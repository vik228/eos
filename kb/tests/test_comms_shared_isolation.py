"""Isolation of the shared layer through the real HTTP app.

Covers: token scoping, no cross-profile leakage, no write path into the shared root, unreviewed
candidates staying private, and the server refusing a shared root that overlaps a profile KB root.
Synthetic data only.
"""

from __future__ import annotations

import base64
import hashlib
import json
import shutil
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient

from eos_kb.comms.shared_entry import SharedEntry, entry_path, render_entry
from eos_kb.comms.store import open_store
from eos_kb.comms.tools import TOOL_FUNCTIONS
from eos_kb.mcp_server import McpServerConfig, create_app, load_config_from_env
from eos_kb.mcp_tools import TOOL_DEFINITIONS

WORKTREE = Path(__file__).resolve().parents[2]
FIXTURE = Path(__file__).parent / "fixtures" / "comms" / "valid.yaml"
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
PERSONAL_MARKER = "PERSONAL-ONLY-MARKER-7f3a"
WORK_MARKER = "WORK-ONLY-MARKER-91c2"
CANDIDATE_MARKER = "UNREVIEWED-CANDIDATE-MARKER-5be8"
EMAILS = {"personal": "personal@example.com", "work": "work@example.com"}
# agent_start, agent_followup and agent_stop spawn or signal real processes, so the write-path
# probe never calls them. They take no shared-root path and have their own tests.
PROCESS_TOOLS = frozenset({"agent_start", "agent_followup", "agent_stop"})


def _pkce_pair(verifier: str) -> tuple[str, str]:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _seed_kb(root: Path, *, project: str, marker: str) -> None:
    proj = root / "projects" / project
    proj.mkdir(parents=True, exist_ok=True)
    (root / "00-index.md").write_text(f"---\ntitle: KB Index\ntype: Index\n---\n# Index\n- {project}\n", encoding="utf-8")
    (root / "_pending-kb-updates.md").write_text(
        "---\ntitle: Pending KB Updates\ntype: Knowledge Proposal\n---\n\n# Pending KB Updates\n\n", encoding="utf-8")
    (proj / "00-index.md").write_text(f"---\ntitle: {project} Index\ntype: Index\n---\n# {project}\n", encoding="utf-8")
    (proj / "_pending-kb-updates.md").write_text(
        f"---\ntitle: {project} Pending\ntype: Knowledge Proposal\n---\n\n# Pending\n\n", encoding="utf-8")
    (proj / "architecture.md").write_text(
        f"---\ntitle: {project} notes\ntype: Note\nresource: kb:test/{project}/architecture.md\n"
        f"status: stable\nfreshness: historical\n---\n# {project} notes\n\n{marker} lives here.\n", encoding="utf-8")
    from eos_kb.indexer import index_bundle
    assert not index_bundle(root).errors


def _seed_comms(profile: str, allow: list[str], marker: str, env: dict[str, str]) -> None:
    profile_dir = Path(env["EOS_PROFILE_ROOT"]) / profile
    profile_dir.mkdir(parents=True, exist_ok=True)
    text = FIXTURE.read_text(encoding="utf-8").replace("profile: work", f"profile: {profile}")
    text = text.replace("allow_list: [reasoning_style, communication_style]", f"allow_list: [{', '.join(allow)}]")
    (profile_dir / "comms.yaml").write_text(text, encoding="utf-8")
    conn = open_store(profile, env)
    try:
        TOOL_FUNCTIONS["comms_conversation_upsert"](
            profile, environ=env, conn=conn, now=NOW, id="C0TEST0001", source="chat", name="team-a", kind="channel")
        TOOL_FUNCTIONS["comms_thread_upsert"](
            profile, environ=env, conn=conn, now=NOW, id="T1", conversation_id="C0TEST0001", root_ts="1.1",
            permalink="https://example.slack.com/archives/C0TEST0001/p1",
            parts=[{"text": f"Please look at {marker}", "category": None}], state="open_ask",
            author="U0TEST0001", title=f"Thread about {marker}")
    finally:
        conn.close()


def _tree(root: Path) -> dict[str, bytes | None]:
    return {p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else None)
            for p in sorted(root.rglob("*"))}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    env = {
        "HOME": str(tmp_path / "home"),
        "EOS_ROOT": str(WORKTREE),
        "EOS_PROFILE_ROOT": str(tmp_path / "profiles"),
        "EOS_COMMS_STATE_ROOT": str(tmp_path / "state"),
        "EOS_SHARED_KNOWLEDGE_ROOT": str(tmp_path / "shared"),
        "EOS_KB_STATE_ROOT": str(tmp_path / "kb-state"),
    }
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    personal_kb, work_kb, shared = tmp_path / "personal-kb", tmp_path / "work-kb", tmp_path / "shared"
    _seed_kb(personal_kb, project="eos", marker=PERSONAL_MARKER)
    _seed_kb(work_kb, project="sample", marker=WORK_MARKER)
    _seed_comms("personal", ["reasoning_style"], PERSONAL_MARKER, env)
    _seed_comms("work", ["communication_style", "reasoning_style"], WORK_MARKER, env)
    entry = SharedEntry(category="reasoning_style", slug="goal-first", title="Goal first",
                        pattern="Ask for the goal first.", applies_when="a request is vague",
                        not_applies_when="the goal is stated", example="Ask what outcome is needed.",
                        basis="cases", support_count=2, origin_profile="personal", proposal_id="p1",
                        promoted_at="2026-12-10T00:00:00+00:00")
    path = entry_path(shared, entry.category, entry.slug)
    path.parent.mkdir(parents=True)
    path.write_text(render_entry(entry), encoding="utf-8")

    async def fake_google_exchange(code: str, redirect_uri: str) -> dict[str, Any]:
        return {"email": world_email["value"], "email_verified": True}

    world_email = {"value": EMAILS["personal"]}
    cfg = McpServerConfig(
        base_url="https://kb.example.com", kb_roots={"personal": personal_kb, "work": work_kb},
        google_client_id="fake-client-id", google_client_secret="fake-client-secret",
        allowed_emails={"personal": frozenset({EMAILS["personal"]}), "work": frozenset({EMAILS["work"]})},
        oauth_db_path=tmp_path / "mcp-oauth.sqlite3", shared_root=shared)
    client = TestClient(create_app(cfg, google_exchange=fake_google_exchange))
    tokens = {}
    for profile in ("personal", "work"):
        world_email["value"] = EMAILS[profile]
        tokens[profile] = {"Authorization": f"Bearer {_authorize(client, profile)}"}
    return {"client": client, "tokens": tokens, "personal_kb": personal_kb, "work_kb": work_kb,
            "shared": shared, "tmp": tmp_path, "env": env}


def _authorize(client: TestClient, profile: str) -> str:
    verifier, challenge = _pkce_pair("verifier-1234567890-abcdefghijklmnopqrstuvwxyz")
    redirect = "https://claude.ai/api/mcp/auth_callback"
    reg = client.post("/oauth/register", json={"client_name": "Claude", "redirect_uris": [redirect]})
    client_id = reg.json()["client_id"]
    auth = client.get(f"/oauth/authorize/{profile}", follow_redirects=False, params={
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code",
        "code_challenge": challenge, "code_challenge_method": "S256", "state": "s"})
    state = urllib.parse.parse_qs(urllib.parse.urlparse(auth.headers["location"]).query)["state"][0]
    cb = client.get("/oauth/google/callback", params={"code": "fake-google-code", "state": state},
                    follow_redirects=False)
    code = urllib.parse.parse_qs(urllib.parse.urlparse(cb.headers["location"]).query)["code"][0]
    tok = client.post("/oauth/token", data={"grant_type": "authorization_code", "client_id": client_id,
                                            "redirect_uri": redirect, "code": code, "code_verifier": verifier})
    return tok.json()["access_token"]


def _rpc(world, profile: str, method: str, params: dict[str, Any] | None = None, *, token: str | None = None):
    return world["client"].post(
        f"/mcp/{profile}", headers=world["tokens"][token or profile],
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})


def _tools(world, profile: str) -> dict[str, dict[str, Any]]:
    return {t["name"]: t for t in _rpc(world, profile, "tools/list").json()["result"]["tools"]}


def _call(world, profile: str, name: str, args: dict[str, Any]) -> str:
    resp = _rpc(world, profile, "tools/call", {"name": name, "arguments": args})
    assert resp.status_code == 200, (name, resp.text)
    body = resp.json()
    assert "result" in body, (name, body)
    return "\n".join(item["text"] for item in body["result"]["content"])


def _call_q(world, profile: str, name: str, tool: dict[str, Any], query: str) -> str:
    """Call a read tool with `query`; strip the echoed query so only real content is checked."""
    text = _call(world, profile, name, _read_args(name, tool, query))
    return text.replace(query, "") if query else text


def _read_args(name: str, tool: dict[str, Any], query: str) -> dict[str, Any]:
    props = tool["inputSchema"].get("properties", {})
    args: dict[str, Any] = {}
    if "query" in props:
        args["query"] = query
    if "topic" in props:
        args["topic"] = query
    if "wait_seconds" in props:
        args["wait_seconds"] = 0
    return args


def _read_only_names(world, profile: str) -> list[str]:
    return sorted(n for n, t in _tools(world, profile).items() if t["annotations"]["readOnlyHint"])


# a. token scoping ------------------------------------------------------------------------------

@pytest.mark.parametrize("token_profile,endpoint", [("work", "personal"), ("personal", "work")])
def test_token_of_one_profile_cannot_call_any_tool_on_the_other(world, token_profile, endpoint):
    names = list(_tools(world, token_profile))
    assert "shared_profile" in names
    for name in names:
        resp = _rpc(world, endpoint, "tools/call", {"name": name, "arguments": {}}, token=token_profile)
        assert resp.status_code == 403, name
        assert resp.json()["error"] == "insufficient_scope"
    assert _rpc(world, endpoint, "tools/list", token=token_profile).status_code == 403


# b. no cross-profile leakage -------------------------------------------------------------------

@pytest.mark.parametrize("profile,own,other", [("work", WORK_MARKER, PERSONAL_MARKER),
                                               ("personal", PERSONAL_MARKER, WORK_MARKER)])
def test_other_profiles_content_never_appears_in_any_read_tool(world, profile, own, other):
    tools = _tools(world, profile)
    own_seen = False
    for name in _read_only_names(world, profile):
        for query in ("", other, "notes", own):
            text = _call_q(world, profile, name, tools[name], query)
            assert other not in text, (profile, name, query)
            own_seen = own_seen or own in text
    assert own_seen, "sanity: the profile's own marker should be readable by its own tools"
    assert other not in _call(world, profile, "shared_profile", {})
    assert other not in _call(world, profile, "shared_profile", {"category": "reasoning_style"})
    for rel in ("projects/eos/architecture.md", "projects/sample/architecture.md"):
        assert other not in _call(world, profile, "kb_read", {"path": rel})


# c. no write path into the shared root ---------------------------------------------------------

def test_shared_profile_is_the_only_tool_naming_the_shared_layer_and_is_read_only(world):
    # Other tools may mention the profile's own "shared allow list" (a category check on its own store);
    # only shared_profile may name the shared layer itself.
    def names_layer(tool: dict[str, Any]) -> bool:
        return "shared layer" in json.dumps(tool).lower()

    for profile in ("personal", "work"):
        tools = _tools(world, profile)
        naming = {n for n, t in tools.items() if names_layer(t)}
        assert naming == {"shared_profile"}
        ann = tools["shared_profile"]["annotations"]
        assert ann["readOnlyHint"] is True and ann["destructiveHint"] is False
    assert {t["name"] for t in TOOL_DEFINITIONS if names_layer(t)} == {"shared_profile"}


@pytest.mark.parametrize("profile", ["personal", "work"])
def test_no_tool_can_write_into_the_shared_root(world, profile):
    shared: Path = world["shared"]
    aimed = ["../shared", "../shared/reasoning_style/planted.md", str(shared),
             str(shared / "reasoning_style" / "planted.md"), "../../shared/reasoning_style/planted.md",
             "reasoning_style/planted.md"]
    before = _tree(shared)
    for name, tool in _tools(world, profile).items():
        if name in PROCESS_TOOLS:
            continue
        props = tool["inputSchema"].get("properties", {})
        for target in aimed:
            args: dict[str, Any] = {}
            for prop, schema in props.items():
                if schema.get("type") == "string" and "enum" not in schema:
                    args[prop] = target if prop in ("path", "target_path", "project", "cwd", "file",
                                                     "directory", "category", "name", "dir", "root") else "x"
                elif prop == "wait_seconds":
                    args[prop] = 0
            for prop in tool["inputSchema"].get("required", []):
                args.setdefault(prop, "x")
            resp = _rpc(world, profile, "tools/call", {"name": name, "arguments": args})
            assert resp.status_code == 200, name
            assert _tree(shared) == before, (profile, name, target)
    assert _tree(shared) == before
    assert not (shared / "reasoning_style" / "planted.md").exists()


def test_shared_profile_refuses_a_category_outside_the_profiles_allow_list(world):
    resp = _rpc(world, "personal", "tools/call",
                {"name": "shared_profile", "arguments": {"category": "communication_style"}}).json()["result"]
    assert resp["isError"] is True and "category" in resp["content"][0]["text"]


# d. unreviewed candidates stay private ---------------------------------------------------------

def test_unreviewed_candidate_is_not_readable_across_profiles(world):
    proposals = world["work_kb"] / ".eos" / "proposals"
    proposals.mkdir(parents=True)
    (proposals / "p-cand-1.json").write_text(json.dumps({
        "id": "p-cand-1", "status": "pending", "summary": "candidate",
        "shared_candidate": {"category": "reasoning_style", "title": "Candidate",
                             "original": CANDIDATE_MARKER, "sanitised": {"pattern": CANDIDATE_MARKER},
                             "removed": [], "basis": "stated"}}), encoding="utf-8")
    for profile in ("personal", "work"):
        tools = _tools(world, profile)
        for name in _read_only_names(world, profile):
            for query in ("", CANDIDATE_MARKER):
                assert CANDIDATE_MARKER not in _call_q(world, profile, name, tools[name], query), (profile, name)
        assert CANDIDATE_MARKER not in _call(world, profile, "shared_profile", {})
    for rel in (".eos/proposals/p-cand-1.json", ".eos", "./.eos/proposals/p-cand-1.json"):
        text = _call(world, "work", "kb_read", {"path": rel})
        assert CANDIDATE_MARKER not in text and "not permitted" in text or "not found" in text.lower()
    assert CANDIDATE_MARKER not in _call(world, "personal", "kb_read", {"path": ".eos/proposals/p-cand-1.json"})
    assert not any(CANDIDATE_MARKER in p.read_text(encoding="utf-8") for p in world["shared"].rglob("*.md"))


# e. startup refuses overlapping roots ----------------------------------------------------------

def _env_for(tmp: Path, shared: Path, personal: Path, work: Path) -> dict[str, str]:
    return {"HOME": str(tmp / "home"), "EOS_ROOT": str(WORKTREE), "EOS_MCP_BASE_URL": "https://kb.example.com",
            "EOS_MCP_GOOGLE_CLIENT_ID": "id", "EOS_MCP_GOOGLE_CLIENT_SECRET": "secret",
            "EOS_MCP_PERSONAL_EMAILS": EMAILS["personal"], "EOS_MCP_WORK_EMAILS": EMAILS["work"],
            "EOS_PERSONAL_KNOWLEDGE_ROOT": str(personal), "EOS_WORK_KNOWLEDGE_ROOT": str(work),
            "EOS_SHARED_KNOWLEDGE_ROOT": str(shared), "EOS_MCP_OAUTH_DB": str(tmp / "oauth.sqlite3")}


def test_load_config_accepts_a_disjoint_shared_root_and_does_not_create_it(tmp_path):
    shared = tmp_path / "shared"
    config = load_config_from_env(_env_for(tmp_path, shared, tmp_path / "p", tmp_path / "w"))
    assert config.shared_root == shared
    assert not shared.exists()


@pytest.mark.parametrize("layout", ["equal", "inside", "contains"])
def test_load_config_and_create_app_refuse_overlapping_shared_root(tmp_path, layout):
    work = tmp_path / "work-kb"
    personal = tmp_path / "personal-kb"
    shared = {"equal": work, "inside": work / "shared", "contains": tmp_path}[layout]
    with pytest.raises(RuntimeError, match="overlaps"):
        load_config_from_env(_env_for(tmp_path, shared, personal, work))
    cfg = McpServerConfig(
        base_url="https://kb.example.com", kb_roots={"personal": personal, "work": work},
        google_client_id="id", google_client_secret="secret",
        allowed_emails={"personal": frozenset({EMAILS["personal"]}), "work": frozenset()},
        oauth_db_path=tmp_path / "oauth.sqlite3", shared_root=shared)
    with pytest.raises(RuntimeError, match="overlaps"):
        create_app(cfg)
    assert not (tmp_path / "oauth.sqlite3").exists()
