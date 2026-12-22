"""Switch from Claude / Anthropic in 5 Minutes — 100% Local Export & Config Importer.

Ingests non-technical business owners' existing Anthropic/Claude assets directly into
their local **Company Brain** (``~/.aither/company-brain/imported-from-claude/``) and an
**AitherOne** import index (ready for Docs & Notes / Proposals / Company Brain) with
**zero bytes uploaded to any cloud** and automatic secret/PII redaction:

Supported sources (any combination):
1. ``claude.ai`` ``Export Data`` ZIP (or extracted folder):
   - ``projects.json`` (Claude Projects name, custom prompt template, attached knowledge docs)
   - ``conversations.json`` (chat history distilled into searchable Markdown notes)
   - ``memories.json`` / ``user_preferences.json`` (custom instructions & brand tone)
2. ``claude_desktop_config.json``:
   - Extracts configured MCP servers into ``~/.aither/imported-claude-mcp.json`` while
     stripping/redacting any API keys, tokens, or Anthropic credentials.
3. ``CLAUDE.md`` (or business SOP markdown):
   - Imports operating instructions directly into Company Brain + AitherOne.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

from adk.business_flavor import (
    default_aither_home,
    load_business_config,
    save_business_config,
)

# Defensive PII / credential redaction (never lets raw secrets enter Company Brain or AitherOne).
_SECRET_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{12,}\b")),
    ("openai_key", re.compile(r"\bsk-(?:proj-|live-|test-)?[A-Za-z0-9_\-]{20,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("stripe_key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    (
        "private_key_pem",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
    ),
    ("ssn", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
)

_SENSITIVE_ENV_KEY_RE = re.compile(
    r"(KEY|TOKEN|SECRET|PASS|AUTH|CREDENTIAL|COOKIE|BEARER)", re.IGNORECASE
)
_MAX_ZIP_MEMBER_BYTES = 25 * 1024 * 1024  # 25 MiB guard per JSON member
_MAX_CONVERSATIONS = 500


def redact_sensitive_text(text: str) -> Tuple[str, int]:
    """Redact API keys, private keys, and SSNs from imported prose.

    Returns (clean_text, redactions).
    """
    if not text:
        return "", 0
    total = 0
    out = text
    for label, pattern in _SECRET_PATTERNS:
        out, count = pattern.subn(f"[REDACTED:{label}]", out)
        total += count
    return out, total


def _safe_slug(name: str, fallback: str = "item") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").strip().lower()).strip("-")
    return slug[:60] or fallback


def _read_json_from_export(source: Path, member_names: Tuple[str, ...]) -> Optional[Any]:
    """Read a JSON file from either a ZIP archive or an extracted directory safely."""
    if source.is_dir():
        for name in member_names:
            candidate = source / name
            if candidate.is_file() and candidate.stat().st_size <= _MAX_ZIP_MEMBER_BYTES:
                try:
                    return json.loads(candidate.read_text(encoding="utf-8", errors="replace"))
                except (OSError, json.JSONDecodeError):
                    continue
        return None

    if source.is_file() and zipfile.is_zipfile(source):
        with zipfile.ZipFile(source, "r") as zf:
            names_map = {
                Path(info.filename).name.lower(): info
                for info in zf.infolist()
                if not info.is_dir()
            }
            for name in member_names:
                info = names_map.get(name.lower())
                if info is None or info.file_size > _MAX_ZIP_MEMBER_BYTES:
                    continue
                # Guard against zip path traversal even though we read in memory
                if ".." in Path(info.filename).parts:
                    continue
                try:
                    raw = zf.read(info.filename).decode("utf-8", errors="replace")
                    return json.loads(raw)
                except (KeyError, json.JSONDecodeError, UnicodeDecodeError):
                    continue
    return None


def _extract_message_text(msg: Mapping[str, Any]) -> str:
    """Extract readable prose from a Claude export chat message (handles text + content blocks)."""
    direct = msg.get("text")
    if isinstance(direct, str) and direct.strip():
        return direct.strip()
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, Mapping) and block.get("type") in (None, "text"):
                val = block.get("text")
                if isinstance(val, str) and val.strip():
                    parts.append(val.strip())
        return "\n".join(parts).strip()
    return ""


def parse_claude_export_payload(
    *,
    projects_data: Optional[Any] = None,
    conversations_data: Optional[Any] = None,
    memories_data: Optional[Any] = None,
    desktop_config_data: Optional[Any] = None,
    claude_md_text: str = "",
) -> Dict[str, Any]:
    """Pure, in-memory parser for Claude web exports, Desktop MCP configs, and CLAUDE.md.

    Safe to call from CLI, Genesis HTTP API, or offline tests (zero network, zero Anthropic calls).
    """
    docs: List[Dict[str, Any]] = []
    mcp_connectors: List[Dict[str, Any]] = []
    redactions = 0
    projects_count = 0
    conversations_count = 0
    instructions_count = 0

    # 1. Projects (Claude Projects -> AitherOne Project Docs + Company Brain SOPs)
    if isinstance(projects_data, list):
        for idx, proj in enumerate(projects_data):
            if not isinstance(proj, Mapping):
                continue
            title = str(
                proj.get("name") or proj.get("title") or f"Claude Project {idx + 1}"
            ).strip()
            prompt_tpl = str(
                proj.get("prompt_template") or proj.get("custom_instructions") or ""
            ).strip()
            desc = str(proj.get("description") or "").strip()

            sections: List[str] = [
                f"# {title}\n",
                "*Imported privately from Claude Projects into AitherOne & Company Brain.*\n",
            ]
            if desc:
                clean_desc, r = redact_sensitive_text(desc)
                redactions += r
                sections.append(f"## Overview\n\n{clean_desc}\n")
            if prompt_tpl:
                clean_tpl, r = redact_sensitive_text(prompt_tpl)
                redactions += r
                sections.append(f"## Operating Instructions & Style\n\n{clean_tpl}\n")
                instructions_count += 1

            proj_docs = proj.get("docs") or proj.get("files") or []
            if isinstance(proj_docs, list):
                for doc in proj_docs:
                    if not isinstance(doc, Mapping):
                        continue
                    fname = str(doc.get("filename") or doc.get("name") or "attachment.md").strip()
                    body = str(doc.get("content") or doc.get("extracted_content") or "").strip()
                    if body:
                        clean_body, r = redact_sensitive_text(body)
                        redactions += r
                        sections.append(f"### Attached Knowledge: {fname}\n\n{clean_body}\n")

            markdown = "\n".join(sections).strip() + "\n"
            docs.append(
                {
                    "kind": "project",
                    "aitherone_collection": "proposals_and_sops",
                    "title": title,
                    "slug": f"project-{_safe_slug(title, f'project-{idx + 1}')}",
                    "markdown": markdown,
                }
            )
            projects_count += 1

    # 2. Memories / Custom Instructions
    mem_entries: List[str] = []
    if isinstance(memories_data, list):
        for item in memories_data:
            if isinstance(item, str) and item.strip():
                mem_entries.append(item.strip())
            elif isinstance(item, Mapping):
                txt = str(
                    item.get("conversations_memory")
                    or item.get("memory")
                    or item.get("content")
                    or item.get("text")
                    or ""
                ).strip()
                if txt:
                    mem_entries.append(txt)
    elif isinstance(memories_data, Mapping):
        for key in ("conversations_memory", "custom_instructions", "preferences", "bio", "memory"):
            val = memories_data.get(key)
            if isinstance(val, str) and val.strip():
                mem_entries.append(f"### {key}\n\n{val.strip()}")

    if mem_entries:
        joined, r = redact_sensitive_text("\n\n".join(mem_entries))
        redactions += r
        instructions_count += len(mem_entries)
        docs.append(
            {
                "kind": "instructions",
                "aitherone_collection": "company_brain",
                "title": "Brand Voice & Custom Instructions (from Claude)",
                "slug": "claude-custom-instructions",
                "markdown": (
                    "# Brand Voice & Custom Instructions\n\n"
                    "*Imported from Claude account preferences.*\n\n"
                    f"{joined}\n"
                ),
            }
        )

    # 3. CLAUDE.md operating rules
    if claude_md_text and claude_md_text.strip():
        clean_md, r = redact_sensitive_text(claude_md_text.strip())
        redactions += r
        instructions_count += 1
        docs.append(
            {
                "kind": "claude_md",
                "aitherone_collection": "company_brain",
                "title": "Business Rules (from CLAUDE.md)",
                "slug": "claude-md-rules",
                "markdown": f"# Business Rules (Migrated from CLAUDE.md)\n\n{clean_md}\n",
            }
        )

    # 4. Conversations (distilled cleanly for Company Brain search)
    if isinstance(conversations_data, list):
        for idx, conv in enumerate(conversations_data[:_MAX_CONVERSATIONS]):
            if not isinstance(conv, Mapping):
                continue
            title = str(conv.get("name") or conv.get("title") or f"Conversation {idx + 1}").strip()
            messages = conv.get("chat_messages") or conv.get("messages") or []
            if not isinstance(messages, list) or not messages:
                continue

            lines: List[str] = [f"# {title}\n", "*Imported privately from Claude chat history.*\n"]
            kept_turns = 0
            for msg in messages:
                if not isinstance(msg, Mapping):
                    continue
                sender = str(msg.get("sender") or msg.get("role") or "user").strip().lower()
                label = "Owner" if sender in ("human", "user") else "Prior Assistant"
                body = _extract_message_text(msg)
                if not body:
                    continue
                clean_body, r = redact_sensitive_text(body)
                redactions += r
                lines.append(f"**{label}:** {clean_body}\n")
                kept_turns += 1

            if kept_turns == 0:
                continue
            docs.append(
                {
                    "kind": "conversation",
                    "aitherone_collection": "docs_and_notes",
                    "title": title,
                    "slug": f"chat-{idx + 1:03d}-{_safe_slug(title, 'chat')}",
                    "markdown": "\n".join(lines).strip() + "\n",
                }
            )
            conversations_count += 1

    # 5. Claude Desktop MCP connectors (strip secrets — late-bind via AitherSecrets / Lockbox!)
    if isinstance(desktop_config_data, Mapping):
        servers = desktop_config_data.get("mcpServers")
        if isinstance(servers, Mapping):
            for srv_name, srv_cfg in servers.items():
                if not isinstance(srv_cfg, Mapping):
                    continue
                raw_env = srv_cfg.get("env") if isinstance(srv_cfg.get("env"), Mapping) else {}
                safe_env: Dict[str, str] = {}
                for k, v in raw_env.items():
                    k_str = str(k)
                    if _SENSITIVE_ENV_KEY_RE.search(k_str):
                        safe_env[k_str] = (
                            f"vault:aither-secrets/{_safe_slug(str(srv_name))}/{k_str.lower()}"
                        )
                        redactions += 1
                    else:
                        clean_v, r = redact_sensitive_text(str(v))
                        redactions += r
                        safe_env[k_str] = clean_v

                args = srv_cfg.get("args")
                safe_args: List[str] = []
                if isinstance(args, list):
                    for a in args:
                        ca, r = redact_sensitive_text(str(a))
                        redactions += r
                        safe_args.append(ca)

                mcp_connectors.append(
                    {
                        "name": str(srv_name),
                        "command": str(srv_cfg.get("command") or ""),
                        "args": safe_args,
                        "env": safe_env,
                        "target": "awdk_mcp_bridge",
                    }
                )

    return {
        "docs": docs,
        "mcp_connectors": mcp_connectors,
        "projects_imported": projects_count,
        "conversations_imported": conversations_count,
        "instructions_imported": instructions_count,
        "mcp_connectors_imported": len(mcp_connectors),
        "secrets_redacted": redactions,
    }


def migrate_claude_workspace(
    *,
    export_zip: Optional[str] = None,
    desktop_config: Optional[str] = None,
    claude_md: Optional[str] = None,
    inline_payload: Optional[Mapping[str, Any]] = None,
    business_name: str = "",
    aither_home: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run the full local-only Claude -> Company Brain + AitherOne migration."""
    home = default_aither_home(aither_home)
    brain_dir = home / "company-brain" / "imported-from-claude"
    brain_dir.mkdir(parents=True, exist_ok=True)

    projects_data: Optional[Any] = None
    conversations_data: Optional[Any] = None
    memories_data: Optional[Any] = None
    desktop_config_data: Optional[Any] = None
    claude_md_text = ""

    if export_zip:
        src = Path(export_zip).expanduser()
        if not src.exists():
            raise FileNotFoundError(f"Claude export path not found: {src}")
        projects_data = _read_json_from_export(src, ("projects.json",))
        conversations_data = _read_json_from_export(src, ("conversations.json",))
        memories_data = _read_json_from_export(src, ("memories.json", "user_preferences.json"))

    if desktop_config:
        dc_path = Path(desktop_config).expanduser()
        if not dc_path.is_file():
            raise FileNotFoundError(f"Claude Desktop config not found: {dc_path}")
        desktop_config_data = json.loads(dc_path.read_text(encoding="utf-8", errors="replace"))

    if claude_md:
        md_path = Path(claude_md).expanduser()
        if not md_path.is_file():
            raise FileNotFoundError(f"CLAUDE.md file not found: {md_path}")
        claude_md_text = md_path.read_text(encoding="utf-8", errors="replace")

    if inline_payload:
        if projects_data is None and "projects" in inline_payload:
            projects_data = inline_payload["projects"]
        if conversations_data is None and "conversations" in inline_payload:
            conversations_data = inline_payload["conversations"]
        if memories_data is None and "memories" in inline_payload:
            memories_data = inline_payload["memories"]
        if desktop_config_data is None and "desktop_config" in inline_payload:
            desktop_config_data = inline_payload["desktop_config"]
        if not claude_md_text and isinstance(inline_payload.get("claude_md"), str):
            claude_md_text = inline_payload["claude_md"]

    parsed = parse_claude_export_payload(
        projects_data=projects_data,
        conversations_data=conversations_data,
        memories_data=memories_data,
        desktop_config_data=desktop_config_data,
        claude_md_text=claude_md_text,
    )

    written_files: List[Dict[str, Any]] = []
    for doc in parsed["docs"]:
        subdir = brain_dir / doc["aitherone_collection"]
        subdir.mkdir(parents=True, exist_ok=True)
        dest = subdir / f"{doc['slug']}.md"
        dest.write_text(doc["markdown"], encoding="utf-8")
        digest = hashlib.sha256(doc["markdown"].encode("utf-8")).hexdigest()[:16]
        written_files.append(
            {
                "kind": doc["kind"],
                "collection": doc["aitherone_collection"],
                "title": doc["title"],
                "path": str(dest),
                "sha256_short": digest,
            }
        )

    mcp_out_path = home / "imported-claude-mcp.json"
    if parsed["mcp_connectors"]:
        mcp_out_path.write_text(
            json.dumps(
                {
                    "schema_version": "1.0.0",
                    "imported_at": datetime.now(timezone.utc).isoformat(),
                    "cloud_egress_bytes": 0,
                    "connectors": parsed["mcp_connectors"],
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        os.chmod(mcp_out_path, 0o600)

    # Write AitherOne import index so Docs/Company Brain can surface imported pages now
    aitherone_dir = home / "aitherone"
    aitherone_dir.mkdir(parents=True, exist_ok=True)
    index_path = aitherone_dir / "claude-import-index.json"
    cfg = load_business_config(aither_home)
    eff_business = business_name.strip() or cfg.business_name
    index_payload = {
        "schema_version": "1.0.0",
        "business_name": eff_business,
        "workspace_slug": cfg.workspace_slug,
        "imported_at": datetime.now(timezone.utc).isoformat(),
        "cloud_egress_bytes": 0,
        "documents": written_files,
        "mcp_connectors_count": parsed["mcp_connectors_imported"],
    }
    index_path.write_text(json.dumps(index_payload, indent=2) + "\n", encoding="utf-8")

    # Record summary inside ~/.aither/business-flavor.json
    summary = {
        "last_migrated_at": index_payload["imported_at"],
        "projects_imported": parsed["projects_imported"],
        "conversations_imported": parsed["conversations_imported"],
        "instructions_imported": parsed["instructions_imported"],
        "mcp_connectors_imported": parsed["mcp_connectors_imported"],
        "secrets_redacted": parsed["secrets_redacted"],
        "documents_written": len(written_files),
    }
    cfg.claude_import_summary = summary
    save_business_config(cfg, aither_home=aither_home)

    return {
        "ok": True,
        "cloud_egress_bytes": 0,
        "business_name": eff_business,
        "brain_output_dir": str(brain_dir),
        "aitherone_index_path": str(index_path),
        "mcp_bridge_path": str(mcp_out_path) if parsed["mcp_connectors"] else "",
        "documents_written": written_files,
        "mcp_connectors": parsed["mcp_connectors"],
        **summary,
    }
