"""Identity: maps a bearer token to a user, team and access scopes.

Two sources, chosen with IDENTITY_MODE:
- static (default): tokens listed in config/users.yaml (demo identities).
- gitlab: the developer uses their own GitLab personal access token (scope read_api) as
  the bearer token. We ask GitLab who they are and which groups they belong to; each
  group becomes an access scope "gitlab:<group full path>". Repos in sources.yaml are
  then scoped the same way, e.g. access_scope: ["gitlab:acme/payments"].
- both: users.yaml first, then GitLab.
Results are cached (IDENTITY_CACHE_SECONDS) so GitLab is not called on every request.
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from dataclasses import dataclass, field
from functools import lru_cache

import requests

from .settings import get_settings

log = logging.getLogger(__name__)
PUBLIC_SCOPE = "public"
NEGATIVE_CACHE_SECONDS = 60


@dataclass(frozen=True)
class User:
    user: str
    name: str
    team: str
    role: str = "developer"
    groups: tuple[str, ...] = field(default_factory=tuple)
    source: str = "static"

    @property
    def scopes(self) -> list[str]:
        return sorted(set(self.groups) | {PUBLIC_SCOPE})

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


@lru_cache(maxsize=1)
def _directory() -> tuple[dict[str, User], dict[str, User]]:
    by_token: dict[str, User] = {}
    by_name: dict[str, User] = {}
    for entry in get_settings().yaml("users.yaml").get("users", []):
        u = User(
            user=entry["user"],
            name=entry.get("name", entry["user"]),
            team=entry.get("team", "unknown"),
            role=entry.get("role", "developer"),
            groups=tuple(entry.get("groups", [])),
        )
        by_token[str(entry["token"])] = u
        by_name[u.user] = u
    return by_token, by_name


# ----------------------------------------------------------------------------- GitLab identity

_cache: dict[str, tuple[float, User | None]] = {}
_seen: dict[str, User] = {}  # GitLab users resolved since start-up (for the console and playground)
_lock = threading.Lock()


def _gitlab_user(token: str) -> User | None:
    settings = get_settings()
    if not settings.gitlab_url:
        log.warning("IDENTITY_MODE=%s but GITLAB_URL is not set", settings.identity_mode)
        return None
    api = f"{settings.gitlab_url}/api/v4"
    headers = {"PRIVATE-TOKEN": token}
    try:
        me = requests.get(f"{api}/user", headers=headers, timeout=10)
        if me.status_code in (401, 403):
            return None
        me.raise_for_status()
        info = me.json()
        groups: list[str] = []
        page = "1"
        while page and len(groups) < 1000:
            resp = requests.get(f"{api}/groups", headers=headers, timeout=10,
                                params={"min_access_level": 10, "per_page": 100, "page": page})
            resp.raise_for_status()
            groups += [g["full_path"] for g in resp.json()]
            page = resp.headers.get("X-Next-Page", "")
    except requests.RequestException as exc:
        log.warning("GitLab identity lookup failed: %s", exc)
        return None
    username = info["username"]
    top = sorted({g.split("/", 1)[0] for g in groups})
    return User(
        user=username,
        name=info.get("name") or username,
        team=top[0] if top else "unknown",
        role="admin" if username in settings.gitlab_admins else "developer",
        groups=tuple(f"gitlab:{g}" for g in sorted(groups)),
        source="gitlab",
    )


def _resolve_gitlab(token: str) -> User | None:
    key = hashlib.sha256(token.encode()).hexdigest()
    now = time.time()
    ttl = get_settings().identity_cache_seconds
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < (ttl if hit[1] else NEGATIVE_CACHE_SECONDS):
            return hit[1]
    user = _gitlab_user(token)
    with _lock:
        _cache[key] = (now, user)
        if user:
            _seen[user.user] = user
    return user


def resolve_token(token: str | None) -> User | None:
    if not token:
        return None
    token = token.strip()
    mode = get_settings().identity_mode
    if mode in ("static", "both"):
        user = _directory()[0].get(token)
        if user or mode == "static":
            return user
    if mode in ("gitlab", "both"):
        return _resolve_gitlab(token)
    return None


def get_user(name: str) -> User | None:
    return _directory()[1].get(name) or _seen.get(name)


def all_users() -> list[User]:
    merged = dict(_directory()[1])
    merged.update({k: v for k, v in _seen.items() if k not in merged})
    return list(merged.values())


def bearer(headers) -> str | None:
    value = headers.get("authorization") or headers.get("Authorization") or ""
    if value.lower().startswith("bearer "):
        return value[7:].strip()
    return headers.get("x-api-key") or None
