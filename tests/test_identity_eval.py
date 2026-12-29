"""GitLab identity mode, Kiro eval scoring, and the standalone scripts' parsers."""
import importlib.util
from datetime import datetime, timedelta, timezone
from pathlib import Path

from codeagent import users
from codeagent.eval import kiro as kiro_eval

ROOT = Path(__file__).resolve().parents[1]


class Resp:
    def __init__(self, data, status=200, headers=None):
        self._d, self.status_code, self.headers = data, status, headers or {}

    def json(self):
        return self._d

    def raise_for_status(self):
        if self.status_code >= 400:
            raise users.requests.HTTPError(str(self.status_code))


def test_gitlab_identity(monkeypatch):
    monkeypatch.setenv("IDENTITY_MODE", "both")
    monkeypatch.setenv("GITLAB_URL", "https://gitlab.example.com")
    monkeypatch.setenv("GITLAB_ADMINS", "carol")
    from codeagent import settings
    settings.get_settings.cache_clear()
    users._cache.clear()
    calls = []

    def fake_get(url, headers=None, params=None, timeout=None):
        calls.append(url)
        if headers["PRIVATE-TOKEN"] == "bad":
            return Resp({}, 401)
        if url.endswith("/user"):
            return Resp({"username": "carol", "name": "Carol Diaz"})
        return Resp([{"full_path": "acme/payments"}, {"full_path": "acme/platform"}])
    monkeypatch.setattr(users.requests, "get", fake_get)

    assert users.resolve_token("dev-alice-7f3k2").user == "alice"          # users.yaml first
    carol = users.resolve_token("glpat-xyz")
    assert carol.user == "carol" and carol.is_admin and carol.team == "acme" and carol.source == "gitlab"
    assert carol.scopes == ["gitlab:acme/payments", "gitlab:acme/platform", "public"]
    n = len(calls)
    assert users.resolve_token("glpat-xyz") == carol and len(calls) == n    # cached
    assert users.resolve_token("bad") is None
    assert users.get_user("carol") == carol and any(u.user == "carol" for u in users.all_users())


def _q():
    return {"id": "q1", "question": "Where is validation?", "expect_paths": ["payments-svc/src/ledger/validation.py"],
            "expect_clauses": ["SCS-4.3"], "forbid_repos": ["web-portal"]}


def test_score_one():
    res = {"answer": "It happens in src/ledger/validation.py per SCS-4.3.", "exit_code": 0}
    calls = [{"source_ids": ["payments-svc/src/ledger/validation.py", "SCS-4.3"], "repos": ["payments-svc"]}]
    checks = kiro_eval.score_one(_q(), res, calls)
    assert all(checks.values()) and set(checks) == {"used_tools", "answered", "retrieval_hit", "cited_expected",
                                                    "standards_hit", "acl_ok"}
    bad = kiro_eval.score_one(_q(), {"answer": "No idea", "exit_code": 0}, [])
    assert not bad["used_tools"] and not bad["retrieval_hit"] and not bad["cited_expected"] and bad["acl_ok"]
    leak = kiro_eval.score_one(_q(), res, calls + [{"source_ids": ["web-portal/src/x.ts"], "repos": ["web-portal"]}])
    assert not leak["acl_ok"]


def test_import_run(fake_db, tmp_path):
    qfile = tmp_path / "q.yaml"
    qfile.write_text("questions:\n  - id: q1\n    as_user: alice\n    question: Where is validation?\n"
                     "    expect_paths: [payments-svc/src/ledger/validation.py]\n    expect_clauses: [SCS-4.3]\n")
    t0 = datetime.now(timezone.utc)
    fake_db["events"].docs += [
        {"ts": t0 + timedelta(seconds=1), "meta": {"user": "alice", "channel": "eval", "action": "mcp:search_code"},
         "source_ids": ["payments-svc/src/ledger/validation.py"], "repos": ["payments-svc"], "cost_usd": 0.001},
        {"ts": t0 + timedelta(seconds=2), "meta": {"user": "alice", "channel": "eval", "action": "mcp:standards_for"},
         "source_ids": ["SCS-4.3"], "repos": [], "cost_usd": 0.0005},
        {"ts": t0 - timedelta(minutes=5), "meta": {"user": "alice", "channel": "eval", "action": "mcp:get_file"},
         "source_ids": [], "repos": []},  # outside the window
    ]
    out = kiro_eval.import_run({"started_at": t0.isoformat(), "kiro_version": "kiro-cli 3.12", "results": [
        {"id": "q1", "as_user": "alice", "answer": "See validation.py (SCS-4.3)", "exit_code": 0,
         "started_at": t0.isoformat(), "finished_at": (t0 + timedelta(seconds=5)).isoformat()}]},
        database=fake_db, questions_path=str(qfile))
    r = out["results"][0]
    assert r["passed"] and r["tools"] == ["search_code", "standards_for"] and r["tool_calls"] == 2
    assert out["summary"]["pass_rate"] == 1.0 and out["summary"]["tool_use_rate"] == 1.0
    assert fake_db["eval_runs"].docs[-1]["model"].startswith("kiro")


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_eval_script_parsers():
    ke = _load("kiro_eval")
    qs = ke.load_questions(ROOT / "eval/questions.yaml")
    assert len(qs) >= 10 and qs[0]["id"] == "ledger-validation-rules" and qs[0]["as_user"] == "alice"
    assert "validated" in qs[0]["question"]
    tokens = ke.load_tokens(ROOT / "config/users.yaml")
    assert tokens == {"alice": "dev-alice-7f3k2", "bob": "dev-bob-9q1m8", "admin": "admin-demo-4x8p6"}


def test_install_template(tmp_path):
    ks = _load("kiro_setup")

    class A:
        repo_dir, repo, server, force = str(tmp_path), "billing-api", "https://ra.example.com/", False
    assert ks.install_template(A) == 0
    mcp = (tmp_path / ".kiro/settings/mcp.json").read_text()
    assert '"url": "https://ra.example.com/mcp"' in mcp and '"X-Repo-Agent-Repos": "billing-api"' in mcp
    assert "${REPO_AGENT_TOKEN}" in mcp
    assert (tmp_path / ".kiro/steering/repo-knowledge.md").read_text().startswith("---\ninclusion: always")
    assert (tmp_path / ".kiro/hooks/standards-check.json").exists()
