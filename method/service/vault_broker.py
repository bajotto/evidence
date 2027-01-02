"""Outbound requests for the vault broker.

The server sends the request with secret values filled in, so the caller receives only the response.
Store.vault_send checks each secret's host allowlist and audits the use before anything is sent here.
"""

from __future__ import annotations

import base64
import html
import ipaddress
import json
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


def encodings(value: str) -> set[str]:
    """The forms a host commonly echoes a value in. Not exhaustive: a host can transform it in any way."""
    forms = {value, html.escape(value), html.escape(value, quote=False)}
    for ascii_only in (True, False):
        escaped = json.dumps(value, ensure_ascii=ascii_only)[1:-1]
        for text in (escaped, escaped.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")):
            forms |= {text, text.replace("/", "\\/")}
    for text in (urllib.parse.quote(value, safe=""), urllib.parse.quote(value), urllib.parse.quote_plus(value)):
        forms |= {text, re.sub("%[0-9A-F]{2}", lambda m: m.group().lower(), text)}
    for encode in (base64.b64encode, base64.urlsafe_b64encode):
        text = encode(value.encode()).decode()
        forms |= {text, text.rstrip("=")}
    return forms


def _cut_off(text: str, form: str) -> int:
    """Length of the longest beginning of `form` that `text` ends with."""
    at = text.find(form[:1], max(0, len(text) - len(form) + 1))
    while at != -1 and not form.startswith(text[at:]):
        at = text.find(form[:1], at + 1)
    return 0 if at == -1 else len(text) - at


def mask(text: str, secret_values: dict[str, str], truncated: bool = False) -> str:
    """Replace every known form of each secret; in a truncated text, also drop a form cut off at the end."""
    forms = sorted(((form, name) for name, value in secret_values.items() if value for form in encodings(value)),
                   key=lambda item: -len(item[0]))  # longest first, so a shorter form cannot split a longer one
    for form, name in forms:
        text = text.replace(form, f"[secret {name}]")
    if truncated:
        text = text.rstrip("\ufffd")  # a character cut in half would hide the partial value before it
        cut = max((_cut_off(text, form) for form, _ in forms), default=0)
        text = text[:len(text) - cut]
    return text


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
    return {"status": status, "content_type": mask(ctype, secret_values),
            "body": mask(text, secret_values, truncated), "truncated": truncated}
