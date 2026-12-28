"""Skill extraction, storage, and retrieval for ADK agents."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger("adk.skills")


@dataclass
class Skill:
    """A learned, reusable agent skill."""

    name: str
    description: str
    steps: list[str] = field(default_factory=list)
    tools_used: list[str] = field(default_factory=list)
    success_count: int = 0
    last_used: str | None = None  # ISO-8601
    tags: list[str] = field(default_factory=list)
    version: int = 1
    session_id: str = ""  # Non-empty for runtime-extracted skills (N57 cross-caller isolation)

    def touch(self) -> None:
        """Record a successful use of this skill."""
        self.success_count += 1
        self.last_used = datetime.now(timezone.utc).isoformat()


def _slugify(name: str) -> str:
    """Convert a skill name to a filesystem-safe slug.

    Args:
        name: Human-readable skill name.

    Returns:
        Lowercase slug with hyphens replacing non-alphanumeric runs.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return slug or "unnamed-skill"


class SkillStore:
    """Persistent skill storage backed by individual JSON files.

    Skills are stored in ``~/.aither/skills/`` (or a custom directory) as
    ``<slugified-name>.json``.
    """

    def __init__(self, data_dir: Path | None = None) -> None:
        self._dir = (data_dir or Path.home() / ".aither") / "skills"
        self._dir.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------------
    # CRUD
    # ------------------------------------------------------------------

    def save(self, skill: Skill) -> Path:
        """Persist a skill to disk.

        If a skill with the same slug already exists the file is overwritten
        and the version is bumped.

        Args:
            skill: The skill to save.

        Returns:
            Path to the written JSON file.
        """
        path = self._path_for(skill.name)
        existing = self._load_path(path)
        if existing is not None:
            skill.version = existing.version + 1
            skill.success_count = max(skill.success_count, existing.success_count)
        try:
            path.write_text(json.dumps(asdict(skill), indent=2), encoding="utf-8")
            logger.info("Saved skill %r (v%d) -> %s", skill.name, skill.version, path)
        except OSError as exc:
            logger.error("Failed to save skill %r: %s", skill.name, exc)
            raise
        return path

    def load(self, name: str) -> Skill | None:
        """Load a skill by name.

        Args:
            name: Human-readable skill name (will be slugified).

        Returns:
            The skill, or ``None`` if not found.
        """
        return self._load_path(self._path_for(name))

    def delete(self, name: str) -> bool:
        """Delete a skill by name.

        Args:
            name: Human-readable skill name.

        Returns:
            ``True`` if a file was removed, ``False`` if it didn't exist.
        """
        path = self._path_for(name)
        if path.exists():
            path.unlink()
            logger.info("Deleted skill %r", name)
            return True
        return False

    # ------------------------------------------------------------------
    # Query
    # ------------------------------------------------------------------

    def list_all(self) -> list[Skill]:
        """Return every stored skill, sorted by success_count descending.

        Returns:
            List of all skills.
        """
        skills: list[Skill] = []
        for path in sorted(self._dir.glob("*.json")):
            skill = self._load_path(path)
            if skill is not None:
                skills.append(skill)
        skills.sort(key=lambda s: s.success_count, reverse=True)
        return skills

    def search(self, query: str, k: int = 5, *, session_id: str | None = None) -> list[Skill]:
        """Search skills by keyword matching against name, description, steps, and tags.

        Each skill is scored by the number of query tokens that appear
        (case-insensitive) in its combined text.  Only skills with at least
        one hit are returned, ordered by descending score.

        Args:
            query: Free-text search query.
            k: Maximum number of results.
            session_id: Optional caller session ID. Runtime-extracted skills with a
                non-empty ``skill.session_id`` are only returned when their session
                matches ``session_id`` (N57 cross-caller privacy isolation).

        Returns:
            Up to *k* matching skills.
        """
        # Content words only, matched as whole words. Any one shared token used to
        # qualify ("you", "is", "the" as substrings), so a learned "who are you"
        # transcript rode along on nearly every turn -- recalled 1526 times and
        # answering a page question as another tenant's persona (2026-10-25).
        tokens = sorted({t for t in _words(query) if t not in _STOPWORDS})
        if not tokens:
            return []
        need = max(2, -(-len(tokens) * 2 // 5))  # at least 2 and 40% of the words

        scored: list[tuple[int, Skill]] = []
        for skill in self.list_all():
            if session_id is not None:
                is_shared = any(t in ("shared", "builtin") for t in (skill.tags or ()))
                if not skill.session_id:
                    if not is_shared:
                        continue  # N57 upgrade: ignore legacy ownerless learned skills
                elif skill.session_id != session_id:
                    continue  # N57: never leak one caller's extracted skill to another caller
            elif skill.session_id:
                continue  # Never recall session-private skills when caller session is absent
            if is_context_dump(skill.description):
                continue  # learned from a preamble, not a task: never recalled
            blob = set(_words(" ".join([
                skill.name,
                skill.description,
                " ".join(skill.steps),
                " ".join(skill.tags),
                " ".join(skill.tools_used),
            ])))
            score = sum(1 for t in tokens if t in blob)
            if score >= min(need, len(tokens)):
                scored.append((score, skill))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        return [s for _, s in scored[:k]]

    # ------------------------------------------------------------------
    # Export
    # ------------------------------------------------------------------

    def export_agentskills(self) -> dict[str, Any]:
        """Export all skills in agentskills.io interchange format.

        Returns:
            Dict with version, agent identifier, and skill list.
        """
        skills = self.list_all()
        return {
            "version": "1.0",
            "agent": "adk",
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "skills": [asdict(s) for s in skills],
        }

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _path_for(self, name: str) -> Path:
        return self._dir / f"{_slugify(name)}.json"

    def _load_path(self, path: Path) -> Skill | None:
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return Skill(**{
                k: v for k, v in data.items()
                if k in Skill.__dataclass_fields__
            })
        except (json.JSONDecodeError, TypeError, OSError) as exc:
            logger.warning("Corrupt skill file %s: %s", path, exc)
            return None


_STOPWORDS = frozenset((
    "a", "an", "the", "and", "or", "but", "of", "to", "in", "on", "at", "for", "by",
    "with", "from", "as", "is", "are", "was", "were", "be", "been", "it", "its", "this",
    "that", "these", "those", "you", "your", "i", "me", "my", "we", "our", "do", "does",
    "did", "what", "how", "why", "when", "where", "which", "who", "can", "will", "would",
    "should", "could", "please", "about", "into", "use", "using", "then", "there",
    "here", "have", "has", "had", "not", "no", "yes", "any", "all", "some", "one",
    "user", "assistant", "tool", "tools",
))
_WORD_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{2,}")


def _words(text: str) -> list[str]:
    return _WORD_RE.findall((text or "").lower())


#: Openings of text the PLATFORM wrote, not the person: injected context blocks, a
#: fenced page, a pasted transcript. A skill "learned" from one of these matched
#: every later turn carrying the same preamble ("GROUNDED CONTEXT" 3727 uses,
#: "## Current date & time" 723, a who-are-you transcript 1526) -- 2026-10-25.
_CONTEXT_DUMP_RE = re.compile(
    r"^\s*(?:={3,}|#{1,3}\s|\[[A-Z][A-Z #_/.-]{2,}\]|\[relay\b|"
    r"(?:USER|User|ASSISTANT|Assistant|SYSTEM|Human)\s*:|"
    r"GROUNDED CONTEXT|Facts from YOUR memory|Company notes:|"
    r"Complete the following task|You are (?:fixing|in)\b)")


def is_context_dump(text: str) -> bool:
    """True when ``text`` opens with platform-injected context, not a person's ask."""
    t = text or ""
    return bool(_CONTEXT_DUMP_RE.match(t)) or "PAGE CONTENT (untrusted" in t[:200]


class SkillExtractor:
    """Extract reusable skills from completed agent sessions.

    Analyzes a conversation (list of message dicts) and an optional list of
    tool names to determine whether the session performed a learnable,
    multi-step task.  Simple Q&A or sessions with fewer than 2 tool calls
    are ignored.
    """

    # Minimum tool calls to consider a session skill-worthy.
    MIN_TOOL_CALLS = 2
    # Minimum assistant messages that look like steps.
    MIN_STEP_MESSAGES = 1

    def extract_from_session(
        self,
        messages: list[dict[str, Any]],
        tools_called: list[str] | None = None,
        *,
        session_id: str = "",
    ) -> Skill | None:
        """Extract a skill from a completed session.

        Args:
            messages: Conversation messages, each with at least ``role`` and
                ``content`` keys.  Tool-call messages may also carry a
                ``tool_calls`` list (OpenAI-style) or a ``name`` field.
            tools_called: Optional explicit list of tool names used.  If
                ``None``, tools are inferred from the messages.

        Returns:
            A :class:`Skill` instance, or ``None`` if the session does not
            contain a meaningful learnable skill.
        """
        if not messages:
            return None

        task = self._extract_task(messages)
        if is_context_dump(task):
            return None  # a preamble or pasted page is not a task anyone asked for
        tools = self._collect_tools(messages, tools_called)
        steps = self._extract_steps(messages)

        # Gate: need enough substance to be a real skill.
        if len(tools) < self.MIN_TOOL_CALLS and len(steps) < self.MIN_STEP_MESSAGES:
            return None

        name = self._derive_name(task)
        description = task or "Skill extracted from agent session"
        tags = self._derive_tags(tools, steps)

        return Skill(
            name=name,
            description=description,
            steps=steps,
            tools_used=sorted(set(tools)),
            success_count=1,
            last_used=datetime.now(timezone.utc).isoformat(),
            tags=tags,
            session_id=str(session_id or ""),
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _extract_task(self, messages: list[dict[str, Any]]) -> str:
        """Find the first substantive user message as the task description."""
        for msg in messages:
            if msg.get("role") != "user":
                continue
            content = (msg.get("content") or "").strip()
            if len(content) > 10:
                # Truncate very long prompts to keep the description concise.
                return content[:300].rstrip()
        return ""

    def _extract_steps(self, messages: list[dict[str, Any]]) -> list[str]:
        """Collect assistant messages that describe actions taken.

        Heuristic: assistant messages longer than 20 chars that are not
        just pleasantries are treated as step descriptions.  Each is
        truncated to a single line for brevity.
        """
        steps: list[str] = []
        trivial = {"hello", "hi", "sure", "ok", "yes", "no", "thanks"}
        for msg in messages:
            if msg.get("role") != "assistant":
                continue
            content = (msg.get("content") or "").strip()
            if not content or len(content) < 20:
                continue
            first_line = content.split("\n", 1)[0].strip()
            if first_line.lower().rstrip(".!") in trivial:
                continue
            steps.append(first_line[:200])
        return steps

    def _collect_tools(
        self,
        messages: list[dict[str, Any]],
        explicit: list[str] | None,
    ) -> list[str]:
        """Build a deduplicated tool list from messages and/or explicit list."""
        tools: list[str] = list(explicit) if explicit else []

        for msg in messages:
            # OpenAI-style tool_calls list.
            for tc in msg.get("tool_calls") or []:
                fn = tc if isinstance(tc, str) else (tc.get("function", {}).get("name") or "")
                if fn:
                    tools.append(fn)

            # Role=tool messages carry a "name" field.
            if msg.get("role") == "tool" and msg.get("name"):
                tools.append(msg["name"])

            # Anthropic-style content blocks.
            if isinstance(msg.get("content"), list):
                for block in msg["content"]:
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        name = block.get("name")
                        if name:
                            tools.append(name)

        return tools

    def _derive_name(self, task: str) -> str:
        """Create a short skill name from the task description."""
        if not task:
            return "unnamed-skill"
        # Take first 60 chars, trim to last word boundary.
        short = task[:60]
        if len(task) > 60:
            space = short.rfind(" ")
            if space > 20:
                short = short[:space]
        # Remove trailing punctuation.
        return short.rstrip(".,;:!?").strip()

    def _derive_tags(self, tools: list[str], steps: list[str]) -> list[str]:
        """Generate a small set of tags from tool names and step content."""
        tags: set[str] = set()
        tag_hints = {
            "file": "file-ops",
            "read": "file-ops",
            "write": "file-ops",
            "search": "search",
            "grep": "search",
            "git": "git",
            "commit": "git",
            "test": "testing",
            "pytest": "testing",
            "deploy": "deployment",
            "docker": "deployment",
            "api": "api",
            "http": "api",
            "bash": "shell",
            "terminal": "shell",
        }
        blob = " ".join(tools + steps).lower()
        for keyword, tag in tag_hints.items():
            if keyword in blob:
                tags.add(tag)
        return sorted(tags)


# ---------------------------------------------------------------------------
# Skill pack authoring helpers (delegating to adk.pack_author + community_publish)
# ---------------------------------------------------------------------------


def scaffold_skill(
    name: str,
    dest: str | Path = ".",
    *,
    author: str = "",
) -> Path:
    """Scaffold a new community skill pack (``pack.yaml`` + ``SKILL.md`` + test)."""
    from adk import pack_author

    return pack_author.scaffold(name, dest, author=author, kind="skillpack")


def validate_skill(
    skill_dir: str | Path,
    *,
    community: bool = True,
):
    """Statically validate a skill pack directory (imports nothing, executes nothing).

    Delegates to :func:`adk.pack_author.validate` when ``pack.yaml`` or
    ``.toolpack.yaml`` is present; also supports validating a standalone
    ``SKILL.md`` directory cleanly.
    """
    from adk import pack_author

    path = Path(skill_dir)
    if (
        (path / pack_author.PACK_V2_MANIFEST).is_file()
        or (path / pack_author.MANIFEST).is_file()
        or not path.is_dir()
    ):
        return pack_author.validate(path, community=community)

    rep = pack_author.Report(pack_dir=path)
    skill_md = path / "SKILL.md"
    if not skill_md.is_file():
        rep.add("PKA001", f"neither {pack_author.PACK_V2_MANIFEST} nor SKILL.md found in {path}")
        return rep
    fm = pack_author.validate_skill_md(skill_md, rep, rel_label="SKILL.md")
    if fm:
        rep.manifest = {
            "id": fm.get("name", path.name),
            "name": fm.get("name", path.name),
            "description": fm.get("description", ""),
            "version": str(fm.get("version") or "0.1.0"),
            "kind": "skillpack",
        }
    pack_author.validate_pack_hygiene(path, rep)
    return rep


def publish_skill(
    skill_dir: str | Path,
    *,
    genesis_url: str,
    headers: dict[str, str],
    client: Any = None,
    summary: str = "",
    one_time_cents: int = 0,
    subscription_cents: int = 0,
    output: str | Path | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Validate, build, and publish a skill pack via ``community_publish`` with ``kind='skill'``."""
    from adk import pack_author
    from adk.community_publish import publish_bundle

    path = Path(skill_dir)
    rep = pack_author.validate(path)
    if not rep.ok:
        raise ValueError("skill pack does not validate:\n  " + "\n  ".join(map(str, rep.findings)))
    built = pack_author.build(path, output)
    manifest = rep.manifest or {}
    pid = str(manifest.get("id") or path.name)
    name = str(manifest.get("name") or pid)
    desc = str(manifest.get("description") or "")
    eff_summary = (summary or desc or f"Skill pack {pid}").strip()[:300]
    version = str(manifest.get("version") or "0.1.0")
    tags = list(manifest.get("tags") or [])
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "kind": "skill",
            "pack_id": pid,
            "name": name,
            "version": version,
            "summary": eff_summary,
            "tarball": str(built.tarball),
            "sha256": built.sha256,
            "files": built.files,
            "one_time_cents": int(one_time_cents or 0),
            "subscription_cents": int(subscription_cents or 0),
            "tags": tags,
        }

    def _run(c: Any) -> dict[str, Any]:
        res = publish_bundle(
            c,
            genesis_url,
            headers,
            bundle=built.tarball,
            kind="skill",
            name=name,
            summary=eff_summary,
            description=desc,
            version=version,
            one_time_cents=int(one_time_cents or 0),
            subscription_cents=int(subscription_cents or 0),
            tags=tags,
        )
        return {
            "ok": True,
            "dry_run": False,
            "kind": "skill",
            "listing_id": res.listing_id,
            "sha256": res.sha256,
            "signed": res.signed,
            "scan_decision": res.scan_decision,
            "status": res.status,
            "tarball": str(built.tarball),
        }

    if client is not None:
        return _run(client)
    import httpx

    with httpx.Client(timeout=120.0) as c:
        return _run(c)
