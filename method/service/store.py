from __future__ import annotations

import hashlib
import re
import secrets
import urllib.parse
import uuid
from pathlib import Path

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,62})[a-z0-9]$")
MAX_PROTOCOL_BYTES = 2_000_000
MAX_NOW_CHARS = 160
MAX_ENTRY_BODY = 16_000
ENTRY_KINDS = ("incident", "decision", "note")
LAST_USED_REFRESH_SECONDS = 300
READ_REFRESH_SECONDS = 300


class RevisionConflict(Exception):
    def __init__(self, current_revision: int):
        self.current_revision = current_revision
        super().__init__(f"stale protocol revision; current revision is {current_revision}")


class PhaseGateBlocked(ValueError):
    """The project's phase gate refused a protocol revision (subclasses ValueError so the UI shows it)."""


class ProjectNotFound(Exception):
    pass


class AccessDenied(Exception):
    pass


class Store:
    def __init__(self, conninfo: str):
        self.conninfo = conninfo

    def connect(self):
        return psycopg.connect(self.conninfo, row_factory=dict_row)

    def initialize(self) -> None:
        schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
        with self.connect() as conn:
            for statement in schema.split(";"):
                if statement.strip():
                    conn.execute(statement)

    def upsert_user(self, subject: str, email: str | None) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO users (subject, email) VALUES (%s, %s) "
                "ON CONFLICT (subject) DO UPDATE SET email = COALESCE(EXCLUDED.email, users.email)",
                (subject, email),
            )

    def create_project(self, slug: str, name: str, content: str, actor: str, email: str | None = None) -> dict:
        validate_protocol(content)
        if not SLUG_RE.fullmatch(slug):
            raise ValueError("slug must be 3-64 lowercase letters, digits, or hyphens")
        if not name.strip() or len(name) > 200:
            raise ValueError("name must contain 1-200 characters")
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO users (subject, email) VALUES (%s, %s) "
                "ON CONFLICT (subject) DO UPDATE SET email = COALESCE(EXCLUDED.email, users.email)",
                (actor, email),
            )
            project_id = uuid.uuid4()
            project = conn.execute(
                "INSERT INTO projects (id, slug, name, created_by) VALUES (%s, %s, %s, %s) "
                "RETURNING id, slug, name",
                (project_id, slug, name, actor),
            ).fetchone()
            conn.execute(
                "INSERT INTO project_memberships (project_id, subject, role) VALUES (%s, %s, 'owner')",
                (project_id, actor),
            )
            conn.execute(
                "INSERT INTO protocols (project_id, content, revision, updated_by) VALUES (%s, %s, 1, %s)",
                (project_id, content, actor),
            )
            conn.execute(
                "INSERT INTO protocol_revisions (project_id, revision, content, actor_subject, summary) "
                "VALUES (%s, 1, %s, %s, 'initial import')",
                (project_id, content, actor),
            )
            conn.execute(
                "INSERT INTO audit_events (project_id, actor_subject, event_type, revision) "
                "VALUES (%s, %s, 'protocol.created', 1)",
                (project_id, actor),
            )
            # startup default: the new project takes the creator's secrets in the default categories
            conn.execute(
                "INSERT INTO project_category_shares (project_id, category_id, owner_subject) "
                "SELECT %s, id, %s FROM secret_categories WHERE default_on_create",
                (project_id, actor),
            )
        return {**project, "id": str(project["id"]), "revision": 1}

    def list_projects(self, subject: str, is_admin: bool = False) -> list[dict]:
        query = (
            "SELECT p.id, p.slug, p.name, m.role, d.revision, d.updated_at "
            "FROM projects p JOIN protocols d ON d.project_id = p.id "
            "LEFT JOIN project_memberships m ON m.project_id = p.id AND m.subject = %s "
        )
        params: tuple = (subject,)
        if not is_admin:
            query += "WHERE m.subject IS NOT NULL "
        query += "ORDER BY p.slug"
        with self.connect() as conn:
            rows = conn.execute(query, params).fetchall()
        return [{**row, "id": str(row["id"])} for row in rows]

    def get_protocol(self, slug: str, subject: str, is_admin: bool = False, research: bool = False) -> dict:
        """research=True also lets members of a project granted research access read it (read-only callers only)."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT p.id, p.slug, p.name, d.content, d.revision, d.updated_at, m.role "
                "FROM projects p JOIN protocols d ON d.project_id = p.id "
                "LEFT JOIN project_memberships m ON m.project_id = p.id AND m.subject = %s "
                "WHERE p.slug = %s",
                (subject, slug),
            ).fetchone()
            if row is None:
                raise ProjectNotFound("project not found")
            if not is_admin and row["role"] is None and not (
                    research and self._research_allowed(conn, subject, row["id"])):
                raise AccessDenied("project access denied")
        return {**row, "id": str(row["id"])}

    def _research_allowed(self, conn, subject: str, target_id) -> bool:
        return conn.execute(
            "SELECT 1 FROM project_research_access r JOIN project_memberships m "
            "ON m.project_id = r.project_id AND m.subject = %s WHERE r.target_project_id = %s",
            (subject, target_id)).fetchone() is not None

    def research_projects(self, subject: str) -> list[dict]:
        """Projects the subject may read only through research access (not ones they belong to)."""
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT DISTINCT t.slug, t.name, d.revision FROM project_memberships m "
                "JOIN project_research_access r ON r.project_id = m.project_id "
                "JOIN projects t ON t.id = r.target_project_id JOIN protocols d ON d.project_id = t.id "
                "WHERE m.subject = %s AND NOT EXISTS (SELECT 1 FROM project_memberships x "
                "WHERE x.project_id = t.id AND x.subject = %s) ORDER BY t.slug", (subject, subject)).fetchall()]

    def research_targets(self, slug: str) -> list[str]:
        """Slugs of the projects that members of `slug` may read."""
        with self.connect() as conn:
            return [r["slug"] for r in conn.execute(
                "SELECT t.slug FROM project_research_access r JOIN projects p ON p.id = r.project_id "
                "JOIN projects t ON t.id = r.target_project_id WHERE p.slug = %s ORDER BY t.slug", (slug,)).fetchall()]

    def set_research_targets(self, slug: str, targets: list[str], actor: str, is_admin: bool = False) -> list[str]:
        """Replace the projects `slug` may read. Admin only: it widens who can see other projects' data."""
        if not is_admin:
            raise AccessDenied("only admins can grant cross-project access")
        wanted = sorted(set(targets) - {slug})
        with self.connect() as conn:
            self._ensure_user(conn, actor)
            rows = conn.execute("SELECT id, slug FROM projects WHERE slug = ANY(%s)", ([slug, *wanted],)).fetchall()
            ids = {r["slug"]: r["id"] for r in rows}
            if slug not in ids or set(wanted) - set(ids):
                raise ProjectNotFound("project not found")
            conn.execute("DELETE FROM project_research_access WHERE project_id = %s", (ids[slug],))
            for t in wanted:
                conn.execute("INSERT INTO project_research_access (project_id, target_project_id) VALUES (%s, %s)",
                             (ids[slug], ids[t]))
            conn.execute("INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                         "VALUES (%s, %s, 'project.research_access_set', %s)", (ids[slug], actor, Jsonb({"targets": wanted})))
        return wanted

    def update_protocol(
        self,
        slug: str,
        content: str,
        expected_revision: int,
        actor: str,
        summary: str,
        email: str | None = None,
    ) -> dict:
        validate_protocol(content)
        if not summary.strip() or len(summary) > 500:
            raise ValueError("summary must contain 1-500 characters")
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO users (subject, email) VALUES (%s, %s) "
                "ON CONFLICT (subject) DO UPDATE SET email = COALESCE(EXCLUDED.email, users.email)",
                (actor, email),
            )
            project = conn.execute(
                "SELECT p.id, m.role FROM projects p "
                "LEFT JOIN project_memberships m ON m.project_id = p.id AND m.subject = %s "
                "WHERE p.slug = %s",
                (actor, slug),
            ).fetchone()
            if project is None:
                raise ProjectNotFound("project not found")
            if project["role"] not in {"owner", "editor"}:
                raise AccessDenied("project edit access denied")
            current = conn.execute(
                "SELECT revision FROM protocols WHERE project_id = %s FOR UPDATE",
                (project["id"],),
            ).fetchone()
            if current is None:
                raise ProjectNotFound("protocol not found")
            if current["revision"] != expected_revision:
                raise RevisionConflict(current["revision"])
            revision = expected_revision + 1
            self._enforce_phase_gate(conn, project["id"], content, revision, actor)
            conn.execute(
                "UPDATE protocols SET content = %s, revision = %s, updated_by = %s, updated_at = now() "
                "WHERE project_id = %s",
                (content, revision, actor, project["id"]),
            )
            conn.execute(
                "INSERT INTO protocol_revisions (project_id, revision, content, actor_subject, summary) "
                "VALUES (%s, %s, %s, %s, %s)",
                (project["id"], revision, content, actor, summary.strip()),
            )
            conn.execute(
                "INSERT INTO audit_events (project_id, actor_subject, event_type, revision, details) "
                "VALUES (%s, %s, 'protocol.updated', %s, %s)",
                (project["id"], actor, revision, Jsonb({"summary": summary.strip()})),
            )
        return {"project_slug": slug, "revision": revision}

    def _enforce_phase_gate(self, conn, project_id, content: str, revision: int, actor: str) -> None:
        """Called inside update_protocol's transaction, after the protocols row is locked.
        Phase moves: same phase passes, +1 needs the latest decision for the current phase to be an approval
        recorded at or after the revision that entered it, a jump is refused, a regression is allowed and audited."""
        gate = conn.execute(
            "SELECT phase_gate, gate_phase, gate_phase_revision FROM projects WHERE id = %s FOR UPDATE",
            (project_id,),
        ).fetchone()
        if not gate["phase_gate"]:
            return
        new, current = declared_phase(content), gate["gate_phase"]
        if new is None:
            raise PhaseGateBlocked("phase gate is on: the protocol must declare its current phase")
        if new > current + 1:
            raise PhaseGateBlocked(f"phase gate: cannot jump from phase {current} to phase {new}")
        if new == current:
            return
        if new == current + 1:
            last = conn.execute(
                "SELECT approved, protocol_revision FROM protocol_approvals "
                "WHERE project_id = %s AND phase_number = %s ORDER BY id DESC LIMIT 1",
                (project_id, current),
            ).fetchone()
            if last is None or not last["approved"] or last["protocol_revision"] < gate["gate_phase_revision"]:
                raise PhaseGateBlocked(
                    f"phase gate: phase {current} has no current approval; an owner must approve it "
                    f"(protocol_approve_phase) before the protocol moves to phase {new}")
        conn.execute("UPDATE projects SET gate_phase = %s, gate_phase_revision = %s WHERE id = %s",
                     (new, revision, project_id))
        conn.execute(
            "INSERT INTO audit_events (project_id, actor_subject, event_type, revision, details) "
            "VALUES (%s, %s, %s, %s, %s)",
            (project_id, actor, "phase.advanced" if new > current else "phase.regressed", revision,
             Jsonb({"from": current, "to": new})),
        )

    def set_phase_gate(self, slug: str, enabled: bool, actor: str) -> dict:
        with self.connect() as conn:
            project = conn.execute(
                "SELECT p.id, m.role FROM projects p "
                "LEFT JOIN project_memberships m ON m.project_id = p.id AND m.subject = %s "
                "WHERE p.slug = %s",
                (actor, slug),
            ).fetchone()
            if project is None:
                raise ProjectNotFound("project not found")
            if project["role"] != "owner":
                raise AccessDenied("only a project owner can change the phase gate")
            protocol = conn.execute(  # same lock order as update_protocol: protocols first, then projects
                "SELECT content, revision FROM protocols WHERE project_id = %s FOR UPDATE", (project["id"],)
            ).fetchone()
            conn.execute("SELECT 1 FROM projects WHERE id = %s FOR UPDATE", (project["id"],))
            phase = None
            if enabled:
                phase = declared_phase(protocol["content"])
                if phase is None:
                    raise PhaseGateBlocked("cannot enable the phase gate: the protocol does not declare a current phase")
            conn.execute(
                "UPDATE projects SET phase_gate = %s, gate_phase = %s, gate_phase_revision = %s WHERE id = %s",
                (enabled, phase, protocol["revision"] if enabled else None, project["id"]),
            )
            conn.execute(
                "INSERT INTO audit_events (project_id, actor_subject, event_type, revision, details) "
                "VALUES (%s, %s, 'phase_gate.changed', %s, %s)",
                (project["id"], actor, protocol["revision"], Jsonb({"enabled": enabled, "phase": phase})),
            )
        return {"project_slug": slug, "phase_gate": enabled, "phase": phase, "revision": protocol["revision"]}

    def record_approval(
        self,
        slug: str,
        phase_number: int,
        expected_revision: int,
        approved: bool,
        note: str,
        actor: str,
    ) -> dict:
        if phase_number < 1 or len(note) > 2000:
            raise ValueError("invalid phase number or note")
        with self.connect() as conn:
            project = conn.execute(
                "SELECT p.id, m.role FROM projects p "
                "LEFT JOIN project_memberships m ON m.project_id = p.id AND m.subject = %s "
                "WHERE p.slug = %s",
                (actor, slug),
            ).fetchone()
            if project is None:
                raise ProjectNotFound("project not found")
            gated = conn.execute("SELECT phase_gate FROM projects WHERE id = %s", (project["id"],)).fetchone()["phase_gate"]
            if project["role"] not in ({"owner"} if gated else {"owner", "editor"}):
                raise AccessDenied("project approval access denied")
            protocol = conn.execute(
                "SELECT revision FROM protocols WHERE project_id = %s FOR UPDATE",
                (project["id"],),
            ).fetchone()
            if protocol is None:
                raise ProjectNotFound("protocol not found")
            if protocol["revision"] != expected_revision:
                raise RevisionConflict(protocol["revision"])
            row = conn.execute(
                "INSERT INTO protocol_approvals "
                "(project_id, phase_number, protocol_revision, actor_subject, approved, note) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id, created_at",
                (project["id"], phase_number, expected_revision, actor, approved, note),
            ).fetchone()
            conn.execute(
                "INSERT INTO audit_events (project_id, actor_subject, event_type, revision, details) "
                "VALUES (%s, %s, 'phase.approval', %s, %s)",
                (project["id"], actor, expected_revision,
                 Jsonb({"phase": phase_number, "approved": approved, "note": note})),
            )
        return {"id": row["id"], "created_at": row["created_at"].isoformat()}

    def add_member(self, slug: str, member_subject: str, role: str, actor: str, is_admin: bool = False) -> dict:
        if role not in {"owner", "editor", "reader"}:
            raise ValueError("role must be owner, editor, or reader")
        if not member_subject or len(member_subject) > 512:
            raise ValueError("member subject must contain 1-512 characters")
        with self.connect() as conn:
            conn.execute("INSERT INTO users (subject) VALUES (%s) ON CONFLICT (subject) DO NOTHING", (actor,))
            project = conn.execute(
                "SELECT p.id, m.role FROM projects p "
                "LEFT JOIN project_memberships m ON m.project_id = p.id AND m.subject = %s "
                "WHERE p.slug = %s FOR UPDATE OF p",
                (actor, slug),
            ).fetchone()
            if project is None:
                raise ProjectNotFound("project not found")
            if not is_admin and project["role"] != "owner":
                raise AccessDenied("only project owners can manage members")
            conn.execute(
                "INSERT INTO users (subject) VALUES (%s) ON CONFLICT (subject) DO NOTHING",
                (member_subject,),
            )
            conn.execute(
                "INSERT INTO project_memberships (project_id, subject, role) VALUES (%s, %s, %s) "
                "ON CONFLICT (project_id, subject) DO UPDATE SET role = EXCLUDED.role",
                (project["id"], member_subject, role),
            )
            conn.execute(
                "INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                "VALUES (%s, %s, 'membership.granted', %s)",
                (project["id"], actor, Jsonb({"subject": member_subject, "role": role})),
            )
        return {"project_slug": slug, "subject": member_subject, "role": role}

    def remove_member(self, slug: str, member_subject: str, actor: str, is_admin: bool = False) -> dict:
        if not member_subject or len(member_subject) > 512:
            raise ValueError("member subject must contain 1-512 characters")
        with self.connect() as conn:
            conn.execute("INSERT INTO users (subject) VALUES (%s) ON CONFLICT (subject) DO NOTHING", (actor,))
            project = conn.execute(
                "SELECT p.id, m.role FROM projects p "
                "LEFT JOIN project_memberships m ON m.project_id = p.id AND m.subject = %s "
                "WHERE p.slug = %s FOR UPDATE OF p",
                (actor, slug),
            ).fetchone()
            if project is None:
                raise ProjectNotFound("project not found")
            if not is_admin and project["role"] != "owner":
                raise AccessDenied("only project owners can manage members")
            member = conn.execute(
                "SELECT role FROM project_memberships WHERE project_id = %s AND subject = %s FOR UPDATE",
                (project["id"], member_subject),
            ).fetchone()
            if member is None:
                raise ProjectNotFound("project member not found")
            if member["role"] == "owner":
                owners = conn.execute(
                    "SELECT count(*) AS count FROM project_memberships "
                    "WHERE project_id = %s AND role = 'owner'",
                    (project["id"],),
                ).fetchone()["count"]
                if owners <= 1:
                    raise ValueError("cannot remove the last project owner")
            conn.execute(
                "INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                "VALUES (%s, %s, 'membership.revoked', %s)",
                (project["id"], actor, Jsonb({"subject": member_subject, "role": member["role"]})),
            )
            conn.execute(
                "DELETE FROM project_memberships WHERE project_id = %s AND subject = %s",
                (project["id"], member_subject),
            )
        return {"project_slug": slug, "subject": member_subject, "removed": True}

    def list_revisions(self, slug: str, subject: str, limit: int = 20, is_admin: bool = False) -> list[dict]:
        project = self.get_protocol(slug, subject, is_admin)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT r.revision, r.actor_subject, u.email AS actor_email, r.summary, r.created_at "
                "FROM protocol_revisions r LEFT JOIN users u ON u.subject = r.actor_subject WHERE r.project_id = %s "
                "ORDER BY r.revision DESC LIMIT %s",
                (uuid.UUID(project["id"]), min(max(limit, 1), 100)),
            ).fetchall()
        return [{**row, "created_at": row["created_at"].isoformat()} for row in rows]

    def get_revision(self, slug: str, revision: int, subject: str, is_admin: bool = False) -> dict:
        project = self.get_protocol(slug, subject, is_admin)
        with self.connect() as conn:
            row = conn.execute(
                "SELECT r.revision, r.content, r.summary, r.created_at, u.email AS actor_email "
                "FROM protocol_revisions r LEFT JOIN users u ON u.subject = r.actor_subject "
                "WHERE r.project_id = %s AND r.revision = %s",
                (uuid.UUID(project["id"]), revision),
            ).fetchone()
        if row is None:
            raise ProjectNotFound("revision not found")
        return {**row, "created_at": row["created_at"].isoformat(), "slug": slug, "name": project["name"], "role": project["role"]}

    def touch_read(self, slug: str, subject: str, revision: int, via: str) -> None:
        """Remember the latest revision a project member read (agents through MCP, people through the web). Non-members are ignored."""
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO protocol_reads (project_id, subject, revision, via) "
                "SELECT p.id, m.subject, %s, %s FROM projects p JOIN project_memberships m ON m.project_id = p.id "
                "WHERE p.slug = %s AND m.subject = %s "
                "ON CONFLICT (project_id, subject) DO UPDATE SET revision = EXCLUDED.revision, via = EXCLUDED.via, read_at = now() "
                "WHERE protocol_reads.revision IS DISTINCT FROM EXCLUDED.revision OR protocol_reads.via IS DISTINCT FROM EXCLUDED.via "
                "OR protocol_reads.read_at < now() - make_interval(secs => %s)",
                (revision, via, slug, subject, READ_REFRESH_SECONDS),
            )

    def sync_status(self, slug: str, subject: str, is_admin: bool = False) -> dict:
        """Per member: has the current protocol revision been read? status is current, behind or never."""
        project = self.get_protocol(slug, subject, is_admin)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT m.subject, u.email, m.role, r.revision, r.via, r.read_at "
                "FROM project_memberships m JOIN users u ON u.subject = m.subject "
                "LEFT JOIN protocol_reads r ON r.project_id = m.project_id AND r.subject = m.subject "
                "WHERE m.project_id = %s ORDER BY lower(u.email)",
                (uuid.UUID(project["id"]),),
            ).fetchall()
        members = []
        for r in rows:
            seen = r["revision"]
            status = "never" if seen is None else "current" if seen >= project["revision"] else "behind"
            members.append({"subject": r["subject"], "email": r["email"], "role": r["role"], "status": status,
                            "read_revision": seen, "behind": 0 if seen is None else max(project["revision"] - seen, 0),
                            "via": r["via"], "read_at": r["read_at"].isoformat() if r["read_at"] else None})
        return {"current_revision": project["revision"], "members": members,
                "synced": sum(1 for m in members if m["status"] == "current"), "total": len(members)}

    def list_members(self, slug: str, subject: str, is_admin: bool = False) -> list[dict]:
        project = self.get_protocol(slug, subject, is_admin)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT m.subject, u.email, m.role, m.created_at "
                "FROM project_memberships m JOIN users u ON u.subject = m.subject "
                "WHERE m.project_id = %s ORDER BY m.role, m.subject",
                (uuid.UUID(project["id"]),),
            ).fetchall()
        return [{**row, "created_at": row["created_at"].isoformat()} for row in rows]

    def list_audit(self, slug: str, subject: str, limit: int = 50, is_admin: bool = False) -> list[dict]:
        project = self.get_protocol(slug, subject, is_admin)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT actor_subject, event_type, revision, details, created_at "
                "FROM audit_events WHERE project_id = %s ORDER BY id DESC LIMIT %s",
                (uuid.UUID(project["id"]), min(max(limit, 1), 100)),
            ).fetchall()
        return [{**row, "created_at": row["created_at"].isoformat()} for row in rows]

    # ---- team log: entries and per-person "Now" lines ----------------------

    def _writer(self, slug: str, actor: str) -> dict:
        project = self.get_protocol(slug, actor)
        if project["role"] not in {"owner", "editor"}:
            raise AccessDenied("project edit access denied")
        return project

    def add_entry(self, slug: str, actor: str, kind: str, title: str, body: str = "") -> dict:
        """Append-only insert: no revision, so concurrent writers never conflict."""
        project = self._writer(slug, actor)
        kind, title, body = _clean_entry(kind, title, body)
        pid = uuid.UUID(project["id"])
        with self.connect() as conn:
            # an agent retrying after a lost response must not log the same thing twice
            conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"entry:{pid}:{actor}",))
            row = conn.execute(
                "SELECT id FROM protocol_entries WHERE project_id = %s AND author_subject = %s AND kind = %s "
                "AND title = %s AND body = %s AND created_at > now() - interval '10 minutes'",
                (pid, actor, kind, title, body)).fetchone()
            if row:
                return {"id": row["id"], "duplicate": True}
            row = conn.execute(
                "INSERT INTO protocol_entries (project_id, author_subject, kind, title, body) "
                "VALUES (%s, %s, %s, %s, %s) RETURNING id", (pid, actor, kind, title, body)).fetchone()
            self._audit_entry(conn, pid, actor, "entry.added", {"id": row["id"], "title": title})
        return {"id": row["id"], "duplicate": False}

    def list_entries(self, slug: str, subject: str, is_admin: bool = False, pattern: str = "", kind: str = "",
                     limit: int = 20, before_id: int | None = None, entry_id: int | None = None) -> list[dict]:
        """Newest first. pattern is a case-insensitive substring of title or body."""
        project = self.get_protocol(slug, subject, is_admin, research=True)
        where, params = ["e.project_id = %s"], [uuid.UUID(project["id"])]
        if pattern:
            like = "%" + pattern.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            where.append("(e.title ILIKE %s OR e.body ILIKE %s)")
            params += [like, like]
        for clause, value in (("e.kind = %s", kind), ("e.id < %s", before_id), ("e.id = %s", entry_id)):
            if value:
                where.append(clause)
                params.append(value)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT e.id, e.kind, e.title, e.body, e.author_subject, u.email AS author_email, e.created_at, e.updated_at "
                "FROM protocol_entries e JOIN users u ON u.subject = e.author_subject "
                f"WHERE {' AND '.join(where)} ORDER BY e.id DESC LIMIT %s", (*params, min(max(limit, 1), 100))).fetchall()
        return [{**r, "created_at": r["created_at"].isoformat(), "updated_at": r["updated_at"].isoformat()} for r in rows]

    def _editable_entry(self, conn, slug: str, entry_id: int, actor: str, is_admin: bool) -> dict:
        row = conn.execute(
            "SELECT e.*, m.role FROM protocol_entries e JOIN projects p ON p.id = e.project_id "
            "LEFT JOIN project_memberships m ON m.project_id = p.id AND m.subject = %s "
            "WHERE p.slug = %s AND e.id = %s FOR UPDATE OF e", (actor, slug, entry_id)).fetchone()
        if row is None:
            raise ProjectNotFound("entry not found")
        if not (is_admin or row["role"] == "owner" or (row["role"] == "editor" and row["author_subject"] == actor)):
            raise AccessDenied("only the author or a project owner can change this entry")
        return row

    def update_entry(self, slug: str, entry_id: int, actor: str, kind: str, title: str, body: str,
                     is_admin: bool = False) -> dict:
        kind, title, body = _clean_entry(kind, title, body)
        with self.connect() as conn:
            old = self._editable_entry(conn, slug, entry_id, actor, is_admin)
            conn.execute("UPDATE protocol_entries SET kind = %s, title = %s, body = %s, updated_at = now() WHERE id = %s",
                         (kind, title, body, entry_id))
            self._audit_entry(conn, old["project_id"], actor, "entry.updated",
                              {"id": entry_id, "previous": {k: old[k] for k in ("kind", "title", "body")}})
        return {"id": entry_id}

    def delete_entry(self, slug: str, entry_id: int, actor: str, is_admin: bool = False) -> dict:
        with self.connect() as conn:
            old = self._editable_entry(conn, slug, entry_id, actor, is_admin)
            conn.execute("DELETE FROM protocol_entries WHERE id = %s", (entry_id,))
            self._audit_entry(conn, old["project_id"], actor, "entry.deleted",  # history is never lost
                              {"id": entry_id, "previous": {k: old[k] for k in ("kind", "title", "body", "author_subject")}})
        return {"id": entry_id, "deleted": True}

    def _audit_entry(self, conn, project_id, actor: str, event: str, details: dict) -> None:
        conn.execute("INSERT INTO audit_events (project_id, actor_subject, event_type, details) VALUES (%s, %s, %s, %s)",
                     (project_id, actor, event, Jsonb(details)))

    def set_now(self, slug: str, actor: str, text: str) -> dict:
        """One line per person; an empty text removes it."""
        pid = uuid.UUID(self._writer(slug, actor)["id"])
        text = " ".join(text.split())
        if len(text) > MAX_NOW_CHARS:
            raise ValueError(f"the Now line must be at most {MAX_NOW_CHARS} characters")
        with self.connect() as conn:
            if text:
                conn.execute(
                    "INSERT INTO protocol_now (project_id, subject, text) VALUES (%s, %s, %s) "
                    "ON CONFLICT (project_id, subject) DO UPDATE SET text = EXCLUDED.text, updated_at = now()",
                    (pid, actor, text))
            else:
                conn.execute("DELETE FROM protocol_now WHERE project_id = %s AND subject = %s", (pid, actor))
        return {"project_slug": slug, "now": text}

    def team_state(self, slug: str, subject: str, is_admin: bool = False, entries: int = 8) -> dict:
        """Now lines of current writers (newest first), who has none, and the latest entries."""
        pid = uuid.UUID(self.get_protocol(slug, subject, is_admin, research=True)["id"])
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT m.subject, u.email, n.text, n.updated_at, "
                "n.updated_at < now() - interval '7 days' AS stale "
                "FROM project_memberships m JOIN users u ON u.subject = m.subject "
                "LEFT JOIN protocol_now n ON n.project_id = m.project_id AND n.subject = m.subject "
                "WHERE m.project_id = %s AND m.role IN ('owner', 'editor') ORDER BY n.updated_at DESC NULLS LAST, u.email",
                (pid,)).fetchall()
        return {
            "now": [{**r, "updated_at": r["updated_at"].isoformat()} for r in rows if r["text"]],
            "without_now": [r["email"] or r["subject"] for r in rows if not r["text"]],
            "entries": self.list_entries(slug, subject, is_admin, limit=entries),
        }

    # ---- users, tokens, join ----------------------------------------------

    def create_user(self, email: str, display_name: str, is_admin: bool) -> dict:
        if not is_admin:
            raise AccessDenied("user management requires evidence:admin scope")
        if not email.strip() or len(email) > 320:
            raise ValueError("email must contain 1-320 characters")
        subject = f"local:{uuid.uuid4()}"
        with self.connect() as conn:
            if conn.execute("SELECT 1 FROM users WHERE lower(email) = lower(%s)", (email.strip(),)).fetchone():
                raise ValueError("a user with this email already exists")
            conn.execute(
                "INSERT INTO users (subject, email, display_name) VALUES (%s, %s, %s)",
                (subject, email.strip(), display_name.strip() or None),
            )
        return {"subject": subject, "email": email.strip(), "display_name": display_name.strip()}

    def login_user(self, email: str, display_name: str, allow_create: bool) -> str | None:
        """Subject for a Google-verified email: an existing enabled user, or a new one when allow_create (admin bootstrap)."""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT subject, disabled FROM users WHERE lower(email) = lower(%s) ORDER BY created_at LIMIT 1",
                (email,),
            ).fetchone()
            if row is not None:
                return None if row["disabled"] else row["subject"]
            if not allow_create:
                return None
            subject = f"local:{uuid.uuid4()}"
            conn.execute("INSERT INTO users (subject, email, display_name) VALUES (%s, %s, %s)",
                         (subject, email, display_name or None))
            return subject

    def list_users(self, is_admin: bool) -> list[dict]:
        if not is_admin:
            raise AccessDenied("user management requires evidence:admin scope")
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT subject, email, display_name, disabled, created_at FROM users ORDER BY created_at"
            ).fetchall()
        return [{**r, "created_at": r["created_at"].isoformat()} for r in rows]

    def update_user(self, subject: str, is_admin: bool, display_name: str | None = None,
                    disabled: bool | None = None) -> dict:
        if not is_admin:
            raise AccessDenied("user management requires evidence:admin scope")
        with self.connect() as conn:
            row = conn.execute(
                "UPDATE users SET display_name = COALESCE(%s, display_name), disabled = COALESCE(%s, disabled) "
                "WHERE subject = %s RETURNING subject, email, display_name, disabled",
                (display_name, disabled, subject),
            ).fetchone()
        if row is None:
            raise ProjectNotFound("user not found")
        return row

    def delete_user(self, subject: str, is_admin: bool) -> dict:
        if not is_admin:
            raise AccessDenied("user management requires evidence:admin scope")
        with self.connect() as conn:
            try:
                deleted = conn.execute("DELETE FROM users WHERE subject = %s RETURNING 1", (subject,)).fetchone()
            except psycopg.errors.ForeignKeyViolation:
                raise ValueError("user authored protocol history; disable the user instead") from None
        if deleted is None:
            raise ProjectNotFound("user not found")
        return {"subject": subject, "deleted": True}

    def issue_token(self, subject: str, label: str, is_admin: bool) -> dict:
        """Returns the plaintext token exactly once; only its SHA-256 is stored."""
        if not is_admin:
            raise AccessDenied("token management requires evidence:admin scope")
        token = "evk_" + secrets.token_urlsafe(32)
        token_id = uuid.uuid4()
        with self.connect() as conn:
            if conn.execute("SELECT 1 FROM users WHERE subject = %s", (subject,)).fetchone() is None:
                raise ProjectNotFound("user not found")
            conn.execute(
                "INSERT INTO user_tokens (id, subject, token_hash, label, token_hint) VALUES (%s, %s, %s, %s, %s)",
                (token_id, subject, _hash_token(token), label[:100], token[-8:]),
            )
        return {"id": str(token_id), "subject": subject, "token": token}

    def list_tokens(self, subject: str, is_admin: bool) -> list[dict]:
        if not is_admin:
            raise AccessDenied("token management requires evidence:admin scope")
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT id, label, token_hint, created_at, last_used, revoked_at FROM user_tokens "
                "WHERE subject = %s ORDER BY created_at",
                (subject,),
            ).fetchall()
        return [{k: (v.isoformat() if hasattr(v, "isoformat") else str(v) if k == "id" else v)
                 for k, v in r.items()} for r in rows]

    def revoke_token(self, token_id: str, is_admin: bool) -> dict:
        if not is_admin:
            raise AccessDenied("token management requires evidence:admin scope")
        with self.connect() as conn:
            row = conn.execute(
                "UPDATE user_tokens SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL RETURNING 1",
                (uuid.UUID(token_id),),
            ).fetchone()
        if row is None:
            raise ProjectNotFound("active token not found")
        return {"id": token_id, "revoked": True}

    def issue_own_token(self, subject: str, label: str) -> dict:
        """A user generates their own Evidence secret (shown once). At most 10 active at a time."""
        with self.connect() as conn:
            user = conn.execute("SELECT disabled FROM users WHERE subject = %s", (subject,)).fetchone()
            if user is None or user["disabled"]:
                raise AccessDenied("user not found or disabled")
            active = conn.execute("SELECT count(*) AS n FROM user_tokens WHERE subject = %s AND revoked_at IS NULL",
                                  (subject,)).fetchone()["n"]
            if active >= 10:
                raise ValueError("you already have 10 active Evidence secrets; revoke one first")
            token, token_id = "evk_" + secrets.token_urlsafe(32), uuid.uuid4()
            conn.execute("INSERT INTO user_tokens (id, subject, token_hash, label, token_hint) VALUES (%s, %s, %s, %s, %s)",
                         (token_id, subject, _hash_token(token), label.strip()[:100], token[-8:]))
            conn.execute("INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                         "VALUES (NULL, %s, 'token.issued', %s)", (subject, Jsonb({"label": label.strip()[:100]})))
        return {"id": str(token_id), "subject": subject, "token": token}

    def list_own_tokens(self, subject: str, recent_revoked: int = 3) -> list[dict]:
        """All active tokens (newest first) plus the most recently revoked few, so the list stays short."""
        everything = self.list_tokens(subject, True)
        active = sorted((t for t in everything if not t["revoked_at"]), key=lambda t: t["created_at"], reverse=True)
        revoked = sorted((t for t in everything if t["revoked_at"]), key=lambda t: t["revoked_at"], reverse=True)
        return active + revoked[:recent_revoked]

    def count_own_revoked(self, subject: str) -> int:
        with self.connect() as conn:
            return conn.execute("SELECT count(*) AS n FROM user_tokens WHERE subject = %s AND revoked_at IS NOT NULL",
                                (subject,)).fetchone()["n"]

    def revoke_own_token(self, token_id: str, subject: str) -> dict:
        with self.connect() as conn:
            row = conn.execute(
                "UPDATE user_tokens SET revoked_at = now() WHERE id = %s AND subject = %s AND revoked_at IS NULL RETURNING 1",
                (uuid.UUID(token_id), subject)).fetchone()
            if row is None:
                raise ProjectNotFound("active token not found")
            conn.execute("INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                         "VALUES (NULL, %s, 'token.revoked', '{}')", (subject,))
        return {"id": token_id, "revoked": True}

    def resolve_token(self, token: str) -> dict | None:
        """Subject and email for an active token of an enabled user, else None."""
        if not token.startswith("evk_"):
            return None
        with self.connect() as conn:
            row = conn.execute(
                "SELECT t.id, t.subject, u.email, (t.last_used IS NULL OR t.last_used < now() - make_interval(secs => %s)) AS stale "
                "FROM user_tokens t JOIN users u ON u.subject = t.subject "
                "WHERE t.token_hash = %s AND t.revoked_at IS NULL AND NOT u.disabled",
                (LAST_USED_REFRESH_SECONDS, _hash_token(token)),
            ).fetchone()
            if row is None:
                return None
            if row["stale"]:  # a commit costs far more than the lookup, so refresh last_used at most every few minutes
                conn.execute("UPDATE user_tokens SET last_used = now() WHERE id = %s", (row["id"],))
            return {"subject": row["subject"], "email": row["email"]}

    def join_project(self, subject: str, join_key: str, name: str, initial_content: str) -> dict:
        """Auto-register: create the project (caller becomes owner) or add the caller as editor.

        Idempotent; an existing membership keeps its role.
        """
        join_key = normalize_join_key(join_key)
        if not name.strip() or len(name) > 200:
            raise ValueError("name must contain 1-200 characters")
        for attempt in range(2):  # second pass handles a concurrent creator winning the unique join_key
            with self.connect() as conn:
                conn.execute("INSERT INTO users (subject) VALUES (%s) ON CONFLICT (subject) DO NOTHING", (subject,))
                project = conn.execute(
                    "SELECT id, slug FROM projects WHERE join_key = %s FOR UPDATE", (join_key,)
                ).fetchone()
                if project is not None:
                    inserted = conn.execute(
                        "INSERT INTO project_memberships (project_id, subject, role) VALUES (%s, %s, 'editor') "
                        "ON CONFLICT DO NOTHING RETURNING 1",
                        (project["id"], subject),
                    ).fetchone()
                    role = conn.execute(
                        "SELECT role FROM project_memberships WHERE project_id = %s AND subject = %s",
                        (project["id"], subject),
                    ).fetchone()["role"]
                    if inserted:
                        conn.execute(
                            "INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                            "VALUES (%s, %s, 'membership.granted', %s)",
                            (project["id"], subject, Jsonb({"subject": subject, "role": "editor", "via": "join"})),
                        )
                    return {"project_slug": project["slug"], "role": role, "created": False}
            slug = slug_from_join_key(join_key, suffix=attempt > 0 or self._slug_taken(join_key))
            try:
                created = self.create_project(slug, name, initial_content, subject)
            except psycopg.errors.UniqueViolation:
                continue
            with self.connect() as conn:
                conn.execute("UPDATE projects SET join_key = %s WHERE id = %s", (join_key, created["id"]))
                conn.execute(
                    "INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                    "VALUES (%s, %s, 'project.autocreated', %s)",
                    (created["id"], subject, Jsonb({"join_key": join_key})),
                )
            return {"project_slug": slug, "role": "owner", "created": True}
        raise RuntimeError("could not register project; retry")

    def _slug_taken(self, join_key: str) -> bool:
        with self.connect() as conn:
            return conn.execute(
                "SELECT 1 FROM projects WHERE slug = %s", (slug_from_join_key(join_key),)
            ).fetchone() is not None

    # ---- vault -------------------------------------------------------------

    def list_categories(self) -> list[dict]:
        with self.connect() as conn:
            return conn.execute("SELECT id, name, description, default_on_create FROM secret_categories ORDER BY name").fetchall()

    def set_default_categories(self, categories: list[str], actor: str) -> list[str]:
        """Replace the set of categories new projects take by default (admin only; callers gate)."""
        with self.connect() as conn:
            found = conn.execute("SELECT name FROM secret_categories WHERE name = ANY(%s)", (list(categories),)).fetchall()
            if len(found) != len(set(categories)):
                raise ValueError("unknown category")
            conn.execute("UPDATE secret_categories SET default_on_create = (name = ANY(%s))", (list(categories),))
            conn.execute("INSERT INTO audit_events (project_id, actor_subject, event_type, details) VALUES (NULL, %s, 'categories.defaults_set', %s)",
                         (actor, Jsonb({"categories": sorted(categories)})))
        return sorted(categories)

    def create_category(self, name: str, description: str = "") -> dict:
        with self.connect() as conn:
            try:
                return conn.execute(
                    "INSERT INTO secret_categories (name, description) VALUES (%s, %s) RETURNING id, name, description",
                    (name, description),
                ).fetchone()
            except psycopg.errors.CheckViolation:
                raise ValueError("category name must be lowercase letters, digits, or hyphens") from None

    def _vault_project(self, conn, slug: str, actor: str, is_admin: bool, need: str) -> dict:
        """need: 'manage' (owner/admin) or 'read' (any member). Returns project row plus readable category ids."""
        conn.execute("INSERT INTO users (subject) VALUES (%s) ON CONFLICT (subject) DO NOTHING", (actor,))
        project = conn.execute(
            "SELECT p.id, m.role FROM projects p "
            "LEFT JOIN project_memberships m ON m.project_id = p.id AND m.subject = %s WHERE p.slug = %s",
            (actor, slug),
        ).fetchone()
        if project is None:
            raise ProjectNotFound("project not found")
        owner = project["role"] == "owner"
        if need == "manage" and not (owner or is_admin):
            raise AccessDenied("only project owners can manage the vault")
        if need == "read" and project["role"] is None and not is_admin:
            raise AccessDenied("project access denied")
        return {**project, "owner": owner}

    def member_category_names(self, slug: str) -> dict[str, set[str]]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT mc.subject, c.name FROM member_categories mc "
                "JOIN secret_categories c ON c.id = mc.category_id "
                "JOIN projects p ON p.id = mc.project_id WHERE p.slug = %s",
                (slug,),
            ).fetchall()
        out: dict[str, set[str]] = {}
        for r in rows:
            out.setdefault(r["subject"], set()).add(r["name"])
        return out

    def set_member_categories(
        self, slug: str, member_subject: str, categories: list[str], actor: str, is_admin: bool = False
    ) -> dict:
        with self.connect() as conn:
            project = self._vault_project(conn, slug, actor, is_admin, "manage")
            if conn.execute(
                "SELECT 1 FROM project_memberships WHERE project_id = %s AND subject = %s",
                (project["id"], member_subject),
            ).fetchone() is None:
                raise ProjectNotFound("project member not found")
            ids = conn.execute(
                "SELECT id FROM secret_categories WHERE name = ANY(%s)", (categories,)
            ).fetchall()
            if len(ids) != len(set(categories)):
                raise ValueError("unknown secret category")
            conn.execute(
                "DELETE FROM member_categories WHERE project_id = %s AND subject = %s",
                (project["id"], member_subject),
            )
            for row in ids:
                conn.execute(
                    "INSERT INTO member_categories (project_id, subject, category_id) VALUES (%s, %s, %s)",
                    (project["id"], member_subject, row["id"]),
                )
            conn.execute(
                "INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                "VALUES (%s, %s, 'vault.grants_set', %s)",
                (project["id"], actor, Jsonb({"subject": member_subject, "categories": sorted(categories)})),
            )
        return {"project_slug": slug, "subject": member_subject, "categories": sorted(categories)}

    # Secrets are independent vault items. Readable by: their owner, users they are shared with directly,
    # and members of projects they are shared with (project owners read all; other members need the category).

    def _access(self, conn, secret: dict, actor: str) -> str:
        """The actor's level on a secret: 'reveal', 'use' or 'none'.

        Order: the owner reveals; an explicit per-person level (secret_user_shares) wins over everything else;
        otherwise a project member reveals when the secret is in one of their projects and their category was granted
        there. Project role no longer grants access by itself. A use-only secret never gives 'reveal'."""
        if secret["owner_subject"] == actor:
            level = "reveal"
        else:
            row = conn.execute("SELECT level FROM secret_user_shares WHERE secret_id = %s AND subject = %s",
                               (secret["id"], actor)).fetchone()
            if row is not None:
                level = row["level"]
            elif conn.execute(
                "SELECT 1 FROM project_secret_scope sp JOIN project_memberships m "
                "ON m.project_id = sp.project_id AND m.subject = %s "
                "WHERE sp.secret_id = %s AND EXISTS ("
                "SELECT 1 FROM member_categories mc WHERE mc.project_id = sp.project_id AND mc.subject = m.subject "
                "AND mc.category_id = %s)",
                (actor, secret["id"], secret["category_id"]),
            ).fetchone() is not None:
                level = "reveal"
            elif conn.execute(  # research access: members of a granted project read what is in the target's scope
                "SELECT 1 FROM project_secret_scope sp JOIN project_research_access r ON r.target_project_id = sp.project_id "
                "JOIN project_memberships m ON m.project_id = r.project_id AND m.subject = %s WHERE sp.secret_id = %s",
                (actor, secret["id"]),
            ).fetchone() is not None:
                level = "reveal"
            else:
                level = "none"
        if secret["use_only"] and level == "reveal":
            level = "use"
        return level

    def _can_read(self, conn, secret: dict, actor: str) -> bool:
        return self._access(conn, secret, actor) == "reveal"

    def _manageable_projects(self, conn, actor: str, is_admin: bool) -> dict:
        """slug -> {id, slug, name} for projects the actor may share secrets into."""
        query = ("SELECT p.id, p.slug, p.name FROM projects p " if is_admin else
                 "SELECT p.id, p.slug, p.name FROM projects p JOIN project_memberships m ON m.project_id = p.id "
                 "AND m.subject = %s AND m.role IN ('owner', 'editor') ")
        rows = conn.execute(query + "ORDER BY p.slug", () if is_admin else (actor,)).fetchall()
        return {r["slug"]: r for r in rows}

    def _secret_row(self, conn, name: str, lock: bool = False):
        return conn.execute("SELECT * FROM vault_secrets WHERE name = %s" + (" FOR UPDATE" if lock else ""),
                            (name,)).fetchone()

    def _ensure_user(self, conn, subject: str) -> None:
        conn.execute("INSERT INTO users (subject) VALUES (%s) ON CONFLICT (subject) DO NOTHING", (subject,))

    def vault_put(self, name: str, category: str, value: str, actor: str, is_admin: bool = False,
                  project_slug: str | None = None, description: str | None = None,
                  use_only: bool | None = None, allowed_hosts: list[str] | None = None) -> dict:
        """Create a secret you own, or rotate one you own (admins may rotate any). Optionally share it into a project."""
        from method.service import vault_broker, vault_crypto

        if not value or len(value.encode()) > 65_536:
            raise ValueError("secret value must contain 1-65536 bytes")
        if description is not None and len(description) > 500:
            raise ValueError("description must be at most 500 characters")
        hosts = vault_broker.normalize_hosts(allowed_hosts) if allowed_hosts is not None else None
        with self.connect() as conn:
            self._ensure_user(conn, actor)
            cat = conn.execute("SELECT id FROM secret_categories WHERE name = %s", (category,)).fetchone()
            if cat is None:
                raise ValueError("unknown secret category")
            project = None
            if project_slug:
                project = self._manageable_projects(conn, actor, is_admin).get(project_slug)
                if project is None:
                    raise AccessDenied("you can only share into projects you own or edit")
            existing = self._secret_row(conn, name, lock=True)
            if existing is not None and existing["owner_subject"] != actor and not is_admin:
                raise AccessDenied("a secret with this name already exists and belongs to someone else")
            secret_id = existing["id"] if existing else uuid.uuid4()
            nonce, blob = vault_crypto.encrypt(value, str(secret_id))
            try:
                if existing:
                    row = conn.execute(
                        "UPDATE vault_secrets SET category_id = %s, nonce = %s, ciphertext = %s, key_version = %s, "
                        "revision = revision + 1, updated_by = %s, updated_at = now(), "
                        "description = COALESCE(%s, description), use_only = COALESCE(%s, use_only), "
                        "allowed_hosts = COALESCE(%s, allowed_hosts) WHERE id = %s RETURNING revision",
                        (cat["id"], nonce, blob, vault_crypto.KEY_VERSION, actor, description, use_only, hosts,
                         secret_id)).fetchone()
                else:
                    row = conn.execute(
                        "INSERT INTO vault_secrets (id, project_id, category_id, name, nonce, ciphertext, key_version, "
                        "updated_by, owner_subject, description, use_only, allowed_hosts) "
                        "VALUES (%s, NULL, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING revision",
                        (secret_id, cat["id"], name, nonce, blob, vault_crypto.KEY_VERSION, actor, actor,
                         (description or "").strip(), bool(use_only), hosts or [])).fetchone()
            except psycopg.errors.CheckViolation:
                raise ValueError("secret name must match [A-Za-z_][A-Za-z0-9_]{0,127}") from None
            if project:
                conn.execute("INSERT INTO secret_project_shares (secret_id, project_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                             (secret_id, project["id"]))
            conn.execute(
                "INSERT INTO audit_events (project_id, actor_subject, event_type, details) VALUES (%s, %s, 'vault.put', %s)",
                (project["id"] if project else None, actor,
                 Jsonb({"name": name, "category": category, "revision": row["revision"], "created": existing is None})))
        return {"name": name, "category": category, "revision": row["revision"], "created": existing is None}

    def secret_exists(self, name: str) -> bool:
        with self.connect() as conn:
            return self._secret_row(conn, name) is not None

    def vault_update(self, name: str, actor: str, is_admin: bool = False, category: str | None = None,
                     description: str | None = None, value: str | None = None,
                     use_only: bool | None = None, allowed_hosts: list[str] | None = None) -> dict:
        """Change a secret's details; the value only changes when a new one is given."""
        from method.service import vault_broker, vault_crypto

        if description is not None and len(description) > 500:
            raise ValueError("description must be at most 500 characters")
        if value is not None and (not value or len(value.encode()) > 65_536):
            raise ValueError("secret value must contain 1-65536 bytes")
        hosts = vault_broker.normalize_hosts(allowed_hosts) if allowed_hosts is not None else None
        with self.connect() as conn:
            sec = self._secret_row(conn, name, lock=True)
            if sec is None or (sec["owner_subject"] != actor and not is_admin):
                raise AccessDenied("secret not found or you are not its owner")
            cat_id = sec["category_id"]
            if category is not None:
                cat = conn.execute("SELECT id FROM secret_categories WHERE name = %s", (category,)).fetchone()
                if cat is None:
                    raise ValueError("unknown secret category")
                cat_id = cat["id"]
            fields, params = ["category_id = %s", "updated_by = %s", "updated_at = now()", "description = %s",
                              "use_only = %s", "allowed_hosts = %s"], [
                cat_id, actor, sec["description"] if description is None else description.strip(),
                sec["use_only"] if use_only is None else bool(use_only), sec["allowed_hosts"] if hosts is None else hosts]
            if value is not None:
                nonce, blob = vault_crypto.encrypt(value, str(sec["id"]))
                fields += ["nonce = %s", "ciphertext = %s", "key_version = %s", "revision = revision + 1"]
                params += [nonce, blob, vault_crypto.KEY_VERSION]
            row = conn.execute(f"UPDATE vault_secrets SET {', '.join(fields)} WHERE id = %s RETURNING revision",
                               (*params, sec["id"])).fetchone()
            conn.execute("INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                         "VALUES (NULL, %s, 'vault.updated', %s)",
                         (actor, Jsonb({"name": name, "value_changed": value is not None, "revision": row["revision"]})))
        return {"name": name, "revision": row["revision"], "value_changed": value is not None}

    def vault_list(self, actor: str, is_admin: bool = False, project_slug: str | None = None,
                   include_unreadable: bool = False) -> list[dict]:
        """Metadata only, never values. Normally just what the actor can read; admins may include everything."""
        with self.connect() as conn:
            project_id = None
            if project_slug:
                project = conn.execute("SELECT id FROM projects WHERE slug = %s", (project_slug,)).fetchone()
                if project is None:
                    raise ProjectNotFound("project not found")
                project_id = project["id"]
            secrets_ = conn.execute(
                "SELECT s.id, s.name, s.category_id, c.name AS category, s.owner_subject, u.email AS owner_email, "
                "s.revision, s.updated_at, s.description, s.use_only, s.allowed_hosts FROM vault_secrets s "
                "JOIN secret_categories c ON c.id = s.category_id "
                "LEFT JOIN users u ON u.subject = s.owner_subject ORDER BY s.name").fetchall()
            out = []
            for sec in secrets_:
                level = self._access(conn, sec, actor)
                readable = level == "reveal"
                shared_projects = [r["slug"] for r in conn.execute(
                    "SELECT p.slug FROM project_secret_scope sp JOIN projects p ON p.id = sp.project_id "
                    "WHERE sp.secret_id = %s ORDER BY p.slug", (sec["id"],)).fetchall()]
                if project_slug and project_slug not in shared_projects:
                    continue
                if level == "none" and not (include_unreadable and is_admin):
                    continue
                users = conn.execute("SELECT count(*) AS n FROM secret_user_shares WHERE secret_id = %s AND level <> 'none'",
                                     (sec["id"],)).fetchone()["n"]
                out.append({"name": sec["name"], "category": sec["category"], "revision": sec["revision"],
                            "description": sec["description"],
                            "owner": sec["owner_email"] or sec["owner_subject"], "mine": sec["owner_subject"] == actor,
                            "projects": shared_projects, "users": users, "readable": readable, "access": level,
                            "use_only": sec["use_only"], "allowed_hosts": list(sec["allowed_hosts"]),
                            "updated_at": sec["updated_at"].isoformat()})
        return out

    def vault_get(self, name: str, actor: str, project_slug: str | None = None) -> str:
        """Decrypt one secret the actor can read; audited. Admin scope does not bypass sharing."""
        from method.service import vault_crypto

        with self.connect() as conn:
            project_id = None
            if project_slug:
                project = conn.execute("SELECT id FROM projects WHERE slug = %s", (project_slug,)).fetchone()
                project_id = project["id"] if project else None
                if project is None:
                    raise AccessDenied("secret not found or not shared with you")
            sec = self._secret_row(conn, name)
            in_scope = sec is not None and (project_id is None or conn.execute(
                "SELECT 1 FROM project_secret_scope WHERE secret_id = %s AND project_id = %s",
                (sec["id"], project_id)).fetchone() is not None)
            if not in_scope or self._access(conn, sec, actor) == "none":
                raise AccessDenied("secret not found or not shared with you")  # same error: no existence oracle
            if self._access(conn, sec, actor) == "use":
                raise AccessDenied("this secret is use-only: its value is never returned; send requests with it through vault_send")
            conn.execute("INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                         "VALUES (%s, %s, 'vault.read', %s)", (project_id, actor, Jsonb({"name": name})))
            return vault_crypto.decrypt(sec["nonce"], sec["ciphertext"], str(sec["id"]))

    def vault_send(self, actor: str, method: str, url: str, headers: dict[str, str], body: str,
                   project_slug: str | None = None) -> dict:
        """Send an HTTPS request with secrets filled in server-side; the caller gets only the response.

        Each {{NAME}} must be a secret the actor can read (and that is in the project, when one is given), and the
        URL's host must be on that secret's allowlist. Audited as vault.use with names, method and host, never values."""
        from method.service import vault_broker, vault_crypto

        names = vault_broker.placeholders(url, body, *headers.keys(), *headers.values())
        if not names:
            raise ValueError("put {{NAME}} where a secret belongs; vault_send only sends requests that use a secret")
        if len(names) > vault_broker.MAX_SECRETS_PER_REQUEST:
            raise ValueError(f"at most {vault_broker.MAX_SECRETS_PER_REQUEST} secrets per request")
        with self.connect() as conn:
            project_id = None
            if project_slug:
                project = conn.execute("SELECT id FROM projects WHERE slug = %s", (project_slug,)).fetchone()
                if project is None:
                    raise AccessDenied("secret not found or not shared with you")
                project_id = project["id"]
            values, rows = {}, {}
            for name in sorted(names):
                sec = self._secret_row(conn, name)
                in_scope = sec is not None and (project_id is None or conn.execute(
                    "SELECT 1 FROM project_secret_scope WHERE secret_id = %s AND project_id = %s",
                    (sec["id"], project_id)).fetchone() is not None)
                if not in_scope or self._access(conn, sec, actor) == "none":
                    raise AccessDenied("secret not found or not shared with you")
                rows[name] = sec
                values[name] = vault_crypto.decrypt(sec["nonce"], sec["ciphertext"], str(sec["id"]))
            url_filled = vault_broker.fill(url, values)
            host = (urllib.parse.urlsplit(url_filled).hostname or "").lower()
            for name, sec in rows.items():
                if host not in sec["allowed_hosts"]:
                    raise AccessDenied(f"secret {name} may not be sent to this host")
            conn.execute("INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                         "VALUES (%s, %s, 'vault.use', %s)",
                         (project_id, actor, Jsonb({"names": sorted(names), "method": method, "host": host})))
        return vault_broker.send(method, url_filled, {k: vault_broker.fill(v, values) for k, v in headers.items()},
                                 vault_broker.fill(body or "", values), values)

    def vault_delete(self, name: str, actor: str, is_admin: bool = False) -> dict:
        with self.connect() as conn:
            sec = self._secret_row(conn, name, lock=True)
            if sec is None:
                raise ProjectNotFound("secret not found")
            if sec["owner_subject"] != actor and not is_admin:
                raise AccessDenied("only the owner can delete a secret")
            conn.execute("DELETE FROM vault_secrets WHERE id = %s", (sec["id"],))
            conn.execute("INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                         "VALUES (NULL, %s, 'vault.deleted', %s)", (actor, Jsonb({"name": name})))
        return {"name": name, "deleted": True}

    def list_people(self, actor: str) -> list[dict]:
        """Other active users (for sharing pickers)."""
        with self.connect() as conn:
            return conn.execute("SELECT subject, email, display_name FROM users WHERE NOT disabled AND email IS NOT NULL "
                                "AND subject <> %s ORDER BY lower(email)", (actor,)).fetchall()

    def list_manageable_projects(self, actor: str, is_admin: bool = False) -> list[dict]:
        with self.connect() as conn:
            return [{"slug": p["slug"], "name": p["name"]} for p in self._manageable_projects(conn, actor, is_admin).values()]

    def subjects_for_emails(self, emails: list[str]) -> list[str]:
        if not emails:
            return []
        with self.connect() as conn:
            rows = conn.execute("SELECT subject, lower(email) AS email FROM users WHERE lower(email) = ANY(%s) AND NOT disabled",
                                ([e.strip().lower() for e in emails],)).fetchall()
        missing = {e.strip().lower() for e in emails} - {r["email"] for r in rows}
        if missing:
            raise ValueError(f"unknown or disabled users: {', '.join(sorted(missing))}")
        return [r["subject"] for r in rows]

    def secret_shares(self, name: str, actor: str, is_admin: bool = False) -> dict:
        """Current shares plus what the actor may add; owner or admin only."""
        with self.connect() as conn:
            sec = self._secret_row(conn, name)
            if sec is None or (sec["owner_subject"] != actor and not is_admin):
                raise AccessDenied("secret not found or you are not its owner")
            category = conn.execute("SELECT name FROM secret_categories WHERE id = %s", (sec["category_id"],)).fetchone()["name"]
            projects = [r["slug"] for r in conn.execute(
                "SELECT p.slug FROM secret_project_shares sp JOIN projects p ON p.id = sp.project_id "
                "WHERE sp.secret_id = %s", (sec["id"],)).fetchall()]
            levels = {r["subject"]: r["level"] for r in conn.execute(
                "SELECT subject, level FROM secret_user_shares WHERE secret_id = %s", (sec["id"],)).fetchall()}
            users = sorted(levels)
            manageable = [{"slug": p["slug"], "name": p["name"]} for p in self._manageable_projects(conn, actor, is_admin).values()]
            people = conn.execute("SELECT subject, email, display_name FROM users WHERE NOT disabled AND email IS NOT NULL "
                                  "AND subject <> %s ORDER BY lower(email)", (sec["owner_subject"],)).fetchall()
        return {"name": name, "category": category, "description": sec["description"], "projects": projects, "users": users,
                "levels": levels, "manageable_projects": manageable,
                "people": people, "owner": sec["owner_subject"]}

    def set_secret_shares(self, name: str, project_slugs: list[str], user_subjects: list[str] | None, actor: str,
                          is_admin: bool = False) -> dict:
        """Replace who a secret is shared with. Projects outside the actor's reach are left untouched."""
        with self.connect() as conn:
            sec = self._secret_row(conn, name, lock=True)
            if sec is None or (sec["owner_subject"] != actor and not is_admin):
                raise AccessDenied("secret not found or you are not its owner")
            manageable = self._manageable_projects(conn, actor, is_admin)
            wanted = set(project_slugs)
            outside = wanted - set(manageable)
            if outside:
                raise AccessDenied("you can only share into projects you own or edit")
            managed_ids = [p["id"] for p in manageable.values()]
            conn.execute("DELETE FROM secret_project_shares WHERE secret_id = %s AND project_id = ANY(%s)",
                         (sec["id"], managed_ids))
            for slug in wanted:
                conn.execute("INSERT INTO secret_project_shares (secret_id, project_id) VALUES (%s, %s)",
                             (sec["id"], manageable[slug]["id"]))
            valid = set()
            if user_subjects is not None:  # None: leave people and their levels alone (project-only change)
                valid = {r["subject"] for r in conn.execute(
                    "SELECT subject FROM users WHERE subject = ANY(%s) AND NOT disabled AND subject <> %s",
                    (list(user_subjects), sec["owner_subject"])).fetchall()}
                if valid != set(user_subjects) - {sec["owner_subject"]}:
                    raise ValueError("unknown or disabled user in share list")
                conn.execute("DELETE FROM secret_user_shares WHERE secret_id = %s AND subject <> ALL(%s)",
                             (sec["id"], list(valid) or [""]))
                for subject in valid:  # new people start at 'reveal'; people already listed keep their level
                    conn.execute("INSERT INTO secret_user_shares (secret_id, subject) VALUES (%s, %s) "
                                 "ON CONFLICT DO NOTHING", (sec["id"], subject))
            conn.execute("INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                         "VALUES (NULL, %s, 'vault.shared', %s)",
                         (actor, Jsonb({"name": name, "projects": sorted(wanted), "users": len(valid)})))
        return {"name": name, "projects": sorted(wanted), "users": len(valid)}

    def set_secret_levels(self, name: str, levels: dict[str, str], actor: str, is_admin: bool = False) -> dict:
        """Set each person's level on a secret: reveal, use, none, or default (no row: category rules apply)."""
        allowed = {"reveal", "use", "none", "default"}
        bad = {v for v in levels.values() if v not in allowed}
        if bad:
            raise ValueError("level must be reveal, use, none or default")
        with self.connect() as conn:
            sec = self._secret_row(conn, name, lock=True)
            if sec is None or (sec["owner_subject"] != actor and not is_admin):
                raise AccessDenied("secret not found or you are not its owner")
            subjects = [k for k in levels if k != sec["owner_subject"]]
            if subjects:
                known = {r["subject"] for r in conn.execute("SELECT subject FROM users WHERE subject = ANY(%s)",
                                                            (subjects,)).fetchall()}
                if known != set(subjects):
                    raise ValueError("unknown user in level list")
            for subject in subjects:
                if levels[subject] == "default":
                    conn.execute("DELETE FROM secret_user_shares WHERE secret_id = %s AND subject = %s", (sec["id"], subject))
                else:
                    conn.execute("INSERT INTO secret_user_shares (secret_id, subject, level) VALUES (%s, %s, %s) "
                                 "ON CONFLICT (secret_id, subject) DO UPDATE SET level = EXCLUDED.level",
                                 (sec["id"], subject, levels[subject]))
            conn.execute("INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                         "VALUES (NULL, %s, 'vault.levels', %s)", (actor, Jsonb({"name": name, "changed": len(subjects)})))
        return {"name": name, "changed": len(subjects)}

    def set_project_categories(self, project_slug: str, categories: list[str], actor: str, is_admin: bool = False) -> dict:
        """Make the project take all of the actor's secrets in these categories (present and future). Replaces the actor's choice."""
        with self.connect() as conn:
            project = self._manageable_projects(conn, actor, is_admin).get(project_slug)
            if project is None:
                raise AccessDenied("project not found, or not yours to share into")
            ids = conn.execute("SELECT id, name FROM secret_categories WHERE name = ANY(%s)", (list(categories),)).fetchall()
            if len(ids) != len(set(categories)):
                raise ValueError("unknown category")
            conn.execute("DELETE FROM project_category_shares WHERE project_id = %s AND owner_subject = %s", (project["id"], actor))
            for row in ids:
                conn.execute("INSERT INTO project_category_shares (project_id, category_id, owner_subject) VALUES (%s, %s, %s)",
                             (project["id"], row["id"], actor))
            conn.execute("INSERT INTO audit_events (project_id, actor_subject, event_type, details) VALUES (%s, %s, 'vault.categories_shared', %s)",
                         (project["id"], actor, Jsonb({"categories": sorted(categories)})))
        return {"project": project_slug, "categories": sorted(categories)}

    def project_category_shares(self, project_slug: str) -> list[dict]:
        """[{category, owner_subject, owner}] for a project; metadata only."""
        with self.connect() as conn:
            return [dict(r) for r in conn.execute(
                "SELECT c.name AS category, pc.owner_subject, COALESCE(u.email, pc.owner_subject) AS owner "
                "FROM project_category_shares pc JOIN projects p ON p.id = pc.project_id "
                "JOIN secret_categories c ON c.id = pc.category_id LEFT JOIN users u ON u.subject = pc.owner_subject "
                "WHERE p.slug = %s ORDER BY c.name, owner", (project_slug,)).fetchall()]

    def share_into_project(self, names: list[str], project_slug: str, actor: str, is_admin: bool = False) -> dict:
        """Add existing secrets to one project (keeps their other shares). Owner of each secret, or an admin."""
        with self.connect() as conn:
            project = self._manageable_projects(conn, actor, is_admin).get(project_slug)
            if project is None:
                raise AccessDenied("project not found, or not yours to share into")
            for name in names:
                sec = self._secret_row(conn, name, lock=True)
                if sec is None or (sec["owner_subject"] != actor and not is_admin):
                    raise AccessDenied("secret not found or you are not its owner")
                conn.execute("INSERT INTO secret_project_shares (secret_id, project_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                             (sec["id"], project["id"]))
            conn.execute("INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                         "VALUES (%s, %s, 'vault.shared', %s)", (project["id"], actor, Jsonb({"names": sorted(names)})))
        return {"project": project_slug, "shared": len(names)}

    def unshare_from_project(self, name: str, project_slug: str, actor: str, is_admin: bool = False) -> dict:
        with self.connect() as conn:
            sec = self._secret_row(conn, name, lock=True)
            project = self._manageable_projects(conn, actor, is_admin).get(project_slug)
            if sec is None or project is None or (sec["owner_subject"] != actor and not is_admin):
                raise AccessDenied("secret or project not found, or not yours to change")
            conn.execute("DELETE FROM secret_project_shares WHERE secret_id = %s AND project_id = %s", (sec["id"], project["id"]))
            conn.execute("INSERT INTO audit_events (project_id, actor_subject, event_type, details) "
                         "VALUES (%s, %s, 'vault.unshared', %s)", (project["id"], actor, Jsonb({"name": name})))
        return {"name": name, "project_slug": project_slug, "unshared": True}

def _clean_entry(kind: str, title: str, body: str) -> tuple[str, str, str]:
    title, body = " ".join(title.split()), body.replace("\r\n", "\n").strip()  # one-line titles cannot fake header sections
    if kind not in ENTRY_KINDS:
        raise ValueError("kind must be incident, decision, or note")
    if not 1 <= len(title) <= 200:
        raise ValueError("title must contain 1-200 characters")
    if len(body) > MAX_ENTRY_BODY:
        raise ValueError(f"body exceeds {MAX_ENTRY_BODY} characters")
    return kind, title, body


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def normalize_join_key(value: str) -> str:
    """git remote (ssh or https) or any identifier -> lowercase host/path without credentials or .git."""
    key = value.strip().lower()
    key = re.sub(r"^[a-z+]+://", "", key)
    key = re.sub(r"^[^@/]*@", "", key)  # drop user[:password]@
    key = key.replace(":", "/", 1) if re.match(r"^[^/]+:[^/]", key) else key
    key = re.sub(r"\.git$", "", key.strip("/"))
    if not re.fullmatch(r"[a-z0-9._/-]{3,200}", key):
        raise ValueError("join key must be a repository identifier such as host/org/repo")
    return key


def slug_from_join_key(join_key: str, suffix: bool = False) -> str:
    parts = join_key.split("/")[1:] or join_key.split("/")  # drop host
    base = re.sub(r"[^a-z0-9]+", "-", "-".join(parts)).strip("-")[:56] or "project"
    if suffix:
        base = f"{base[:56]}-{hashlib.sha256(join_key.encode()).hexdigest()[:6]}"
    return base if len(base) >= 3 else base + "-prj"


_HEADER_BLOCK = re.compile(r"<!-- PROTOCOL-HEADER:START -->.*?<!-- PROTOCOL-HEADER:END -->", re.S)


def declared_phase(content: str) -> int | None:
    """The phase a protocol declares, derived exactly as method/protocol-header.sh does: the highest
    'Phase N' in the body's **Status:** paragraph, else the last '### Phase N' heading."""
    text = _HEADER_BLOCK.sub("", content)
    match = re.search(r"^\*\*(?:Status|Estado):?[ \t]*(.*)$", text, re.M | re.I)
    if match:
        continuation = re.split(r"\n\s*\n|\n\*\*[^\n]+", text[match.end():], maxsplit=1)[0]
        nums = re.findall(r"\b(?:Phase|Fase)\s+(\d+)", match.group(1) + " " + continuation, re.I)
        if nums:
            return max(map(int, nums))
    heads = re.findall(r"^###\s+Phase\s+(\d+)", text, re.M | re.I)
    return int(heads[-1]) if heads else None


def validate_protocol(content: str) -> None:
    if not isinstance(content, str) or not content.strip():
        raise ValueError("protocol content must be a non-empty string")
    if len(content.encode("utf-8")) > MAX_PROTOCOL_BYTES:
        raise ValueError(f"protocol content exceeds {MAX_PROTOCOL_BYTES} bytes")
