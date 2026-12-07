"""Web security helpers: reviewer login, login throttling, CSRF and response headers."""

from __future__ import annotations

import hmac
import secrets
import time
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable

from fastapi import HTTPException, Request, Response

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
        "form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
}
MAX_BODY_BYTES = 128 * 1024


class LoginRequiredError(Exception):
    """Raised by the `reviewer` dependency; turned into a redirect to /login."""


async def security_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Reject oversized or unsized bodies and add security headers to every response.

    A body must announce its length: chunked uploads (no Content-Length) are refused,
    so the size limit cannot be sidestepped.
    """
    length = request.headers.get("content-length")
    if length is None and request.method in ("POST", "PUT", "PATCH"):
        return Response("Content-Length required", status_code=411)
    if length is not None and (not length.isdigit() or int(length) > MAX_BODY_BYTES):
        return Response("request body too large", status_code=413)
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        if name == "Content-Security-Policy" and request.url.path in ("/docs", "/openapi.json"):
            continue  # Swagger UI loads its assets from a CDN; it renders no user data
        response.headers.setdefault(name, value)
    return response


class LoginThrottle:
    """At most `max_failures` failed logins per key (client address + username) per window."""

    def __init__(
        self, max_failures: int, window_seconds: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self.max_failures = max_failures
        self.window = window_seconds
        self.clock = clock
        self._failures: dict[str, deque[float]] = defaultdict(deque)

    def _recent(self, key: str) -> deque[float]:
        q = self._failures[key]
        cutoff = self.clock() - self.window
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def blocked(self, key: str) -> bool:
        """Return True if this client has used up its attempts."""
        return len(self._recent(key)) >= self.max_failures

    def fail(self, key: str) -> None:
        """Record one failed attempt."""
        self._recent(key).append(self.clock())

    def reset(self, key: str) -> None:
        """Forget failures after a successful login."""
        self._failures.pop(key, None)


def check_password(given: str, expected: str) -> bool:
    """Constant-time comparison; an empty configured password never matches."""
    return bool(expected) and hmac.compare_digest(given.encode(), expected.encode())


def csrf_token(request: Request) -> str:
    """Return the session's CSRF token, creating it if needed."""
    token = request.session.get("csrf")
    if not isinstance(token, str):
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


def require_csrf(request: Request, submitted: str) -> None:
    """Raise 403 unless the form's token matches the session's token."""
    expected = request.session.get("csrf")
    if not isinstance(expected, str) or not hmac.compare_digest(expected, submitted):
        raise HTTPException(status_code=403, detail="invalid CSRF token")


def reviewer(request: Request) -> str:
    """Dependency: the logged-in reviewer's name, or a redirect to the login page."""
    user = request.session.get("user")
    if not isinstance(user, str) or not user:
        raise LoginRequiredError
    return user
