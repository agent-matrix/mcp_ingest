# Private catalog ingest

`mcp_ingest.sdk.normalize_source(record)` is a pure check for one registry response with three additional fields supplied by a trusted collector. The collector supplies the approved `publisher`, the HTTPS `source_url` and an independently obtained `artifact_digest` in lowercase sha256 form. This step compares declarations only. It cannot establish ownership, artifact safety or permission to operate a release.

Use an active `server` with a reverse-domain name such as `io.example.one/weather`, an exact three-part version and one distribution per record. A title never determines identity. Publisher case is normalized, while the product name is preserved.

- A remote must be a single HTTPS SSE or Streamable HTTP endpoint. Omit `headers` or supply an empty list. The exporter cannot carry header requirements into the manifest.
- A package must use a simple npm or PyPI identifier with a matching version and file digest. Omit `transport` or use `"stdio"` or `{"type":"stdio"}`. Omit `registryBaseUrl` or specify the matching default, `https://registry.npmjs.org` or `https://pypi.org/simple`, with an optional trailing slash. The command does not override the local runner's registry settings. Verify those settings separately before any use.

Other registries, transports, headers, arguments, environments and runners require separate review.

```python
from mcp_ingest.sdk import export_catalog

report = export_catalog(records, private_parent / "snapshot-1")
for error in report["rejected"]:
    quarantine(error["row"], error["field"], error["reason"])
```

The parent must exist, be private to the operator and have a single writer. Supply a fresh destination. Records are zero-indexed. An identical record coalesces. Conflicting sources for the same publisher, product, version and transport are all excluded. The caller retains rejected originals privately by row. An invalid-only batch creates no directory.

The export stages all files before rename. Each manifest has a sibling `source.json` with the full original JSON data in deterministic encoding. Do not submit secrets or private metadata, publish these files or point an installer at a staging directory. The index lists active source records only. No enrollment, demand, approval, validation badge or watchlist is created. The existing `describe` path pair stays unchanged.

Run `python -m pytest -q tests/test_ingest_identity.py tests/test_ingest_distribution.py`. For the catalog replay, add the catalog `scripts` directory at `ba8841eadcf5f145bdf7a93d4df71c4c50277b4d` to PYTHONPATH and set `MATRIX_CATALOG_CHECK=1`. The test alone supplies a synthetic watchlist in temporary directories. To roll back, stop invoking the new exporter and keep the original records and previous snapshot.
