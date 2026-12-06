"""Portal mode: OpenPrism opened from a host application (Tessera) that decides who may use it.

Off unless a shared secret is given (OPENPRISM_PORTAL_SECRET, or create_app(portal_secret=...)); without it
OpenPrism works exactly as on its own. With it:

  * Nobody makes an OpenPrism account or signs in with an OpenPrism password: registration, password sign-in
    and reset requests are refused. The host's administrator decides who may use OpenPrism.
  * The host sends a signed, short-lived, single-use ticket:  GET /portal/enter?t=<ticket>
    ticket = b64url(json {"u": user id, "exp": unix time, "nonce": random}) "." b64url(HMAC-SHA256(secret,
    "ticket|" + first part)). The account of that user id is made on first use (or an existing one with that
    id is used) and enabled; a session cookie is set.
  * The host lists who may use OpenPrism:  POST /api/portal/sync  {"users": [...], "ts": unix time} with
    header X-Portal-Signature = hex HMAC-SHA256(secret, "sync|" + raw body). Everyone else is disabled and
    signed out at once. The host calls it when OpenPrism starts and whenever access changes.
  * Projects stay end-to-end encrypted. A new account has no keys yet: in the browser the user chooses an
    OpenPrism passphrase and receives a recovery key (POST /api/auth/portal-keys). An existing account
    unlocks with its old password, which simply becomes its passphrase.

Environment: OPENPRISM_PORTAL_SECRET (at least 32 characters), OPENPRISM_PORTAL_NAME (shown to users, default
"the portal"), OPENPRISM_PORTAL_PORT (the host's port on the same computer, for the "open from ..." link).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time

TICKET_MAX_AGE = 120          # seconds a ticket may be valid for (the host gives it ~60)
SYNC_SKEW = 300               # seconds of clock difference allowed on a sync call
BLOCKED = {"/api/auth/register", "/api/auth/login", "/api/auth/reset-request"}


def _b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


class Portal:
    def __init__(self, secret: str, name: str = "the portal", port: int | None = None):
        if len(secret) < 32:
            raise ValueError("the portal secret must be at least 32 characters")
        self.key = secret.encode()
        self.name = (name or "the portal")[:40]
        self.port = port
        self._used: dict[str, float] = {}       # nonce -> expiry: each ticket works once
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls) -> "Portal | None":
        s = os.environ.get("OPENPRISM_PORTAL_SECRET", "")
        if not s:
            return None
        port = os.environ.get("OPENPRISM_PORTAL_PORT", "")
        return cls(s, os.environ.get("OPENPRISM_PORTAL_NAME", "the portal"), int(port) if port.isdigit() else None)

    def public(self) -> dict:
        return {"name": self.name, "port": self.port}

    # the host's side (also used by tests)
    def make_ticket(self, user: str, ttl: int = 60) -> str:
        body = _b64e(json.dumps({"u": user, "exp": int(time.time()) + ttl, "nonce": os.urandom(12).hex()}).encode())
        return body + "." + _b64e(hmac.new(self.key, b"ticket|" + body.encode(), hashlib.sha256).digest())

    def sign_sync(self, raw: bytes) -> str:
        return hmac.new(self.key, b"sync|" + raw, hashlib.sha256).hexdigest()

    # OpenPrism's side
    def read_ticket(self, t: str) -> str | None:
        """The user id in a valid, unexpired, unused ticket; else None."""
        try:
            body, sig = str(t or "").split(".")
            want = hmac.new(self.key, b"ticket|" + body.encode(), hashlib.sha256).digest()
            if len(body) > 600 or not hmac.compare_digest(_b64d(sig), want):
                return None
            d = json.loads(_b64d(body))
            exp, nonce, user = int(d["exp"]), str(d["nonce"]), str(d["u"])
        except (ValueError, KeyError, TypeError):
            return None
        now = time.time()
        if not (now <= exp <= now + TICKET_MAX_AGE):
            return None
        with self._lock:
            for n in [n for n, e in self._used.items() if e < now]:
                del self._used[n]
            if nonce in self._used:
                return None
            self._used[nonce] = exp
        return user

    def read_sync(self, raw: bytes, sig: str) -> list | None:
        """The allowed user ids in a correctly signed, fresh sync body; else None."""
        if not hmac.compare_digest(self.sign_sync(raw), str(sig or "")):
            return None
        try:
            d = json.loads(raw)
            users, ts = d["users"], float(d["ts"])
        except (ValueError, KeyError, TypeError):
            return None
        if abs(time.time() - ts) > SYNC_SKEW or not isinstance(users, list):
            return None
        return [str(u) for u in users]
