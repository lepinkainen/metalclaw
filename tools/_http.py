"""Shared HTTP client for outbound tool calls."""

import httpx

_MAX_BYTES = 20 * 1024 * 1024


def fetch_private(url: str, what: str, params: dict[str, str] | None = None) -> bytes:
    """GET a URL that carries a secret (feed token, API key).

    httpx puts the full URL in its error messages, which would reach the model,
    the chat and the log; errors raised here name only ``what``.
    """
    try:
        with HTTP.stream("GET", url, params=params, follow_redirects=True) as resp:
            if resp.status_code >= 400:
                raise RuntimeError(f"{what}: HTTP {resp.status_code}")
            body = bytearray()
            for chunk in resp.iter_bytes():
                body += chunk
                if len(body) > _MAX_BYTES:
                    raise RuntimeError(f"{what}: response is too large")
            return bytes(body)
    except httpx.HTTPError as e:
        raise RuntimeError(f"{what}: request failed ({type(e).__name__})") from None


HTTP = httpx.Client(
    headers={"User-Agent": "metalclaw/0.1 github.com/lepinkainen/metalclaw"},
    timeout=15.0,
)
