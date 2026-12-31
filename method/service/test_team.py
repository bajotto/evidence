from __future__ import annotations

import asyncio
import json
import os
import threading
import unittest
import uuid
from unittest.mock import patch

from mcp.server.auth.provider import AccessToken
from starlette.testclient import TestClient

from method.service.remote_mcp_server import _protocol_file, create_server, team_section
from method.service.store import AccessDenied, Store

CONNINFO = os.environ.get("EVIDENCE_TEST_CONNINFO")


@unittest.skipUnless(CONNINFO, "set EVIDENCE_TEST_CONNINFO to an isolated PostgreSQL test database")
class TeamLogTests(unittest.TestCase):
    """H8: 30 writers on one project."""

    def setUp(self):
        self.store = Store(CONNINFO)
        self.store.initialize()
        sfx = uuid.uuid4().hex[:8]
        self.slug = f"team-{sfx}"
        self.people = [f"dev{i:02d}-{sfx}" for i in range(30)]
        self.reader = f"reader-{sfx}"
        self.owner = self.people[0]
        for who in self.people + [self.reader]:
            self.store.upsert_user(who, f"{who}@example.test")
        self.store.create_project(self.slug, "Team", "# Team\n\n**Status:** Phase 1\n", self.owner)
        for who in self.people[1:]:
            self.store.add_member(self.slug, who, "editor", self.owner)
        self.store.add_member(self.slug, self.reader, "reader", self.owner)

    def tearDown(self):
        with self.store.connect() as conn:
            conn.execute("DELETE FROM projects WHERE slug = %s", (self.slug,))
            conn.execute("DELETE FROM users WHERE subject = ANY(%s)", (self.people + [self.reader],))

    def test_thirty_simultaneous_writers_lose_nothing(self):
        errors, gate = [], threading.Barrier(30)

        def write(who):
            try:
                gate.wait()
                self.store.add_entry(self.slug, who, "incident", f"failure seen by {who}", "evidence")
                self.store.set_now(self.slug, who, f"working on module of {who}")
            except Exception as exc:  # any failure is a lost write
                errors.append(exc)

        threads = [threading.Thread(target=write, args=(p,)) for p in self.people]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(len(self.store.list_entries(self.slug, self.owner, limit=100)), 30)
        state = self.store.team_state(self.slug, self.owner)
        self.assertEqual((len(state["now"]), state["without_now"]), (30, []))

    def test_a_year_of_entries_leaves_body_alone_and_header_bounded(self):
        before = self.store.get_protocol(self.slug, self.owner)
        for who in self.people:
            self.store.set_now(self.slug, who, "x" * 160)
        with self.store.connect() as conn:  # 30 people x 252 workdays
            conn.execute(
                "INSERT INTO protocol_entries (project_id, author_subject, kind, title, body) "
                "SELECT p.id, %s, 'incident', 'synthetic ' || g || ' ' || repeat('t', 150), repeat('b', 1300) "
                "FROM projects p, generate_series(1, 7560) g WHERE p.slug = %s", (self.owner, self.slug))
        self.store.add_entry(self.slug, self.people[1], "decision", "the newest one")
        after = self.store.get_protocol(self.slug, self.owner)
        self.assertEqual((after["content"], after["revision"]), (before["content"], before["revision"]))
        section = team_section(self.store.team_state(self.slug, self.owner))
        for who in self.people:
            self.assertIn(who.split("@")[0], section)
        self.assertIn("decision: the newest one", section.split("## Latest entries")[1].splitlines()[1])
        header = section + _protocol_file(self.slug, after["content"], "header")
        print(f"\nheader with 30 Now lines and {7561} entries: {len(header)} characters")
        self.assertLess(len(header), 16000, len(header))  # MAX_LIVE_HEADER in protocol-header.sh
        self.assertEqual(len(self.store.list_entries(self.slug, self.owner, pattern="synthetic 7560 ")), 1)

    def test_roles_retries_and_history(self):
        a, b = self.people[1], self.people[2]
        with self.assertRaises(AccessDenied):
            self.store.add_entry(self.slug, self.reader, "note", "no")
        with self.assertRaises(AccessDenied):
            self.store.set_now(self.slug, self.reader, "no")
        with self.assertRaises(AccessDenied):
            self.store.list_entries(self.slug, "stranger")
        with self.assertRaises(ValueError):
            self.store.add_entry(self.slug, a, "bogus", "t")
        first = self.store.add_entry(self.slug, a, "note", "line one\n## forged heading", "body")
        self.assertTrue(self.store.add_entry(self.slug, a, "note", "line one ## forged heading", "body")["duplicate"])
        with self.assertRaises(AccessDenied):  # another editor cannot rewrite it
            self.store.update_entry(self.slug, first["id"], b, "note", "mine", "")
        with self.assertRaises(AccessDenied):
            self.store.delete_entry(self.slug, first["id"], b)
        self.store.update_entry(self.slug, first["id"], a, "decision", "fixed", "new")
        self.store.delete_entry(self.slug, first["id"], self.owner)
        self.assertEqual(self.store.list_entries(self.slug, a), [])
        events = [x for x in self.store.list_audit(self.slug, self.owner) if x["event_type"].startswith("entry.")]
        self.assertEqual([x["event_type"] for x in events], ["entry.deleted", "entry.updated", "entry.added"])
        self.assertEqual(events[0]["details"]["previous"]["body"], "new")
        self.store.set_now(self.slug, a, "x")
        self.store.set_now(self.slug, a, "")
        self.assertEqual(self.store.team_state(self.slug, a)["now"], [])

    def test_agent_path_mcp_tools_and_hook_endpoint(self):
        env = {"MCP_PUBLIC_URL": "https://mcp.example.test/mcp", "MCP_ALLOWED_HOSTS": "testserver"}
        me = self.people[1]
        token = AccessToken(token="t", client_id="c", scopes=["evidence:access"], subject=me, claims={})

        class Verify:
            async def verify_token(self, _):
                return token

        with patch.dict(os.environ, env), patch("method.service.remote_mcp_server.get_access_token", lambda: token):
            app = create_server(self.store, Verify())

            def call(tool, **args):
                out = asyncio.run(app.call_tool(tool, {"project_slug": self.slug, **args}))
                return json.dumps(out, default=lambda o: getattr(o, "text", str(o)))

            call("entry_add", kind="incident", title="queue stalled", body="worker died")
            call("now_set", text="fixing the queue")
            for header in (call("protocol_header"),
                           TestClient(app.streamable_http_app(), base_url="https://testserver").get(
                               f"/api/protocol/header?project={self.slug}", headers={"Authorization": "Bearer t"}).text):
                self.assertIn("queue stalled", header)
                self.assertIn("fixing the queue", header)
                self.assertNotIn("Read the full body before acting", header)
            self.assertIn("queue stalled", call("protocol_search", mode="grep", pattern="worker died"))
            self.assertIn("queue stalled", call("protocol_search", mode="incidents"))
            self.assertIn("queue stalled", call("entry_list", pattern="QUEUE"))


if __name__ == "__main__":
    unittest.main()
