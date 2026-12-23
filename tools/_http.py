"""Shared HTTP client for outbound tool calls."""

import httpx


def fetch_private(url: str, what: str, params: dict[str, str] | None = None) -> bytes:
    """GET a URL that carries a secret (feed token, API key).

    httpx puts the full URL in its error messages, which would reach the model,
    the chat and the log; errors raised here name only ``what``.
    """
    try:
        resp = HTTP.get(url, params=params, follow_redirects=True)
    except httpx.HTTPError as e:
        raise RuntimeError(f"{what}: request failed ({type(e).__name__})") from None
    if resp.status_code >= 400:
        raise RuntimeError(f"{what}: HTTP {resp.status_code}")
    return resp.content


HTTP = httpx.Client(
    headers={"User-Agent": "metalclaw/0.1 github.com/lepinkainen/metalclaw"},
    timeout=15.0,
)
