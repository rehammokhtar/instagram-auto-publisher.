"""Password login for the web app (one owner, one password).

Set APP_PASSWORD. Every page needs the login cookie except:
  /files/...  Instagram downloads post media from here (names are random and unguessable)
  /static/... CSS
  /login, /healthz
Without APP_PASSWORD the app stays open, which is only acceptable on your own computer.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from threading import Lock

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse

COOKIE = "session"
SESSION_DAYS = 30
OPEN_PREFIXES = ("/files/", "/static/", "/login", "/healthz")
MAX_FAILURES = 5          # wrong passwords in a row before slowing down
LOCK_SECONDS = 60


class Auth:
    def __init__(self, password: str, secret: str = ""):
        self.password = password
        # Changing the password logs everyone out, because the signing key depends on it.
        self.key = hashlib.sha256(f"{secret}|{password}".encode()).digest()
        self.failures = 0
        self.locked_until = 0.0
        self._lock = Lock()

    @property
    def enabled(self) -> bool:
        return bool(self.password)

    # ------------------------------------------------------------ cookie

    def make_cookie(self, now: float | None = None) -> str:
        expires = int((now or time.time()) + SESSION_DAYS * 86400)
        nonce = secrets.token_hex(8)
        payload = f"{expires}.{nonce}"
        return f"{payload}.{self._sign(payload)}"

    def valid_cookie(self, value: str | None, now: float | None = None) -> bool:
        if not value or value.count(".") != 2:
            return False
        expires, nonce, sig = value.split(".")
        if not hmac.compare_digest(sig, self._sign(f"{expires}.{nonce}")):
            return False
        return expires.isdigit() and int(expires) > (now or time.time())

    def _sign(self, payload: str) -> str:
        return hmac.new(self.key, payload.encode(), hashlib.sha256).hexdigest()

    # ------------------------------------------------------------ password

    def check_password(self, attempt: str) -> bool | None:
        """True/False, or None while locked out after too many wrong tries."""
        with self._lock:
            if time.time() < self.locked_until:
                return None
            ok = hmac.compare_digest(attempt.encode(), self.password.encode())
            if ok:
                self.failures = 0
            else:
                self.failures += 1
                if self.failures >= MAX_FAILURES:
                    self.failures = 0
                    self.locked_until = time.time() + LOCK_SECONDS
            return ok

    # ------------------------------------------------------------ middleware

    def is_open(self, path: str) -> bool:
        return not self.enabled or path.startswith(OPEN_PREFIXES)

    def allowed(self, request: Request) -> bool:
        return self.is_open(request.url.path) or self.valid_cookie(request.cookies.get(COOKIE))


LOGIN_PAGE = """<!doctype html><html lang="ar" dir="rtl"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>دخول</title>
<link rel="stylesheet" href="/static/style.css"></head><body>
<main class="login"><div class="card">
<h1>📸 الـ Agent بتاعك</h1>
{error}
<form method="post" action="/login">
<input type="hidden" name="next" value="{next}">
<label>كلمة السر</label><input type="password" name="password" autofocus required autocomplete="current-password">
<p><button>دخول</button></p></form></div></main></body></html>"""


def login_page(next_url: str = "/", error: str = "") -> HTMLResponse:
    from html import escape
    err = f'<div class="flash err">{escape(error)}</div>' if error else ""
    safe_next = next_url if next_url.startswith("/") and not next_url.startswith("//") else "/"
    return HTMLResponse(LOGIN_PAGE.format(error=err, next=escape(safe_next)),
                        status_code=401 if error else 200)


def redirect_to_login(request: Request) -> RedirectResponse:
    from urllib.parse import quote
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(f"/login?next={quote(target)}", status_code=303)
