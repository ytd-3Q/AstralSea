"""Isolated HTTP, storage and key recovery integration tests."""
import contextlib
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


class PhaseTwoTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        for name in ("board.py", "overview.html", "remove_guest_key.py", "config.example.json"):
            shutil.copy(ROOT / name, root)
        spec = importlib.util.spec_from_file_location("isolated_board", root / "board.py")
        self.board = b = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(b)
        with patch.dict(os.environ, {}, clear=True):
            b.apply_config(b.load_config(root / "config.example.json"))
        Path(b.DB_PATH).parent.mkdir()
        Path(b.TOKEN_DIR).mkdir()
        self.auth = {role: secrets.token_hex(24) for role in b.RESIDENTS}
        Path(b.TOKENS_PATH).write_text(json.dumps(self.auth))
        b.init_db()
        b.enroll_guest(self.guest, self.auth[self.guest], b.now()+3600)
        self.logs = io.StringIO()
        capture = contextlib.redirect_stderr(self.logs)
        capture.__enter__()
        self.addCleanup(capture.__exit__, None, None, None)
        self.server = b.ThreadingHTTPServer(("127.0.0.1", 0), b.Handler)
        thread = threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(self.server.shutdown)

    def http(self, role, path, data=None, code=200):
        headers = {}
        if role:
            headers["Authorization"] = "Bearer " + self.auth[role]
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            conn.request("GET" if data is None else "POST", path,
                         None if data is None else json.dumps(data), headers)
            response = conn.getresponse()
            raw = response.read()
            self.assertEqual(response.status, code, (role, path.split("?")[0]))
            return json.loads(raw)
        finally:
            conn.close()

    def sql(self, sql, *args):
        with self.board.LOCK, contextlib.closing(sqlite3.connect(self.board.DB_PATH)) as c, c:
            return c.execute(sql, args).fetchall()

    def proposal(self, role="worker"):
        pid = self.http(role, "/proposals", dict(title="topic", body="discussion",
                        idempotency_key=secrets.token_hex()), 201)["proposal_id"]
        return f"/proposals/{pid}"

    def freeze(self, p):
        through = self.http("admin", p + "/transition", dict(to="summarizing"))["status_event_id"]
        self.http("admin", p + "/summary", dict(body="private-summary",
                  idempotency_key=secrets.token_hex(), through_comment_id=through), 201)
        return self.http("admin", p + "/confirmation", {}, 201)["nonce"]

    def decide(self, p, outcome="approved"):
        return self.http("admin", p + "/decide", dict(nonce=self.freeze(p),
                         outcome=outcome, evidence_ref="chat-ref"), 201)["decision_id"]

    def task(self, **kw):
        return self.http("admin", "/tasks", dict(title="job", goal="work", **kw), 201)["task_id"]

    guest = "guest"

    def raw(self, role, path, method="GET", body=None, code=200, **headers):
        if role:
            headers["Authorization"] = "Bearer " + self.auth[role]
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            conn.request(method, path, body, headers)
            r = conn.getresponse()
            data = r.read()
            self.assertEqual(r.status, code, (path, method))
            return data, r.headers
        finally:
            conn.close()

    def test_overview(self):
        p = self.proposal()
        bad = '<img src=x onerror="alert(1)"><script>throw 1</script>'
        self.sql("update proposals set title=?", bad)
        self.http(self.guest, p+"/read", dict(through_comment_id=1))
        self.decide(p)
        self.task()
        self.http("worker", "/claim", {})
        self.sql("update tasks set lease_until=1,has_progress=1")
        def snapshot():
            return [self.sql("select * from "+t) for t in ("read_cursors", "tasks", "audit")]
        before = snapshot()
        page, headers = self.raw(None, "/")
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertNotIn(bad.encode(), page)
        self.assertIn(b"node.textContent=text", page)
        self.assertIn(b"sessionStorage", page)
        self.assertIn(b"fetch('/overview'", page)
        self.assertNotRegex(page.decode(), "innerHTML|outerHTML|localStorage|document.write|https?://")
        self.http(None, "/overview", code=401)
        self.http(self.guest, "/overview?role=admin", code=400)
        for role in self.auth:
            data = self.http(role, "/overview")
            self.assertEqual(data["proposals"][0]["title"], bad)
            self.assertEqual(data["unread"]["total_unread"],
                             self.http(role, "/has_discussion")["total_unread"])
            self.assertIn(self.guest, [s["role"] for s in data["seats"]])
            if role == self.guest:
                self.assertNotRegex(json.dumps(data), "decision|summary|outcome|confirmed_by|evidence|tasks")
                self.assertEqual(data["unread"]["total_unread"], 0)
            else:
                decision = data["decisions"][0]
                self.assertEqual(decision["outcome"], "approved")
                self.assertEqual("evidence_ref" in decision, role == "admin")
            self.assertEqual("tasks" in data, role in ("admin", "worker"))
        self.assertEqual(snapshot(), before)
        with contextlib.closing(self.board.readonly()) as c:
            with self.assertRaises(sqlite3.OperationalError):
                c.execute("delete from tasks")

    def test_guest_lifecycle(self):
        guest = self.guest
        rotate = "/guests/"+guest+"/rotate"
        revoke = "/guests/"+guest+"/revoke"
        until = self.board.now()+3600
        payload = dict(expires_at=until)
        self.http(None, rotate, payload, 401)
        self.http(guest, rotate, payload, 403)
        self.http("worker", revoke, {}, 403)
        self.http("admin", "/guests/admin/rotate", payload, 404)
        self.http("admin", rotate, dict(expires_at=1), 400)
        self.http(guest, "/overview")
        result = self.http("admin", rotate, payload)
        self.assertEqual(set(result), {"token", "expires_at"})
        self.assertEqual(result["expires_at"], until)
        self.http(guest, "/overview", code=401)
        self.auth["fresh"] = result["token"]
        view = self.http("fresh", "/overview")
        self.sql("update guest_credentials set expires_at=?", self.board.now())
        self.http("fresh", "/overview", code=401)
        self.http("fresh", "/artifacts", code=401)
        self.auth["latest"] = self.http("admin", rotate, payload)["token"]
        self.http("latest", "/proposals")
        self.http("admin", revoke, {})
        self.board.init_db()
        self.assertFalse(self.board.enroll_guest(guest, self.auth[guest], until))
        for stale in (guest, "fresh", "latest"):
            self.http(stale, "/overview", code=401)
        rows = self.sql("select * from guest_audit")
        self.assertEqual([r[1] for r in rows[-3:]], ["rotate", "rotate", "revoke"])
        self.assertTrue(all(len(r)==4 for r in rows))
        self.assertIn("denied", [r[3] for r in rows])
        stored = repr(self.sql("select * from guest_credentials")) + repr(rows) + self.logs.getvalue()+repr(view)
        self.assertFalse(any(t in stored for t in self.auth.values()))

    def test_key_recovery(self):
        import subprocess
        path = Path(self.board.DB_PATH).parent / "authorized_keys"
        keep = b"# guest-tag\nssh-ed25519 AAAA guest-tag-extra\nssh-ed25519 AAAA other guest-tag\n"
        original = keep+b'restrict,command="echo hello" ssh-ed25519 AAAA guest-tag\n'
        path.write_bytes(original)
        args = [sys.executable, str(Path(self.board.BASE)/"remove_guest_key.py"),
                "guest-tag", "--file", str(path)]
        def run(mode):
            return subprocess.check_output(args+[mode])
        self.assertIn(b"matched: 1", run("--dry-run"))
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(list(path.parent.glob("authorized_keys.bak-*")))
        run("--apply")
        self.assertEqual(path.read_bytes(), keep)
        self.assertIn(b"matched: 0", run("--apply"))
        backup, = path.parent.glob("authorized_keys.bak-*")
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)

    def test_artifact_access(self):
        g, url = self.guest, "/artifacts"
        for method, route in [("GET", url), ("POST", url), ("GET", url+"/"+"a"*32),
                              ("DELETE", url+"/"+"a"*32)]:
            self.raw(None, route, method, code=401)
        payload = b"\x00<script>1</script>\xff"
        def put(role, code=201, **kwargs):
            raw, _ = self.raw(role, url, "POST", payload, code, **{"X-Filename":"a%22.bin", **kwargs})
            return json.loads(raw)
        tid = self.task()
        put(g, 403, **{"X-Task-ID":str(tid)})
        put("admin", 404, **{"X-Task-ID":"9999"})
        other = put("worker", **{"X-Task-ID":str(tid)})
        self.assertEqual(other["task_id"], tid)
        mine = put(g)
        self.assertEqual(mine["filename"], "a_.bin")
        self.assertEqual(mine["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(mine["size"], len(payload))
        self.assertEqual(self.http(g, url)["artifacts"], [mine])
        own = url+"/"+mine["id"]
        theirs = url+"/"+other["id"]
        for role in (g, "student", "admin", "worker"):
            blob, h = self.raw(role, own)
            self.assertEqual(blob, payload)
            self.assertEqual(h["Content-Type"], "application/octet-stream")
            self.assertEqual(h["X-Content-Type-Options"], "nosniff")
            self.assertTrue(h["Content-Disposition"].startswith("attachment;"))
            if role != g:
                self.assertEqual(len(self.http(role, url)["artifacts"]), 2)
                self.assertEqual(self.raw(role, theirs)[0], payload)
        self.raw(g, theirs, code=404)
        self.raw(g, theirs, "DELETE", code=404)
        self.raw("student", own, "DELETE", code=403)
        self.raw(g, own, "DELETE")
        self.raw("admin", theirs, "DELETE")
        self.raw(g, own, code=404)
        self.assertEqual(self.http("admin", url)["artifacts"], [])

    def test_artifact_boundaries(self):
        url, g = "/artifacts", self.guest
        for bad in ("../a", "/etc/passwd", "%2e%2e%2fa", "C:%5Ctemp", "a/b"):
            self.raw(g, url, "POST", b"a", 400, **{"X-Filename":bad})
            for method in ("GET","DELETE"):
                self.raw(g, url+"/"+bad, method, code=404)
        headers = {"X-Filename":"upload.html"}
        self.raw(g, url, "POST", b"", 413,
                 **headers, **{"Content-Length":str(self.board.MAX_ARTIFACT+1)})
        raw, _ = self.raw(g, url, "POST", b"a", 201, **headers)
        key = json.loads(raw)["id"]
        self.assertRegex(key, "^[0-9a-f]{32}$")
        root = Path(self.board.DB_PATH).parent/"artifacts"
        path = root/key
        self.assertEqual(root.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        path.write_bytes(b"b")
        self.raw(g, url+"/"+key, code=404)
        outside = root.parent/"outside"
        outside.write_bytes(b"a")
        path.unlink()
        path.symlink_to(outside)
        for method in ("GET", "DELETE"):
            self.raw(g, url+"/"+key, method, code=404)
        self.assertEqual(outside.read_bytes(), b"a")
        self.assertTrue(path.is_symlink())
        moved = root.rename(root.parent/"moved")
        root.symlink_to(moved)
        self.raw(g, url, "POST", b"x", 503, **headers)
        self.assertEqual(len(list(moved.iterdir())), 1)

    def test_two_guests(self):
        b = self.board
        b.CONFIG["seats"].append(dict(role="visitor", guest=True, actor_id="visitor", seat=True))
        b.apply_config(b.CONFIG)
        self.auth["visitor"] = secrets.token_hex(24)
        b.enroll_guest("visitor", self.auth["visitor"], b.now()+100)
        data, _ = self.raw("visitor", "/artifacts", "POST", b"data", 201,
                           **{"X-Filename":"file"})
        path = "/artifacts/" + json.loads(data)["id"]
        self.assertEqual(self.http(self.guest, "/artifacts")["artifacts"], [])
        self.raw(self.guest, path, code=404)
        self.raw(self.guest, path, "DELETE", code=404)
        self.http("admin", "/guests/guest/revoke", {})
        self.assertEqual(self.raw("visitor", path)[0], b"data")
        self.http(self.guest, "/artifacts", code=401)

    def test_init_does_not_restore_revoked_guest(self):
        import subprocess
        b = self.board
        self.http("admin", "/guests/guest/revoke", {})
        args = [sys.executable, str(ROOT/"scripts"/"init_tokens.py"),
                "--config", str(Path(b.BASE)/"config.example.json"), "--force"]
        output = subprocess.check_output(args, env={}).decode()
        self.assertFalse(any(t in output for t in self.auth.values()))
        self.http(self.guest, "/overview", code=401)
        self.assertIsNone(self.sql("select digest from guest_credentials")[0][0])
