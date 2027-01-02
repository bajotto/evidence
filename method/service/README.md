# Central Evidence service

## Quick start (Google login + personal keys, no identity server)

This is the simplest complete setup: PostgreSQL, the service, the web UI at `/ui` and the secrets vault.

1. Get the files: `git clone` this repository, or `python3 evidence_install.py server --target /srv/evidence` and `cd /srv/evidence/evidence-server`.
2. `cp .env.example .env` and fill it in. Required: the database passwords, `MCP_PUBLIC_URL`, `MCP_ALLOWED_HOSTS`, `VAULT_MASTER_KEY`
   (`python3 -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"`), `UI_SESSION_SECRET`, `GOOGLE_CLIENT_ID`,
   `GOOGLE_CLIENT_SECRET` and `ADMIN_EMAILS`. The Keycloak variables are only needed for the optional overlay below.
3. Create a Google OAuth client (Web application) with redirect URI `https://<your-host>/ui/callback`.
4. `docker compose up -d --build` (from `method/service/` in a clone, or from `evidence-server/`). Put your own TLS reverse proxy in front of `127.0.0.1:8000`.
5. Open `https://<your-host>/ui`, sign in with an `ADMIN_EMAILS` account, create an **Evidence secret**, then in any repository run
   `EVIDENCE_TOKEN=evk_... python3 evidence_install.py join --target . --agent claude --service-url https://<your-host>/mcp`.

Using an external PostgreSQL instead of the bundled one: point `EVIDENCE_PGHOST`/`EVIDENCE_PGPORT` and the other `EVIDENCE_PG*` values at it and drop the `database` service.
Optional Keycloak as an OAuth authorization server for MCP clients: `docker compose -f compose.yaml -f compose.keycloak.yaml up -d --build` (see the sections below; set the `KC_*`/`KEYCLOAK_*` variables).

# Keycloak overlay and pilot notes

This mode stores the authoritative Markdown protocol and its revisions in PostgreSQL. Clients connect to the remote MCP endpoint over HTTPS/Streamable HTTP; each tool call is authenticated and authorized by project membership. A local `EVIDENCE_PROTOCOL.md` is not read by the central service.

This implementation is a **development pilot, not production-ready**. The Compose bundle includes Keycloak 26.6.4 as the OAuth authorization server, but does not provision a realm, Google credentials/identity provider, scope policies, or client registration policies. Live Claude Code, Devin CLI, Codex, Cursor, and Trae OAuth flows have not been verified, and there is no backup/restore automation. Do not expose it to the public internet or import real project protocols until these gaps are closed and the 3–5 protocol pilot is approved.

## Components

- `remote_mcp_server.py`: Streamable HTTP MCP resource server.
- `store.py` and `schema.sql`: PostgreSQL project records, memberships, current protocol, immutable revisions, approvals, and audit events.
- `oidc.py`: validates RS256 bearer tokens against the configured Keycloak issuer/JWKS, audience, expiry, subject, and scopes.
- `compose.yaml`: Evidence PostgreSQL and the MCP app; `compose.keycloak.yaml`: optional Keycloak with its own PostgreSQL database. Neither database is host-published; Keycloak and MCP bind to host loopback for separate HTTPS reverse proxies.
- `evidence_install.py`: safe project-configuration and service-bundle installer modes.

Keycloak is the MCP OAuth authorization server and can federate users to Google. Google OIDC alone is not the MCP authorization server. The operator configures Google in Keycloak, grants the appropriate scopes, and sets client-registration policies. The service validates access tokens; it does not issue them or automatically configure the Google application/realm.

## Prepare the self-host bundle

From the repository root:

```bash
python3 evidence_install.py server --target /srv/evidence --dry-run
python3 evidence_install.py server --target /srv/evidence
cd /srv/evidence/evidence-server
cp .env.example .env
```

Edit `.env` with strong unique passwords, the public Keycloak URL (`OIDC_PUBLIC_URL`), the public MCP URL, and allowed host/origin values. Restrict `.env` permissions and do not commit it. The installer only lays down files; it does not start Docker, alter firewall/DNS, install a reverse proxy, or deploy to the internet.

Configure DNS/TLS and a reverse proxy for both URLs. Register this Google OAuth redirect URI in Google Cloud:

```text
{OIDC_PUBLIC_URL}/realms/evidence/broker/google/endpoint
```

Then start the stack with the Keycloak overlay in staging and use the Keycloak admin console to create the `evidence` realm, configure the Google identity provider, and configure the MCP client-registration policy. Create/assign `evidence:access` to normal users and `evidence:admin` only to service administrators. Map the `evidence-mcp` audience into access tokens. Follow Keycloak's [MCP authorization guide](https://www.keycloak.org/securing-apps/mcp-authz-server), especially its trusted-host and dynamic client-registration policy guidance; do not allow unrestricted public registration.

Keycloak's MCP conformance varies by specification revision; the current docs list gaps around Resource Indicators in newer revisions. Live client compatibility is a release gate. If a client cannot complete OAuth against this Keycloak version, stop and evaluate an authorization server that supports that client's required revision before scale.

The host ports are `127.0.0.1:8081` for Keycloak and `127.0.0.1:8000` for MCP; PostgreSQL has no host ports. Review rendered Compose config and firewall rules before exposing either HTTPS endpoint. Backup/restore automation is not implemented yet.

## Create/import a project

An authenticated service administrator with `evidence:admin` calls the `protocol_create_project` MCP tool with a unique slug, project name, and reviewed initial Markdown. This creates revision 1 and an owner membership. The administrator can obtain their OIDC subject with `protocol_identity`; use `protocol_add_member` to grant `owner`, `editor`, or `reader` roles. `protocol_members_list` and `protocol_audit_history` expose membership and audit history. Removing the last owner is rejected.

For an existing local `EVIDENCE_PROTOCOL.md`, inspect and approve the content before importing it. Keep the local file as a snapshot only; database content is authoritative. Then configure the project folder:

```bash
python3 evidence_install.py project \
  --target /path/to/project \
  --agent claude \
  --service-url https://evidence.example.com/mcp \
  --project-slug project-slug \
  --confirm-project-linked \
  --dry-run
```

Review the listed paths, then repeat without `--dry-run`. The installer merges only the selected project's agent config and instructions, rejects incompatible name collisions, rejects symlink escapes, and does not modify global client settings. `--confirm-project-linked` is required for every project install to confirm the central slug exists; if a local protocol exists, it also confirms that the content was reviewed/imported. The flag does not perform the import.

## Central-aware global hooks

The Claude Code and Devin global hooks detect `.evidence/project.json`. For central projects, they inject a pointer to the live MCP tools and skip any local `EVIDENCE_PROTOCOL.md` snapshot; for standalone projects, they keep the existing file-backed behavior. Updating hook files in this checkout does not alter a user's home directory. If the global standalone hooks are already installed, rerun the Claude/Devin global installer after reviewing its settings merge to deploy the central-aware scripts. Project-mode installation does not modify global configuration implicitly.

The hook injects a pointer, not the database contents. The agent still must call MCP for current state; tool availability does not force the model to call it.

## Tool behavior and data integrity

- `protocol_get`, `protocol_header`, and `protocol_search` read the current database revision.
- `protocol_patch` replaces one exact, unique string (e.g. a stale host) without resending the body; same role, revision, normalization and audit path as `protocol_update`.
- `protocol_update` requires an `expected_revision`, checks project role, normalizes the generated header, and creates the next revision and audit record in one transaction. Stale writes conflict instead of overwriting another editor.
- `protocol_approve_phase` records an approval against an exact revision.
- `protocol_set_phase_gate` (owner) turns the approval into a rule: with the gate on, `protocol_update` refuses to advance a phase without a current owner approval of the previous one.
- `protocol_identity`, `protocol_projects_list`, `protocol_add_member`, `protocol_remove_member`, `protocol_members_list`, and `protocol_audit_history` support identity, access, and audit workflows.
- Header/search reuse the existing scripts against a temporary copy. No local project path is accepted by the remote tools.

## Remaining release gates

Before production use, configure and test Google sign-in, Keycloak client registration/scope policies, and end-to-end OAuth/tool calls for all five agents; test rate limiting, encrypted backup/restore, and operational monitoring; and run the approved 3–5 real-project pilot with 100% pass. Hosting, domain, reverse proxy/TLS, Google OAuth administration, backups, and maintenance remain the self-hosting operator's responsibility. The code is MIT-licensed; this does not promise zero infrastructure cost.

## Users, vault, admin UI, and auto-join

- **Two different kinds of secret.** An **Evidence secret** is a person's own key (`evk_...`): it lets them and their AI
  agents join projects and pull what is shared with them. Everyone generates theirs in the web UI after logging in
  (**Evidence secret** page): it is shown once, only its SHA-256 is stored, up to 10 can be active, and it can be revoked
  at any time. The **secrets** in the vault are the private information itself (like a Cloudflare token, a database login,
  an API key). Evidence secrets only open the door; they are never stored in or shared through the vault. Tokens
  authenticate to `/mcp` and `/api/*` with `evidence:access` only, never admin.
- **Auto-join.** In any repository: `EVIDENCE_TOKEN=evk_… python3 evidence_install.py join --target . --agent claude
  --service-url https://host/mcp`. The repo's git origin becomes the join key. If no project has that key it is created
  and the caller becomes owner; otherwise the caller is added as `editor`. Re-running is idempotent and never downgrades.
  The generated MCP config references `${EVIDENCE_TOKEN}` by name; the token is never written to disk.
- **Vault: secrets that are shared across projects and people.** A secret is an independent item (AES-256-GCM, key
  `VAULT_MASTER_KEY`, bound to the secret's id), owned by whoever created it. The owner shares it with any number of
  projects and/or named users. Each person has a level on each secret: **reveal** (sees the value), **use** (only `vault_send`), **blocked** (no
  access, even when a category grants it), or **default**. The owner always reveals. With no explicit level, a person
  reveals the secret only if it is shared with a project they are in and their category was granted there, or research access reaches that project. A project
  role (owner, editor, reader) grants nothing by itself, and owners need the category like everyone else. The owner or
  an admin sets levels in the secret's **Access per person** table. Only the
  owner (or an admin) rotates, reshares or deletes it. The `evidence:admin` scope can manage but cannot read values
  unless it also qualifies through sharing. Every read is audited. Agents should use
  `EVIDENCE_TOKEN=... python3 evidence_install.py run --target . -- <command>`, which injects the secrets shared with the
  project as environment variables without printing them. **Use-only secrets and `vault_send`.** A secret marked **Use only** is never returned to anyone: not by the UI reveal, `vault_get`, or `run`. Agents use it through the `vault_send` MCP tool, which fills `{{NAME}}` placeholders in the URL, headers or body on the server and returns only the response. The URL's host must be on that secret's **Allowed hosts** list (exact names, HTTPS on port 443, no redirects, non-public addresses refused, secret values masked in the response, including their JSON-escaped, URL-encoded, HTML-escaped and base64 forms). Every use is audited as `vault.use` with names, method and host, never the value. Use-only secrets let a person or an AI agent use a password without being handed it. The protection is only as strong as the allowed hosts. Masking matches those common forms only: it cannot catch a value that a host transforms in another way (split, reversed, hashed, or base64 together with other text, as in a Basic `Authorization` header), and it cannot help when a host stores what it receives where the caller can read it. Because the caller chooses what is sent, treat use-only as protection against exposure by accident, not against a determined person with access to such a host. **Back up `VAULT_MASTER_KEY` separately; losing it loses every secret.**
- **Web UI** (`/ui`, enabled when `UI_SESSION_SECRET`, `GOOGLE_CLIENT_ID` and `GOOGLE_CLIENT_SECRET` are set).
  Login is Google OpenID Connect (code + PKCE, verified email required). A Google account may enter only if an admin
  created a user with that email, or it is listed in `ADMIN_EMAILS`. Every user gets **Secrets** (what they own or
  what was shared with them, with **Reveal** and **Copy to clipboard**, plus a **New secret** page with a multi-line value box, description and sharing pickers, and a **Manage** page to share
  or rotate their own) and **Evidence secret**. Values are not in the page HTML; they are fetched on
  click (CSRF-protected, audited as `vault.read`), and Reveal auto-hides after 30 seconds. Admins also get users and
  tokens, projects and members, secret categories, per-member category grants, write-only secret entry, and audit.
  Google setup: create a Web-application OAuth client with redirect URI `<public origin>/ui/callback`.
- **Keeping this repo public.** No instance-specific detail may ever be committed: real hostnames, IPs, deploy
  notes and credentials belong in `.env` or `private/` (both gitignored). `public_safe.py` enforces it through git
  hooks in `.githooks/`: `pre-commit` scans the staged files, `commit-msg` the message, and `pre-push` every commit
  being pushed (so a `--no-verify` commit is still stopped). It refuses private IPs, SSH login targets, private
  keys, internal hostnames, credential assignments and known token formats, and reports the file and rule but never
  the matched text. After cloning, run `git config core.hooksPath .githooks`. Put your own domain and host names,
  one per line, in the gitignored `.public-safe-deny` and the hooks refuse those too. `test_public_safe.py` checks the
  tree and proves the hooks block bad commits and pushes.

## Team use: log entries and "Now" lines

For several people on one project, do not log events in the protocol body. Use `entry_add`
(incident, decision or note) and `now_set` (one line per person), or the project's **Team log** page.
Entries never conflict and do not grow the body; the header shows every Now line and the latest entries.
`entry_list` and `protocol_search` (modes `grep`, `incidents`) search them. Editing or deleting an entry
keeps the previous text in the audit history. The Markdown download contains the body only, not the entries.
