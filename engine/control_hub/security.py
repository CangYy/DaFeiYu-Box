"""Strict loopback security, forwarded-header rejection, and dual auth (Browser Cookie / Bearer Token)."""

from __future__ import annotations

import hmac
import secrets
from typing import Callable

from fastapi import HTTPException, Request, Response

PROXY_FORWARD_HEADERS = (
    "x-forwarded-for",
    "x-real-ip",
    "forwarded",
    "cf-connecting-ip",
    "x-forwarded-host",
    "x-forwarded-proto",
)

LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "testclient"}
SESSION_COOKIE_NAME = "dfy_hub_sid"


class HubSecurity:
    def __init__(self, get_debug_token: Callable[[], str]):
        self._get_debug_token = get_debug_token
        self._browser_session_secret = secrets.token_urlsafe(32)

    def assert_loopback_direct(self, request: Request) -> None:
        # Reject any reverse-proxy forwarding headers to prevent accidental WAN exposure
        for hdr in PROXY_FORWARD_HEADERS:
            if request.headers.get(hdr):
                raise HTTPException(
                    status_code=403,
                    detail=f"Proxy forwarding header '{hdr}' is rejected by loopback security policy.",
                )
        client_host = (request.client.host if request.client else "") or ""
        if client_host not in LOOPBACK_HOSTS:
            raise HTTPException(status_code=403, detail="Only direct 127.0.0.1 loopback access is allowed.")

    def issue_browser_cookie(self, request: Request, response: Response) -> None:
        self.assert_loopback_direct(request)
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=self._browser_session_secret,
            httponly=True,
            samesite="strict",
            path="/",
        )

    def verify_api_request(self, request: Request, require_csrf_on_cookie: bool = False) -> str:
        """Verify either Bearer debug token (CLI/AI Agent) or direct loopback HttpOnly browser cookie."""
        self.assert_loopback_direct(request)

        auth_hdr = request.headers.get("authorization", "").strip()
        if auth_hdr.lower().startswith("bearer "):
            presented = auth_hdr[7:].strip()
            expected = self._get_debug_token()
            if expected and hmac.compare_digest(presented, expected):
                return "bearer"
            raise HTTPException(status_code=401, detail="Invalid Bearer debug token.")

        cookie_val = request.cookies.get(SESSION_COOKIE_NAME, "")
        if cookie_val and hmac.compare_digest(cookie_val, self._browser_session_secret):
            if require_csrf_on_cookie:
                origin = request.headers.get("origin", "").strip()
                if origin and not (origin.startswith("http://127.0.0.1:") or origin.startswith("http://localhost:")):
                    raise HTTPException(status_code=403, detail="Cross-origin write blocked.")
                sfs = request.headers.get("sec-fetch-site", "").strip().lower()
                if sfs and sfs not in ("same-origin", "none"):
                    raise HTTPException(status_code=403, detail="Cross-site request blocked.")
            return "cookie"

        raise HTTPException(
            status_code=401,
            detail="Authentication required: open http://127.0.0.1:3091 in local browser or pass Authorization: Bearer <token>.",
        )
