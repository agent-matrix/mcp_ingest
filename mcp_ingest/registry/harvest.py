"""Harvest MCP servers from Registry API into catalog format."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .client import RegistryClient
from .normalize import normalize_registry_server
from .promote import promote_to_agent, promote_to_tool

__all__ = ["harvest_registry"]

log = logging.getLogger(__name__)


def utc_now_iso() -> str:
    """Get current UTC timestamp in ISO format (Python 3.11 compatible)."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def safe_slug(s: str) -> str:
    """Convert string to safe filesystem slug."""
    s = (s or "").lower()
    s = re.sub(r"[^a-z0-9]+", "-", s).strip("-")
    return s or "unknown"


def write_json(path: Path, obj: Any) -> None:
    """Write JSON object to file with pretty formatting."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _without_run_stamp(obj: Any) -> Any:
    """The manifest minus harvest.last_seen_at, which changes on every run."""
    if not isinstance(obj, dict) or not isinstance(obj.get("harvest"), dict):
        return obj
    out = dict(obj)
    out["harvest"] = {k: v for k, v in obj["harvest"].items() if k != "last_seen_at"}
    return out


def write_manifest(path: Path, obj: dict[str, Any]) -> bool:
    """Write a harvested manifest unless only its run timestamp would change.

    Every manifest carries harvest.last_seen_at = <time of this run>. Writing
    it unconditionally rewrote all ~480k catalog files on every weekly sync:
    GitHub then timed out creating the pull request, and the repository grew
    by a full copy of the catalog each week. An unchanged manifest now keeps
    its file (and its earlier last_seen_at); seen_in_latest_run still says it
    was present. Returns True when the file was written.
    """
    if path.exists():
        try:
            old = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            old = None
        if old is not None and _without_run_stamp(old) == _without_run_stamp(obj):
            return False
    write_json(path, obj)
    return True


def group_and_variant(manifest: dict[str, Any]) -> tuple[str, str]:
    """
    Determine deterministic group and variant names for manifest.

    Group: based on server name namespace
    Variant: based on manifest ID (stable, collision-free)
    """
    name = manifest.get("name") or "unknown"
    # Extract namespace (e.g., "io.github.user" from "io.github.user/weather")
    group = safe_slug(name.split("/", 1)[0])

    # Variant based on manifest id (already includes transport + hash)
    variant = safe_slug(manifest.get("id") or "unknown")

    return group, variant


def harvest_registry(
    registry_base_url: str = "https://registry.modelcontextprotocol.io",
    out_dir: str | Path = "catalog",
    updated_since: str | None = None,
    top: int | None = None,
    limit: int = 100,
    promote_tools: bool = True,
    promote_agents: bool = True,
) -> Path:
    """
    Harvest MCP servers from Registry API into catalog format.

    This produces a clean, deterministic catalog with:
    - servers/** as source of truth
    - tools/** and agents/** as promoted siblings (when enabled)
    - relative paths in index.json
    - proper lifecycle states
    - stable manifest IDs

    Parameters
    ----------
    registry_base_url : str
        Base URL of the MCP Registry API
    out_dir : str | Path
        Output directory for catalog
    updated_since : str | None
        ISO timestamp for incremental sync
    top : int | None
        Limit to first N servers (for testing)
    limit : int
        Page size for API pagination
    promote_tools : bool
        If True (default), each high-quality active mcp_server also yields
        a sibling `tool` manifest under tools/<group>/<variant>/manifest.json
        so the MatrixHub Tools tab is populated.
    promote_agents : bool
        If True (default), mcp_servers showing agent signal also yield a
        sibling `agent` manifest under agents/<group>/<variant>/manifest.json.
        Conservative; expect roughly 1-3% of active servers to qualify.

    Returns
    -------
    Path
        Path to generated index.json
    """
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    log.info(
        "Starting registry harvest: registry=%s out=%s top=%s",
        registry_base_url,
        out_dir,
        top or "unlimited",
    )

    client = RegistryClient(base_url=registry_base_url)

    servers_dir = out_dir / "servers"
    servers_dir.mkdir(parents=True, exist_ok=True)
    tools_dir = out_dir / "tools"
    agents_dir = out_dir / "agents"

    items: list[dict[str, Any]] = []
    manifests_active: list[str] = []
    server_count = 0
    manifest_count = 0
    promoted_tools_count = 0
    promoted_agents_count = 0

    for srv in client.iter_servers_latest(updated_since=updated_since, limit=limit, top=top):
        server_count += 1
        server_name = (srv.get("server") or {}).get("name", "unknown")

        log.debug("Processing server %d: %s", server_count, server_name)

        try:
            manifests = normalize_registry_server(srv, registry_base_url)

            for m in manifests:
                manifest_count += 1
                status = (m.get("lifecycle") or {}).get("status", "active")

                # Skip deleted servers (not installable)
                if status == "deleted":
                    log.debug("Skipping deleted manifest: %s", m["id"])
                    continue

                # Determine storage location
                group, variant = group_and_variant(m)
                folder = servers_dir / group / variant
                dest = folder / "manifest.json"

                # Write manifest
                write_manifest(dest, m)

                # Calculate relative path for index
                rel = str(dest.relative_to(out_dir)).replace("\\", "/")

                # Add to items list (includes deprecated for audit)
                items.append(
                    {
                        "type": "mcp_server",
                        "id": m["id"],
                        "name": m.get("name"),
                        "version": m.get("version"),
                        "transport": (m.get("mcp_registration") or {})
                        .get("server", {})
                        .get("transport"),
                        "status": status,
                        "manifest_path": rel,
                    }
                )

                # Add to active manifests list (for ingestion)
                if status == "active":
                    manifests_active.append(rel)

                # ----- Promotion to sibling tool / agent entries -----
                # Each promoted entry preserves the parent's
                # mcp_registration block so MatrixHub's one-click install
                # works without a second lookup.
                if promote_tools and status == "active":
                    tool = promote_to_tool(m)
                    if tool is not None:
                        t_group, t_variant = group_and_variant(tool)
                        t_dest = tools_dir / t_group / t_variant / "manifest.json"
                        write_manifest(t_dest, tool)
                        t_rel = str(t_dest.relative_to(out_dir)).replace("\\", "/")
                        items.append(
                            {
                                "type": "tool",
                                "id": tool["id"],
                                "name": tool.get("name"),
                                "version": tool.get("version"),
                                "transport": (tool.get("mcp_registration") or {})
                                .get("server", {})
                                .get("transport"),
                                "status": "active",
                                "manifest_path": t_rel,
                            }
                        )
                        manifests_active.append(t_rel)
                        promoted_tools_count += 1

                if promote_agents and status == "active":
                    agent = promote_to_agent(m)
                    if agent is not None:
                        a_group, a_variant = group_and_variant(agent)
                        a_dest = agents_dir / a_group / a_variant / "manifest.json"
                        write_manifest(a_dest, agent)
                        a_rel = str(a_dest.relative_to(out_dir)).replace("\\", "/")
                        items.append(
                            {
                                "type": "agent",
                                "id": agent["id"],
                                "name": agent.get("name"),
                                "version": agent.get("version"),
                                "transport": (agent.get("mcp_registration") or {})
                                .get("server", {})
                                .get("transport"),
                                "status": "active",
                                "manifest_path": a_rel,
                            }
                        )
                        manifests_active.append(a_rel)
                        promoted_agents_count += 1

        except Exception as e:
            log.error("Failed to process server %s: %s", server_name, e, exc_info=True)
            continue

    # Dedupe items by manifest_path (latest wins based on version)
    # This fixes the issue where multiple server versions point to the same manifest
    items_by_path: dict[str, dict[str, Any]] = {}
    for item in items:
        path = item["manifest_path"]
        if path not in items_by_path:
            items_by_path[path] = item
        else:
            # Keep the item with the higher version (semantic version comparison would be better)
            existing_version = items_by_path[path].get("version") or ""
            new_version = item.get("version") or ""
            if new_version >= existing_version:
                items_by_path[path] = item

    deduped_items = list(items_by_path.values())

    # Count active vs deprecated from unique manifests only
    active_count = sum(1 for item in deduped_items if item["status"] == "active")
    deprecated_count = sum(1 for item in deduped_items if item["status"] == "deprecated")
    disabled_count = sum(1 for item in deduped_items if item["status"] == "disabled")

    # Per-type breakdown for the homepage tabs (MCP / Tools / Agents).
    by_type: dict[str, int] = {}
    for item in deduped_items:
        if item.get("status") != "active":
            continue
        t = item.get("type") or "mcp_server"
        by_type[t] = by_type.get(t, 0) + 1

    log.info(
        "Harvest complete: %d servers, %d unique manifests "
        "(%d active, %d deprecated, %d disabled) | promoted: tools=%d agents=%d",
        server_count,
        len(deduped_items),
        active_count,
        deprecated_count,
        disabled_count,
        promoted_tools_count,
        promoted_agents_count,
    )

    # Build top-level index.json (MatrixHub-friendly)
    # Only include active manifests in the manifests[] stream for ingestion
    active_manifest_paths = [
        item["manifest_path"] for item in deduped_items if item["status"] == "active"
    ]

    index = {
        "generated_at": utc_now_iso(),
        "source": {
            "kind": "mcp-registry",
            "registry_base_url": registry_base_url,
            "endpoint": "/v0.1/servers?version=latest",
            "updated_since": updated_since,
        },
        "counts": {
            "total_items": len(deduped_items),
            "active_manifests": active_count,
            "deprecated": deprecated_count,
            "disabled": disabled_count,
            "by_type": dict(sorted(by_type.items())),
        },
        "items": sorted(deduped_items, key=lambda x: (x["id"], x["manifest_path"])),
        "manifests": sorted(active_manifest_paths),
    }

    index_path = out_dir / "index.json"
    write_json(index_path, index)

    log.info("Wrote index to: %s", index_path)
    return index_path
