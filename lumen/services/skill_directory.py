"""Skill directory (skills.sh) discovery and SKILL.md import.

Lumen never executes anything from a directory entry. A skill is only its instruction text, so an import fetches one
``SKILL.md`` from a public GitHub repository, shows it to the user, and stores the instructions as an ordinary private
(or, for administrators, global) skill. Resources, scripts and tool allow-lists of the upstream skill are not imported.

Outbound requests go to three fixed hosts only (the skills.sh search API, raw.githubusercontent.com and, when a skill is not
at one of the common paths, the GitHub tree API of the same repository). Repository and
skill identifiers are validated before they are placed in a URL, redirects are not followed, and every body is capped.
"""

from __future__ import annotations

import hashlib
import logging
import re
import shlex
import time
from dataclasses import dataclass, field
from typing import Any

import httpx
import yaml

from lumen.config import get_settings

logger = logging.getLogger(__name__)

SEARCH_URL = "https://skills.sh/api/search"
RAW_HOST = "https://raw.githubusercontent.com"
API_HOST = "https://api.github.com"
SITE_HOST = "https://skills.sh"
USER_AGENT = "lumen-skill-directory"

INSTRUCTION_LIMIT = 20_000
DESCRIPTION_LIMIT = 500
NAME_LIMIT = 100
PREVIEW_CHARS = 4_000
MAX_SKILL_BYTES = 300_000
MAX_SEARCH_BYTES = 1_000_000
MAX_TREE_BYTES = 6_000_000
MAX_QUERY = 100

_SEGMENT = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,99}"
_SOURCE = re.compile(rf"^({_SEGMENT})/({_SEGMENT})$")
_SKILL_ID = re.compile(rf"^{_SEGMENT}$")
_SKILLS_CLI = re.compile(
    r"^(?:(?:npx|bunx|pnpx|pnpm\s+dlx|yarn\s+dlx)\s+(?:-y\s+|--yes\s+)?)?skills(?:@[\w.\-]+)?\s+(?:add|install|i)\s+(.+)$",
    re.IGNORECASE,
)
_SEARCH_TTL = 300.0
_SKILL_TTL = 120.0
_TREE_TTL = 600.0
_TREE_MISS_TTL = 60.0
_CACHE_MAX = 256

# Tests replace this to serve fixtures without the network.
_transport: httpx.AsyncBaseTransport | None = None
_cache: dict[tuple, tuple[float, Any]] = {}


class SkillDirectoryError(Exception):
    """A stable machine-readable code plus the HTTP status the route should answer."""

    def __init__(self, code: str, status: int) -> None:
        super().__init__(code)
        self.code = code
        self.status = status


def _disabled() -> SkillDirectoryError:
    return SkillDirectoryError("skill_directory_disabled", 404)


def _unavailable() -> SkillDirectoryError:
    return SkillDirectoryError("skill_directory_unavailable", 503)


def enabled() -> bool:
    return bool(get_settings().skill_directory_enabled)


def require_enabled() -> None:
    if not enabled():
        raise _disabled()


@dataclass(frozen=True)
class Reference:
    kind: str  # command | repo | url | skills_sh
    source: str  # owner/repo
    skill_id: str | None


@dataclass
class ParsedSkill:
    name: str
    description: str
    instructions: str
    license: str | None
    warnings: list[str] = field(default_factory=list)


def _invalid() -> SkillDirectoryError:
    return SkillDirectoryError("invalid_skill_reference", 400)


def _source(value: str) -> str:
    value = value.strip().removesuffix(".git")
    if not _SOURCE.fullmatch(value):
        raise _invalid()
    return value


def _skill_id(value: str) -> str:
    value = value.strip()
    if not _SKILL_ID.fullmatch(value):
        raise _invalid()
    return value


def parse_reference(text: str) -> Reference:
    """Understand what users copy from skills.sh or a README: an install command, `owner/repo`, or a URL."""
    line = (text or "").strip().splitlines()[0].strip() if (text or "").strip() else ""
    line = line.removeprefix("$").strip()
    if not line or len(line) > 400:
        raise _invalid()
    command = _SKILLS_CLI.match(line)
    if command:
        try:
            tokens = shlex.split(command.group(1))
        except ValueError:
            raise _invalid() from None
        positional: list[str] = []
        skill: str | None = None
        i = 0
        while i < len(tokens):
            token = tokens[i]
            if token in ("--skill", "-s") and i + 1 < len(tokens):
                skill = skill or tokens[i + 1]
                i += 2
                continue
            if token.startswith("--skill="):
                skill = skill or token.split("=", 1)[1]
            elif token in ("-a", "--agent", "-t", "--target") and i + 1 < len(tokens):
                i += 2
                continue
            elif not token.startswith("-"):
                positional.append(token)
            i += 1
        if not positional:
            raise _invalid()
        inner = _reference_from_target(positional[0])
        return Reference("command", inner.source, _skill_id(skill) if skill else inner.skill_id)
    inner = _reference_from_target(line)
    return Reference(inner.kind, inner.source, inner.skill_id)


def _reference_from_target(target: str) -> Reference:
    target = target.strip()
    if target.startswith(("https://", "http://")):
        match = re.match(r"^https?://(?:www\.)?(skills\.sh|github\.com)/(.+)$", target, re.IGNORECASE)
        if not match:
            raise _invalid()
        host, rest = match.group(1).lower(), match.group(2).split("?")[0].split("#")[0].strip("/")
        parts = rest.split("/")
        if host == "skills.sh":
            if len(parts) < 2:
                raise _invalid()
            return Reference("skills_sh", _source("/".join(parts[:2])), _skill_id(parts[2]) if len(parts) >= 3 else None)
        if len(parts) < 2:
            raise _invalid()
        skill = None
        if len(parts) >= 5 and parts[2] == "tree":
            skill = _skill_id(parts[-1])  # .../tree/<branch>/<path>/<skill>
        return Reference("url", _source("/".join(parts[:2])), skill)
    if "@" in target and "/" in target:
        repo, skill = target.rsplit("@", 1)
        return Reference("repo", _source(repo), _skill_id(skill))
    parts = target.split("/")
    if len(parts) == 3:
        return Reference("repo", _source("/".join(parts[:2])), _skill_id(parts[2]))
    return Reference("repo", _source(target), None)


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(8.0, connect=4.0),
        follow_redirects=False,
        headers={"User-Agent": USER_AGENT, "Accept": "application/json, text/plain;q=0.9"},
        transport=_transport,
    )


async def _get_capped(url: str, limit: int) -> tuple[int, bytes]:
    try:
        async with _client() as client, client.stream("GET", url) as response:
            if response.status_code != 200:
                return response.status_code, b""
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > limit:
                    raise SkillDirectoryError("skill_too_large", 400)
            return 200, bytes(body)
    except SkillDirectoryError:
        raise
    except (httpx.HTTPError, OSError):
        logger.warning("skill directory upstream request failed host=%s", httpx.URL(url).host)
        raise _unavailable() from None


def _cached(key: tuple, ttl: float):
    hit = _cache.get(key)
    if hit is not None and time.monotonic() - hit[0] <= ttl:
        return hit[1]
    return None


def _remember(key: tuple, value: Any) -> None:
    if len(_cache) >= _CACHE_MAX:
        for stale in sorted(_cache, key=lambda item: _cache[item][0])[: _CACHE_MAX // 4]:
            _cache.pop(stale, None)
    _cache[key] = (time.monotonic(), value)


def _item(source: str, skill_id: str, name: str, installs: int) -> dict:
    return {
        "id": f"{source}/{skill_id}",
        "source": source,
        "skill_id": skill_id,
        "name": name,
        "installs": installs,
        "install_command": f"npx skills add {source} --skill {skill_id}",
        "page_url": f"{SITE_HOST}/{source}/{skill_id}",
    }


async def search(query: str, limit: int = 20) -> list[dict]:
    require_enabled()
    query = (query or "").strip()
    if len(query) < 2 or len(query) > MAX_QUERY:
        raise SkillDirectoryError("invalid_query", 422)
    limit = max(1, min(int(limit), 50))
    key = ("search", query.lower(), limit)
    hit = _cached(key, _SEARCH_TTL)
    if hit is not None:
        return hit
    url = str(httpx.URL(SEARCH_URL, params={"q": query, "limit": limit}))
    status, body = await _get_capped(url, MAX_SEARCH_BYTES)
    if status != 200:
        raise _unavailable()
    try:
        payload = httpx.Response(200, content=body).json()
        rows = payload["skills"]
    except (ValueError, KeyError, TypeError):
        raise _unavailable() from None
    items: list[dict] = []
    if not isinstance(rows, list):
        raise _unavailable()
    for row in rows[:limit]:
        if not isinstance(row, dict):
            continue
        source, skill_id = row.get("source"), row.get("skillId")
        if not isinstance(source, str) or not isinstance(skill_id, str):
            continue
        if not _SOURCE.fullmatch(source) or not _SKILL_ID.fullmatch(skill_id):
            continue  # Never surface an identifier we would refuse to fetch.
        installs = row.get("installs")
        name = row.get("name") if isinstance(row.get("name"), str) else skill_id
        items.append(_item(source, skill_id, name[:NAME_LIMIT], installs if type(installs) is int and installs >= 0 else 0))
    _remember(key, items)
    return items


async def resolve(text: str) -> dict:
    require_enabled()
    ref = parse_reference(text)
    items: list[dict] = []
    if ref.skill_id is None:
        found = await search(ref.source, 50)
        items = [item for item in found if item["source"].lower() == ref.source.lower()]
    return {"kind": ref.kind, "source": ref.source, "skill_id": ref.skill_id, "items": items}


def _candidate_paths(skill_id: str) -> list[str]:
    return [
        f"skills/{skill_id}/SKILL.md",
        f"{skill_id}/SKILL.md",
        f"skills/.curated/{skill_id}/SKILL.md",
        f".claude/skills/{skill_id}/SKILL.md",
        f".agents/skills/{skill_id}/SKILL.md",
        f"skill/{skill_id}/SKILL.md",
        "SKILL.md",
    ]


async def _tree_paths(source: str, skill_id: str) -> list[str]:
    """Locate `<anything>/<skill_id>/SKILL.md` through the repository tree (one cached request per repository).

    The unauthenticated GitHub API allows 60 requests per hour per address, so this runs only after the common raw
    paths missed, the tree is cached for ten minutes and a failure is remembered for a minute.
    """
    key = ("tree", source.lower())
    cached = _cached(key, _TREE_TTL)
    if cached is None:
        miss = _cached(("tree-miss", source.lower()), _TREE_MISS_TTL)
        if miss is not None:
            raise _unavailable()
        try:
            status, body = await _get_capped(f"{API_HOST}/repos/{source}/git/trees/HEAD?recursive=1", MAX_TREE_BYTES)
        except SkillDirectoryError:
            _remember(("tree-miss", source.lower()), True)
            raise
        if status == 404:
            return []
        if status != 200:
            _remember(("tree-miss", source.lower()), True)
            raise _unavailable()
        try:
            tree = httpx.Response(200, content=body).json()["tree"]
            cached = [
                entry["path"] for entry in tree
                if isinstance(entry, dict) and isinstance(entry.get("path"), str) and entry.get("type") == "blob"
                and entry["path"].endswith("SKILL.md")
            ]
        except (ValueError, KeyError, TypeError):
            raise _unavailable() from None
        _remember(key, cached)
    wanted = f"/{skill_id}/SKILL.md".lower()
    return sorted((path for path in cached if path.lower().endswith(wanted)), key=lambda path: (len(path), path))[:3]


def parse_skill_md(text: str, skill_id: str) -> ParsedSkill:
    """Split frontmatter and body. A missing or broken frontmatter is a blocker, not a guess."""
    if text.startswith("\ufeff"):
        text = text[1:]
    meta: dict[str, Any] = {}
    body = text
    match = re.match(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", text, re.DOTALL)
    if match:
        try:
            loaded = yaml.safe_load(match.group(1))
        except yaml.YAMLError:
            raise SkillDirectoryError("skill_frontmatter_invalid", 400) from None
        if loaded is not None and not isinstance(loaded, dict):
            raise SkillDirectoryError("skill_frontmatter_invalid", 400)
        meta = loaded or {}
        body = text[match.end():]
    warnings: list[str] = []
    name = meta.get("name") if isinstance(meta.get("name"), str) else ""
    name = name.strip() or skill_id
    description = meta.get("description") if isinstance(meta.get("description"), str) else ""
    description = " ".join(description.split())
    if len(description) > DESCRIPTION_LIMIT:
        description = description[: DESCRIPTION_LIMIT - 1].rstrip() + "…"
        warnings.append("description_truncated")
    instructions = body.strip()
    license_value = meta.get("license")
    if re.search(r"(?:^|[\s(`/])(?:scripts|references|assets|resources)/[\w./-]+", instructions):
        warnings.append("resources_not_imported")
    if re.search(r"(?:^|[\s(`/])scripts/[\w./-]+", instructions):
        warnings.append("scripts_not_imported")
    if meta.get("allowed-tools") or meta.get("allowed_tools"):
        warnings.append("allowed_tools_ignored")
    return ParsedSkill(
        name=name[:NAME_LIMIT],
        description=description,
        instructions=instructions,
        license=license_value.strip()[:100] if isinstance(license_value, str) and license_value.strip() else None,
        warnings=sorted(set(warnings)),
    )


async def fetch(source: str, skill_id: str, *, fresh: bool = False) -> dict:
    """Fetch and parse one SKILL.md; the digest identifies exactly the bytes the user will confirm."""
    require_enabled()
    source, skill_id = _source(source), _skill_id(skill_id)
    key = ("skill", source.lower(), skill_id.lower())
    hit = None if fresh else _cached(key, _SKILL_TTL)
    if hit is not None:
        return hit
    async def attempt(paths: list[str]) -> dict | None:
        for path in paths:
            status, body = await _get_capped(f"{RAW_HOST}/{source}/HEAD/{path}", MAX_SKILL_BYTES)
            if status == 404:
                continue
            if status != 200:
                raise _unavailable()
            try:
                text = body.decode("utf-8")
            except UnicodeDecodeError:
                raise SkillDirectoryError("skill_not_text", 400) from None
            parsed = parse_skill_md(text, skill_id)
            if path == "SKILL.md" and parsed.name.lower() != skill_id.lower():
                continue  # A repo-root skill is only the named skill when its own name says so.
            return {
                "source": source,
                "skill_id": skill_id,
                "path": path,
                "digest": hashlib.sha256(body).hexdigest(),
                "parsed": parsed,
                "source_url": f"https://github.com/{source}/blob/HEAD/{path}",
            }
        return None

    common = _candidate_paths(skill_id)
    result = await attempt(common)
    if result is None:
        result = await attempt([path for path in await _tree_paths(source, skill_id) if path not in common])
    if result is None:
        raise SkillDirectoryError("skill_not_found", 404)
    _remember(key, result)
    return result


def source_ref(source: str, skill_id: str) -> str:
    return f"skills.sh:{source}#{skill_id}"


def blockers_for(parsed: ParsedSkill) -> list[str]:
    blockers: list[str] = []
    if not parsed.instructions:
        blockers.append("instructions_empty")
    elif len(parsed.instructions) > INSTRUCTION_LIMIT:
        blockers.append("instructions_too_large")
    return blockers


def preview_view(fetched: dict, existing_skill_id: int | None) -> dict:
    parsed: ParsedSkill = fetched["parsed"]
    blockers = blockers_for(parsed)
    return {
        "source": fetched["source"],
        "skill_id": fetched["skill_id"],
        "name": parsed.name,
        "description": parsed.description,
        "instructions_preview": parsed.instructions[:PREVIEW_CHARS],
        "instruction_chars": len(parsed.instructions),
        "size_limit": INSTRUCTION_LIMIT,
        "content_digest": fetched["digest"],
        "source_url": fetched["source_url"],
        "license": parsed.license,
        "importable": not blockers and existing_skill_id is None,
        "blockers": blockers,
        "warnings": parsed.warnings,
        "existing_skill_id": existing_skill_id,
    }


def skill_fields(fetched: dict, *, is_active: bool) -> dict:
    """Exactly what becomes a Lumen skill row; nothing else of the upstream skill is kept."""
    parsed: ParsedSkill = fetched["parsed"]
    return {
        "name": parsed.name,
        "description": parsed.description,
        "instructions": parsed.instructions,
        "is_active": is_active,
        "source_ref": source_ref(fetched["source"], fetched["skill_id"]),
        "source_digest": fetched["digest"],
    }
