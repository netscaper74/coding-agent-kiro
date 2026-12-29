"""Webhook matching, the sync worker queue, and diff-based incremental ingest."""
import subprocess

import pytest

from codeagent import voyage
from codeagent.ingest import pipeline
from codeagent.settings import get_settings
from codeagent.sync import webhook
from codeagent.sync.worker import SyncWorker

CFG = {"repos": [
    {"name": "billing-api", "source": "gitlab", "project": "platform/billing-api", "branch": "main"},
    {"name": "web", "source": "gitlab", "project": "42"},
    {"name": "local-one", "source": "local", "path": "/x"},
], "standards": [{"id": "ACME-SCS", "name": "Std", "source": "gitlab", "project": "platform/coding-standards"}]}


def push(path="platform/billing-api", ref="refs/heads/main", after="a" * 40, pid=7, default="main"):
    return {"object_kind": "push", "ref": ref, "after": after, "project_id": pid,
            "project": {"id": pid, "path_with_namespace": path, "default_branch": default}}


def test_verify():
    assert webhook.verify("s3cret", "s3cret")
    assert not webhook.verify("s3cret", "nope") and not webhook.verify("", "") and not webhook.verify("s", None)


def test_match_push_to_branch():
    assert webhook.match(push(), CFG)[0] == ["billing-api"]
    assert webhook.match(push(path="PLATFORM/Billing-API"), CFG)[0] == ["billing-api"]   # case-insensitive
    assert webhook.match(push(ref="refs/heads/feature/x"), CFG)[0] == []                 # other branch
    assert webhook.match(push(after="0" * 40), CFG)[0] == []                              # branch deleted
    assert webhook.match(push(path="other/repo", pid=42), CFG)[0] == ["web"]              # numeric id, default branch
    assert webhook.match(push(path="platform/coding-standards"), CFG)[0] == ["ACME-SCS"]  # standards repo
    assert webhook.match({"object_kind": "merge_request"}, CFG)[0] == []


def test_worker_coalesces_and_prefers_webhook():
    ran = []
    w = SyncWorker(lambda only, trigger: ran.append((only, trigger)) or {"ok": True, "repos": []})
    w.enqueue(["a"], "poll")
    w.enqueue(["a", "b"], "webhook")
    w.enqueue(["a"], "webhook")
    assert w.pending() == {"a": "webhook", "b": "webhook"}
    w.process_one()
    assert ran == [(["a", "b"], "webhook")]
    w.enqueue(["c"], "manual")
    w.enqueue(None, "poll")  # everything supersedes individual entries
    w.process_one()
    assert ran[-1] == (None, "poll") and w.pending() == {}
    assert w.history[0]["ok"] is True


@pytest.fixture
def git_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src/a.py").write_text("def a():\n    return 1\n")
    (repo / "src/b.py").write_text("def b():\n    return 2\n")

    def git(*args):
        subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)
    git("init", "-q")
    git("-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "one")
    return repo, git


def test_diff_based_ingest(monkeypatch, fake_db, git_repo):
    embedded = []

    def embed(texts, input_type):
        embedded.append(len(texts))
        return voyage.EmbedResult([[0.0] * 4 for _ in texts], len(texts))
    monkeypatch.setattr(voyage, "embed", embed)
    repo, git = git_repo
    cfg = {"name": "demo", "source": "local", "path": str(repo), "access_scope": ["group:x"]}
    ext = set(pipeline.DEFAULT_EXTENSIONS)

    s1 = pipeline.ingest_repo(fake_db, cfg, get_settings(), ext, 200_000, trigger="startup")
    assert s1.mode == "full" and s1.files_changed == 2
    state = fake_db["sync_state"].find_one({"_id": "demo"})
    assert state["commit"] == s1.commit and state["trigger"] == "startup" and state["status"] == "ok"

    s2 = pipeline.ingest_repo(fake_db, cfg, get_settings(), ext, 200_000, trigger="poll")
    assert s2.mode == "unchanged" and s2.files_seen == 0

    (repo / "src/a.py").write_text("def a2():\n    return 3\n")
    (repo / "src/b.py").unlink()
    (repo / "src/c.py").write_text("def c():\n    return 4\n")
    git("-c", "user.email=t@t", "-c", "user.name=t", "add", "-A")
    git("-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "two")
    n_before = len(embedded)
    s3 = pipeline.ingest_repo(fake_db, cfg, get_settings(), ext, 200_000, trigger="webhook")
    assert s3.mode == "diff" and s3.previous_commit == s1.commit
    assert (s3.files_seen, s3.files_changed, s3.files_deleted) == (2, 2, 1)
    assert {c["symbol"] for c in fake_db["chunks"].docs} == {"a2", "c"}
    assert len(embedded) == n_before + 1  # one batch for the two changed files
    assert fake_db["sync_state"].find_one({"_id": "demo"})["trigger"] == "webhook"

    # a changed access scope forces a full pass so every chunk gets the new scope
    cfg["access_scope"] = ["group:y"]
    s4 = pipeline.ingest_repo(fake_db, cfg, get_settings(), ext, 200_000)
    assert s4.mode == "full" and all(c["access_scope"] == ["group:y"] for c in fake_db["chunks"].docs)


def test_select_only():
    repos, stds = pipeline.select(CFG, ["web", "ACME-SCS"])
    assert [r["name"] for r in repos] == ["web"] and [s["id"] for s in stds] == ["ACME-SCS"]
    repos, stds = pipeline.select(CFG, None)
    assert len(repos) == 3 and len(stds) == 1


def test_gitlab_compare(monkeypatch):
    """GitLabSource.changes_since turns a compare result into changed/deleted files."""
    import base64
    from codeagent.ingest import sources

    class Resp:
        def __init__(self, data, status=200, headers=None):
            self._d, self.status_code, self.headers, self.text = data, status, headers or {}, ""

        def json(self):
            return self._d

    def fake_get(self, path, **params):
        if path.startswith("/projects/platform"):
            return Resp({"id": 7, "web_url": "https://gl/p", "default_branch": "main"})
        if "/repository/branches/" in path:
            return Resp({"commit": {"id": "new"}})
        if path.endswith("/compare"):
            assert params == {"from": "old", "to": "new"}
            return Resp({"diffs": [
                {"old_path": "src/a.py", "new_path": "src/a.py"},
                {"old_path": "src/gone.py", "new_path": "src/gone.py", "deleted_file": True},
                {"old_path": "src/old.py", "new_path": "src/new.py", "renamed_file": True},
                {"old_path": "logo.png", "new_path": "logo.png"}]})
        if "/repository/files/" in path:
            name = path.rsplit("/", 1)[-1]
            return Resp({"blob_id": "blob-" + name, "content": base64.b64encode(b"def x(): pass").decode()})
        raise AssertionError(path)

    monkeypatch.setattr(sources.GitLabSource, "_get", fake_get)
    src = sources.GitLabSource("billing", "https://gl", "tok", "platform/billing", None, {".py"}, 100_000)
    ch = src.changes_since("old")
    assert [f.path for f in ch.changed] == ["src/a.py", "src/new.py"]
    assert ch.changed[0].fingerprint == "blob-src%2Fa.py" and ch.changed[0].data == b"def x(): pass"
    assert sorted(ch.deleted) == ["src/gone.py", "src/old.py"]
    assert src.changes_since("new").changed == []


def test_sync_service_endpoints(monkeypatch, fake_db, tmp_path):
    """Runs the real sync app: webhook auth, matching, queueing, admin-only manual trigger."""
    import json
    import socket
    import threading
    import time

    import requests
    import uvicorn

    from codeagent import settings as S
    from codeagent.sync import app as sync_app

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    (cfg_dir / "sources.yaml").write_text(json.dumps(CFG))
    (cfg_dir / "users.yaml").write_text((S.get_settings().config_dir / "users.yaml").read_text())
    monkeypatch.setenv("CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("GITLAB_WEBHOOK_SECRET", "s3cret")
    monkeypatch.setenv("INGEST_INTERVAL_SECONDS", "0")
    S.get_settings.cache_clear()
    from codeagent import users
    users._directory.cache_clear()

    ran = []
    worker = SyncWorker(lambda only, trigger: ran.append((only, trigger)) or {"ok": True, "repos": []})
    monkeypatch.setattr(sync_app, "worker", worker)
    monkeypatch.setattr(sync_app, "ensure_collections", lambda *a, **k: None)
    monkeypatch.setattr(sync_app, "ensure_search_indexes", lambda *a, **k: None)
    monkeypatch.setattr(sync_app.D, "get_db", lambda: fake_db)

    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    server = uvicorn.Server(uvicorn.Config(sync_app.app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            requests.get(base + "/health", timeout=0.2); break
        except requests.RequestException:
            time.sleep(0.05)

    for _ in range(50):
        if ran: break
        time.sleep(0.05)
    assert ran[0] == (None, "startup")

    assert requests.post(base + "/hooks/gitlab", json=push(), headers={"X-Gitlab-Token": "wrong"}).status_code == 401
    r = requests.post(base + "/hooks/gitlab", json=push(), headers={"X-Gitlab-Token": "s3cret", "X-Gitlab-Event": "Push Hook"})
    assert r.status_code == 202 and r.json()["queued"] == ["billing-api"]
    ignored = requests.post(base + "/hooks/gitlab", json=push(ref="refs/heads/dev"), headers={"X-Gitlab-Token": "s3cret"})
    assert ignored.status_code == 200 and ignored.json()["queued"] == []
    for _ in range(50):
        if len(ran) > 1: break
        time.sleep(0.05)
    assert ran[1] == (["billing-api"], "webhook")

    assert requests.post(base + "/sync?repo=web", headers={"Authorization": "Bearer dev-alice-7f3k2"}).status_code == 401
    ok = requests.post(base + "/sync?repo=web&full=1", headers={"Authorization": "Bearer admin-demo-4x8p6"})
    assert ok.status_code == 202 and ok.json() == {"ok": True, "queued": ["web"], "full": True}
    for _ in range(50):
        if len(ran) > 2: break
        time.sleep(0.05)
    assert ran[2] == (["web"], "manual-full")
    st = requests.get(base + "/sync/status", headers={"Authorization": "Bearer admin-demo-4x8p6"}).json()
    assert st["recent"][0]["only"] == ["web"]
    server.should_exit = True
