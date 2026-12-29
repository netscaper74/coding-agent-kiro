"""Repository sources: local folders (sample repos) and GitLab projects (read-only API)."""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator
from urllib.parse import quote

import requests

log = logging.getLogger(__name__)

SKIP_DIRS = {".git", ".kiro", ".vscode", "node_modules", "vendor", "dist", "build", "target", ".venv", "venv", "__pycache__", ".idea"}


@dataclass
class SourceFile:
    path: str          # repo-relative, forward slashes
    fingerprint: str   # blob sha / content hash; unchanged fingerprint => skip
    size: int
    data: bytes | None = None  # already fetched (diff-based sync), saves a second request


@dataclass
class Changes:
    """Files changed between two commits. None from changes_since() means: do a full scan."""
    changed: list[SourceFile]
    deleted: list[str]


class RepoSource:
    name: str
    branch: str
    commit: str = "unknown"

    def list_files(self) -> Iterator[SourceFile]:
        raise NotImplementedError

    def read(self, f: SourceFile) -> bytes:
        raise NotImplementedError

    def web_url(self, path: str, start: int | None = None, end: int | None = None) -> str | None:
        return None

    def changes_since(self, commit: str) -> Changes | None:
        return None


def _wanted(path: str, extensions: set[str]) -> bool:
    parts = path.split("/")
    if any(p in SKIP_DIRS for p in parts[:-1]):
        return False
    return any(path.lower().endswith(ext) for ext in extensions)


class LocalSource(RepoSource):
    def __init__(self, name: str, root: str, branch: str, extensions: set[str], max_bytes: int):
        self.name, self.root, self.branch = name, Path(root), branch
        self.extensions, self.max_bytes = extensions, max_bytes
        if not self.root.exists():
            raise FileNotFoundError(f"Local repo path not found: {root}")
        self.commit = self._git_head() or "local"

    def _git_head(self) -> str | None:
        if not (self.root / ".git").exists():
            return None
        try:
            return subprocess.check_output(["git", "-C", str(self.root), "rev-parse", "HEAD"], text=True).strip()
        except Exception:
            return None

    def list_files(self) -> Iterator[SourceFile]:
        for dirpath, dirnames, filenames in os.walk(self.root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fn in filenames:
                full = Path(dirpath) / fn
                rel = full.relative_to(self.root).as_posix()
                if not _wanted(rel, self.extensions):
                    continue
                data = full.read_bytes()
                if len(data) > self.max_bytes:
                    continue
                yield SourceFile(rel, hashlib.sha1(data).hexdigest(), len(data))

    def read(self, f: SourceFile) -> bytes:
        return f.data if f.data is not None else (self.root / f.path).read_bytes()

    def changes_since(self, commit: str) -> Changes | None:
        """Uses `git diff` when the folder is a git checkout; otherwise the caller does a full scan."""
        if self.commit in ("local", "", None) or not commit or commit == "local":
            return None
        try:
            out = subprocess.check_output(["git", "-C", str(self.root), "diff", "--name-status", "--no-renames",
                                           commit, self.commit], text=True, stderr=subprocess.DEVNULL)
        except Exception:
            return None
        changed, deleted = [], []
        for line in out.splitlines():
            status, _, path = line.partition("\t")
            if not _wanted(path, self.extensions):
                continue
            if status.startswith("D"):
                deleted.append(path)
                continue
            full = self.root / path
            if not full.exists():
                continue
            data = full.read_bytes()
            if len(data) <= self.max_bytes:
                changed.append(SourceFile(path, hashlib.sha1(data).hexdigest(), len(data), data))
        return Changes(changed, deleted)


class GitLabSource(RepoSource):
    """Reads a GitLab project through the REST API using a read_repository / read_api token."""

    def __init__(self, name: str, base_url: str, token: str, project: str, branch: str | None,
                 extensions: set[str], max_bytes: int):
        if not base_url or not token:
            raise ValueError(f"GITLAB_URL and GITLAB_TOKEN are required for GitLab repo '{name}'")
        self.name, self.extensions, self.max_bytes = name, extensions, max_bytes
        self.api = f"{base_url.rstrip('/')}/api/v4"
        self.session = requests.Session()
        self.session.headers["PRIVATE-TOKEN"] = token
        info = self._get(f"/projects/{quote(str(project), safe='')}").json()
        self.project_id = info["id"]
        self.project_web_url = info["web_url"]
        self.branch = branch or info.get("default_branch") or "main"
        branch_info = self._get(f"/projects/{self.project_id}/repository/branches/{quote(self.branch, safe='')}").json()
        self.commit = branch_info["commit"]["id"]

    def _get(self, path: str, **params) -> requests.Response:
        resp = self.session.get(self.api + path, params=params, timeout=60)
        if resp.status_code >= 400:
            raise RuntimeError(f"GitLab GET {path} failed ({resp.status_code}): {resp.text[:200]}")
        return resp

    def list_files(self) -> Iterator[SourceFile]:
        page = "1"
        while page:
            resp = self._get(f"/projects/{self.project_id}/repository/tree",
                             recursive="true", ref=self.commit, per_page=100, page=page)
            for item in resp.json():
                if item["type"] == "blob" and _wanted(item["path"], self.extensions):
                    yield SourceFile(item["path"], item["id"], -1)
            page = resp.headers.get("X-Next-Page", "")

    def read(self, f: SourceFile) -> bytes:
        if f.data is not None:
            return f.data
        data = self._get(f"/projects/{self.project_id}/repository/blobs/{f.fingerprint}/raw").content
        return data if len(data) <= self.max_bytes else b""

    MAX_DIFF_FILES = 500

    def changes_since(self, commit: str) -> Changes | None:
        """Compare API: only the files touched since the last synced commit are fetched."""
        if not commit or commit == self.commit:
            return Changes([], [])
        try:
            cmp = self._get(f"/projects/{self.project_id}/repository/compare", **{"from": commit, "to": self.commit}).json()
        except RuntimeError as exc:  # e.g. force-push removed the old commit: fall back to a full scan
            log.info("Compare %s..%s failed for %s, doing a full scan: %s", commit[:8], self.commit[:8], self.name, exc)
            return None
        diffs = cmp.get("diffs") or []
        if cmp.get("compare_timeout") or len(diffs) >= self.MAX_DIFF_FILES or any(d.get("too_large") for d in diffs):
            return None
        changed, deleted = [], []
        for d in diffs:
            if d.get("deleted_file") or d.get("renamed_file"):
                if _wanted(d["old_path"], self.extensions):
                    deleted.append(d["old_path"])
                if d.get("deleted_file"):
                    continue
            path = d["new_path"]
            if not _wanted(path, self.extensions):
                continue
            meta = self._get(f"/projects/{self.project_id}/repository/files/{quote(path, safe='')}", ref=self.commit).json()
            data = base64.b64decode(meta.get("content") or "")
            if len(data) <= self.max_bytes:
                changed.append(SourceFile(path, meta["blob_id"], len(data), data))
        return Changes(changed, deleted)

    def read_path(self, path: str) -> bytes:
        meta = self._get(f"/projects/{self.project_id}/repository/files/{quote(path, safe='')}", ref=self.commit).json()
        return base64.b64decode(meta.get("content") or "")

    def web_url(self, path: str, start: int | None = None, end: int | None = None) -> str | None:
        anchor = f"#L{start}-{end}" if start and end else ""
        return f"{self.project_web_url}/-/blob/{self.commit}/{quote(path)}{anchor}"


def build_source(repo: dict, settings, extensions: set[str], max_bytes: int) -> RepoSource:
    kind = repo.get("source", "local")
    if kind == "local":
        return LocalSource(repo["name"], repo["path"], repo.get("branch", "main"), extensions, max_bytes)
    if kind == "gitlab":
        return GitLabSource(repo["name"], repo.get("gitlab_url") or settings.gitlab_url,
                            repo.get("token") or settings.gitlab_token, repo["project"],
                            repo.get("branch"), extensions, max_bytes)
    raise ValueError(f"Unknown source type '{kind}' for repo {repo.get('name')}")
