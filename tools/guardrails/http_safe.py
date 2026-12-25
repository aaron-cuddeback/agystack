#!/usr/bin/env python3
"""Redirect-blocking urllib helpers so credentials never follow HTTP 3xx redirects."""

from __future__ import annotations

import urllib.error
import urllib.request
from typing import Any


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"refusing HTTP {code} redirect to {newurl}",
            headers,
            fp,
        )

    def _reject_redirect(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
    ) -> Any:
        location = headers.get("Location", "") if hasattr(headers, "get") else ""
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            f"refusing HTTP {code} redirect to {location}",
            headers,
            fp,
        )

    http_error_301 = _reject_redirect
    http_error_302 = _reject_redirect
    http_error_303 = _reject_redirect
    http_error_307 = _reject_redirect
    http_error_308 = _reject_redirect


def urlopen_no_redirect(req: urllib.request.Request | str, *, timeout: float = 30.0) -> Any:
    opener = urllib.request.build_opener(NoRedirectHandler())
    return opener.open(req, timeout=timeout)
