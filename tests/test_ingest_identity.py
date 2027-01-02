"""Deterministic, private export with the actual LM-015 reader when supplied."""

import hashlib
import json
import os
import socket
import subprocess
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest

from mcp_ingest import sdk


def record(publisher="io.example.one", version="1.0.0"):
    return {
        "publisher": publisher,
        "source_url": "https://registry.invalid/records/weather",
        "artifact_digest": "sha256:" + hashlib.sha256((publisher + version).encode()).hexdigest(),
        "server": {
            "name": publisher + "/weather",
            "title": "Weather",
            "version": version,
            "repository": {"url": "https://git.invalid/example/weather"},
            "remotes": [{"type": "streamable-http", "url": "https://weather.invalid/mcp/"}],
        },
        "_meta": {"fixture": {"origin": "example", "links": ["original", "archive"]}},
    }


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    spy = Mock(side_effect=AssertionError("unexpected external action"))
    for obj, name in [
        (socket, "create_connection"),
        (socket.socket, "connect"),
        (socket, "getaddrinfo"),
        (subprocess, "Popen"),
        (os, "system"),
        (sdk, "autoinstall"),
        (sdk, "HubClient"),
    ]:
        monkeypatch.setattr(obj, name, spy)
    yield
    spy.assert_not_called()


def snapshot(root):
    return {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def test_identity_and_original(tmp_path):
    a = record("io.example.ONE")
    doc = sdk.normalize_source(a)
    assert doc.entity_id == sdk.normalize_source(record(version="2.0.0")).entity_id
    assert doc.entity_id != sdk.normalize_source(record("io.example.two")).entity_id
    out = tmp_path / "new"
    (row,) = sdk.export_catalog([a, a], out)["items"]
    file = out / row["manifest_path"]
    source = file.with_name("source.json")
    assert json.loads(source.read_text()) == a
    manifest = json.loads(file.read_text())
    assert (
        manifest["provenance"]["source_digest"]
        == "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()
    )
    server = manifest["mcp_registration"]["server"]
    assert (
        server["transport"] == "STREAMABLE-HTTP" and server["url"] == "https://weather.invalid/mcp/"
    )


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", "latest"),
        ("version", "01.0.0"),
        ("version", "1.2.*"),
        ("publisher", "io.example.other"),
        ("serverName", "io.other/weather"),
        ("status", "archived"),
        ("name", "io.example.one/../file"),
        ("name", "no-namespace"),
        ("remotes", []),
        ("remotes", [{"type": "sse", "url": "https://bad.invalid"}]),
        ("remotes", [{"type": "streamable-http", "url": "https://secret@bad.invalid/mcp"}]),
        ("remotes", [{}, {}]),
        ("artifact_digest", "sha256:" + "0" * 64),
    ],
)
def test_bad_row_leaves_no_files(tmp_path, field, value):
    raw = record()
    raw["server"][field] = value
    report = sdk.export_catalog([raw], tmp_path / "new")
    (error,) = report["rejected"]
    assert error["field"] and error["reason"] and error["row"] == 0
    assert not report["items"] and "secret" not in json.dumps(error)
    assert list(tmp_path.iterdir()) == []


def test_conflicting_release_rejects_both_sources(tmp_path):
    a = record()
    b = {**a, "artifact_digest": "sha256:" + "b" * 64}
    report = sdk.export_catalog([a, b], tmp_path / "new")
    assert [r["row"] for r in report["rejected"]] == [0, 1]
    assert list(tmp_path.iterdir()) == []


def test_pinned_package_never_runs(tmp_path):
    raw = record()
    del raw["server"]["remotes"]
    pkg = {
        "registryType": "pypi",
        "identifier": "weather",
        "version": "1.0.0",
        "fileSha256": raw["artifact_digest"][7:],
    }
    raw["server"]["packages"] = [pkg]
    assert sdk.normalize_source(raw).command == ("uvx", "weather==1.0.0")
    pkg["fileSha256"] = "0" * 64
    report = sdk.export_catalog([raw], tmp_path / "new")
    assert report["rejected"][0]["field"] == "package.fileSha256"


def test_original_describe_contract(tmp_path):
    paths = sdk.describe(name="weather", url="https://weather.invalid", out_dir=tmp_path)
    assert paths == {
        "manifest_path": str(tmp_path / "manifest.json"),
        "index_path": str(tmp_path / "index.json"),
    }
    before = snapshot(tmp_path)
    with pytest.raises(FileExistsError):
        sdk.export_catalog([record()], tmp_path)
    assert snapshot(tmp_path) == before


def test_interrupted_export_is_private(tmp_path, monkeypatch):
    from pathlib import Path

    original = Path.write_bytes

    def fail(path, data):
        if path.name == "index.json":
            raise OSError("interrupted")
        return original(path, data)

    monkeypatch.setattr(Path, "write_bytes", fail)
    with pytest.raises(OSError):
        sdk.export_catalog([record()], tmp_path / "new")
    assert list(tmp_path.iterdir()) == []


def test_twice(tmp_path):
    rows = [
        record(),
        record(version="test"),
        record(version="2.0.0"),
        record("io.example.two"),
        {**record(), "publisher": None},
    ]
    outputs = []
    for name in ("first", "second"):
        root = tmp_path / name
        report = sdk.export_catalog(rows, root)
        assert [x["field"] for x in report["rejected"]] == ["version", "publisher"]
        assert len(report["items"]) == 3 and len({i["id"] for i in report["items"]}) == 2
        outputs.append((report, snapshot(root)))
        if os.getenv("MATRIX_CATALOG_CHECK") == "1":
            import catalog_index
            import maintained_overlay as overlay

            assert catalog_index.load(root)["items"] == report["items"]
            entries = []
            for row in report["items"]:
                entries.append(
                    {k: row[k] for k in (*overlay.KEY, "manifest_path", "manifest_digest")}
                    | {
                        "permission": "granted",
                        "permission_ref": "consent:fixture",
                        "license_review_ref": "approved:fixture",
                        "maintainer": "fixture",
                        "expires_at": "2030-01-02T00:00:00Z",
                        "support_scope": "read-only-health",
                        "fixture_id": "fixture@sha256:" + "a" * 64,
                    }
                )
            watch = root / overlay.WATCHLIST
            watch.parent.mkdir()
            watch.write_text(json.dumps({"schema_version": 1, "entries": entries}))
            result = overlay.export(root, now=datetime(2030, 1, 1, tzinfo=timezone.utc))
            assert not result["rejected"] and not result["selected"]
            assert list(map(overlay.release_key, result["eligible"])) == list(
                map(overlay.release_key, report["items"])
            )
    assert outputs[0] == outputs[1]
