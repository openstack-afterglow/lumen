"""skills.sh directory: reference parsing, SKILL.md parsing, bounded upstream access and the import routes."""

import hashlib
import json

import httpx
import pytest

from lumen.config import get_settings
from lumen.models.chat_db import ChatSkill
from lumen.services import extensions_store as es
from lumen.services import skill_directory as sd

_USER = "/api/v1/chat/skills/directory"
_ADMIN = "/api/v1/chat/admin/skills/directory"

SKILL_MD = """---
name: frontend-design
description: Distinctive frontend interfaces.
license: MIT
---

# Frontend Design

Be deliberate.
"""


def _serve(routes: dict[str, tuple[int, bytes | dict]], seen: list[str] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if seen is not None:
            seen.append(url)
        for prefix, (status, body) in routes.items():
            if url.startswith(prefix):
                content = json.dumps(body).encode() if isinstance(body, dict) else body
                return httpx.Response(status, content=content)
        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr(sd, "_cache", {})
    monkeypatch.setattr(sd, "_transport", _serve({}))
    monkeypatch.setattr(get_settings(), "skill_directory_enabled", True)


@pytest.mark.parametrize("text,expected", [
    ("npx skills add anthropics/skills --skill frontend-design", ("command", "anthropics/skills", "frontend-design")),
    ("$ npx -y skills@latest add vercel-labs/agent-skills -s web-design-guidelines -g -y",
     ("command", "vercel-labs/agent-skills", "web-design-guidelines")),
    ("bunx skills add https://github.com/mattpocock/skills --skill=grill-me -a claude-code",
     ("command", "mattpocock/skills", "grill-me")),
    ("skills add owner/repo", ("command", "owner/repo", None)),
    ("owner/repo", ("repo", "owner/repo", None)),
    ("owner/repo@my-skill", ("repo", "owner/repo", "my-skill")),
    ("owner/repo/my-skill", ("repo", "owner/repo", "my-skill")),
    ("https://skills.sh/anthropics/skills/frontend-design", ("skills_sh", "anthropics/skills", "frontend-design")),
    ("https://github.com/anthropics/skills.git", ("url", "anthropics/skills", None)),
    ("https://github.com/o/r/tree/main/skills/pdf", ("url", "o/r", "pdf")),
])
def test_parse_reference(text, expected):
    ref = sd.parse_reference(text)
    assert (ref.kind, ref.source, ref.skill_id) == expected


@pytest.mark.parametrize("text", [
    "", "   ", "npx skills add", "https://evil.example/o/r", "../../etc/passwd", "a/b/c/d", "owner/rep o",
    "npx skills add owner/repo --skill ../x", "npx skills add 'owner/repo; rm -rf /'", "x" * 500,
])
def test_parse_reference_refuses_anything_that_could_not_be_a_source(text):
    with pytest.raises(sd.SkillDirectoryError) as caught:
        sd.parse_reference(text)
    assert caught.value.code == "invalid_skill_reference" and caught.value.status == 400


def test_parse_skill_md_reads_frontmatter_and_flags_what_is_not_imported():
    text = SKILL_MD + "\nSee references/guide.md and run scripts/build.sh first.\n"
    parsed = sd.parse_skill_md(text.replace("license: MIT", "license: MIT\nallowed-tools: Bash"), "frontend-design")
    assert (parsed.name, parsed.description, parsed.license) == ("frontend-design", "Distinctive frontend interfaces.", "MIT")
    assert parsed.instructions.startswith("# Frontend Design") and "name:" not in parsed.instructions
    assert parsed.warnings == ["allowed_tools_ignored", "resources_not_imported", "scripts_not_imported"]


def test_parse_skill_md_truncates_long_descriptions_and_rejects_broken_frontmatter():
    long = "---\nname: x\ndescription: " + "word " * 200 + "\n---\nbody\n"
    parsed = sd.parse_skill_md(long, "x")
    assert len(parsed.description) <= sd.DESCRIPTION_LIMIT and "description_truncated" in parsed.warnings
    with pytest.raises(sd.SkillDirectoryError) as caught:
        sd.parse_skill_md("---\nname: [unclosed\n---\nbody", "x")
    assert caught.value.code == "skill_frontmatter_invalid"
    plain = sd.parse_skill_md("just instructions", "my-skill")
    assert (plain.name, plain.instructions) == ("my-skill", "just instructions")


async def test_search_keeps_only_identifiers_it_would_fetch_and_caches(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(sd, "_transport", _serve({sd.SEARCH_URL: (200, {"skills": [
        {"id": "a/b/ok", "source": "anthropics/skills", "skillId": "frontend-design", "name": "frontend-design", "installs": 12},
        {"id": "x", "source": "evil/../../x", "skillId": "y", "name": "bad", "installs": 1},
        {"source": "o/r", "skillId": "../up", "name": "bad2"},
        "junk",
    ]})}, seen))
    items = await sd.search("frontend", 5)
    assert [item["id"] for item in items] == ["anthropics/skills/frontend-design"]
    assert items[0]["install_command"] == "npx skills add anthropics/skills --skill frontend-design"
    await sd.search("Frontend", 5)
    assert len(seen) == 1  # second call served from the cache


async def test_search_reports_unavailable_when_the_upstream_fails(monkeypatch):
    monkeypatch.setattr(sd, "_transport", _serve({sd.SEARCH_URL: (500, b"")}))
    with pytest.raises(sd.SkillDirectoryError) as caught:
        await sd.search("frontend")
    assert (caught.value.code, caught.value.status) == ("skill_directory_unavailable", 503)
    with pytest.raises(sd.SkillDirectoryError) as short:
        await sd.search("a")
    assert short.value.status == 422


async def test_fetch_walks_the_known_layouts_and_hashes_the_exact_bytes(monkeypatch):
    seen: list[str] = []
    base = f"{sd.RAW_HOST}/anthropics/skills/HEAD"
    monkeypatch.setattr(sd, "_transport", _serve({f"{base}/skills/frontend-design/SKILL.md": (200, SKILL_MD.encode())}, seen))
    fetched = await sd.fetch("anthropics/skills", "frontend-design")
    assert fetched["digest"] == hashlib.sha256(SKILL_MD.encode()).hexdigest()
    assert fetched["path"] == "skills/frontend-design/SKILL.md"
    assert all(url.startswith(sd.RAW_HOST + "/") for url in seen)


async def test_repo_root_skill_must_name_itself_and_missing_skills_are_404(monkeypatch):
    base = f"{sd.RAW_HOST}/o/r/HEAD"
    monkeypatch.setattr(sd, "_transport", _serve({f"{base}/SKILL.md": (200, SKILL_MD.encode())}))
    with pytest.raises(sd.SkillDirectoryError) as caught:
        await sd.fetch("o/r", "other-skill")
    assert (caught.value.code, caught.value.status) == ("skill_not_found", 404)
    assert (await sd.fetch("o/r", "frontend-design"))["path"] == "SKILL.md"


async def test_nested_layouts_are_found_through_the_repository_tree_once(monkeypatch):
    seen: list[str] = []
    tree = {"tree": [
        {"path": "skills/engineering/grill-me/SKILL.md", "type": "blob"},
        {"path": "skills/engineering/other/SKILL.md", "type": "blob"},
        {"path": "skills/engineering", "type": "tree"},
        {"path": "README.md", "type": "blob"},
    ]}
    monkeypatch.setattr(sd, "_transport", _serve({
        f"{sd.API_HOST}/repos/m/s/git/trees/HEAD": (200, tree),
        f"{sd.RAW_HOST}/m/s/HEAD/skills/engineering/grill-me/SKILL.md": (200, SKILL_MD.encode()),
        f"{sd.RAW_HOST}/m/s/HEAD/skills/engineering/other/SKILL.md": (200, SKILL_MD.encode()),
    }, seen))
    assert (await sd.fetch("m/s", "grill-me"))["path"] == "skills/engineering/grill-me/SKILL.md"
    await sd.fetch("m/s", "other")
    assert sum(url.startswith(sd.API_HOST) for url in seen) == 1


async def test_tree_failures_are_remembered_instead_of_hammering_the_github_api(monkeypatch):
    seen: list[str] = []
    monkeypatch.setattr(sd, "_transport", _serve({f"{sd.API_HOST}/repos/m/s": (403, b"rate limited")}, seen))
    for _ in range(3):
        with pytest.raises(sd.SkillDirectoryError) as caught:
            await sd.fetch("m/s", "missing")
        assert caught.value.status == 503
    assert sum(url.startswith(sd.API_HOST) for url in seen) == 1


async def test_oversized_skill_files_are_refused(monkeypatch):
    big = b"x" * (sd.MAX_SKILL_BYTES + 1)
    monkeypatch.setattr(sd, "_transport", _serve({f"{sd.RAW_HOST}/o/r/HEAD/skills/s/SKILL.md": (200, big)}))
    with pytest.raises(sd.SkillDirectoryError) as caught:
        await sd.fetch("o/r", "s")
    assert caught.value.code == "skill_too_large"


def test_import_fields_carry_provenance_and_nothing_else_of_the_upstream_skill():
    row = ChatSkill(scope="user", instructions="")
    parsed = sd.parse_skill_md(SKILL_MD, "frontend-design")
    fetched = {"source": "anthropics/skills", "skill_id": "frontend-design", "digest": "a" * 64, "parsed": parsed}
    fields = sd.skill_fields(fetched, is_active=False)
    es._apply_fields("skill", row, fields)
    assert (row.source_ref, row.source_digest, row.is_active) == ("skills.sh:anthropics/skills#frontend-design", "a" * 64, False)
    assert row.name == "frontend-design" and row.description == "Distinctive frontend interfaces."


class TestRoutes:
    @pytest.fixture(autouse=True)
    def upstream(self, monkeypatch):
        base = f"{sd.RAW_HOST}/anthropics/skills/HEAD/skills/frontend-design/SKILL.md"
        monkeypatch.setattr(sd, "_transport", _serve({
            sd.SEARCH_URL: (200, {"skills": [
                {"source": "anthropics/skills", "skillId": "frontend-design", "name": "frontend-design", "installs": 5}]}),
            base: (200, SKILL_MD.encode()),
        }))
        self.digest = hashlib.sha256(SKILL_MD.encode()).hexdigest()
        self.created: list[dict] = []

        async def fake_create(kind, fields, **kwargs):
            self.created.append({"kind": kind, "fields": fields, **kwargs})
            return {"id": 7, "scope": kwargs["scope"], "name": fields["name"], "source_ref": fields["source_ref"]}

        async def no_skills(kind, **kwargs):
            return self.existing

        self.existing: list[dict] = []
        monkeypatch.setattr(es, "create", fake_create)
        monkeypatch.setattr(es, "list_for_user", no_skills)

    async def test_status_search_resolve_and_preview(self, client):
        assert (await client.get(f"{_USER}/status")).json() == {"enabled": True, "sources": ["skills.sh", "github"]}
        found = await client.get(f"{_USER}/search", params={"q": "frontend"})
        assert found.status_code == 200 and found.json()["items"][0]["skill_id"] == "frontend-design"
        resolved = await client.get(f"{_USER}/resolve", params={"input": "npx skills add anthropics/skills --skill frontend-design"})
        assert resolved.json()["source"] == "anthropics/skills" and resolved.json()["skill_id"] == "frontend-design"
        repo = await client.get(f"{_USER}/resolve", params={"input": "anthropics/skills"})
        assert [item["skill_id"] for item in repo.json()["items"]] == ["frontend-design"]
        preview = await client.get(f"{_USER}/preview", params={"source": "anthropics/skills", "skill_id": "frontend-design"})
        body = preview.json()
        assert preview.status_code == 200 and body["importable"] is True and body["content_digest"] == self.digest
        assert body["instruction_chars"] == len("# Frontend Design\n\nBe deliberate.") and body["license"] == "MIT"
        bad = await client.get(f"{_USER}/resolve", params={"input": "https://evil.example/x/y"})
        assert (bad.status_code, bad.json()["detail"]) == (400, "invalid_skill_reference")

    async def test_import_creates_a_private_skill_for_the_caller(self, client):
        payload = {"source": "anthropics/skills", "skill_id": "frontend-design", "content_digest": self.digest}
        created = await client.post(f"{_USER}/import", json=payload)
        assert created.status_code == 201 and created.json()["source_ref"] == "skills.sh:anthropics/skills#frontend-design"
        call = self.created[0]
        assert call["scope"] == "user" and call["owner_user_id"] and call["fields"]["source_digest"] == self.digest
        assert call["fields"]["instructions"].startswith("# Frontend Design")

    async def test_import_refuses_changed_content_and_duplicates(self, client):
        stale = await client.post(f"{_USER}/import", json={
            "source": "anthropics/skills", "skill_id": "frontend-design", "content_digest": "0" * 64})
        assert (stale.status_code, stale.json()["detail"]) == (409, "skill_changed")
        self.existing = [{"id": 3, "scope": "user", "source_ref": "skills.sh:anthropics/skills#frontend-design"}]
        dupe = await client.post(f"{_USER}/import", json={
            "source": "anthropics/skills", "skill_id": "frontend-design", "content_digest": self.digest})
        assert (dupe.status_code, dupe.json()["detail"]) == (409, "already_imported")
        preview = await client.get(f"{_USER}/preview", params={"source": "anthropics/skills", "skill_id": "frontend-design"})
        assert preview.json()["existing_skill_id"] == 3 and preview.json()["importable"] is False
        assert self.created == []

    async def test_oversized_instructions_are_a_blocker(self, client, monkeypatch):
        huge = ("---\nname: big\ndescription: d\n---\n" + "x" * (sd.INSTRUCTION_LIMIT + 1)).encode()
        monkeypatch.setattr(sd, "_transport", _serve({f"{sd.RAW_HOST}/o/r/HEAD/skills/big/SKILL.md": (200, huge)}))
        preview = await client.get(f"{_USER}/preview", params={"source": "o/r", "skill_id": "big"})
        assert preview.json()["blockers"] == ["instructions_too_large"] and preview.json()["importable"] is False
        digest = hashlib.sha256(huge).hexdigest()
        refused = await client.post(f"{_USER}/import", json={"source": "o/r", "skill_id": "big", "content_digest": digest})
        assert (refused.status_code, refused.json()["detail"]) == (400, "instructions_too_large")

    async def test_admin_import_is_global(self, admin_client):
        payload = {"source": "anthropics/skills", "skill_id": "frontend-design", "content_digest": self.digest}
        created = await admin_client.post(f"{_ADMIN}/import", json=payload)
        assert created.status_code == 201 and self.created[-1]["scope"] == "global"

    async def test_admin_import_is_refused_for_non_admins(self, non_admin_client):
        payload = {"source": "anthropics/skills", "skill_id": "frontend-design", "content_digest": self.digest}
        assert (await non_admin_client.post(f"{_ADMIN}/import", json=payload)).status_code == 403
        assert self.created == []

    async def test_disabled_directory_answers_404_everywhere(self, client, monkeypatch):
        monkeypatch.setattr(get_settings(), "skill_directory_enabled", False)
        assert (await client.get(f"{_USER}/status")).json() == {"enabled": False, "sources": []}
        for path, params in (("search", {"q": "frontend"}), ("resolve", {"input": "o/r"}),
                             ("preview", {"source": "o/r", "skill_id": "s"})):
            response = await client.get(f"{_USER}/{path}", params=params)
            assert (response.status_code, response.json()["detail"]) == (404, "skill_directory_disabled")
