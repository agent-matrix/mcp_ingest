"""Offline distribution constraints for the restricted identity exporter."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from mcp_ingest import sdk


def source(*, remote=None, **package):
    server = {"name": "io.example/weather", "version": "1.0.0"}
    if remote is not None:
        server["remotes"] = [remote]
    else:
        server["packages"] = [
            {
                "registryType": "pypi",
                "identifier": "weather",
                "version": server["version"],
                "fileSha256": "a" * 64,
                **package,
            }
        ]
    return {
        "publisher": "io.example",
        "source_url": "https://registry.invalid/weather",
        "artifact_digest": "sha256:" + "a" * 64,
        "server": server,
    }


class DistributionTests(TestCase):
    def assert_quarantined(self, raw, field):
        with TemporaryDirectory() as root:
            target = Path(root) / "snapshot"
            report = sdk.export_catalog([raw], target)
            self.assertEqual(report["items"], [])
            (error,) = report["rejected"]
            self.assertEqual((error["row"], error["field"]), (0, field))
            self.assertNotIn("sensitive", json.dumps(error))
            self.assertFalse(target.exists())

    def test_explicit_and_implicit_defaults(self):
        for kind, url, command in (
            ("pypi", "https://pypi.org/simple", ("uvx", "weather==1.0.0")),
            ("npm", "https://registry.npmjs.org", ("npx", "weather@1.0.0")),
        ):
            for options in (
                {},
                {"registryBaseUrl": url, "transport": "stdio"},
                {"registryBaseUrl": url + "/", "transport": {"type": "stdio"}},
            ):
                with self.subTest(kind=kind, options=options):
                    release = sdk.normalize_source(source(registryType=kind, **options))
                    self.assertEqual(release.command, command)
                    server = release.manifest()["mcp_registration"]["server"]
                    self.assertEqual(server["transport"], "STDIO")
                    self.assertEqual(server["exec"]["cmd"], list(command))

    def test_non_default_origins(self):
        for kind, url in (
            ("pypi", "https://sensitive.invalid/simple"),
            ("npm", "https://registry.npmjs.org.sensitive.invalid"),
            ("npm", "https://pypi.org/simple"),
            ("pypi", "https://pypi.org/simple?token=sensitive"),
            ("pypi", None),
            ("npm", []),
        ):
            with self.subTest(kind=kind, url=url):
                self.assert_quarantined(
                    source(registryType=kind, registryBaseUrl=url), "package.registryBaseUrl"
                )

    def test_unsupported_package_transport(self):
        for value in ({"type": "streamable-http"}, "sse", {}, None, {"type": "stdio", "url": "x"}):
            with self.subTest(value=value):
                self.assert_quarantined(source(transport=value), "package.transport")

    def test_remote_headers(self):
        for kind, path in (("sse", "sse"), ("streamable-http", "mcp")):
            remote = {"type": kind, "url": f"https://weather.invalid/{path}"}
            release = sdk.normalize_source(source(remote={**remote, "headers": []}))
            self.assertEqual(release.endpoint, remote["url"])
            for headers in ([{"name": "X-Tenant", "value": "sensitive"}], {}, None):
                with self.subTest(kind=kind, headers=headers):
                    self.assert_quarantined(
                        source(remote={**remote, "headers": headers}), "remote.headers"
                    )
