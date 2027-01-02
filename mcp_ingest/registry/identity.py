"""Offline release normalization. Only explicitly pinned public registry records."""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from urllib.parse import urlsplit

from ..emit.manifest import build_manifest

VERSION = (
    r"(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}"
    r"(?:-[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?(?:\+[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?"
)
SLUG = r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}"
LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
DEFAULT_REGISTRIES = {"npm": "https://registry.npmjs.org", "pypi": "https://pypi.org/simple"}


class RejectedError(ValueError):
    def __init__(self, field: str, reason: str):
        self.field, self.reason = field, reason
        super().__init__(f"{field}: {reason}")


def _require(condition, field, reason):
    if not condition:
        raise RejectedError(field, reason)


def _match(value, pattern, field):
    _require(isinstance(value, str) and re.fullmatch(pattern, value), field, "missing or invalid")
    return value


def _url(value, field):
    _match(value, r"https://[^\s\\?#\x00-\x1f\x7f]+", field)
    try:
        parts = urlsplit(value)
        valid = parts.hostname and parts.username is None and parts.port in (None, 443)
    except ValueError:
        valid = False
    _require(valid, field, "expected public HTTPS reference without credentials")
    return value


def _encode(obj):
    return json.dumps(
        obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode()


def _hash(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Release:
    publisher: str
    product_id: str
    version: str
    transport: str
    artifact_digest: str
    source_url: str
    original: bytes
    endpoint: str | None = None
    command: tuple[str, ...] = ()

    @property
    def entity_id(self):
        return self.publisher + "/" + self.product_id

    @property
    def key(self):
        return (self.publisher, self.product_id, self.version, self.transport)

    def manifest(self):
        doc = build_manifest(
            server_name=self.entity_id,
            entity_id=self.entity_id,
            entity_name=self.entity_id,
            version=self.version,
            transport=self.transport.upper(),
            server_url=self.endpoint,
            exec_cmd=list(self.command) or None,
        )
        doc["artifact_digest"] = self.artifact_digest
        doc["provenance"] = {
            "server_name": self.entity_id,
            "source_url": self.source_url,
            "source_digest": _hash(self.original),
        }
        return doc


def normalize_source(raw: dict[str, Any]) -> Release:
    """Parse one registry envelope plus publisher, source URL and independently pinned digest."""
    _require(isinstance(raw, dict), "record", "expected object")
    try:
        original = _encode(raw)
        _require(json.loads(original) == raw, "record", "lossy JSON")
    except (TypeError, ValueError, RecursionError) as exc:
        raise RejectedError("record", "invalid JSON") from exc
    server = raw.get("server")
    _require(isinstance(server, dict), "server", "expected object")
    meta = raw.get("_meta", {})
    _require(isinstance(meta, dict), "_meta", "expected object")
    official = meta.get("io.modelcontextprotocol.registry/official", {})
    _require(isinstance(official, dict), "_meta", "expected registry metadata")
    _require(
        all(part.get("status", "active") == "active" for part in (raw, server, meta, official)),
        "status",
        "not an active record",
    )
    name = _match(server.get("name"), r"[^/]+/[^/]+", "server.name")
    publisher, product = name.split("/")
    publisher = publisher.lower()
    _match(publisher, rf"{LABEL}(?:\.{LABEL})+", "publisher")
    _require(
        len(publisher) <= 100
        and isinstance(raw.get("publisher"), str)
        and raw["publisher"].lower() == publisher,
        "publisher",
        "missing or conflicting publisher",
    )
    _require(
        server.get("serverName", name) == name
        and server.get("publisher", raw["publisher"]) == raw["publisher"],
        "server.name",
        "conflicting identity",
    )
    _match(product, SLUG, "product_id")
    version = _match(server.get("version"), VERSION, "version")
    _require(len(version) <= 100, "version", "version too long")
    source = _url(raw.get("source_url"), "source_url")
    digest = _match(raw.get("artifact_digest"), r"sha256:[0-9a-f]{64}", "artifact_digest")
    _require(
        server.get("artifact_digest", digest) == digest, "artifact_digest", "conflicting digest"
    )
    packages, remotes = server.get("packages", []), server.get("remotes", [])
    _require(
        isinstance(packages, list)
        and isinstance(remotes, list)
        and len(packages) + len(remotes) == 1,
        "transport",
        "expected exactly one distribution",
    )
    item = (packages or remotes)[0]
    _require(isinstance(item, dict), "transport", "expected object")
    if remotes:
        _require(item.get("headers", []) == [], "remote.headers", "headers require separate review")
        transport = item.get("type") or item.get("transport")
        _require(
            transport in ("sse", "streamable-http")
            and item.get("transport", transport) == transport,
            "transport",
            "unsupported remote",
        )
        endpoint = _url(item.get("url"), "remote.url")
        _require(
            transport != "sse" or endpoint.rstrip("/").endswith("/sse"),
            "remote.url",
            "expected explicit SSE endpoint",
        )
        return Release(publisher, product, version, transport, digest, source, original, endpoint)
    _require(item.get("version") == version, "package.version", "conflicting version")
    _require(
        item.get("fileSha256") == digest[7:], "package.fileSha256", "missing or conflicting digest"
    )
    kind = item.get("registryType")
    _require(kind in ("npm", "pypi"), "package.registryType", "unsupported package")
    # The emitted command carries only a version pin, with no custom index or endpoint.
    registry = DEFAULT_REGISTRIES[kind]
    _require(
        item.get("registryBaseUrl", registry) in (registry, registry + "/"),
        "package.registryBaseUrl",
        "expected the default package registry",
    )
    _require(
        item.get("transport", "stdio") in ("stdio", {"type": "stdio"}),
        "package.transport",
        "only stdio packages are supported",
    )
    _require(
        not any(
            item.get(k) for k in ("runtimeArguments", "packageArguments", "environmentVariables")
        ),
        "package",
        "arguments or environment require separate review",
    )
    package = _match(item.get("identifier"), SLUG, "package.identifier")
    runner, sep = ("uvx", "==") if kind == "pypi" else ("npx", "@")
    _require(item.get("runtimeHint", runner) == runner, "package.runtimeHint", "unexpected runner")
    return Release(
        publisher,
        product,
        version,
        "stdio",
        digest,
        source,
        original,
        command=(runner, package + sep + version),
    )


def export_catalog(records: Iterable[dict], destination: str | Path) -> dict:
    """Build a fresh isolated catalog. Quarantine every side of a release collision."""
    dest = Path(destination)
    if dest.exists() or dest.is_symlink():
        raise FileExistsError(dest)
    groups = defaultdict(list)
    rejected = []
    for number, record in enumerate(records):
        try:
            release = normalize_source(record)
        except RejectedError as exc:
            rejected.append({"row": number, "field": exc.field, "reason": exc.reason})
        else:
            groups[release.key].append((number, release))
    ready = []
    for key in sorted(groups):
        rows = groups[key]
        if len({r.original for _, r in rows}) != 1:
            rejected.extend(
                {"row": n, "field": "release", "reason": "conflicting sources"} for n, _ in rows
            )
        else:
            ready.append(rows[0][1])
    errors = sorted(rejected, key=lambda e: e["row"])
    if not ready:
        return {"items": [], "rejected": errors}
    items = []
    with TemporaryDirectory(dir=dest.parent) as tmp:
        stage = Path(tmp) / "snapshot"
        stage.mkdir(mode=0o700)
        for release in ready:
            path = f"servers/{release.publisher}/{_hash(_encode(release.key))[7:]}/manifest.json"
            target = stage / path
            target.parent.mkdir(parents=True)
            data = _encode(release.manifest())
            target.write_bytes(data)
            target.with_name("source.json").write_bytes(release.original)
            items.append(
                {
                    "id": release.entity_id,
                    "name": release.entity_id,
                    "type": "mcp_server",
                    "publisher": release.publisher,
                    "product_id": release.product_id,
                    "version": release.version,
                    "transport": release.transport,
                    "artifact_digest": release.artifact_digest,
                    "status": "active",
                    "manifest_path": path,
                    "manifest_digest": _hash(data),
                }
            )
        index = {"items": items, "manifests": [item["manifest_path"] for item in items]}
        (stage / "index.json").write_bytes(_encode(index))
        stage.rename(dest)
    return {"items": items, "rejected": errors}
