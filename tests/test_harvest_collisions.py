"""Several registry entries mapping to one manifest folder must not churn the catalog.

On real registry data ~26% of manifest folders receive more than one
candidate per run (different versions of a server share a folder). The
last one used to win, so files flip-flopped between versions and were
rewritten with a fresh timestamp even when the final content was unchanged
(78k changed files in the 2026-12-21 sync).
"""
import json

from mcp_ingest.registry import harvest as H


def man(version, ts="2026-12-01T00:00:00+00:00", title=None):
    return {"id": "mcp.acme-weather.sse.abc", "name": "io.github.acme/weather", "version": version,
            "title": title or f"Weather {version}", "provenance": {"published_at": f"2026-0{version[2]}-01"},
            "harvest": {"seen_in_latest_run": True, "last_seen_at": ts}}


def test_highest_version_wins_in_any_order(tmp_path):
    for order in (["1.0.0", "1.10.0", "1.9.0"], ["1.10.0", "1.9.0", "1.0.0"], ["1.9.0", "1.0.0", "1.10.0"]):
        p = tmp_path / order[0] / "manifest.json"
        w = H.ManifestWriter()
        for v in order:
            w.write(p, man(v))
        assert json.loads(p.read_text())["version"] == "1.10.0", order


def test_unchanged_winner_leaves_file_byte_identical(tmp_path):
    p = tmp_path / "manifest.json"
    H.write_json(p, man("1.10.0", ts="2026-12-18T14:17:55+00:00"))
    before = p.read_bytes()
    w = H.ManifestWriter()
    for v in ("1.0.0", "1.9.0", "1.10.0"):          # lower versions arrive first and overwrite
        w.write(p, man(v, ts="2026-12-21T08:50:12+00:00"))
    assert p.read_bytes() == before                  # original bytes restored, old timestamp kept
    w2 = H.ManifestWriter()
    for v in ("1.10.0", "1.0.0"):
        w2.write(p, man(v, ts="2026-12-28T08:00:00+00:00"))
    assert p.read_bytes() == before


def test_real_change_is_written_once(tmp_path):
    p = tmp_path / "manifest.json"
    H.write_json(p, man("1.9.0"))
    w = H.ManifestWriter()
    assert w.write(p, man("1.10.0", ts="2026-12-21T00:00:00+00:00")) is True
    assert w.write(p, man("1.9.0")) is False
    assert json.loads(p.read_text())["version"] == "1.10.0"


def test_harvest_is_stable_across_registry_order(tmp_path, monkeypatch):
    def srv(version, url):
        return {"server": {"name": "io.github.acme/weather", "description": "Forecasts.", "version": version,
                           "remotes": [{"type": "sse", "url": url}]},
                "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active", "isLatest": True}}}
    entries = [srv("1.0.0", "https://w.example.com/sse"), srv("1.10.0", "https://w.example.com/sse"),
               srv("1.9.0", "https://w.example.com/sse")]

    class Client:
        order = list(entries)

        def __init__(self, base_url):
            pass

        def iter_servers_latest(self, **kw):
            yield from Client.order

    monkeypatch.setattr(H, "RegistryClient", Client)
    idx_path = H.harvest_registry(out_dir=tmp_path)
    files = sorted(p for p in tmp_path.rglob("manifest.json"))
    assert files
    snap = {p: p.read_bytes() for p in files}
    idx = json.loads(idx_path.read_text())
    for it in idx["items"]:
        assert json.loads((tmp_path / it["manifest_path"]).read_text())["version"] == it["version"]
        assert "_rank" not in it

    import mcp_ingest.registry.normalize as N
    import mcp_ingest.registry.promote as P
    monkeypatch.setattr(N, "utc_now_iso", lambda: "2099-01-01T00:00:00+00:00")
    monkeypatch.setattr(P, "_utc_now_iso", lambda: "2099-01-01T00:00:00+00:00")
    Client.order = list(reversed(entries))
    H.harvest_registry(out_dir=tmp_path)
    assert {p: p.read_bytes() for p in files} == snap      # nothing rewritten
