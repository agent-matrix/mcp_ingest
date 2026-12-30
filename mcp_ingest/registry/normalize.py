"""Normalize MCP Registry ServerResponse to MatrixHub-compatible manifests."""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any

__all__ = ["normalize_registry_server"]


# Default runtime hint per registry type, used when the registry payload
# omits the optional `runtimeHint` field. Without this fallback, otherwise
# valid servers (e.g. io.github.ExpertVagabond/watsonx) get marked
# `disabled` even though their identifier and version are present.
RUNTIME_HINT_BY_TYPE: dict[str, str] = {
    "npm": "npx",
    "pypi": "uvx",
    "oci": "docker",
    "docker": "docker",
}

# Version separator for `<identifier><sep><version>` per registry type.
# npm uses `name@version`; pypi/uvx uses `name==version`; OCI/docker uses
# `image:tag`. The previous implementation hard-coded `==` which produced
# unrunnable commands like `npx pkg==1.0.1` for npm packages.
VERSION_SEP_BY_TYPE: dict[str, str] = {
    "npm": "@",
    "pypi": "==",
    "oci": ":",
    "docker": ":",
}


def utc_now_iso() -> str:
    """Get current UTC timestamp in ISO format (Python 3.11 compatible)."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def short_hash(s: str) -> str:
    """Generate short hash for stable identity keys."""
    return hashlib.sha256(s.encode("utf-8")).hexdigest()[:10]


def stable_manifest_id(server_name: str, transport: str, variant_key: str) -> str:
    """
    Generate collision-proof manifest ID for DB-safe upserts.

    Format: mcp.{server_name}.{transport}.{hash}
    Example: mcp.io.github.user-weather.stdio.a1b2c3d4e5
    """
    safe_name = server_name.replace("/", "-").replace(".", "-")
    return f"mcp.{safe_name}.{transport.lower()}.{short_hash(variant_key)}"


def pick_links(server: dict[str, Any]) -> dict[str, Any]:
    """Extract repository/homepage/documentation links from server metadata."""
    links: dict[str, Any] = {}

    # Repository can be a string or object with url field
    repo = server.get("repository")
    if isinstance(repo, dict):
        repo_url = repo.get("url")
    elif isinstance(repo, str):
        repo_url = repo
    else:
        repo_url = None

    if repo_url:
        links["repository"] = repo_url
        links["homepage"] = repo_url
        links["documentation"] = repo_url

    return links


def build_lifecycle(status: str, reason: str | None = None) -> dict[str, Any]:
    """
    Build lifecycle object, omitting None values for schema compliance.

    The catalog schema requires deprecated_at/reason/replaced_by to be strings when present,
    so we omit them entirely when they are None.
    """
    lifecycle: dict[str, Any] = {"status": status}
    # Only include optional fields if they have values
    if reason:
        lifecycle["reason"] = reason
    # deprecated_at, replaced_by are omitted when None
    return lifecycle


def _fill(text: str, variables: Any) -> str | None:
    """Put known values into ``{name}`` placeholders.

    A required placeholder without a value stays visible, because the user has to
    fill it in. None means that an optional one has no value: leave the argument out.
    """
    for name, spec in (variables if isinstance(variables, dict) else {}).items():
        mark = "{" + str(name) + "}"
        if mark not in text:
            continue
        spec = spec if isinstance(spec, dict) else {}
        value = spec.get("value", spec.get("default"))
        if value not in (None, ""):
            text = text.replace(mark, str(value))
        elif not spec.get("isRequired"):
            return None
    return text


def render_arguments(args: Any) -> list[str]:
    """Registry argument objects as plain command-line words."""
    out: list[str] = []
    for arg in args if isinstance(args, list) else []:
        if isinstance(arg, str):
            out.append(arg)
            continue
        if not isinstance(arg, dict):
            continue
        name = str(arg.get("name") or "")
        named = arg.get("type") == "named" and bool(name)
        value = arg.get("value", arg.get("default"))
        if named and str(arg.get("format") or "") == "boolean":
            if str(value if value is not None else arg.get("isRequired", False)).lower() == "true":
                out.append(name)
            continue
        if value in (None, ""):
            hint = arg.get("valueHint") or ("" if named else name)
            if named and not hint:
                out.append(name)  # a bare flag such as -y
            elif arg.get("isRequired"):
                out += ([name] if named else []) + ["{" + str(hint or "value") + "}"]
            continue
        text = _fill(str(value), arg.get("variables"))
        if text is not None:
            out += ([name] if named else []) + [text]
    return out


def _has_tag(image: str) -> bool:
    return "@" in image or ":" in image.rsplit("/", 1)[-1]


def _docker_command(rt: str, args: list[str], image: str) -> list[str]:
    """``docker run -i --rm <options> <image>``; -i because MCP talks over stdin."""
    if args[:1] == ["run"]:
        args = args[1:]
    # Some publishers repeat the image, without its tag, as the last argument.
    if args and args[-1] in (image, image.rsplit("@", 1)[0], image.rsplit(":", 1)[0]):
        args = args[:-1]
    flags = [f for f in ("-i", "--rm") if f not in args]
    return [rt, "run", *flags, *args, image]


def to_stdio_exec(pkg: dict[str, Any]) -> dict[str, Any] | None:
    """
    Convert registry package to exec command for STDIO transport.

    Registry packages include:
    - registryType (pypi/npm/oci/...)
    - identifier
    - version
    - runtimeHint (uvx/npx/docker/...) - optional
    - runtimeArguments []

    When `runtimeHint` is absent we infer it from `registryType`. The
    version separator also varies per type (`@` for npm, `==` for pypi,
    `:` for oci/docker). Returns None only if neither a hint nor a
    derivable hint is available, or if `identifier` is missing.
    """
    reg_type = (pkg.get("registryType") or "").strip().lower()
    rt = (pkg.get("runtimeHint") or "").strip()
    if not rt:
        rt = RUNTIME_HINT_BY_TYPE.get(reg_type, "")

    args = render_arguments(pkg.get("runtimeArguments"))
    ident = pkg.get("identifier")
    ver = pkg.get("version")

    if not (rt and ident):
        return None

    sep = VERSION_SEP_BY_TYPE.get(reg_type, "==")
    if reg_type in ("oci", "docker") and rt in ("docker", "podman"):
        image = str(ident) if _has_tag(str(ident)) or not ver else f"{ident}:{ver}"
        return {"cmd": _docker_command(rt, args, image), "env": {}}
    if ver:
        return {"cmd": [rt, *args, f"{ident}{sep}{ver}"], "env": {}}
    return {"cmd": [rt, *args, str(ident)], "env": {}}


def normalize_registry_server(
    server_response: dict[str, Any], registry_base_url: str
) -> list[dict[str, Any]]:
    """
    Convert a Registry ServerResponse into MatrixHub-compatible manifests.

    One registry server can produce multiple manifests:
    - Each package (stdio install) → one manifest
    - Each remote (SSE/WS URL) → one manifest

    Parameters
    ----------
    server_response : dict
        ServerResponse from registry API
    registry_base_url : str
        Base URL of the registry (for provenance)

    Returns
    -------
    list[dict]
        List of MatrixHub mcp_server manifests
    """
    server = server_response.get("server") or {}
    meta = server_response.get("_meta") or {}

    # Extract core server info
    server_name = server.get("name") or server.get("serverName") or "unknown"
    title = server.get("title")
    description = server.get("description")
    version = server.get("version")

    # Lifecycle status from registry metadata
    official_meta = meta.get("io.modelcontextprotocol.registry/official") or {}
    status = official_meta.get("status") or meta.get("status") or "active"
    published_at = official_meta.get("publishedAt") or meta.get("publishedAt")
    updated_at = official_meta.get("updatedAt") or meta.get("updatedAt")

    manifests: list[dict[str, Any]] = []
    links = pick_links(server)

    # Extract inputs/variables if present
    inputs = server.get("inputs") or {}
    variables = inputs.get("variables") or {}

    # 1) Process packages => STDIO manifests
    for pkg in server.get("packages") or []:
        reg_type = pkg.get("registryType")
        identifier = pkg.get("identifier")
        pkg_version = pkg.get("version")

        variant_key = f"{server_name}|package|{reg_type}|{identifier}|{pkg_version}"
        mid = stable_manifest_id(server_name, "STDIO", variant_key)

        # Check if we can build a valid exec command
        exec_cmd = to_stdio_exec(pkg)
        if exec_cmd is None:
            # Can't infer a runner even after the registryType fallback;
            # mark as disabled with the precise reason so operators can
            # tell what's missing without re-reading the manifest.
            manifest_status = "disabled"
            if not identifier:
                lifecycle_reason = "Missing required package metadata (identifier)"
            else:
                lifecycle_reason = (
                    "Missing required package metadata (runtimeHint not provided "
                    f"and registryType={reg_type!r} not in the inference table)"
                )
        else:
            manifest_status = status
            lifecycle_reason = None

        manifest = {
            "type": "mcp_server",
            "id": mid,
            "name": server_name,
            "title": title,
            "description": description,
            "version": version,
            "mcp_registration": {
                "server": {
                    "transport": "STDIO",
                    "exec": exec_cmd or {"cmd": [], "env": {}},
                }
            },
            "packages": [pkg],
            "links": links,
            "provenance": {
                "source": "mcp-registry",
                "registry_base_url": registry_base_url,
                "server_name": server_name,
                "server_version": version,
                "published_at": published_at,
                "updated_at": updated_at,
                "identity_key": short_hash(variant_key),
            },
            "lifecycle": build_lifecycle(manifest_status, lifecycle_reason),
            "harvest": {"seen_in_latest_run": True, "last_seen_at": utc_now_iso()},
        }

        # Add inputs/variables if present
        if variables:
            manifest["inputs"] = {"variables": variables}

        # Add tags and license if present
        if server.get("tags"):
            manifest["tags"] = server["tags"]
        if server.get("license"):
            manifest["license"] = server["license"]

        manifests.append(manifest)

    # 2) Process remotes => SSE/WS manifests
    for remote in server.get("remotes") or []:
        rtype = (remote.get("transport") or remote.get("type") or "").upper()
        url = remote.get("url")

        # Map registry transport names to MatrixHub supported transports
        if rtype in ("SSE", "STREAMABLE_HTTP", "HTTP"):
            transport = "SSE"
        elif rtype in ("WS", "WEBSOCKET"):
            transport = "WS"
        else:
            transport = "SSE"  # Default fallback

        variant_key = f"{server_name}|remote|{transport}|{url}"
        mid = stable_manifest_id(server_name, transport, variant_key)

        manifest = {
            "type": "mcp_server",
            "id": mid,
            "name": server_name,
            "title": title,
            "description": description,
            "version": version,
            "mcp_registration": {"server": {"transport": transport, "url": url}},
            "remotes": [remote],
            "links": links,
            "provenance": {
                "source": "mcp-registry",
                "registry_base_url": registry_base_url,
                "server_name": server_name,
                "server_version": version,
                "published_at": published_at,
                "updated_at": updated_at,
                "identity_key": short_hash(variant_key),
            },
            "lifecycle": build_lifecycle(status),
            "harvest": {"seen_in_latest_run": True, "last_seen_at": utc_now_iso()},
        }

        # Add inputs/variables if present
        if variables:
            manifest["inputs"] = {"variables": variables}

        # Add tags and license if present
        if server.get("tags"):
            manifest["tags"] = server["tags"]
        if server.get("license"):
            manifest["license"] = server["license"]

        manifests.append(manifest)

    return manifests
