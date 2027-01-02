from __future__ import annotations

import base64
import html
import json
import os
import re
import unittest
import urllib.parse
import uuid

from cryptography.exceptions import InvalidTag

from method.service import vault_crypto
from method.service.store import AccessDenied, ProjectNotFound, Store, normalize_join_key, slug_from_join_key

KEY = base64.b64encode(os.urandom(32)).decode()
CONNINFO = os.environ.get("EVIDENCE_TEST_CONNINFO")


class CryptoTests(unittest.TestCase):
    def setUp(self):
        os.environ["VAULT_MASTER_KEY"] = KEY

    def test_round_trip_and_tamper_rejection(self):
        nonce, blob = vault_crypto.encrypt("s3cret-value", "p:NAME")
        self.assertNotIn(b"s3cret", blob)
        self.assertEqual(vault_crypto.decrypt(nonce, blob, "p:NAME"), "s3cret-value")
        with self.assertRaises(InvalidTag):
            vault_crypto.decrypt(nonce, blob, "p:OTHER")  # AAD binds ciphertext to project+name

    def test_bad_key_fails_fast(self):
        os.environ["VAULT_MASTER_KEY"] = "short"
        with self.assertRaises(RuntimeError):
            vault_crypto.encrypt("x", "a")


class JoinKeyTests(unittest.TestCase):
    def test_ssh_https_and_credentials_normalize_to_one_key(self):
        keys = {normalize_join_key(v) for v in (
            "git@github.com:Acme/Repo.git", "https://github.com/acme/repo", "https://tok:x@github.com/acme/repo.git/")}
        self.assertEqual(keys, {"github.com/acme/repo"})
        self.assertEqual(slug_from_join_key("github.com/acme/repo"), "acme-repo")
        with self.assertRaises(ValueError):
            normalize_join_key("a b")


@unittest.skipUnless(CONNINFO, "set EVIDENCE_TEST_CONNINFO to an isolated PostgreSQL test database")
class JoinAndTokenTests(unittest.TestCase):
    def setUp(self):
        self.store = Store(CONNINFO)
        self.store.initialize()
        self.sfx = uuid.uuid4().hex[:10]
        self.key = f"git.example/org/repo-{self.sfx}"
        self.users = [self.store.create_user(f"u{i}-{self.sfx}@x.test", f"U{i}", True) for i in range(2)]

    def tearDown(self):
        with self.store.connect() as conn:
            conn.execute("DELETE FROM projects WHERE join_key = %s", (self.key,))
            conn.execute("DELETE FROM users WHERE subject = ANY(%s)", ([u["subject"] for u in self.users],))

    def test_last_used_is_refreshed_at_most_every_few_minutes(self):
        tok = self.store.issue_token(self.users[0]["subject"], "throttle", True)
        with self.store.connect() as conn:
            conn.execute("UPDATE user_tokens SET last_used = now() - interval '1 hour' WHERE id = %s", (tok["id"],))
        self.store.resolve_token(tok["token"])  # stale: refreshed
        with self.store.connect() as conn:
            first = conn.execute("SELECT last_used FROM user_tokens WHERE id = %s", (tok["id"],)).fetchone()["last_used"]
        self.store.resolve_token(tok["token"])  # fresh: no write
        with self.store.connect() as conn:
            self.assertEqual(conn.execute("SELECT last_used FROM user_tokens WHERE id = %s", (tok["id"],)).fetchone()["last_used"], first)
            self.assertGreater(first, conn.execute("SELECT now() - interval '1 minute' AS t").fetchone()["t"])

    def test_token_lifecycle_and_admin_gate(self):
        with self.assertRaises(AccessDenied):
            self.store.create_user("a@x.test", "", False)
        tok = self.store.issue_token(self.users[0]["subject"], "laptop", True)
        self.assertEqual(self.store.resolve_token(tok["token"])["subject"], self.users[0]["subject"])
        self.assertIsNone(self.store.resolve_token("evk_wrong"))
        with self.store.connect() as conn:  # only the hash is stored
            stored = conn.execute("SELECT token_hash FROM user_tokens WHERE id = %s", (tok["id"],)).fetchone()
        self.assertNotIn(tok["token"], stored["token_hash"])
        self.store.update_user(self.users[0]["subject"], True, disabled=True)
        self.assertIsNone(self.store.resolve_token(tok["token"]))
        self.store.update_user(self.users[0]["subject"], True, disabled=False)
        self.store.revoke_token(tok["id"], True)
        self.assertIsNone(self.store.resolve_token(tok["token"]))

    def test_join_creates_then_adds_idempotently(self):
        a, b = (u["subject"] for u in self.users)
        first = self.store.join_project(a, self.key, "Repo", "# Repo\n")
        self.assertTrue(first["created"])
        self.assertEqual(first["role"], "owner")
        second = self.store.join_project(b, self.key, "Repo", "# Repo\n")
        self.assertEqual((second["created"], second["role"], second["project_slug"]),
                         (False, "editor", first["project_slug"]))
        again = self.store.join_project(a, self.key, "Repo", "# Repo\n")  # owner is not downgraded
        self.assertEqual(again["role"], "owner")
        self.assertEqual({m["role"] for m in self.store.list_members(first["project_slug"], a)}, {"owner", "editor"})
        self.assertEqual(self.store.vault_list(b, False, first["project_slug"]), [])  # joined, but nothing shared


@unittest.skipUnless(CONNINFO, "set EVIDENCE_TEST_CONNINFO to an isolated PostgreSQL test database")
class VaultStoreTests(unittest.TestCase):
    def setUp(self):
        os.environ["VAULT_MASTER_KEY"] = KEY
        self.store = Store(CONNINFO)
        self.store.initialize()
        sfx = uuid.uuid4().hex[:10]
        self.sfx = sfx
        self.owner, self.powner, self.m1, self.m2, self.direct, self.stranger = (
            self.store.create_user(f"{n}-{sfx}@v.test", n, True)["subject"]
            for n in ("secretowner", "projectowner", "member1", "member2", "direct", "stranger"))
        self.slug_a, self.slug_b = f"va-{sfx}", f"vb-{sfx}"
        self.store.create_project(self.slug_a, "A", "# a\n", self.powner)
        self.store.create_project(self.slug_b, "B", "# b\n", self.owner)
        self.store.add_member(self.slug_a, self.owner, "editor", self.powner)  # may share into A
        self.store.add_member(self.slug_a, self.m1, "reader", self.powner)
        self.store.add_member(self.slug_a, self.m2, "reader", self.powner)
        self.store.add_member(self.slug_b, self.m1, "reader", self.owner)
        self.names = []

    def tearDown(self):
        with self.store.connect() as conn:
            conn.execute("DELETE FROM vault_secrets WHERE name LIKE %s", (f"T{self.sfx}%",))
            conn.execute("DELETE FROM projects WHERE slug = ANY(%s)", ([self.slug_a, self.slug_b, f"vd-{self.sfx}"],))
            conn.execute("DELETE FROM audit_events WHERE project_id IS NULL AND actor_subject IN "
                         "(SELECT subject FROM users WHERE email LIKE %s)", (f"%-{self.sfx}@v.test",))
            conn.execute("DELETE FROM users WHERE email LIKE %s", (f"%-{self.sfx}@v.test",))

    def n(self, suffix):
        return f"T{self.sfx}_{suffix}"

    def test_sharing_rules_projects_users_and_categories(self):
        db, api = self.n("DB"), self.n("API")
        self.store.vault_put(db, "credentials", "pw-123", self.owner, project_slug=self.slug_a)
        self.store.vault_put(api, "api-keys", "sk-456", self.owner)  # private: shared with nobody yet
        self.store.set_member_categories(self.slug_a, self.m1, ["credentials"], self.powner)

        self.assertEqual(self.store.vault_get(db, self.owner), "pw-123")  # owner always
        self.assertEqual(self.store.vault_get(db, self.m1), "pw-123")  # member with the category
        with self.assertRaises(AccessDenied):
            self.store.vault_get(db, self.powner)  # a project owner needs the category like anyone else
        self.store.set_member_categories(self.slug_a, self.powner, ["credentials"], self.powner)
        self.assertEqual(self.store.vault_get(db, self.powner), "pw-123")  # ...and reads it once granted
        for who in (self.m2, self.stranger):  # no category grant / not in the project
            with self.assertRaises(AccessDenied):
                self.store.vault_get(db, who)
        with self.assertRaises(AccessDenied):
            self.store.vault_get(api, self.powner)  # not shared with project A
        with self.assertRaises(AccessDenied):
            self.store.vault_get(db, self.stranger)

        # direct user share ignores categories and projects
        self.store.set_secret_shares(api, [], [self.direct], self.owner)
        self.assertEqual(self.store.vault_get(api, self.direct), "sk-456")
        self.assertEqual([x["name"] for x in self.store.vault_list(self.direct)], [api])
        self.assertEqual(self.store.vault_list(self.stranger), [])

        # one secret, many projects: shared into B as well, project-scoped reads see only that route
        self.store.set_secret_shares(db, [self.slug_a, self.slug_b], [], self.owner)
        self.assertEqual(self.store.vault_get(db, self.m1, self.slug_a), "pw-123")
        self.assertEqual(self.store.vault_get(db, self.m1, self.slug_b), "pw-123")  # in scope of B, readable via A
        with self.assertRaises(AccessDenied):
            self.store.vault_get(api, self.direct, self.slug_b)  # readable by direct share, but not part of project B
        scoped = self.store.vault_list(self.owner, False, self.slug_a)
        self.assertEqual([x["name"] for x in scoped], [db])
        listed = {x["name"]: x for x in self.store.vault_list(self.owner)}
        self.assertEqual(sorted(listed[db]["projects"]), sorted([self.slug_a, self.slug_b]))
        self.assertEqual((listed[api]["projects"], listed[api]["users"]), ([], 1))

    def test_default_categories_apply_to_new_projects_and_stay_editable(self):
        slug = f"vd-{self.sfx}"
        before = [c["name"] for c in self.store.list_categories() if c["default_on_create"]]
        self.store.set_default_categories(["env", "infra"], self.owner)
        try:
            self.store.create_project(slug, "D", "# d\n", self.owner)
        finally:
            self.store.set_default_categories(before, self.owner)
        self.assertEqual(sorted(c["category"] for c in self.store.project_category_shares(slug)), ["env", "infra"])
        self.store.set_project_categories(slug, ["env"], self.owner)  # editable after the add
        self.assertEqual([c["category"] for c in self.store.project_category_shares(slug)], ["env"])
        with self.assertRaises(ValueError):
            self.store.set_default_categories(["nope"], self.owner)

    def test_share_into_project_adds_without_dropping_other_shares(self):
        a, b = self.n("SA"), self.n("SB")
        self.store.vault_put(a, "env", "va", self.owner, project_slug=self.slug_b)
        self.store.vault_put(b, "env", "vb", self.owner)
        self.assertEqual(self.store.vault_list(self.owner, False, self.slug_a), [])  # nothing shared: project reads nothing
        self.store.share_into_project([a, b], self.slug_a, self.owner)
        self.assertEqual(sorted(x["name"] for x in self.store.vault_list(self.owner, False, self.slug_a)), sorted([a, b]))
        self.assertEqual(self.store.vault_get(a, self.owner, self.slug_b), "va")  # earlier share to B kept
        with self.assertRaises(AccessDenied):
            self.store.share_into_project([a], self.slug_a, self.stranger)  # not the secret's owner
        with self.assertRaises(AccessDenied):
            self.store.share_into_project([a], self.slug_b, self.m1)  # reader of B cannot share into it

    def test_share_by_category_covers_present_and_future_secrets_of_the_owner(self):
        old, later, other = self.n("CO"), self.n("CL"), self.n("CX")
        self.store.vault_put(old, "env", "v1", self.owner)
        self.store.vault_put(other, "env", "vx", self.m1)  # someone else's secret in the same category
        self.store.set_project_categories(self.slug_a, ["env"], self.owner)
        self.store.vault_put(later, "env", "v2", self.owner)  # added after the category was shared
        self.assertEqual(sorted(x["name"] for x in self.store.vault_list(self.owner, False, self.slug_a)), sorted([old, later]))
        self.store.set_member_categories(self.slug_a, self.powner, ["env"], self.powner)
        self.assertEqual(self.store.vault_get(later, self.powner, self.slug_a), "v2")  # project owner reads via the granted category
        with self.assertRaises(AccessDenied):
            self.store.vault_get(other, self.powner, self.slug_a)  # not the sharer's secret
        self.store.set_project_categories(self.slug_a, [], self.owner)
        self.assertEqual(self.store.vault_list(self.owner, False, self.slug_a), [])
        with self.assertRaises(AccessDenied):
            self.store.set_project_categories(self.slug_b, ["env"], self.m1)  # reader cannot share into B

    def test_ciphertext_at_rest_audit_and_admin_cannot_read(self):
        name = self.n("AT")
        self.store.vault_put(name, "env", "plain-value-9", self.owner)
        with self.store.connect() as conn:
            row = conn.execute("SELECT ciphertext FROM vault_secrets WHERE name = %s", (name,)).fetchone()
            self.assertNotIn(b"plain-value-9", bytes(row["ciphertext"]))
        with self.assertRaises(AccessDenied):
            self.store.vault_get(name, self.stranger)
        self.assertEqual(len(self.store.vault_list(self.stranger, True)), 0)  # admin flag alone shows nothing readable
        self.assertEqual(len([x for x in self.store.vault_list(self.stranger, True, include_unreadable=True) if x["name"] == name]), 1)
        self.store.vault_get(name, self.owner)
        with self.store.connect() as conn:
            reads = conn.execute("SELECT count(*) AS n FROM audit_events WHERE event_type = 'vault.read' AND actor_subject = %s",
                                 (self.owner,)).fetchone()["n"]
        self.assertGreaterEqual(reads, 1)

    def test_only_the_owner_rotates_shares_or_deletes(self):
        name = self.n("OWN")
        self.assertTrue(self.store.vault_put(name, "env", "v1", self.owner)["created"])
        self.assertEqual(self.store.vault_put(name, "env", "v2", self.owner)["revision"], 2)
        self.assertEqual(self.store.vault_get(name, self.owner), "v2")
        for call in (lambda: self.store.vault_put(name, "env", "hijack", self.m1),
                     lambda: self.store.set_secret_shares(name, [], [self.m1], self.m1),
                     lambda: self.store.vault_delete(name, self.m1)):
            with self.assertRaises(AccessDenied):
                call()
        self.store.vault_delete(name, self.owner)
        self.assertEqual(self.store.vault_list(self.owner), [])

    def test_sharing_is_limited_to_projects_you_own_or_edit_and_preserves_others(self):
        name = self.n("SH")
        self.store.vault_put(name, "env", "v", self.owner)
        with self.assertRaises(AccessDenied):  # m1 is only a reader of B, and not in A as editor
            self.store.vault_put(self.n("X"), "env", "v", self.m1, project_slug=self.slug_b)
        self.store.set_secret_shares(name, [self.slug_a, self.slug_b], [], self.owner)
        # the A project owner shares it nowhere else; project-owner edits must not touch B
        self.store.add_member(self.slug_a, self.powner, "owner", self.powner)
        self.store.set_secret_shares(name, [self.slug_a], [], self.owner, is_admin=False)
        shares = self.store.secret_shares(name, self.owner)
        self.assertEqual(shares["projects"], [self.slug_a])  # owner manages A and B and removed B explicitly
        with self.assertRaises(AccessDenied):
            self.store.set_secret_shares(name, [self.slug_b], [], self.powner)  # powner is not the secret's owner

    def test_update_details_without_touching_the_value_then_rotate(self):
        name = self.n("UPD")
        self.store.vault_put(name, "env", "keep-me", self.owner, description="first")
        out = self.store.vault_update(name, self.owner, category="infra", description="second")
        self.assertEqual((out["value_changed"], out["revision"]), (False, 1))
        self.assertEqual(self.store.vault_get(name, self.owner), "keep-me")
        listed = {x["name"]: x for x in self.store.vault_list(self.owner)}[name]
        self.assertEqual((listed["category"], listed["description"]), ("infra", "second"))
        self.assertEqual(self.store.vault_update(name, self.owner, value="new\nvalue")["revision"], 2)
        self.assertEqual(self.store.vault_get(name, self.owner), "new\nvalue")  # multi-line survives encryption
        with self.assertRaises(AccessDenied):
            self.store.vault_update(name, self.m1, description="not mine")
        with self.assertRaisesRegex(ValueError, "500"):
            self.store.vault_update(name, self.owner, description="x" * 501)

    def test_token_list_shows_all_active_and_only_the_three_newest_revoked_with_last_8_characters(self):
        issued = [self.store.issue_own_token(self.m1, f"t{i}") for i in range(6)]
        for t in issued[:5]:  # revoke the first five, oldest first
            self.store.revoke_own_token(t["id"], self.m1)
        listed = self.store.list_own_tokens(self.m1)
        active = [t for t in listed if not t["revoked_at"]]
        revoked = [t for t in listed if t["revoked_at"]]
        self.assertEqual([t["label"] for t in active], ["t5"])
        self.assertEqual([t["label"] for t in revoked], ["t4", "t3", "t2"])  # most recently revoked first
        self.assertEqual(self.store.count_own_revoked(self.m1), 5)
        by_label = {f"t{i}": t for i, t in enumerate(issued)}
        for t in listed:
            self.assertEqual(t["token_hint"], by_label[t["label"]]["token"][-8:])  # last 8 characters, never more
            self.assertEqual(len(t["token_hint"]), 8)
        extra = [self.store.issue_own_token(self.m1, f"a{i}") for i in range(3)]
        self.assertEqual(sum(1 for t in self.store.list_own_tokens(self.m1) if not t["revoked_at"]), 4)  # every active one stays
        admin_view = self.store.issue_token(self.m2, "by-admin", True)
        self.assertEqual(self.store.list_tokens(self.m2, True)[0]["token_hint"], admin_view["token"][-8:])
        self.assertIsNotNone(extra)

    def test_read_tracking_skips_writes_when_nothing_changed(self):
        slug = self.slug_a
        self.store.touch_read(slug, self.m1, 1, "hook")
        with self.store.connect() as conn:
            conn.execute("UPDATE protocol_reads SET read_at = now() - interval '1 hour' WHERE subject = %s", (self.m1,))
        self.store.touch_read(slug, self.m1, 1, "hook")  # same revision and channel but stale: refreshed
        def read_at():
            with self.store.connect() as conn:
                return conn.execute("SELECT read_at, revision, via FROM protocol_reads WHERE subject = %s", (self.m1,)).fetchone()
        stamped = read_at()
        self.store.touch_read(slug, self.m1, 1, "hook")  # unchanged and fresh: no write
        self.assertEqual(read_at(), stamped)
        self.store.touch_read(slug, self.m1, 2, "hook")  # a new revision is always recorded
        self.assertEqual(read_at()["revision"], 2)
        self.store.touch_read(slug, self.m1, 2, "mcp")  # and so is a new channel
        self.assertEqual(read_at()["via"], "mcp")

    def test_sync_status_tells_who_has_read_the_current_protocol_revision(self):
        slug = self.slug_a  # members: powner (owner), owner (editor), m1 and m2 (readers)
        self.assertEqual({m["status"] for m in self.store.sync_status(slug, self.powner)["members"]}, {"never"})
        self.store.touch_read(slug, self.m1, 1, "mcp")
        self.store.touch_read(slug, self.stranger, 1, "mcp")  # not a member: ignored
        st = self.store.sync_status(slug, self.powner)
        by = {m["email"].split("-")[0]: m for m in st["members"]}
        self.assertEqual((by["member1"]["status"], by["member1"]["via"], by["member1"]["read_revision"]), ("current", "mcp", 1))
        self.assertNotIn("stranger", by)
        self.assertEqual((st["synced"], st["total"], st["current_revision"]), (1, 4, 1))

        self.store.update_protocol(slug, "# changed\n", 1, self.powner, "new revision")  # now everyone is behind or never
        by = {m["email"].split("-")[0]: m for m in self.store.sync_status(slug, self.powner)["members"]}
        self.assertEqual((by["member1"]["status"], by["member1"]["behind"]), ("behind", 1))
        self.assertEqual(by["member2"]["status"], "never")
        self.store.touch_read(slug, self.m1, 2, "web")
        self.store.touch_read(slug, self.m2, 2, "mcp")
        st = self.store.sync_status(slug, self.m1)  # any member may look
        self.assertEqual({m["email"].split("-")[0]: m["status"] for m in st["members"]},
                         {"member1": "current", "member2": "current", "secretowner": "never", "projectowner": "never"})
        self.assertEqual(st["synced"], 2)
        with self.assertRaises(AccessDenied):
            self.store.sync_status(slug, self.stranger)

    def test_self_service_evidence_secret(self):
        issued = self.store.issue_own_token(self.m1, "laptop")
        self.assertEqual(self.store.resolve_token(issued["token"])["subject"], self.m1)
        self.assertEqual(len(self.store.list_own_tokens(self.m1)), 1)
        with self.assertRaises(ProjectNotFound):
            self.store.revoke_own_token(issued["id"], self.m2)  # cannot revoke someone else's
        self.store.revoke_own_token(issued["id"], self.m1)
        self.assertIsNone(self.store.resolve_token(issued["token"]))
        for _ in range(10):
            self.store.issue_own_token(self.m2, "x")
        with self.assertRaisesRegex(ValueError, "10 active"):
            self.store.issue_own_token(self.m2, "one too many")
        self.store.update_user(self.m1, True, disabled=True)
        with self.assertRaises(AccessDenied):
            self.store.issue_own_token(self.m1, "disabled users cannot")


if __name__ == "__main__":
    unittest.main()


class BrokerUnitTests(unittest.TestCase):
    def test_hosts_must_be_exact_dns_names(self):
        from method.service import vault_broker

        self.assertEqual(vault_broker.normalize_hosts([" API.example.com ", "api.example.com"]), ["api.example.com"])
        for bad in ("203.0.113.7", "*.example.com", "example.com/path", "example.com:8443", "localhost", "a b.com"):
            with self.subTest(host=bad), self.assertRaises(ValueError):
                vault_broker.normalize_hosts([bad])

    def test_placeholders_and_fill(self):
        from method.service import vault_broker

        text = "Bearer {{API_TOKEN}} for {{ORG_ID}} and {{API_TOKEN}}"
        self.assertEqual(vault_broker.placeholders(text), {"API_TOKEN", "ORG_ID"})
        self.assertEqual(vault_broker.fill(text, {"API_TOKEN": "t1", "ORG_ID": "o2"}), "Bearer t1 for o2 and t1")

    def test_only_https_default_port_and_no_credentials(self):
        from method.service import vault_broker

        for url in ("http://api.example.com/x", "https://api.example.com:8443/x", "https://u:p@api.example.com/x", "ftp://x.com"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                vault_broker.send("GET", url, {}, "", {})
        with self.assertRaises(ValueError):
            vault_broker.send("TRACE", "https://api.example.com/", {}, "", {})

    def test_non_public_destinations_are_refused(self):
        from method.service import vault_broker

        for host in ("127.0.0.1", "localhost", "::1", "::ffff:127.0.0.1"):
            with self.subTest(host=host), self.assertRaises(ValueError):
                vault_broker.check_destination(host)

    def test_response_is_masked_and_redirects_are_not_followed(self):
        from method.service import vault_broker

        class FakeResponse:
            status = 200
            headers = {"Content-Type": "text/plain"}

            def read(self, n=-1):
                return b"echo: s3cret-token-value and again s3cret-token-value"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class FakeOpener:
            def open(self, request, timeout):
                FakeOpener.seen = request
                return FakeResponse()

        real_opener, real_check = vault_broker.urllib.request.build_opener, vault_broker.check_destination
        vault_broker.urllib.request.build_opener = lambda *handlers: FakeOpener()
        vault_broker.check_destination = lambda host: None
        try:
            out = vault_broker.send("POST", "https://api.example.com/v1", {"Authorization": "Bearer s3cret-token-value"},
                                    "{}", {"API_TOKEN": "s3cret-token-value"})
        finally:
            vault_broker.urllib.request.build_opener, vault_broker.check_destination = real_opener, real_check
        self.assertNotIn("s3cret-token-value", out["body"])
        self.assertIn("[secret API_TOKEN]", out["body"])
        self.assertEqual(FakeOpener.seen.get_header("Authorization"), "Bearer s3cret-token-value")
        self.assertIsNone(vault_broker._NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.test/"))

    def _send_echoing(self, echoed: bytes, value: str) -> dict:
        from method.service import vault_broker

        class FakeResponse:
            status = 200
            headers = {"Content-Type": "text/plain"}

            def read(self, n=-1):
                return echoed[:n] if n >= 0 else echoed

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class FakeOpener:
            def open(self, request, timeout):
                return FakeResponse()

        real_opener, real_check = vault_broker.urllib.request.build_opener, vault_broker.check_destination
        vault_broker.urllib.request.build_opener = lambda *handlers: FakeOpener()
        vault_broker.check_destination = lambda host: None
        try:
            return vault_broker.send("GET", "https://api.example.com/v1", {}, "", {"API_TOKEN": value})
        finally:
            vault_broker.urllib.request.build_opener, vault_broker.check_destination = real_opener, real_check

    def test_encoded_echoes_of_a_secret_are_masked(self):
        value = 'dummy/va"lu\\e <&> \u00e9+1'  # every character some encoder rewrites
        quoted = urllib.parse.quote(value, safe="")
        echoes = {
            "plain": value,
            "json": json.dumps(value)[1:-1],
            "json, non-ascii kept": json.dumps(value, ensure_ascii=False)[1:-1],
            "json, slashes escaped": json.dumps(value)[1:-1].replace("/", "\\/"),
            "json, html characters escaped": json.dumps(value)[1:-1].replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"),
            "url": quoted,
            "url, slash kept": urllib.parse.quote(value),
            "url, lowercase hex": re.sub("%[0-9A-F]{2}", lambda m: m.group().lower(), quoted),
            "form": urllib.parse.quote_plus(value),
            "base64": base64.b64encode(value.encode()).decode(),
            "base64url, unpadded": base64.urlsafe_b64encode(value.encode()).decode().rstrip("="),
            "html": html.escape(value),
        }
        for label, echoed in echoes.items():
            with self.subTest(encoding=label):
                out = self._send_echoing(f"<{echoed}>".encode(), value)
                self.assertEqual(out["body"], "<[secret API_TOKEN]>")

    def test_truncation_does_not_leave_part_of_a_secret(self):
        from method.service import vault_broker

        value = "dummy-secret-\u00e9-0123456789"
        limit = vault_broker.MAX_RESPONSE_BYTES
        for kept in (6, 14):  # the second cut falls inside the two bytes of the accented character
            with self.subTest(kept=kept):
                out = self._send_echoing(b"x" * (limit - kept) + value.encode(), value)
                self.assertTrue(out["truncated"])
                self.assertEqual(out["body"], "x" * (limit - kept))


@unittest.skipUnless(CONNINFO, "set EVIDENCE_TEST_CONNINFO to an isolated PostgreSQL test database")
class UseOnlyAndBrokerStoreTests(unittest.TestCase):
    def setUp(self):
        os.environ["VAULT_MASTER_KEY"] = KEY
        self.store = Store(CONNINFO)
        self.store.initialize()
        self.sfx = uuid.uuid4().hex[:10]
        self.owner, self.member, self.stranger = (
            self.store.create_user(f"{n}-{self.sfx}@b.test", n, True)["subject"] for n in ("bowner", "bmember", "bstranger"))
        self.slug = f"bk-{self.sfx}"
        self.store.create_project(self.slug, "Broker", "# b\n", self.owner)
        self.store.add_member(self.slug, self.member, "reader", self.owner)
        self.name = f"TB{self.sfx}_TOKEN"

    def tearDown(self):
        with self.store.connect() as conn:
            conn.execute("DELETE FROM vault_secrets WHERE name LIKE %s", (f"TB{self.sfx}%",))
            conn.execute("DELETE FROM projects WHERE slug = %s", (self.slug,))
            conn.execute("DELETE FROM audit_events WHERE actor_subject IN (SELECT subject FROM users WHERE email LIKE %s)",
                         (f"%-{self.sfx}@b.test",))
            conn.execute("DELETE FROM users WHERE email LIKE %s", (f"%-{self.sfx}@b.test",))

    def test_use_only_value_is_never_returned_but_is_listed_and_sendable(self):
        self.store.vault_put(self.name, "credentials", "use-only-value-1", self.owner, description="",
                             use_only=True, allowed_hosts=["api.example.com"])
        with self.assertRaises(AccessDenied):
            self.store.vault_get(self.name, self.owner)  # owner too: no reveal path at all
        listed = [s for s in self.store.vault_list(self.owner) if s["name"] == self.name][0]
        self.assertTrue(listed["use_only"])
        self.assertEqual(listed["allowed_hosts"], ["api.example.com"])

    def test_send_fills_the_secret_only_for_an_allowed_host_and_audits_without_the_value(self):
        from method.service import vault_broker

        self.store.vault_put(self.name, "api-keys", "tok-abc-123", self.owner, allowed_hosts=["api.example.com"])
        self.store.set_secret_shares(self.name, [self.slug], [], self.owner)
        self.store.set_member_categories(self.slug, self.member, ["api-keys"], self.owner)  # reader needs the category
        sent = {}

        def fake_send(method, url, headers, body, values):
            sent.update(method=method, url=url, headers=headers, body=body)
            return {"status": 200, "content_type": "text/plain", "body": "ok", "truncated": False}

        real = vault_broker.send
        vault_broker.send = fake_send
        try:
            out = self.store.vault_send(self.member, "POST", "https://api.example.com/v1/{{%s}}" % self.name,
                                        {"Authorization": "Bearer {{%s}}" % self.name}, '{"x": 1}', self.slug)
        finally:
            vault_broker.send = real
        self.assertEqual(out["status"], 200)
        self.assertEqual(sent["headers"]["Authorization"], "Bearer tok-abc-123")
        self.assertEqual(sent["url"], "https://api.example.com/v1/tok-abc-123")
        with self.store.connect() as conn:
            row = conn.execute("SELECT details FROM audit_events WHERE event_type = 'vault.use' AND project_id = "
                               "(SELECT id FROM projects WHERE slug = %s) ORDER BY id DESC LIMIT 1", (self.slug,)).fetchone()
        self.assertEqual(row["details"]["host"], "api.example.com")
        self.assertNotIn("tok-abc-123", str(row["details"]))

    def test_send_refuses_other_hosts_strangers_and_requests_without_a_secret(self):
        self.store.vault_put(self.name, "api-keys", "tok-xyz-999", self.owner, allowed_hosts=["api.example.com"])
        with self.assertRaises(AccessDenied):
            self.store.vault_send(self.owner, "GET", "https://evil.example.org/?k={{%s}}" % self.name, {}, "")
        with self.assertRaises(AccessDenied):
            self.store.vault_send(self.stranger, "GET", "https://api.example.com/?k={{%s}}" % self.name, {}, "")
        with self.assertRaises(ValueError):
            self.store.vault_send(self.owner, "GET", "https://api.example.com/", {}, "")

    def test_a_secret_without_allowed_hosts_cannot_be_sent_anywhere(self):
        self.store.vault_put(self.name, "api-keys", "tok-none-1", self.owner)
        with self.assertRaises(AccessDenied):
            self.store.vault_send(self.owner, "GET", "https://api.example.com/?k={{%s}}" % self.name, {}, "")

    def test_update_changes_use_only_and_hosts_without_touching_the_value(self):
        self.store.vault_put(self.name, "api-keys", "tok-upd-5", self.owner)
        self.store.vault_update(self.name, self.owner, category="api-keys", use_only=True, allowed_hosts=["api.example.com"])
        listed = [s for s in self.store.vault_list(self.owner) if s["name"] == self.name][0]
        self.assertTrue(listed["use_only"])
        self.assertEqual(listed["allowed_hosts"], ["api.example.com"])
        with self.assertRaises(ValueError):
            self.store.vault_update(self.name, self.owner, category="api-keys", allowed_hosts=["*.example.com"])


@unittest.skipUnless(CONNINFO, "set EVIDENCE_TEST_CONNINFO to an isolated PostgreSQL test database")
class PerPersonLevelTests(unittest.TestCase):
    def setUp(self):
        os.environ["VAULT_MASTER_KEY"] = KEY
        self.store = Store(CONNINFO)
        self.store.initialize()
        self.sfx = uuid.uuid4().hex[:10]
        self.owner, self.member, self.other = (
            self.store.create_user(f"{n}-{self.sfx}@lv.test", n, True)["subject"] for n in ("lvowner", "lvmember", "lvother"))
        self.slug = f"lv-{self.sfx}"
        self.store.create_project(self.slug, "Levels", "# l\n", self.owner)
        self.store.add_member(self.slug, self.member, "reader", self.owner)
        self.store.add_member(self.slug, self.other, "reader", self.owner)
        self.name = f"TL{self.sfx}_KEY"
        self.store.vault_put(self.name, "api-keys", "lv-secret-7", self.owner, project_slug=self.slug)
        self.store.set_member_categories(self.slug, self.member, ["api-keys"], self.owner)
        self.store.set_member_categories(self.slug, self.other, ["api-keys"], self.owner)

    def tearDown(self):
        with self.store.connect() as conn:
            conn.execute("DELETE FROM vault_secrets WHERE name LIKE %s", (f"TL{self.sfx}%",))
            conn.execute("DELETE FROM projects WHERE slug = %s", (self.slug,))
            conn.execute("DELETE FROM audit_events WHERE actor_subject IN (SELECT subject FROM users WHERE email LIKE %s)",
                         (f"%-{self.sfx}@lv.test",))
            conn.execute("DELETE FROM users WHERE email LIKE %s", (f"%-{self.sfx}@lv.test",))

    def test_blocked_person_loses_access_a_category_grants_to_others(self):
        self.assertEqual(self.store.vault_get(self.name, self.member, self.slug), "lv-secret-7")
        self.store.set_secret_levels(self.name, {self.member: "none"}, self.owner)
        with self.assertRaises(AccessDenied):
            self.store.vault_get(self.name, self.member, self.slug)
        self.assertEqual(self.store.vault_get(self.name, self.other, self.slug), "lv-secret-7")  # visible to the other
        self.assertEqual([x["name"] for x in self.store.vault_list(self.member, False, self.slug)], [])

    def test_use_level_sends_but_never_reveals_and_default_restores_the_category_rule(self):
        self.store.set_secret_levels(self.name, {self.other: "use"}, self.owner)
        with self.assertRaises(AccessDenied):
            self.store.vault_get(self.name, self.other, self.slug)
        listed = {x["name"]: x for x in self.store.vault_list(self.other, False, self.slug)}
        self.assertEqual(listed[self.name]["access"], "use")
        self.store.set_secret_levels(self.name, {self.other: "default"}, self.owner)
        self.assertEqual(self.store.vault_get(self.name, self.other, self.slug), "lv-secret-7")

    def test_reveal_level_grants_without_a_category_and_project_membership_alone_does_not(self):
        outsider = self.store.create_user(f"lvout-{self.sfx}@lv.test", "out", True)["subject"]
        with self.assertRaises(AccessDenied):
            self.store.vault_get(self.name, outsider, self.slug)
        self.store.set_secret_levels(self.name, {outsider: "reveal"}, self.owner)
        self.assertEqual(self.store.vault_get(self.name, outsider), "lv-secret-7")

    def test_only_the_owner_sets_levels_and_unknown_people_are_refused(self):
        with self.assertRaises(AccessDenied):
            self.store.set_secret_levels(self.name, {self.other: "none"}, self.member)
        with self.assertRaises(ValueError):
            self.store.set_secret_levels(self.name, {self.other: "admin"}, self.owner)
        with self.assertRaises(ValueError):
            self.store.set_secret_levels(self.name, {"no-such-subject": "reveal"}, self.owner)

    def test_project_only_share_keeps_each_persons_level(self):
        self.store.set_secret_levels(self.name, {self.member: "none"}, self.owner)
        self.store.set_secret_shares(self.name, [self.slug], None, self.owner)  # project-only change
        self.assertEqual(self.store.secret_shares(self.name, self.owner)["levels"], {self.member: "none"})

    def test_research_access_never_lifts_use_only_or_a_block(self):
        """Sharing between projects must not turn into a way to copy a use-only or blocked secret."""
        guest = self.store.create_user(f"lvguest-{self.sfx}@lv.test", "guest", True)["subject"]
        gslug = f"lvg-{self.sfx}"
        self.store.create_project(gslug, "Guests", "# g\n", self.owner)
        try:
            self.store.add_member(gslug, guest, "reader", self.owner)
            self.store.set_research_targets(gslug, [self.slug], self.owner, True)
            self.assertEqual(self.store.vault_get(self.name, guest, self.slug), "lv-secret-7")
            self.store.vault_update(self.name, self.owner, use_only=True, allowed_hosts=["api.example.com"])
            with self.assertRaises(AccessDenied):
                self.store.vault_get(self.name, guest, self.slug)
            self.store.vault_update(self.name, self.owner, use_only=False)
            self.store.set_secret_levels(self.name, {guest: "none"}, self.owner)
            with self.assertRaises(AccessDenied):
                self.store.vault_get(self.name, guest, self.slug)
        finally:  # before tearDown, which deletes the users this project references
            with self.store.connect() as conn:
                conn.execute("DELETE FROM projects WHERE slug = %s", (gslug,))
