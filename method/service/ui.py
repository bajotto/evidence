"""Web UI: "Secrets" for every user, plus admin pages (users, tokens, projects, members, categories, grants, vault).

Server-rendered with the stdlib only. Login is Google OpenID Connect (authorization code + PKCE). A Google account
may enter only if its verified email belongs to a user an admin created, or is listed in ADMIN_EMAILS. Vault values
are never in page HTML: they are fetched on click (CSRF-protected, audited per read) to reveal or copy.
"""
from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import hmac
import json
import pathlib
import secrets
import time
import urllib.parse
import urllib.request
from html import escape as e

from starlette.requests import Request
import jwt
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from method.service.markdown_view import render as render_markdown
from method.service.store import AccessDenied, ProjectNotFound, RevisionConflict, Store
from method.service.store import ENTRY_KINDS, MAX_ENTRY_BODY, MAX_NOW_CHARS

GOOGLE_DISCOVERY = "https://accounts.google.com/.well-known/openid-configuration"
GOOGLE_ISSUERS = ("https://accounts.google.com", "accounts.google.com")

SESSION_TTL = 8 * 3600
def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def sign(secret: str, payload: dict) -> str:
    body = _b64(json.dumps(payload, separators=(",", ":")).encode())
    return f"{body}.{_b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())}"


def unsign(secret: str, value: str | None) -> dict | None:
    try:
        body, mac = (value or "").split(".")
        good = _b64(hmac.new(secret.encode(), body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(mac, good):
            return None
        payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        return payload if payload.get("exp", 0) > time.time() else None
    except (ValueError, TypeError):
        return None


STATIC = pathlib.Path(__file__).with_name("static")
# Content hash of the static files: appended to asset URLs so a changed file is never served from an old CDN/browser cache.
ASSET_V = hashlib.sha256(b"".join(f.read_bytes() for f in sorted(STATIC.glob("*")) if f.is_file())).hexdigest()[:10]
STATIC_TYPES = {"pico.min.css": "text/css", "app.css": "text/css", "logo.png": "image/png", "icon.png": "image/png"}
_SESSION: contextvars.ContextVar = contextvars.ContextVar("evui_session", default=None)
_NAV: contextvars.ContextVar = contextvars.ContextVar("evui_nav", default="")
_FLASH: contextvars.ContextVar = contextvars.ContextVar("evui_flash", default="")
FLASH = {"created": "Secret created.", "saved": "Changes saved.", "shared": "Sharing updated.", "deleted": "Deleted.",
         "revoked": "Evidence secret revoked.", "user-created": "User created.", "user-updated": "User updated.",
         "user-deleted": "User deleted.", "category-created": "Category added.", "project-created": "Project created.",
         "member-added": "Member added.", "member-removed": "Member removed.",
         "protocol-saved": "Protocol saved as a new revision.",
         "entry-added": "Entry added.", "entry-saved": "Entry saved.", "entry-deleted": "Entry deleted.",
         "now-saved": "Your Now line is saved."}
BASE_JS = (
    "document.addEventListener('submit',e=>{const m=e.target.dataset&&e.target.dataset.confirm;if(m&&!confirm(m))e.preventDefault();});"
    "document.addEventListener('change',e=>{const t=e.target,id=t.dataset&&t.dataset.mask;"
    "if(id)document.getElementById(id).classList.toggle('masked',t.checked);});"
    "document.addEventListener('click',e=>{const b=e.target.closest('button[data-all]');if(!b)return;"
    "const c=[...b.form.querySelectorAll('input[type=checkbox]')],on=c.some(x=>!x.checked);"
    "c.forEach(x=>x.checked=on);b.textContent=on?'Clear all':'Select all';});"
    "document.addEventListener('click',async e=>{const b=e.target.closest('button[data-copy]');if(!b)return;"
    "await navigator.clipboard.writeText(document.getElementById(b.dataset.copy).textContent);"
    "const t=b.textContent;b.textContent='Copied';setTimeout(()=>b.textContent=t,1500);});"
    "document.querySelectorAll('textarea[data-autoload]').forEach(async t=>{t.disabled=true;try{"
    "const r=await fetch('/ui/vault/value',{method:'POST',credentials:'same-origin',headers:{'Content-Type':'application/x-www-form-urlencoded'},"
    "body:new URLSearchParams({csrf:document.body.dataset.csrf,name:t.dataset.autoload})});"
    "if(r.ok){t.value=(await r.json()).value;t.defaultValue=t.value;}}finally{t.disabled=false;}});")
NAV_FOR = (("/ui/vault", "secrets"), ("/ui/secret", "secrets"), ("/ui/token", "token"), ("/ui/users", "users"),
           ("/ui/tokens", "users"), ("/ui/project", "projects"), ("/ui/protocol", "projects"), ("/ui/team", "projects"), ("/ui/categories", "categories"))
GOOGLE_G = (
    "<svg width='20' height='20' viewBox='0 0 48 48' aria-hidden='true'>"
    "<path fill='#EA4335' d='M24 9.5c3.5 0 6.6 1.2 9.1 3.6l6.8-6.8C35.8 2.4 30.3 0 24 0 14.6 0 6.5 5.4 2.6 13.2l7.9 6.1C12.4 13.6 17.7 9.5 24 9.5z'/>"
    "<path fill='#4285F4' d='M46.5 24.5c0-1.6-.1-3.1-.4-4.5H24v9h12.7c-.6 3-2.3 5.5-4.8 7.2l7.6 5.9c4.4-4.1 7-10.1 7-17.6z'/>"
    "<path fill='#FBBC05' d='M10.5 28.7c-.5-1.4-.8-3-.8-4.7s.3-3.2.8-4.7l-7.9-6.1C.9 16.3 0 20 0 24s.9 7.7 2.6 10.8l7.9-6.1z'/>"
    "<path fill='#34A853' d='M24 48c6.5 0 11.9-2.1 15.9-5.8l-7.6-5.9c-2.1 1.4-4.9 2.3-8.3 2.3-6.3 0-11.6-4.1-13.5-9.8l-7.9 6.1C6.5 42.6 14.6 48 24 48z'/>"
    "</svg>")


def mail(address: str | None) -> str:
    """Escaped email wrapped so Cloudflare's email obfuscation leaves it readable."""
    return f"<!--email_off-->{e(address or '')}<!--/email_off-->"


def page(title: str, body: str, csrf: str = "", status: int = 200, admin: bool = False, script: str = "",
         bare: bool = False) -> HTMLResponse:
    sess = _SESSION.get()
    if csrf and not bare:
        active = _NAV.get()

        def link(key: str, href: str, label: str) -> str:
            return f"<li><a href='{href}'{' aria-current=page' if key == active else ''}>{label}</a></li>"

        links = (link("secrets", "/ui/vault", "Secrets") + link("projects", "/ui/projects", "Projects")
                 + link("token", "/ui/token", "Evidence secret")
                 + (link("users", "/ui/users", "Users") + link("categories", "/ui/categories", "Categories") if admin else ""))
        who = (f"<li class='who'>{mail(sess.get('email')) if sess else ''} "
               f"<mark>{'admin' if admin else 'member'}</mark></li>")
        logout = (f"<li><form class='inline' method='post' action='/ui/logout'>"
                  f"<input type='hidden' name='csrf' value='{e(csrf)}'><button class='outline secondary'>Log out</button></form></li>")
        top = (f"<header class='app'><nav class='container'><ul><li><a href='/ui/vault'>"
               f"<img src='/ui/static/logo.png?v={ASSET_V}' alt='Evidence' height='40'></a></li></ul>"
               f"<ul class='links'>{links}</ul><ul class='account'>{who}{logout}</ul></nav></header>")
        flash = _FLASH.get()
        notice = f"<p class='flash' role='status'>{e(flash)}</p>" if flash else ""
        content = f"<a class='skip' href='#main'>Skip to content</a>{top}<main id='main' class='container'>{notice}{body}</main>"
    else:
        content = body
    nonce = secrets.token_urlsafe(16)
    tag = f"<script nonce='{nonce}'>{BASE_JS}{script}</script>"
    html = (f"<!doctype html><html lang='en' data-theme='dark'><meta charset=utf-8>"
            f"<meta name=viewport content='width=device-width,initial-scale=1'><title>{e(title)} - Evidence</title>"
            f"<link rel='icon' type='image/png' href='/ui/static/icon.png?v={ASSET_V}'>"
            f"<link rel='stylesheet' href='/ui/static/pico.min.css?v={ASSET_V}'><link rel='stylesheet' href='/ui/static/app.css?v={ASSET_V}'>"
            f"<body data-csrf='{e(csrf)}'>{content}{tag}")
    return HTMLResponse(html, status_code=status, headers={
        "Cache-Control": "no-store", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": ("default-src 'none'; style-src 'self'; img-src 'self'; "
                                    f"script-src 'nonce-{nonce}'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")})


def agent_prompt(origin: str) -> str:
    """The prompt a person pastes into an AI agent to register the current repository with this service."""
    return (
        f"Connect this repository to my Evidence service at {origin}.\n\n"
        "My personal Evidence secret is already exported as EVIDENCE_TOKEN in this shell. "
        "Never print it, echo it, log it or write it to any file.\n\n"
        f"1. Download the installer: curl -fsSL {origin}/install.py -o /tmp/evidence_install.py\n"
        f"2. Run: python3 /tmp/evidence_install.py join --target . --agent claude --service-url {origin}/mcp\n"
        "   (use --agent codex, cursor, devin or trae if that is the agent I am running)\n"
        "   - This registers the repository: its git origin is the project key. If the project is new, an existing "
        "EVIDENCE_PROTOCOL.md in this folder is imported as the first protocol revision. If the project already exists, "
        "I am just added to it as an editor.\n"
        "   - If it refuses because of old standalone Evidence guidance (for example CLAUDE.md or a rules file that points "
        "at a local EVIDENCE_PROTOCOL.md), show me those files and wait for my OK before changing anything.\n"
        "3. Show me what changed (git status and the new files). Do not commit anything yet: .mcp.json contains the service URL.\n"
        "4. Tell me whether I must restart this session so the \"evidence\" MCP server loads, then verify it by calling "
        "protocol_header for this project and show me the first lines.\n"
    )


def verify_google_id_token(token: str, jwks, client_id: str, nonce: str) -> dict:
    """Validated claims of a Google ID token; raises jwt.PyJWTError or ValueError. Needs a verified email."""
    claims = jwt.decode(token, jwks.get_signing_key_from_jwt(token).key, algorithms=["RS256"], audience=client_id,
                        options={"require": ["exp", "iat", "sub", "iss", "aud", "email"]}, leeway=30)
    if claims["iss"] not in GOOGLE_ISSUERS:
        raise ValueError("unexpected issuer")
    if claims.get("nonce") != nonce:
        raise ValueError("nonce mismatch")
    if claims.get("email_verified") is not True:
        raise ValueError("email is not verified")
    return claims


def register_ui(app, store: Store, public_url: str, google_client_id: str, google_client_secret: str,
                session_secret: str, protocol_file, admin_emails: frozenset[str] = frozenset()) -> None:
    secure = public_url.startswith("https://")
    origin = public_url.rstrip("/").removesuffix("/mcp")
    discovery: dict = {}
    jwks = {}

    def endpoints() -> dict:
        if not discovery:
            with urllib.request.urlopen(GOOGLE_DISCOVERY, timeout=10) as r:
                discovery.update(json.load(r))
            jwks["client"] = jwt.PyJWKClient(discovery["jwks_uri"], cache_jwk_set=True, lifespan=3600)
        return discovery

    def set_cookie(resp, name: str, payload: dict, ttl: int):
        resp.set_cookie(name, sign(session_secret, {**payload, "exp": time.time() + ttl}), max_age=ttl,
                        httponly=True, secure=secure, samesite="lax", path="/ui")

    def session_of(request: Request) -> dict | None:
        return unsign(session_secret, request.cookies.get("evui"))

    async def guarded(request: Request, handler, post: bool = False, admin: bool = True):
        """Session (+ admin) + CSRF gate; maps store errors to HTML error pages."""
        sess = session_of(request)
        if sess is None or (admin and not sess.get("admin")):
            return RedirectResponse("/ui/login" if sess is None else "/ui/vault", status_code=303)
        _SESSION.set(sess)  # lets page() show the signed-in email; to_thread copies the context
        _NAV.set(next((k for prefix, k in NAV_FOR if request.url.path.startswith(prefix)), ""))
        _FLASH.set(FLASH.get(request.query_params.get("msg", ""), ""))
        form = await request.form() if post else {}
        if post and not hmac.compare_digest(str(form.get("csrf", "")), sess["csrf"]):
            return page("Error", "<p class='err'>Invalid CSRF token.</p>", sess["csrf"], 403, sess["admin"])
        try:
            return await asyncio.to_thread(handler, sess, form)
        except AccessDenied as exc:
            return page("Denied", f"<p class='err'>{e(str(exc))}</p>", sess["csrf"], 403, sess["admin"])
        except ProjectNotFound as exc:
            return page("Not found", f"<p class='err'>{e(str(exc))}</p>", sess["csrf"], 404, sess["admin"])
        except (ValueError, RevisionConflict) as exc:
            return page("Error", f"<p class='err'>{e(str(exc))}</p>", sess["csrf"], 400, sess["admin"])

    def form_html(action: str, csrf: str, fields: dict, button: str, inline: bool = True, extra: str = "",
                  confirm: str = "", cls: str = "") -> str:
        hidden = "".join(f"<input type='hidden' name='{e(k)}' value='{e(str(v))}'>" for k, v in fields.items())
        ask = f" data-confirm='{e(confirm)}'" if confirm else ""
        btn = f"<button class='{cls}'>{e(button)}</button>" if cls else f"<button>{e(button)}</button>"
        if inline:
            return (f"<form method='post' action='{e(action)}' class='inline'{ask}>"
                    f"<input type='hidden' name='csrf' value='{e(csrf)}'>{hidden}{extra}{btn}</form>")
        return (f"<form method='post' action='{e(action)}'{ask}><input type='hidden' name='csrf' value='{e(csrf)}'>{hidden}"
                f"<fieldset role='group'>{extra}{btn}</fieldset></form>")

    def back(path: str, msg: str = ""):
        if msg:
            path += ("&" if "?" in path else "?") + "msg=" + msg
        return RedirectResponse(path, status_code=303)

    # ---- login -------------------------------------------------------------

    @app.custom_route("/", methods=["GET"], include_in_schema=False)
    @app.custom_route("/ui", methods=["GET"], include_in_schema=False)
    async def ui_root(_request):
        return back("/ui/vault")

    @app.custom_route("/ui/static/{name}", methods=["GET"], include_in_schema=False)
    async def static(request: Request):
        name = request.path_params["name"]
        if name not in STATIC_TYPES:
            return HTMLResponse("Not found", status_code=404)
        return FileResponse(STATIC / name, media_type=STATIC_TYPES[name], headers={"Cache-Control": "public, max-age=86400"})

    @app.custom_route("/ui/login", methods=["GET"], include_in_schema=False)
    async def login_page(request: Request):
        if session_of(request) is not None:
            return back("/ui/vault")
        problem = {"denied": "This Google account is not authorised. Ask an administrator to add your email.",
                   "state": "The sign-in expired or was interrupted. Please try again."}.get(request.query_params.get("e", ""))
        note = f"<p class='err' role='alert'>{e(problem)}</p>" if problem else ""
        body = ("<main id='main' class='login'><article><h1 class='sr-only'>Sign in to Evidence</h1>"
                f"<img src='/ui/static/logo.png?v={ASSET_V}' alt='Evidence' width='260'>"
                f"<p class='tagline'>Shared protocols and secrets for your AI agents.</p>"
                f"<a role='button' class='google' href='/ui/login/google'>{GOOGLE_G}<span>Sign in with Google</span></a>"
                f"{note}</article></main>")
        return page("Sign in", body, bare=True)

    @app.custom_route("/ui/login/google", methods=["GET"], include_in_schema=False)
    async def login(_request):
        cfg = await asyncio.to_thread(endpoints)
        state, nonce, verifier_code = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
        query = urllib.parse.urlencode({
            "client_id": google_client_id, "response_type": "code", "redirect_uri": f"{origin}/ui/callback",
            "scope": "openid email profile", "state": state, "nonce": nonce, "prompt": "select_account",
            "code_challenge": _b64(hashlib.sha256(verifier_code.encode()).digest()), "code_challenge_method": "S256"})
        resp = back(f"{cfg['authorization_endpoint']}?{query}")
        set_cookie(resp, "evui_login", {"state": state, "nonce": nonce, "v": verifier_code}, 600)
        return resp

    @app.custom_route("/ui/callback", methods=["GET"], include_in_schema=False)
    async def callback(request: Request):
        pending = unsign(session_secret, request.cookies.get("evui_login"))
        code, state = request.query_params.get("code"), request.query_params.get("state", "")
        if not pending or not code or not hmac.compare_digest(state, pending["state"]):
            return back("/ui/login?e=state")
        cfg = await asyncio.to_thread(endpoints)
        data = urllib.parse.urlencode({
            "grant_type": "authorization_code", "code": code, "client_id": google_client_id,
            "client_secret": google_client_secret, "redirect_uri": f"{origin}/ui/callback",
            "code_verifier": pending["v"]}).encode()

        def authenticate():
            with urllib.request.urlopen(urllib.request.Request(cfg["token_endpoint"], data=data), timeout=10) as r:
                raw = json.load(r)["id_token"]
            claims = verify_google_id_token(raw, jwks["client"], google_client_id, pending["nonce"])
            email = claims["email"].lower()
            is_admin = email in admin_emails
            subject = store.login_user(email, claims.get("name") or "", is_admin)
            return None if subject is None else (subject, email, is_admin)

        try:
            who = await asyncio.to_thread(authenticate)
        except Exception:  # noqa: BLE001 - any exchange/verification failure is a failed login; details stay off the page
            who = None
        if who is None:
            return back("/ui/login?e=denied")
        resp = back("/ui/vault")
        set_cookie(resp, "evui", {"sub": who[0], "email": who[1], "admin": who[2], "csrf": secrets.token_urlsafe(24)}, SESSION_TTL)
        resp.delete_cookie("evui_login", path="/ui")
        return resp

    # ---- secrets (every logged-in user) ------------------------------------

    SECRETS_JS = (
        "const csrf=document.body.dataset.csrf;"
        "document.addEventListener('click',async ev=>{const b=ev.target.closest('button[data-act]');if(!b)return;"
        "const card=b.closest('.secret'),out=card.querySelector('pre.val'),act=b.dataset.act;"
        "if(act==='reveal'&&!out.hidden){out.hidden=true;out.textContent='';b.textContent='Reveal';b.setAttribute('aria-expanded','false');return;}"
        "b.setAttribute('aria-busy','true');let r;try{r=await fetch('/ui/vault/value',{method:'POST',credentials:'same-origin',"
        "headers:{'Content-Type':'application/x-www-form-urlencoded'},"
        "body:new URLSearchParams({csrf,name:card.dataset.name})});}finally{b.removeAttribute('aria-busy');}"
        "if(!r.ok){alert('You are not allowed to read this secret.');return;}const v=(await r.json()).value;"
        "if(act==='copy'){await navigator.clipboard.writeText(v);const t=b.textContent;b.textContent='Copied';"
        "setTimeout(()=>b.textContent=t,1500);}"
        "else{out.textContent=v;out.hidden=false;b.textContent='Hide';b.setAttribute('aria-expanded','true');"
        "setTimeout(()=>{out.hidden=true;out.textContent='';b.textContent='Reveal';b.setAttribute('aria-expanded','false');},30000);}});"
        "const q=document.getElementById('q'),cat=document.getElementById('cat'),proj=document.getElementById('proj'),cards=[...document.querySelectorAll('.secret')],"
        "count=document.getElementById('count');"
        "function filter(){const t=(q.value||'').toLowerCase(),c=cat.value,p=proj.value;let n=0;cards.forEach(a=>{"
        "const ok=(!t||a.dataset.search.includes(t))&&(!c||a.dataset.cat===c)&&(!p||a.dataset.projects.split(' ').includes(p));a.hidden=!ok;if(ok)n++;});"
        "count.textContent=n+' of '+cards.length+' secret'+(cards.length===1?'':'s');}"
        "if(q){q.addEventListener('input',filter);cat.addEventListener('change',filter);proj.addEventListener('change',filter);}")

    # Generic row filter for the table listings (users, projects, categories): a text box plus optional
    # exact-match selects. Each select carries data-f naming the row dataset key it filters on.
    FILTER_JS = (
        "const q=document.getElementById('q'),items=[...document.querySelectorAll('[data-search]')],"
        "count=document.getElementById('count'),sels=[...document.querySelectorAll('.toolbar select')];"
        "function apply(){const t=(q.value||'').toLowerCase();let n=0;items.forEach(a=>{"
        "const ok=(!t||a.dataset.search.includes(t))&&sels.every(s=>!s.value||a.dataset[s.dataset.f]===s.value);"
        "a.hidden=!ok;if(ok)n++;});"
        "count.textContent=n+' of '+items.length+' '+(items.length===1?count.dataset.one:count.dataset.many);}"
        "q.addEventListener('input',apply);sels.forEach(x=>x.addEventListener('change',apply));")

    def head(title: str, actions: str = "", sub: str = "") -> str:
        return (f"<div class='page-head'><div><h1>{e(title)}</h1>{f'<p class=muted>{sub}</p>' if sub else ''}</div>"
                f"<div class='page-actions'>{actions}</div></div>")

    def pick(key: str, label: str, options) -> str:
        return (f"<select data-f='{e(key)}' aria-label='{e(label)}'><option value=''>{e(label)}</option>"
                + "".join(f"<option>{e(o)}</option>" for o in options) + "</select>")

    def filter_bar(single: str, plural: str, total: int, placeholder: str, selects: str = "") -> str:
        return (f"<div class='toolbar'><input id='q' type='search' placeholder='{e(placeholder)}' "
                f"aria-label='Search'>{selects}</div>"
                f"<p id='count' class='muted' data-one='{e(single)}' data-many='{e(plural)}'>"
                f"{total} of {total} {e(single if total == 1 else plural)}</p>")

    def category_options(selected: str = "") -> str:
        return "".join(
            f"<option value='{e(c['name'])}'{' selected' if c['name'] == selected else ''}>"
            f"{e(c['name'])}{' - ' + e(c['description']) if c['description'] else ''}</option>" for c in store.list_categories())

    def clean_value(raw: str) -> str:
        """Browsers submit textarea newlines as CRLF. Keep multi-line text as typed (with LF); trim single-line values."""
        text = raw.replace("\r\n", "\n").replace("\r", "\n")
        return text.strip() if "\n" not in text.strip() else text.rstrip("\n") + "\n"

    def use_fields(use_only: bool, hosts: list[str]) -> str:
        return (f"<div class='grid'><label class='check'><input type='checkbox' name='use_only' value='on'"
                f"{' checked' if use_only else ''}> Use only</label>"
                f"<label>Allowed hosts <small>(comma separated; agents may send this secret only to these)</small>"
                f"<input name='allowed_hosts' value='{e(', '.join(hosts))}' placeholder='api.example.com'></label></div>"
                "<p class='muted'>Use only means nobody can reveal, copy or load the value: it is never returned to a person or an agent, "
                "only filled into a request the server sends to an allowed host.</p>")

    def split_hosts(raw: str) -> list[str]:
        return [h.strip() for h in (raw or "").split(",") if h.strip()]

    LEVEL_OPTIONS = (("default", "Default (project categories)"), ("reveal", "Reveal"), ("use", "Use only (vault_send)"), ("none", "Blocked"))

    def levels_table(people: list[dict], levels: dict) -> str:
        rows = "".join(
            f"<tr><td>{mail(u['email'])}<br><small class='muted'>{e(u.get('display_name') or '')}</small></td><td>"
            f"<input type='hidden' name='subject' value='{e(u['subject'])}'>"
            f"<select name='level' aria-label='Access for {e(u['email'])}'>"
            + "".join(f"<option value='{v}'{' selected' if levels.get(u['subject'], 'default') == v else ''}>{e(t)}</option>"
                      for v, t in LEVEL_OPTIONS)
            + "</select></td></tr>" for u in people)
        return (f"<table class='striped'><tr><th>Person</th><th>Access</th></tr>{rows}</table>" if rows
                else "<p class='muted'>No other users yet.</p>")

    def project_pickers(projects: list[dict], picked_projects=()) -> str:
        proj = "".join(
            f"<label><input type='checkbox' name='project' value='{e(p['slug'])}'{' checked' if p['slug'] in picked_projects else ''}> "
            f"<span>{e(p['name'])} <small class='muted'>{e(p['slug'])}</small></span></label>" for p in projects
        ) or "<p class='muted'>You do not own or edit a project yet.</p>"
        return f"<fieldset class='pickers'><legend>Share with projects</legend><div class='checks'>{proj}</div></fieldset>"

    def share_pickers(projects: list[dict], people: list[dict], picked_projects=(), picked_users=()) -> str:
        proj = "".join(
            f"<label><input type='checkbox' name='project' value='{e(p['slug'])}'{' checked' if p['slug'] in picked_projects else ''}> "
            f"<span>{e(p['name'])} <small class='muted'>{e(p['slug'])}</small></span></label>" for p in projects
        ) or "<p class='muted'>You do not own or edit a project yet.</p>"
        def person(u):
            name = f" <small class='muted'>{e(u['display_name'])}</small>" if u.get("display_name") else ""
            checked = " checked" if u["subject"] in picked_users else ""
            return f"<label><input type='checkbox' name='user' value='{e(u['subject'])}'{checked}> <span>{mail(u['email'])}{name}</span></label>"

        ppl = "".join(person(u) for u in people) or "<p class='muted'>No other users yet.</p>"
        return (f"<fieldset class='pickers'><legend>Share with projects</legend><div class='checks'>{proj}</div></fieldset>"
                f"<fieldset class='pickers'><legend>Share with people</legend><div class='checks'>{ppl}</div></fieldset>")

    def secrets_page(sess, _f):
        items = store.vault_list(sess["sub"], False)
        cards = ""
        for it in items:
            pills = "".join(f"<span class='badge proj'>{e(s)}</span>" for s in it["projects"])
            if it["users"]:
                pills += f"<span class='badge'>{it['users']} {'person' if it['users'] == 1 else 'people'}</span>"
            shared = pills or "<span class='badge'>private</span>"
            manage = (f"<a role='button' class='outline secondary compact' href='/ui/secret?name={e(urllib.parse.quote(it['name']))}'>Manage</a>"
                      if it["mine"] or sess["admin"] else "")
            desc = f"<p class='desc'>{e(it['description'])}</p>" if it["description"] else ""
            reveal_buttons = "<button data-act='reveal' aria-expanded='false'>Reveal</button><button data-act='copy' class='outline'>Copy</button>"
            use_badge = "<span class='badge'>use only: agents send it through vault_send, nobody can reveal it</span>"
            search = " ".join([it["name"], it["description"] or "", it["category"], str(it["owner"])]).lower()
            cards += (
                f"<article class='secret' data-name='{e(it['name'])}' data-cat='{e(it['category'])}' data-search='{e(search)}' data-projects='{e(" ".join(it["projects"]))}'>"
                f"<header><div class='title'><strong class='sname'>{e(it['name'])}</strong>"
                f"<span class='badge cat'>{e(it['category'])}</span></div>"
                f"<div class='actions'>{use_badge if it['use_only'] else reveal_buttons}{manage}</div></header>"
                f"{desc}"
                f"<p class='meta'><small class='muted'>{'Owned by you' if it['mine'] else 'From ' + mail(it['owner'])} &middot; "
                f"Shared with:</small> {shared} <small class='muted'>&middot; updated {e(it['updated_at'][:10])}</small></p>"
                f"<pre class='val' aria-live='polite' hidden></pre></article>")
        cats = sorted({it["category"] for it in items})
        toolbar = (f"<div class='toolbar'><input id='q' type='search' placeholder='Search by name, description or category' aria-label='Search secrets'>"
                   f"<select id='cat' aria-label='Category'><option value=''>All categories</option>"
                   + "".join(f"<option>{e(c)}</option>" for c in cats) + "</select>"
                   "<select id='proj' aria-label='Project'><option value=''>All projects</option>"
                   + "".join(f"<option>{e(x)}</option>" for x in sorted({p for it in items for p in it["projects"]})) + "</select></div>"
                   f"<p id='count' class='muted'>{len(items)} of {len(items)} secret{'' if len(items) == 1 else 's'}</p>") if items else ""
        empty = ("<article class='empty'><h3>No secrets yet</h3><p class='muted'>Store passwords, API keys, certificates or whole .env "
                 "files, then share them with projects and people. Nothing is shown until someone asks to reveal or copy it.</p>"
                 "<a role='button' href='/ui/secret/new'>Add your first secret</a></article>")
        body = (head("Secrets", "<a role='button' href='/ui/secret/new'>+ New secret</a>",
                     "Everything you own or that was shared with you. Values load only when you click, and every read is logged.")
                + toolbar + (cards or empty))
        return page("Secrets", body, sess["csrf"], admin=sess["admin"], script=SECRETS_JS if items else "")

    @app.custom_route("/ui/vault", methods=["GET"], include_in_schema=False)
    async def vault_page(request):
        return await guarded(request, secrets_page, admin=False)

    def secret_value(sess, f):
        value = store.vault_get(f.get("name", ""), sess["sub"])  # audited as vault.read
        return JSONResponse({"value": value}, headers={"Cache-Control": "no-store"})

    @app.custom_route("/ui/vault/value", methods=["POST"], include_in_schema=False)
    async def vault_value(request):
        return await guarded(request, secret_value, True, admin=False)

    def new_secret_page(preselect: str):
        def render(sess, _f):
            projects = store.list_manageable_projects(sess["sub"], sess["admin"])
            people = store.list_people(sess["sub"])
            form = (
                f"<form method='post' action='/ui/vault/save' class='secret-form'>"
                f"<input type='hidden' name='csrf' value='{e(sess['csrf'])}'>"
                f"<div class='grid'><label>Name<input name='name' required maxlength='128' pattern='[A-Za-z_][A-Za-z0-9_]*' "
                f"placeholder='CLOUDFLARE_API_TOKEN' autocomplete='off' spellcheck='false'>"
                f"<small>Letters, digits and underscores. This is also the environment variable name when you use <code>run</code>.</small></label>"
                f"<label>Category<select name='category'>{category_options()}</select>"
                f"<small>Each person sees a secret only if it is shared with them, or with their project and their category is granted there.</small></label></div>"
                f"<label>Description <small>(optional, not secret)</small><input name='description' maxlength='500' "
                f"placeholder='What it is for and where it is used'></label>"
                f"<label>Value<textarea id='secret-value' name='value' class='mono masked' rows='10' required spellcheck='false' "
                f"autocomplete='off' autocapitalize='off' placeholder='Paste the secret. Several lines are fine: SSH keys, certificates, JSON, .env blocks.'></textarea>"
                f"<small>Line breaks are kept exactly as typed. It is encrypted before it is stored.</small></label>"
                f"<label class='check'><input type='checkbox' data-mask='secret-value' checked> Hide characters</label>"
                f"{use_fields(False, [])}"
                f"{share_pickers(projects, people, picked_projects=(preselect,) if preselect else ())}"
                f"<div class='form-actions'><button>Create secret</button><a role='button' class='outline secondary' href='/ui/vault'>Cancel</a></div></form>")
            body = (f"<p><a href='/ui/vault'>&larr; Secrets</a></p>"
                    + head("New secret", sub="Share it with projects and people now, or later from its Manage page.")
                    + f"<article>{form}</article>")
            return page("New secret", body, sess["csrf"], admin=sess["admin"])
        return render

    @app.custom_route("/ui/secret/new", methods=["GET"], include_in_schema=False)
    async def secret_new_get(request):
        return await guarded(request, new_secret_page(request.query_params.get("project", "")), admin=False)

    def secret_create(sess, f):
        name = f["name"].strip()
        if store.secret_exists(name):
            raise ValueError(f"A secret named {name} already exists. Open it from the list and use Manage to change it.")
        store.vault_put(name, f["category"], clean_value(f["value"]), sess["sub"], sess["admin"], None, f.get("description", ""),
                        use_only=f.get("use_only") == "on", allowed_hosts=split_hosts(f.get("allowed_hosts", "")))
        projects, users = f.getlist("project"), f.getlist("user")
        if projects or users:
            store.set_secret_shares(name, projects, users, sess["sub"], sess["admin"])
        return back("/ui/vault", "created")

    @app.custom_route("/ui/vault/save", methods=["POST"], include_in_schema=False)
    async def vault_save(request):
        return await guarded(request, secret_create, True, admin=False)

    def secret_page(name: str):
        def render(sess, _f):
            shares = store.secret_shares(name, sess["sub"], sess["admin"])
            csrf = sess["csrf"]
            current = next((x for x in store.vault_list(sess["sub"], sess["admin"], include_unreadable=True) if x["name"] == name), None)
            if current and current["use_only"]:
                value_field = ("<p class='muted'>Use-only secret: its value cannot be shown. Enter a new value only to replace it.</p>"
                               "<label>New value <textarea id='new-value' name='value' class='mono masked' rows='6' spellcheck='false' "
                               "autocomplete='off' autocapitalize='off'></textarea></label>")
            else:
                value_field = (f"<label>Value <small>(loaded from the vault; every load is logged)</small>"
                               f"<textarea id='new-value' name='value' class='mono masked' rows='6' spellcheck='false' autocomplete='off' "
                               f"autocapitalize='off' data-autoload='{e(name)}'></textarea></label>")
            details = (
                f"<form method='post' action='/ui/secret/update'><input type='hidden' name='csrf' value='{e(csrf)}'>"
                f"<input type='hidden' name='name' value='{e(name)}'>"
                f"<div class='grid'><label>Category<select name='category'>{category_options(shares['category'])}</select></label>"
                f"<label>Description<input name='description' maxlength='500' value='{e(shares['description'])}'></label></div>"
                + use_fields(bool(current and current["use_only"]), current["allowed_hosts"] if current else [])
                + value_field
                + f"<label class='check'><input type='checkbox' data-mask='new-value' checked> Hide characters</label>"
                f"<button>Save changes</button></form>")
            sharing = (f"<form method='post' action='/ui/secret/share'><input type='hidden' name='csrf' value='{e(csrf)}'>"
                       f"<input type='hidden' name='name' value='{e(name)}'>"
                       + project_pickers(shares["manageable_projects"], shares["projects"])
                       + "<button>Save project sharing</button></form>"
                       + "<h4>Access per person</h4><p class='muted'>Reveal shows the value. Use lets their agents send it with <code>vault_send</code> "
                         "but never shows it. Blocked stops them even when a category grants it. Default follows the project categories.</p>"
                       + f"<form method='post' action='/ui/secret/levels'><input type='hidden' name='csrf' value='{e(csrf)}'>"
                       f"<input type='hidden' name='name' value='{e(name)}'>"
                       + levels_table(shares["people"], shares["levels"]) + "<button>Save access</button></form>")
            delete = (f"<p class='muted'>Deleting removes the secret for everyone it is shared with. This cannot be undone.</p>"
                      + form_html("/ui/secret/delete", csrf, {"name": name}, "Delete this secret",
                                  confirm=f"Delete {name} for everyone? This cannot be undone.", cls="danger"))
            owner = mail(current["owner"]) if current else ""
            body = (f"<p><a href='/ui/vault'>&larr; Secrets</a></p>"
                    + head(name, sub=f"Owned by {owner}. Revision {current['revision'] if current else 1}. "
                           f"Project members read it only with the <strong>{e(shares['category'])}</strong> category on a project it is shared with. "
                           f"Set a person's access below to override that.")
                    + f"<article><header>Details</header>{details}</article>"
                    + f"<article><header>Sharing</header>{sharing}</article>"
                    + f"<article class='danger-zone'><header>Delete</header>{delete}</article>")
            return page(name, body, csrf, admin=sess["admin"])
        return render

    @app.custom_route("/ui/secret", methods=["GET"], include_in_schema=False)
    async def secret_get(request):
        return await guarded(request, secret_page(request.query_params.get("name", "")), admin=False)

    def secret_update(sess, f):
        raw = f.get("value", "")
        value = clean_value(raw) if raw.strip() else None
        if value is not None:
            try:
                unchanged = value == store.vault_get(f["name"], sess["sub"]).replace("\r\n", "\n")
            except AccessDenied:  # use-only secrets cannot be read back, so any value entered is a replacement
                unchanged = False
            if unchanged:
                value = None  # editor was prefilled and left alone: keep the revision
        store.vault_update(f["name"], sess["sub"], sess["admin"], category=f["category"],
                           description=f.get("description", ""), value=value,
                           use_only=f.get("use_only") == "on", allowed_hosts=split_hosts(f.get("allowed_hosts", "")))
        return back(f"/ui/secret?name={urllib.parse.quote(f['name'])}", "saved")

    @app.custom_route("/ui/secret/update", methods=["POST"], include_in_schema=False)
    async def secret_update_route(request):
        return await guarded(request, secret_update, True, admin=False)

    def secret_share(sess, f):
        store.set_secret_shares(f["name"], f.getlist("project"), None, sess["sub"], sess["admin"])  # people keep their levels
        return back(f"/ui/secret?name={urllib.parse.quote(f['name'])}", "shared")

    def secret_levels(sess, f):
        subjects, levels = f.getlist("subject"), f.getlist("level")
        if len(subjects) != len(levels):
            raise ValueError("access list is incomplete")
        store.set_secret_levels(f["name"], dict(zip(subjects, levels)), sess["sub"], sess["admin"])
        return back(f"/ui/secret?name={urllib.parse.quote(f['name'])}", "saved")

    @app.custom_route("/ui/secret/levels", methods=["POST"], include_in_schema=False)
    async def secret_levels_route(request):
        return await guarded(request, secret_levels, True, admin=False)

    @app.custom_route("/ui/secret/share", methods=["POST"], include_in_schema=False)
    async def secret_share_route(request):
        return await guarded(request, secret_share, True, admin=False)

    def secret_delete(sess, f):
        store.vault_delete(f["name"], sess["sub"], sess["admin"])
        return back("/ui/vault", "deleted")

    @app.custom_route("/ui/secret/delete", methods=["POST"], include_in_schema=False)
    async def secret_delete_route(request):
        return await guarded(request, secret_delete, True, admin=False)

    # ---- my Evidence secret (the evk_ token) -------------------------------

    def hint(t) -> str:
        return (f"<code>evk_&hellip;{e(t['token_hint'])}</code>" if t.get("token_hint")
                else "<span class='muted'>not recorded</span>")

    def token_page(sess, _f, notice: str = ""):
        csrf = sess["csrf"]
        tokens = store.list_own_tokens(sess["sub"])
        shown_revoked = sum(1 for t in tokens if t["revoked_at"])
        hidden = store.count_own_revoked(sess["sub"]) - shown_revoked
        rows = "".join(
            f"<tr><td>{e(t['label'] or 'unnamed')}</td><td>{hint(t)}</td>"
            f"<td>{e(str(t['created_at'])[:16].replace('T', ' '))}</td>"
            f"<td>{e(str(t['last_used'])[:16].replace('T', ' ')) if t['last_used'] else 'never'}</td><td>"
            + ("<span class='badge off'>revoked</span>" if t["revoked_at"] else
               form_html("/ui/token/revoke", csrf, {"id": t["id"]}, "Revoke",
                         confirm="Revoke this Evidence secret? Anything using it will stop working.", cls="danger"))
            + "</td></tr>" for t in tokens)
        more = (f"<p class='muted'><small>{hidden} older revoked secret{'s' if hidden != 1 else ''} not shown. "
                f"All active ones and your 3 most recently revoked are listed.</small></p>") if hidden > 0 else ""
        table = (f"<table class='striped'><tr><th>Label</th><th>Ends with</th><th>Created</th><th>Last used</th><th></th></tr>{rows}</table>{more}"
                 if rows else "<p class='muted'>You have not generated an Evidence secret yet.</p>")
        gen = form_html("/ui/token/new", csrf, {}, "Generate Evidence secret", False,
                        "<input name='label' aria-label='Where will you use it' placeholder='Where will you use it? (laptop, CI...)' maxlength='100'>")
        how = (f"<pre><code>export EVIDENCE_TOKEN=&lt;your Evidence secret&gt;\n"
               f"python3 evidence_install.py join --target . --agent claude --service-url {e(origin)}/mcp\n"
               f"python3 evidence_install.py run --target . -- ./your-command</code></pre>")
        body = (f"{notice}" + head("Evidence secret", sub="The key that lets you and your AI agents join projects and pull the secrets "
                                    "shared with you. It is not one of the vault secrets: keep it private and revoke it if it leaks.")
                + f"<article><header>Generate a new one</header>{gen}</article>"
                + f"<article><header>Your Evidence secrets</header>{table}</article>"
                + f"<article><header>Add a project to Evidence "
                  f"<button type='button' class='compact' data-copy='agent-prompt'>Copy prompt</button></header>"
                  f"<ol class='steps'><li>In a terminal, in the repository, run <code>export EVIDENCE_TOKEN=&lt;your Evidence secret&gt;</code>.</li>"
                  f"<li>Start your AI agent there and paste this prompt. The secret itself is never part of the prompt.</li></ol>"
                  f"<pre id='agent-prompt' class='prompt'>{e(agent_prompt(origin))}</pre></article>"
                + f"<article><header>How to use it</header>{how}</article>")
        return page("Evidence secret", body, csrf, admin=sess["admin"])

    @app.custom_route("/ui/token", methods=["GET"], include_in_schema=False)
    async def token_get(request):
        return await guarded(request, token_page, admin=False)

    def token_new(sess, f):
        issued = store.issue_own_token(sess["sub"], f.get("label", ""))
        notice = ("<article class='reveal-once'><header><strong>Copy it now</strong></header>"
                  "<p>This Evidence secret is shown only once. Only a fingerprint is stored, so it cannot be recovered later.</p>"
                  f"<pre class='tok'>{e(issued['token'])}</pre></article>")
        return token_page(sess, f, notice)

    @app.custom_route("/ui/token/new", methods=["POST"], include_in_schema=False)
    async def token_new_route(request):
        return await guarded(request, token_new, True, admin=False)

    def token_revoke_own(sess, f):
        store.revoke_own_token(f["id"], sess["sub"])
        return back("/ui/token", "revoked")

    @app.custom_route("/ui/token/revoke", methods=["POST"], include_in_schema=False)
    async def token_revoke_route(request):
        return await guarded(request, token_revoke_own, True, admin=False)

    # ---- users (admin) -----------------------------------------------------

    def users_page(sess, _form, notice: str = ""):
        csrf = sess["csrf"]
        users = store.list_users(True)
        rows = ""
        for u in users:
            sub = u["subject"]
            tokens = [t for t in store.list_tokens(sub, True) if not t["revoked_at"]]
            tok_html = "".join(
                f"<div class='tokrow'>{hint(t)} <small class='muted'>created {e(str(t['created_at'])[:10])}</small> "
                f"{form_html('/ui/tokens/revoke', csrf, {'id': t['id']}, 'Revoke', confirm='Revoke this Evidence secret?', cls='danger')}</div>"
                for t in tokens) or "<span class='muted'>none</span>"
            status = "<span class='badge off'>disabled</span>" if u["disabled"] else "<span class='badge ok'>active</span>"
            who = u['email'] or u['subject']
            search = f"{who} {u['display_name'] or ''}".lower()
            rows += (f"<tr data-search='{e(search)}' data-status='{'disabled' if u['disabled'] else 'active'}'>"
                     f"<td><div class='usercell'><span class='avatar' aria-hidden='true'>{e(who[:1].upper())}</span>"
                     f"<div>{mail(who)}<br><small class='muted'>{e(u['display_name'] or '')}</small></div></div></td><td>{status}</td>"
                     f"<td>{tok_html}{form_html('/ui/users/token', csrf, {'subject': sub}, 'New Evidence secret', cls='outline')}</td><td class='row-actions'>"
                     f"{form_html('/ui/users/toggle', csrf, {'subject': sub, 'disabled': '0' if u['disabled'] else '1'}, 'Enable' if u['disabled'] else 'Disable', cls='outline')}"
                     f"{form_html('/ui/users/delete', csrf, {'subject': sub}, 'Delete', confirm='Delete this user? This cannot be undone.', cls='danger')}</td></tr>")
        create = ("<details class='create'><summary role='button'>+ New user</summary>"
                  + form_html("/ui/users", csrf, {}, "Create user", False,
                              "<input name='email' type='email' aria-label='Google email' placeholder='Google email' required> <input name='display_name' aria-label='Name' placeholder='Name'>")
                  + "<p class='muted'>They sign in with that Google account, then generate their own Evidence secret.</p></details>")
        body = (f"{notice}" + head("Users", sub="People who can sign in. Unknown Google accounts are refused.") + create
                + filter_bar("user", "users", len(users), "Search by name or email",
                             pick("status", "Any status", ("active", "disabled")))
                + f"<table class='striped'><tr><th>User</th><th>Status</th><th>Evidence secrets</th><th></th></tr>{rows}</table>")
        return page("Users", body, csrf, admin=True, script=FILTER_JS)

    @app.custom_route("/ui/users", methods=["GET"], include_in_schema=False)
    async def users_get(request):
        return await guarded(request, users_page)

    def user_create(sess, f):
        store.create_user(f.get("email", ""), f.get("display_name", ""), True)
        return back("/ui/users", "user-created")

    @app.custom_route("/ui/users", methods=["POST"], include_in_schema=False)
    async def users_post(request):
        return await guarded(request, user_create, True)

    def user_toggle(sess, f):
        store.update_user(f["subject"], True, disabled=f.get("disabled") == "1")
        return back("/ui/users", "user-updated")

    @app.custom_route("/ui/users/toggle", methods=["POST"], include_in_schema=False)
    async def users_toggle(request):
        return await guarded(request, user_toggle, True)

    def user_delete(sess, f):
        store.delete_user(f["subject"], True)
        return back("/ui/users", "user-deleted")

    @app.custom_route("/ui/users/delete", methods=["POST"], include_in_schema=False)
    async def users_delete(request):
        return await guarded(request, user_delete, True)

    def token_issue(sess, f):
        issued = store.issue_token(f["subject"], f.get("label", ""), True)
        notice = ("<article class='reveal-once'><header><strong>Copy it now</strong></header>"
                  "<p>Shown once; only its hash is stored.</p>"
                  f"<pre class='tok'>{e(issued['token'])}</pre></article>")
        return users_page(sess, f, notice)  # rendered in-response, never redirected or logged

    @app.custom_route("/ui/users/token", methods=["POST"], include_in_schema=False)
    async def users_token(request):
        return await guarded(request, token_issue, True)

    def token_revoke(sess, f):
        store.revoke_token(f["id"], True)
        return back("/ui/users", "revoked")

    @app.custom_route("/ui/tokens/revoke", methods=["POST"], include_in_schema=False)
    async def tokens_revoke(request):
        return await guarded(request, token_revoke, True)

    # ---- categories (admin) ------------------------------------------------

    def categories_page(sess, _f):
        cats = store.list_categories()
        rows = "".join(f"<tr data-search='{e((c['name'] + ' ' + c['description']).lower())}'>"
                       f"<td><span class='badge cat'>{e(c['name'])}</span></td><td>{e(c['description'])}</td></tr>" for c in cats)
        create = ("<details class='create'><summary role='button'>+ New category</summary>"
                  + form_html("/ui/categories", sess["csrf"], {}, "Add category", False,
                              "<input name='name' aria-label='Category name' placeholder='name (lowercase)' required pattern='[a-z0-9][a-z0-9-]*'> <input name='description' aria-label='Description' placeholder='Description'>")
                  + "</details>")
        boxes = "".join(f"<label><input type='checkbox' name='cat' value='{e(c['name'])}'{' checked' if c['default_on_create'] else ''}> "
                        f"<span>{e(c['name'])}</span></label>" for c in cats)
        defaults = ("<article><h4>Defaults for new projects</h4><p class='muted'>A project added from now on takes its creator's secrets in the ticked "
                    "categories. Each project's access can still be changed on its own page.</p>"
                    + form_html("/ui/categories/defaults", sess["csrf"], {}, "Save defaults", True,
                                f"<div class='checks'>{boxes}</div><button type='button' class='outline secondary' data-all>Select all</button>")
                    + "</article>")
        toolbar = filter_bar("category", "categories", len(cats), "Search by name or description") if cats else ""
        body = (head("Categories", sub="Secrets are grouped into categories. Share a whole category with a project, and give members the categories they may read.")
                + create + defaults + toolbar
                + f"<table class='striped'><tr><th>Category</th><th>Description</th></tr>{rows}</table>")
        return page("Categories", body, sess["csrf"], admin=True, script=FILTER_JS if cats else "")

    @app.custom_route("/ui/categories", methods=["GET"], include_in_schema=False)
    async def categories_get(request):
        return await guarded(request, categories_page)

    def category_create(sess, f):
        store.create_category(f.get("name", ""), f.get("description", ""))
        return back("/ui/categories", "category-created")

    def category_defaults(sess, f):
        store.set_default_categories(f.getlist("cat"), sess["sub"])
        return back("/ui/categories", "saved")

    @app.custom_route("/ui/categories/defaults", methods=["POST"], include_in_schema=False)
    async def categories_defaults_post(request):
        return await guarded(request, category_defaults, True)

    @app.custom_route("/ui/categories", methods=["POST"], include_in_schema=False)
    async def categories_post(request):
        return await guarded(request, category_create, True)

    # ---- projects, members, grants (admin) ---------------------------------

    def projects_page(sess, _f):
        csrf, admin = sess["csrf"], sess["admin"]
        projects = store.list_projects(sess["sub"], admin)
        rows = ""
        for p in projects:
            role = f"<span class='badge ok'>{e(p['role'])}</span>" if p["role"] else "<span class='badge'>admin view</span>"
            manage = (f"<a role='button' class='outline secondary compact' href='/ui/project?slug={e(urllib.parse.quote(p['slug']))}'>Manage</a>"
                      if admin else "")
            rows += (f"<tr data-search='{e((p['name'] + ' ' + p['slug']).lower())}' data-role='{e(p['role'] or 'admin view')}'>"
                     f"<td><a href='/ui/protocol?slug={e(urllib.parse.quote(p['slug']))}'><strong>{e(p['name'])}</strong></a>"
                     f"<br><small class='muted'>{e(p['slug'])}</small></td><td>{role}</td>"
                     f"<td>revision {p['revision']}<br><small class='muted'>{e(str(p['updated_at'])[:10])}</small></td>"
                     f"<td class='row-actions'><a role='button' class='compact' href='/ui/protocol?slug={e(urllib.parse.quote(p['slug']))}'>Protocol</a> {manage}</td></tr>")
        create = ("<details class='create'><summary role='button'>+ New project</summary>"
                  + form_html("/ui/projects", csrf, {}, "Create project", False,
                              "<input name='slug' aria-label='Project slug' placeholder='slug (lowercase)' required> <input name='name' aria-label='Project name' placeholder='Name' required>")
                  + "</details>") if admin else ""
        empty = ("<article class='empty'><h3>No projects yet</h3><p class='muted'>Add a repository from your terminal with an AI agent: "
                 "the prompt is on the <a href='/ui/token'>Evidence secret</a> page. The project appears here once it is registered.</p></article>")
        toolbar = (filter_bar("project", "projects", len(projects), "Search by name or slug",
                              pick("role", "Any role", sorted({p["role"] or "admin view" for p in projects})))
                   if rows else "")
        body = (head("Projects", sub="Each project keeps its protocol here: read it, download it, edit it and see its history.") + create
                + toolbar
                + (f"<table class='striped'><tr><th>Project</th><th>Your role</th><th>Protocol</th><th></th></tr>{rows}</table>" if rows else empty))
        return page("Projects", body, csrf, admin=admin, script=FILTER_JS if rows else "")

    @app.custom_route("/ui/projects", methods=["GET"], include_in_schema=False)
    async def projects_get(request):
        return await guarded(request, projects_page, admin=False)

    # ---- team log: Now lines and entries ------------------------------------

    def entry_fields(entry: dict | None = None) -> str:
        entry = entry or {"kind": "incident", "title": "", "body": ""}
        options = "".join(f"<option{' selected' if k == entry['kind'] else ''}>{k}</option>" for k in ENTRY_KINDS)
        return (f"<label>Kind<select name='kind'>{options}</select></label>"
                f"<label>Title<input name='title' required maxlength='200' value='{e(entry['title'])}'></label>"
                f"<label>Details (Markdown)<textarea name='body' rows='8' maxlength='{MAX_ENTRY_BODY}'>{e(entry['body'])}</textarea></label>")

    def team_page(slug: str, pattern: str, kind: str, before: str):
        def render(sess, _f):
            csrf, q = sess["csrf"], e(urllib.parse.quote(slug))
            project = store.get_protocol(slug, sess["sub"], sess["admin"])
            state = store.team_state(slug, sess["sub"], sess["admin"], entries=1)
            entries = store.list_entries(slug, sess["sub"], sess["admin"], pattern[:256],
                                         kind if kind in ENTRY_KINDS else "", 50, int(before) if before.isdigit() else None)
            writer = project["role"] in ("owner", "editor")
            now_rows = "".join(
                f"<tr><td>{mail(n['email'] or n['subject'])}</td><td>{e(n['text'])}</td>"
                f"<td><small class='muted'>{e(n['updated_at'][:10])}</small>{' <span class=badge>stale</span>' if n['stale'] else ''}</td></tr>"
                for n in state["now"])
            now_box = (f"<div class='team-now'><table class='striped'><tr><th>Who</th><th>Now</th><th>Updated</th></tr>{now_rows}</table></div>"
                       if now_rows else "<p class='muted'>Nobody has set a Now line yet.</p>")
            if state["without_now"]:
                now_box += f"<p class='muted'>No Now line: {', '.join(mail(x) for x in state['without_now'])}</p>"
            add = ""
            if writer:
                mine = next((n["text"] for n in state["now"] if n["subject"] == sess["sub"]), "")
                now_box += form_html("/ui/team/now", csrf, {"slug": slug}, "Save", False,
                                     f"<input name='text' maxlength='{MAX_NOW_CHARS}' value='{e(mine)}' aria-label='Your Now line' "
                                     "placeholder='What you are doing now (empty clears it)'>")
                add = ("<details class='create'><summary role='button'>+ New entry</summary>"
                       f"<form method='post' action='/ui/team/add'><input type='hidden' name='csrf' value='{e(csrf)}'>"
                       f"<input type='hidden' name='slug' value='{e(slug)}'>{entry_fields()}<button>Add entry</button></form></details>")
            options = "<option value=''>Any kind</option>" + "".join(
                f"<option{' selected' if k == kind else ''}>{k}</option>" for k in ENTRY_KINDS)
            search = (f"<form method='get' action='/ui/team'><input type='hidden' name='slug' value='{e(slug)}'>"
                      f"<fieldset role='group'><input type='search' name='q' value='{e(pattern)}' placeholder='Search entries' aria-label='Search entries'>"
                      f"<select name='kind' aria-label='Kind'>{options}</select><button>Search</button></fieldset></form>")
            items = ""
            for x in entries:
                actions = ""
                if sess["admin"] or project["role"] == "owner" or (writer and x["author_subject"] == sess["sub"]):
                    actions = (f"<a role='button' class='outline secondary compact' href='/ui/team/edit?slug={q}&id={x['id']}'>Edit</a> "
                               + form_html("/ui/team/delete", csrf, {"slug": slug, "id": x["id"]}, "Delete",
                                           confirm="Delete this entry?", cls="danger"))
                if actions:
                    actions = f"<div class='entry-actions'>{actions}</div>"
                items += (f"<article class='entry'><header><span class='badge'>{e(x['kind'])}</span> <strong>{e(x['title'])}</strong><br>"
                          f"<small class='muted'>#{x['id']} &middot; {e(x['created_at'][:16].replace('T', ' '))} by "
                          f"{mail(x['author_email'] or x['author_subject'])}</small></header>"
                          f"<p class='entry-body'>{e(x['body'])}</p>{actions}</article>")
            if not entries:
                items = "<p class='muted'>No entries found.</p>"
            elif len(entries) == 50:
                older = urllib.parse.urlencode({"slug": slug, "q": pattern, "kind": kind, "before": entries[-1]["id"]})
                items += f"<p><a role='button' class='outline secondary' href='/ui/team?{e(older)}'>Older entries</a></p>"
            body = (f"<p><a href='/ui/protocol?slug={q}'>&larr; Protocol</a></p>" + head(f"{project['name']}: team log")
                    + f"<article><header>Team now</header>{now_box}</article>" + add + search + items)
            return page("Team log", body, csrf, admin=sess["admin"])
        return render

    @app.custom_route("/ui/team", methods=["GET"], include_in_schema=False)
    async def team_get(request):
        q = request.query_params
        return await guarded(request, team_page(q.get("slug", ""), q.get("q", ""), q.get("kind", ""), q.get("before", "")),
                             admin=False)

    def entry_edit_page(slug: str, entry_id: str):
        def render(sess, _f):
            found = store.list_entries(slug, sess["sub"], sess["admin"], entry_id=int(entry_id)) if entry_id.isdigit() else []
            if not found or not int(entry_id):
                raise ProjectNotFound("entry not found")
            q = e(urllib.parse.quote(slug))
            body = (f"<p><a href='/ui/team?slug={q}'>&larr; Team log</a></p>" + head(f"Edit entry #{entry_id}")
                    + f"<article><form method='post' action='/ui/team/update'><input type='hidden' name='csrf' value='{e(sess['csrf'])}'>"
                      f"<input type='hidden' name='slug' value='{e(slug)}'><input type='hidden' name='id' value='{e(entry_id)}'>"
                      f"{entry_fields(found[0])}<button>Save</button></form></article>")
            return page("Edit entry", body, sess["csrf"], admin=sess["admin"])
        return render

    @app.custom_route("/ui/team/edit", methods=["GET"], include_in_schema=False)
    async def team_edit_get(request):
        q = request.query_params
        return await guarded(request, entry_edit_page(q.get("slug", ""), q.get("id", "")), admin=False)

    def team_action(fn, msg: str):
        async def route(request: Request):
            def handler(sess, f):
                fn(sess, f)
                return back(f"/ui/team?slug={urllib.parse.quote(f['slug'])}", msg)
            return await guarded(request, handler, True, admin=False)
        return route

    @app.custom_route("/ui/team/now", methods=["POST"], include_in_schema=False)
    async def team_now_post(request):
        return await team_action(lambda s, f: store.set_now(f["slug"], s["sub"], f.get("text", "")), "now-saved")(request)

    @app.custom_route("/ui/team/add", methods=["POST"], include_in_schema=False)
    async def team_add(request):
        return await team_action(lambda s, f: store.add_entry(
            f["slug"], s["sub"], f.get("kind", ""), f.get("title", ""), f.get("body", "")), "entry-added")(request)

    @app.custom_route("/ui/team/update", methods=["POST"], include_in_schema=False)
    async def team_update(request):
        return await team_action(lambda s, f: store.update_entry(
            f["slug"], int(f["id"]), s["sub"], f.get("kind", ""), f.get("title", ""), f.get("body", ""), s["admin"]),
            "entry-saved")(request)

    @app.custom_route("/ui/team/delete", methods=["POST"], include_in_schema=False)
    async def team_delete(request):
        return await team_action(lambda s, f: store.delete_entry(f["slug"], int(f["id"]), s["sub"], s["admin"]),
                                 "entry-deleted")(request)

    # ---- the protocol document (what EVIDENCE_PROTOCOL.md used to be) ------

    def sync_badge(m: dict) -> str:
        when = f" <small class='muted'>{e(str(m['read_at'])[:16].replace('T', ' '))} via {e(m['via'])}</small>" if m["read_at"] else ""
        if m["status"] == "current":
            return f"<span class='badge ok'>up to date</span> <small class='muted'>revision {m['read_revision']}</small>{when}"
        if m["status"] == "behind":
            return f"<span class='badge warn'>{m['behind']} behind</span> <small class='muted'>read revision {m['read_revision']}</small>{when}"
        return "<span class='badge off'>never read</span>"

    def sync_card(status: dict) -> str:
        rows = "".join(f"<tr><td>{mail(m['email'])}<br><small class='muted'>{e(m['role'])}</small></td><td>{sync_badge(m)}</td></tr>"
                       for m in status["members"])
        warn = status["synced"] < status["total"]
        return (f"<details class='sync{' attention' if warn else ''}'><summary>Sync status: {status['synced']} of {status['total']} member"
                f"{'' if status['total'] == 1 else 's'} {'has' if status['total'] == 1 else 'have'} read revision {status['current_revision']}</summary>"
                f"<table class='striped'><tr><th>Member</th><th>Protocol read</th></tr>{rows}</table>"
                f"<p class='muted'><small>Counted when a member's AI agent reads the protocol through Evidence, or when they open it here. "
                f"Someone who never starts an agent session on this project shows as never read.</small></p></details>")

    def protocol_tabs(slug: str, role: str | None, admin: bool, current: bool = True) -> str:
        q = e(urllib.parse.quote(slug))
        out = (f"<a role='button' class='outline secondary compact' href='/ui/team?slug={q}'>Team log</a>"
               f"<a role='button' class='outline secondary compact' href='/ui/protocol/history?slug={q}'>History</a>"
               f"<a role='button' class='outline secondary compact' href='/ui/protocol/raw?slug={q}'>Download .md</a>")
        if role in ("owner", "editor") and current:
            out += f"<a role='button' class='compact' href='/ui/protocol/edit?slug={q}'>Edit</a>"
        if admin:
            out += f"<a role='button' class='outline secondary compact' href='/ui/project?slug={q}'>Manage</a>"
        return out

    def protocol_view(slug: str, rev: str):
        def render(sess, _f):
            current = store.get_protocol(slug, sess["sub"], sess["admin"])
            latest = store.list_revisions(slug, sess["sub"], 1, sess["admin"])[0]
            if rev.isdigit() and int(rev) != current["revision"]:
                doc = store.get_revision(slug, int(rev), sess["sub"], sess["admin"])
                banner = (f"<p class='flash'>You are reading revision {doc['revision']}, not the current one (revision {current['revision']}). "
                          f"<a href='/ui/protocol?slug={e(urllib.parse.quote(slug))}'>Back to the current protocol</a></p>")
                sub = f"Revision {doc['revision']} &middot; {e(doc['created_at'][:16].replace('T', ' '))}{' by ' + mail(doc['actor_email']) if doc['actor_email'] else ''}"
                content, is_current = doc["content"], False
            else:
                banner, is_current, content = "", True, current["content"]
                store.touch_read(slug, sess["sub"], current["revision"], "web")
                sub = (f"{e(slug)} &middot; revision {current['revision']} &middot; updated {e(latest['created_at'][:16].replace('T', ' '))}"
                       f"{' by ' + mail(latest['actor_email'] or latest['actor_subject']) if (latest['actor_email'] or latest['actor_subject']) else ''}"
                       f"{' &mdash; ' + e(latest['summary']) if latest['summary'] else ''}")
            body = (f"<p><a href='/ui/projects'>&larr; Projects</a></p>" + banner
                    + head(current["name"], protocol_tabs(slug, current["role"], sess["admin"], is_current), sub)
                    + sync_card(store.sync_status(slug, sess["sub"], sess["admin"]))
                    + f"<article class='protocol'>{render_markdown(content)}</article>")
            return page(current["name"], body, sess["csrf"], admin=sess["admin"])
        return render

    @app.custom_route("/ui/protocol", methods=["GET"], include_in_schema=False)
    async def protocol_get(request):
        return await guarded(request, protocol_view(request.query_params.get("slug", ""), request.query_params.get("rev", "")), admin=False)

    def protocol_raw(slug: str, rev: str):
        def render(sess, _f):
            if rev.isdigit():
                text = store.get_revision(slug, int(rev), sess["sub"], sess["admin"])["content"]
            else:
                text = store.get_protocol(slug, sess["sub"], sess["admin"])["content"]
            return PlainTextResponse(text, media_type="text/markdown; charset=utf-8", headers={
                "Content-Disposition": 'attachment; filename="EVIDENCE_PROTOCOL.md"', "Cache-Control": "no-store"})
        return render

    @app.custom_route("/ui/protocol/raw", methods=["GET"], include_in_schema=False)
    async def protocol_raw_get(request):
        return await guarded(request, protocol_raw(request.query_params.get("slug", ""), request.query_params.get("rev", "")), admin=False)

    def protocol_history(slug: str):
        def render(sess, _f):
            current = store.get_protocol(slug, sess["sub"], sess["admin"])
            q = e(urllib.parse.quote(slug))
            rows = "".join(
                f"<tr><td>revision {r['revision']}{' <span class=badge-ok>current</span>' if r['revision'] == current['revision'] else ''}</td>"
                f"<td>{e(r['created_at'][:16].replace('T', ' '))}</td><td>{mail(r['actor_email'] or r['actor_subject'])}</td><td>{e(r['summary'])}</td>"
                f"<td class='row-actions'><a role='button' class='outline secondary compact' href='/ui/protocol?slug={q}&rev={r['revision']}'>Read</a> "
                f"<a role='button' class='outline secondary compact' href='/ui/protocol/raw?slug={q}&rev={r['revision']}'>.md</a></td></tr>"
                for r in store.list_revisions(slug, sess["sub"], 100, sess["admin"])).replace("badge-ok", "badge ok")
            body = (f"<p><a href='/ui/protocol?slug={q}'>&larr; Protocol</a></p>" + head(f"{current['name']}: history", sub="Every saved revision is kept.")
                    + f"<table class='striped'><tr><th>Revision</th><th>When</th><th>Who</th><th>What changed</th><th></th></tr>{rows}</table>")
            return page("History", body, sess["csrf"], admin=sess["admin"])
        return render

    @app.custom_route("/ui/protocol/history", methods=["GET"], include_in_schema=False)
    async def protocol_history_get(request):
        return await guarded(request, protocol_history(request.query_params.get("slug", "")), admin=False)

    def edit_page(sess, slug: str, content: str, expected: int, name: str, error: str = "", summary: str = ""):
        q = e(urllib.parse.quote(slug))
        note = f"<p class='err' role='alert'>{e(error)}</p>" if error else ""
        form = (f"<form method='post' action='/ui/protocol/save'><input type='hidden' name='csrf' value='{e(sess['csrf'])}'>"
                f"<input type='hidden' name='slug' value='{e(slug)}'><input type='hidden' name='expected_revision' value='{expected}'>"
                f"<label>What did you change?<input name='summary' required maxlength='500' value='{e(summary)}' "
                f"placeholder='One line for the history'></label>"
                f"<label>Protocol (Markdown)<textarea name='content' class='mono protocol-edit' rows='32' spellcheck='false' required>{e(content)}</textarea>"
                f"<small>Saving creates revision {expected + 1}. The header block is regenerated for you.</small></label>"
                f"<div class='form-actions'><button>Save revision</button><a role='button' class='outline secondary' href='/ui/protocol?slug={q}'>Cancel</a></div></form>")
        body = (f"<p><a href='/ui/protocol?slug={q}'>&larr; Protocol</a></p>" + head(f"Edit {name}") + note + f"<article>{form}</article>")
        return page(f"Edit {name}", body, sess["csrf"], admin=sess["admin"])

    def protocol_edit(slug: str):
        def render(sess, _f):
            current = store.get_protocol(slug, sess["sub"], sess["admin"])
            if current["role"] not in ("owner", "editor"):
                raise AccessDenied("You can read this protocol but only owners and editors can change it.")
            return edit_page(sess, slug, current["content"], current["revision"], current["name"])
        return render

    @app.custom_route("/ui/protocol/edit", methods=["GET"], include_in_schema=False)
    async def protocol_edit_get(request):
        return await guarded(request, protocol_edit(request.query_params.get("slug", "")), admin=False)

    def protocol_save(sess, f):
        slug = f["slug"]
        content = f.get("content", "").replace("\r\n", "\n").replace("\r", "\n")
        try:
            expected = int(f["expected_revision"])
        except (KeyError, ValueError):
            raise ValueError("missing revision; reload the edit page") from None
        normalized = protocol_file(slug, content, "normalize")
        try:
            store.update_protocol(slug, normalized, expected, sess["sub"], f.get("summary", ""), sess.get("email"))
        except RevisionConflict as exc:  # keep the user's text, never lose work; saving again is a deliberate overwrite
            current = store.get_protocol(slug, sess["sub"], sess["admin"])
            return edit_page(sess, slug, content, exc.current_revision, current["name"], summary=f.get("summary", ""),
                             error=(f"Revision {exc.current_revision} was saved by someone else while you were editing. Your text is kept below. "
                                    f"Open the latest in another tab to compare, then save again to replace it."))
        return back(f"/ui/protocol?slug={urllib.parse.quote(slug)}", "protocol-saved")

    @app.custom_route("/ui/protocol/save", methods=["POST"], include_in_schema=False)
    async def protocol_save_post(request):
        return await guarded(request, protocol_save, True, admin=False)

    def projects_admin_gate(sess):
        if not sess["admin"]:
            raise AccessDenied("Only administrators can create projects here. Register a repository with the join command instead.")

    def project_create(sess, f):
        projects_admin_gate(sess)
        slug, name = f.get("slug", ""), f.get("name", "")
        content = protocol_file(slug, f"# {name}\n", "normalize")
        store.create_project(slug, name, content, sess["sub"])
        return back(f"/ui/project?slug={urllib.parse.quote(slug)}", "project-created")

    @app.custom_route("/ui/projects", methods=["POST"], include_in_schema=False)
    async def projects_post(request):
        return await guarded(request, project_create, True)

    RESEARCH_JS = ("const rq=document.getElementById('rq');if(rq)rq.addEventListener('input',()=>{const t=rq.value.toLowerCase();"
                   "document.querySelectorAll('#rt label').forEach(l=>l.hidden=!!t&&!l.dataset.t.includes(t));});")

    def project_page(slug: str):
        def render(sess, _f):
            csrf = sess["csrf"]
            members = store.list_members(slug, sess["sub"], True)
            cats = store.list_categories()
            granted = store.member_category_names(slug)
            sync = {m["subject"]: m for m in store.sync_status(slug, sess["sub"], True)["members"]}
            mrows = ""
            for m in members:
                boxes = "".join(
                    f"<label><input type='checkbox' name='cat' value='{e(c['name'])}'"
                    f"{' checked' if c['name'] in granted.get(m['subject'], set()) else ''}> {e(c['name'])}</label>" for c in cats)
                access = ("<small class='mlabel muted'>Secrets they can read</small>"
                          + form_html('/ui/project/grants', csrf, {'slug': slug, 'subject': m['subject']}, 'Save', extra=boxes))
                mrows += (f"<tr><td>{mail(m['email'] or m['subject'])}<br><small class='muted'>{e(m['role'])}</small></td>"
                          f"<td>{sync_badge(sync[m['subject']])}</td><td>{access}</td><td>"
                          f"{form_html('/ui/project/member/remove', csrf, {'slug': slug, 'subject': m['subject']}, 'Remove', confirm='Remove this member?', cls='danger')}</td></tr>")
            roles = "<select name='role'><option>editor</option><option>reader</option><option>owner</option></select>"
            users = "".join(f"<option value='{e(u['subject'])}'>{mail(u['email'] or u['subject'])}</option>" for u in store.list_users(True))
            add_member = ("<details class='create'><summary role='button'>+ Add member</summary>"
                          + form_html("/ui/project/member", csrf, {"slug": slug}, "Add member", False, f"<select name='subject'>{users}</select> {roles}")
                          + "</details>")
            via = {(c['category'], c['owner']) for c in store.project_category_shares(slug)}
            proj_secrets = store.vault_list(sess["sub"], True, slug, include_unreadable=True)
            srows = "".join(
                f"<tr data-search='{e((s['name'] + ' ' + (s['description'] or '') + ' ' + s['category'] + ' ' + str(s['owner'])).lower())}' data-category='{e(s['category'])}'>"
                f"<td>{e(s['name'])}<br><small class='muted'>{e(s['description'])}</small></td><td><span class='badge cat'>{e(s['category'])}</span></td>"
                f"<td>{mail(s['owner'])}</td><td class='row-actions'>"
                + ("<span class='badge'>via category</span>" if (s['category'], s['owner']) in via else
                   form_html('/ui/project/vault/unshare', csrf, {'slug': slug, 'name': s['name']}, 'Unshare', confirm='Stop sharing this secret with the project?', cls='outline')) + "</td></tr>"
                for s in proj_secrets)
            toolbar = (filter_bar("secret", "secrets", len(proj_secrets), "Search by name, description, category or owner",
                                  pick("category", "All categories", sorted({s["category"] for s in proj_secrets})))
                       if proj_secrets else "")
            stable = (toolbar + f"<table class='striped'><tr><th>Secret</th><th>Category</th><th>Owner</th><th></th></tr>{srows}</table>"
                      if srows else "<p class='muted'>Nothing is shared with this project yet, so this project reads no secrets.</p>")
            cshares = store.project_category_shares(slug)
            mine = {c["category"] for c in cshares if c["owner_subject"] == sess["sub"]}
            cboxes = "".join(f"<label><input type='checkbox' name='cat' value='{e(c['name'])}'{' checked' if c['name'] in mine else ''}> {e(c['name'])}</label>" for c in cats)
            crows = "".join(f"<span class='badge cat'>{e(c['category'])}</span> <small class='muted'>from {e(c['owner'])}</small> " for c in cshares)
            catbox = ("<article><header>What this project can read</header>"
                      "<p class='muted'>Tick a category and this project gets <strong>all your credentials in it</strong>, including ones you add later.</p>"
                      + form_html("/ui/project/vault/categories", csrf, {"slug": slug}, "Save", True,
                                  f"<div class='checks'>{cboxes}</div><button type='button' class='outline secondary' data-all>Select all</button>")
                      + (f"<p>{crows}</p>" if crows else "") + "</article>")
            loose = [s for s in store.vault_list(sess["sub"], True, None, include_unreadable=True) if slug not in s["projects"]]
            if loose:
                picks = "".join(f"<label><input type='checkbox' name='name' value='{e(s['name'])}'> {e(s['name'])} "
                                f"<span class='badge cat'>{e(s['category'])}</span></label>" for s in loose)
                stable += ("<details class='create'><summary role='button'>+ Share single secrets</summary>"
                           + form_html("/ui/project/vault/share", csrf, {"slug": slug}, "Share selected", False, f"<div class='checks'>{picks}</div>")
                           + "</details>")
            granted_t = set(store.research_targets(slug))
            tboxes = "".join(
                f"<label data-t='{e((o['slug'] + ' ' + o['name']).lower())}'><input type='checkbox' name='target' value='{e(o['slug'])}'"
                f"{' checked' if o['slug'] in granted_t else ''}> {e(o['slug'])} <small class='muted'>{e(o['name'])}</small></label>"
                for o in store.list_projects(sess["sub"], True) if o["slug"] != slug)
            researchbox = ("<article><header>Research other projects</header>"
                           "<p class='muted'>Members of this project can <strong>read</strong> the protocol and vault of the projects ticked here "
                           "(never edit them). Everything in the other project's vault is readable, whatever its categories.</p>"
                           + form_html("/ui/project/research", csrf, {"slug": slug}, "Save", True,
                                       "<input id='rq' type='search' placeholder='Search projects' aria-label='Search projects'>"
                                       f"<div class='checks' id='rt'>{tboxes}</div>")
                           + "</article>") if tboxes else ""
            audit = "".join(
                f"<tr><td>{e(a['created_at'][:19].replace('T', ' '))}</td><td>{e(a['event_type'])}</td>"
                f"<td><small class='muted'>{e(json.dumps(a['details'])) if a['details'] else ''}</small></td></tr>" for a in store.list_audit(slug, sess["sub"], 30, True))
            body = (f"<p><a href='/ui/projects'>&larr; Projects</a></p>" + head(slug, f"<a role='button' href='/ui/protocol?slug={e(urllib.parse.quote(slug))}'>Protocol</a>")
                    + catbox + researchbox
                    + f"<article><header>Secrets this project reads "
                      f"<a role='button' class='compact' href='/ui/secret/new?project={e(urllib.parse.quote(slug))}'>+ New secret</a></header>{stable}</article>"
                    + f"<article><header>Members and secret access</header>"
                      "<p class='muted'>Every member, owners included, reads only the categories ticked below, unless a secret sets their access to Reveal or Blocked. "
                      "What the project holds is set in the sections above.</p>" + add_member
                    + f"<table class='striped'><tr><th>Member</th><th>Protocol</th><th>Secrets they can read (by category)</th><th></th></tr>{mrows}</table></article>"
                    + f"<article><header>Activity</header><table class='striped'><tr><th>When</th><th>Event</th><th>Details</th></tr>{audit}</table></article>")
            return page(slug, body, csrf, admin=True, script=RESEARCH_JS + (";" + FILTER_JS if proj_secrets else ""))
        return render

    @app.custom_route("/ui/project", methods=["GET"], include_in_schema=False)
    async def project_get(request):
        return await guarded(request, project_page(request.query_params.get("slug", "")))

    def project_action(fn, msg: str = "saved"):
        async def route(request: Request):
            def handler(sess, f):
                fn(sess, f)
                return back(f"/ui/project?slug={urllib.parse.quote(f['slug'])}", msg)
            return await guarded(request, handler, True)
        return route

    @app.custom_route("/ui/project/member", methods=["POST"], include_in_schema=False)
    async def member_add(request):
        return await project_action(lambda s, f: store.add_member(f["slug"], f["subject"], f["role"], s["sub"], True), "member-added")(request)

    @app.custom_route("/ui/project/member/remove", methods=["POST"], include_in_schema=False)
    async def member_remove(request):
        return await project_action(lambda s, f: store.remove_member(f["slug"], f["subject"], s["sub"], True), "member-removed")(request)

    @app.custom_route("/ui/project/grants", methods=["POST"], include_in_schema=False)
    async def grants_set(request):
        return await project_action(
            lambda s, f: store.set_member_categories(f["slug"], f["subject"], f.getlist("cat"), s["sub"], True), "saved")(request)

    @app.custom_route("/ui/project/vault/categories", methods=["POST"], include_in_schema=False)
    async def vault_categories(request):
        return await project_action(lambda s, f: store.set_project_categories(f["slug"], f.getlist("cat"), s["sub"], True), "shared")(request)

    @app.custom_route("/ui/project/research", methods=["POST"], include_in_schema=False)
    async def research_set(request):
        return await project_action(lambda s, f: store.set_research_targets(f["slug"], f.getlist("target"), s["sub"], True), "saved")(request)

    @app.custom_route("/ui/project/vault/share", methods=["POST"], include_in_schema=False)
    async def vault_share(request):
        return await project_action(lambda s, f: store.share_into_project(f.getlist("name"), f["slug"], s["sub"], True), "shared")(request)

    @app.custom_route("/ui/project/vault/unshare", methods=["POST"], include_in_schema=False)
    async def vault_unshare(request):
        return await project_action(lambda s, f: store.unshare_from_project(f["name"], f["slug"], s["sub"], True), "shared")(request)
