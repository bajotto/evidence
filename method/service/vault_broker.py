"""Outbound requests for the vault broker.

The server sends the request with secret values filled in, so the caller receives only the response.
Store.vault_send checks each secret's host allowlist and audits the use before anything is sent here.
"""

from __future__ import annotations

import ipaddress
import re
import socket
import urllib.error
import urllib.parse
import urllib.request

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")
MAX_RESPONSE_BYTES = 64 * 1024
TIMEOUT_SECONDS = 20
MAX_SECRETS_PER_REQUEST = 10
PLACEHOLDER = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_]{0,127})\}\}")
# Exact DNS names only: no IP literals, wildcards, ports or paths.
HOST = re.compile(r"^(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")


def normalize_hosts(values) -> list[str]:
    hosts = sorted({str(v).strip().lower() for v in values if str(v).strip()})
    if len(hosts) > 20:
        raise ValueError("at most 20 allowed hosts per secret")
    if any(not HOST.match(h) for h in hosts):
        raise ValueError("allowed hosts must be exact DNS names such as api.example.com (no IP addresses, wildcards, ports or paths)")
    return hosts


def placeholders(*texts: str) -> set[str]:
    return {name for text in texts for name in PLACEHOLDER.findall(text or "")}


def fill(text: str, values: dict[str, str]) -> str:
    return PLACEHOLDER.sub(lambda m: values[m.group(1)], text)


def check_destination(host: str) -> None:
    """Refuse hosts that resolve to any address that is not public (loopback, private, link-local, ...)."""
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise ValueError("host does not resolve") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.version == 6 and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        if not ip.is_global:
            raise ValueError("host resolves to a non-public address")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ARG002
        return None  # a redirect could move a secret to another host: return it to the caller unfollowed


def send(method: str, url: str, headers: dict[str, str], body: str, secret_values: dict[str, str]) -> dict:
    """Send one HTTPS request. Secret values are masked in the response; the URL must already be filled in."""
    if method not in METHODS:
        raise ValueError(f"method must be one of {', '.join(METHODS)}")
    if len(headers) > 20 or sum(len(k) + len(v) for k, v in headers.items()) > 8_192:
        raise ValueError("too many or too large headers")
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("url must be an https:// URL")
    if parts.port not in (None, 443) or parts.username or parts.password:
        raise ValueError("url must not carry a port or credentials")
    host = parts.hostname.lower()
    check_destination(host)
    safe_headers = {k: v for k, v in headers.items() if k.lower() not in ("host", "content-length")}
    request = urllib.request.Request(url, data=body.encode() if body else None, method=method, headers=safe_headers)
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=TIMEOUT_SECONDS) as resp:
            status, ctype, raw = resp.status, resp.headers.get("Content-Type", ""), resp.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:  # 3xx without a followed redirect, and 4xx/5xx land here
        status, ctype, raw = exc.code, exc.headers.get("Content-Type", ""), exc.read(MAX_RESPONSE_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # Never echo the exception text: it can contain the URL, which may carry a secret.
        raise ValueError(f"request failed: {type(exc).__name__}") from None
    truncated = len(raw) > MAX_RESPONSE_BYTES
    text = raw[:MAX_RESPONSE_BYTES].decode("utf-8", "replace")
    for name, value in sorted(secret_values.items(), key=lambda item: -len(item[1])):
        if value:
            text = text.replace(value, f"[secret {name}]")
            ctype = ctype.replace(value, f"[secret {name}]")
    return {"status": status, "content_type": ctype, "body": text, "truncated": truncated}
