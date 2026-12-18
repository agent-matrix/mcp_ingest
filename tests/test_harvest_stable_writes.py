"""harvest_registry must not rewrite manifests whose only change is the run timestamp."""
import json

from mcp_ingest.registry import harvest as H


def m(ts, version="1.0.0"):
    return {"id": "mcp.x", "version": version, "name": "x",
            "harvest": {"seen_in_latest_run": True, "last_seen_at": ts}}


def test_unchanged_manifest_keeps_its_file(tmp_path):
    p = tmp_path / "servers" / "g" / "v" / "manifest.json"
    assert H.write_manifest(p, m("2026-12-01T00:00:00+00:00")) is True
    before = p.read_bytes()
    assert H.write_manifest(p, m("2026-12-08T00:00:00+00:00")) is False
    assert p.read_bytes() == before


def test_real_change_is_written(tmp_path):
    p = tmp_path / "manifest.json"
    H.write_manifest(p, m("2026-12-01T00:00:00+00:00"))
    assert H.write_manifest(p, m("2026-12-08T00:00:00+00:00", version="1.1.0")) is True
    data = json.loads(p.read_text())
    assert data["version"] == "1.1.0"
    assert data["harvest"]["last_seen_at"] == "2026-12-08T00:00:00+00:00"


def test_unreadable_old_file_is_replaced(tmp_path):
    p = tmp_path / "manifest.json"
    p.write_text("{not json")
    assert H.write_manifest(p, m("2026-12-08T00:00:00+00:00")) is True


def test_harvest_registry_rerun_rewrites_nothing(tmp_path, monkeypatch):
    servers = [{"server": {"name": "io.github.acme/weather", "description": "Forecasts.", "version": "1.0.0",
                           "remotes": [{"type": "streamable-http", "url": "https://weather.example.com/mcp"}]},
                "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active", "isLatest": True}}}]

    class FakeClient:
        def __init__(self, base_url):
            pass

        def iter_servers_latest(self, **kw):
            yield from servers

    monkeypatch.setattr(H, "RegistryClient", FakeClient)
    H.harvest_registry(out_dir=tmp_path)
    files = sorted(p for p in tmp_path.rglob("manifest.json"))
    assert files
    snap = {p: p.read_bytes() for p in files}
    import mcp_ingest.registry.normalize as N
    import mcp_ingest.registry.promote as P
    monkeypatch.setattr(N, "utc_now_iso", lambda: "2099-01-01T00:00:00+00:00")
    monkeypatch.setattr(P, "_utc_now_iso", lambda: "2099-01-01T00:00:00+00:00")
    H.harvest_registry(out_dir=tmp_path)
    assert {p: p.read_bytes() for p in files} == snap
