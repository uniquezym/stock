from __future__ import annotations

import os
import sys
from typing import Any

import akshare.utils.request as ak_request
import requests


def get_runtime_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


class NoProxySession(requests.Session):
    """Force AkShare requests to bypass environment and system proxy settings."""

    def __init__(self) -> None:
        super().__init__()
        self.trust_env = False
        self.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/136.0.0.0 Safari/537.36"
                ),
                "Connection": "close",
            }
        )


_ORIGINAL_REQUEST = requests.sessions.Session.request


def _request_without_proxy(
    self: requests.Session,
    method: str,
    url: str,
    **kwargs: Any,
) -> requests.Response:
    self.trust_env = False
    self.proxies = {}
    headers = dict(kwargs.pop("headers", {}) or {})
    headers.setdefault(
        "User-Agent",
        (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/136.0.0.0 Safari/537.36"
        ),
    )
    headers.setdefault("Connection", "close")
    kwargs["headers"] = headers
    return _ORIGINAL_REQUEST(self, method, url, **kwargs)


def configure_akshare_network() -> None:
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        os.environ.pop(key, None)
    os.environ["NO_PROXY"] = "*"
    os.environ["no_proxy"] = "*"
    requests.sessions.Session.request = _request_without_proxy
    ak_request.requests.Session = NoProxySession
