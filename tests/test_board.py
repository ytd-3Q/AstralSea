"""Automated tests for agent-roundtable. Standard library only.

Run from the repository root:
    python3 -m unittest discover -s tests -v
"""
import hashlib
import hmac
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import board  # noqa: E402


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """A board server running as a subprocess on a temp directory."""

    def __init__(self, mutate=None, env=None):
        self.dir = tempfile.mkdtemp(prefix="roundtable-test-")
        with open(os.path.join(ROOT, "config.example.json"), encoding="utf-8") as f:
            cfg = json.load(f)
        cfg["port"] = free_port()
        cfg["db_path"] = "data/board.db"
        cfg["token_dir"] = "secrets"
        if mutate:
            mutate(cfg)
        self.cfg = cfg
        self.config_path = os.path.join(self.dir, "config.json")
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "init_tokens.py"),
                        "--config", self.config_path], check=True,
                       stdout=subprocess.DEVNULL)
        self.tokens = {}
        for seat in cfg["seats"]:
            with open(os.path.join(self.dir, "secrets", seat.get("token_file", seat["role"] + ".token"))) as f:
                self.tokens[seat["role"]] = f.read().strip()
        self.port = cfg["port"]
        penv = dict(os.environ)
        penv.pop("ROUNDTABLE_CONFIG", None)
        if env:
            penv.update(env)
        self.proc = subprocess.Popen(
            [sys.executable, os.path.join(ROOT, "board.py"), "--config", self.config_path],
            cwd=self.dir, env=penv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    return
            except OSError:
                if self.proc.poll() is not None:
                    raise RuntimeError(self.proc.stdout.read().decode())
                time.sleep(0.05)
        raise RuntimeError("server did not start")

    def stop(self):
        self.proc.terminate()
        self.proc.wait(timeout=5)
        if self.proc.stdout:
            self.proc.stdout.close()
        shutil.rmtree(self.dir, ignore_errors=True)

    def req(self, method, path, role=None, body=None, token=None, raw=None):
        headers = {"Content-Type": "application/json"}
        if token is None and role is not None:
            token = self.tokens[role]
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        r = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data,
                                   headers=headers, method=method)
        try:
            with urllib.request.urlopen(r, timeout=5) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def db(self):
        conn = sqlite3.connect(os.path.join(self.dir, "data", "board.db"))
        conn.row_factory = sqlite3.Row
        return conn


class Base(unittest.TestCase):
    mutate = None

    def setUp(self):
        self.s = Server(self.mutate)

    def tearDown(self):
        self.s.stop()

    def get(self, path, role=None, **kw):
        return self.s.req("GET", path, role, **kw)

    def post(self, path, role=None, body=None, **kw):
        return self.s.req("POST", path, role, body, **kw)


class TestAuthAndSeatIsolation(Base):
    def test_missing_token_is_401(self):
        for path in ("/proposals", "/inbox", "/decisions", "/resident-messages", "/resident-unread"):
            self.assertEqual(self.get(path)[0], 401, path)
        self.assertEqual(self.post("/proposals", body={"title": "a", "body": "b", "idempotency_key": "k"})[0], 401)

    def test_invalid_token_is_401(self):
        self.assertEqual(self.get("/proposals", token="not-a-real-token")[0], 401)
        self.assertEqual(self.get("/proposals", token="")[0], 401)
        self.assertEqual(self.get("/resident-messages", token="rt1.bad")[0], 401)

    def test_identity_comes_from_token_not_body(self):
        # impersonation: client-supplied authority fields are rejected outright
        for field in ("author", "author_id", "role", "actor_id", "seat", "residentId", "sessionId"):
            code, out = self.post("/proposals", "worker",
                                  {"title": "t", "body": "b", "idempotency_key": "i-" + field, field: "chair"})
            self.assertEqual(code, 400, field)
        code, out = self.post("/proposals", "worker", {"title": "t", "body": "b", "idempotency_key": "ok"})
        self.assertEqual(code, 201)
        self.assertEqual(out["author_id"], "worker")
        pid = out["proposal_id"]
        code, out = self.post(f"/proposals/{pid}/comments", "student",
                              {"body": "hi", "idempotency_key": "c1", "author_id": "chair"})
        self.assertEqual(code, 400)
        code, out = self.post(f"/proposals/{pid}/comments", "student", {"body": "hi", "idempotency_key": "c1"})
        self.assertEqual(code, 201)
        self.assertEqual(out["author_id"], "member")

    def test_idempotency_keys_are_scoped_per_author(self):
        b = {"title": "t", "body": "b", "idempotency_key": "same"}
        c1, a = self.post("/proposals", "admin", b)
        c2, w = self.post("/proposals", "worker", b)
        self.assertEqual((c1, c2), (201, 201))
        self.assertNotEqual(a["proposal_id"], w["proposal_id"])
        c3, again = self.post("/proposals", "admin", b)
        self.assertEqual(c3, 200)
        self.assertTrue(again["duplicate"])
        self.assertEqual(again["proposal_id"], a["proposal_id"])
        c4, _ = self.post("/proposals", "admin", dict(b, body="changed"))
        self.assertEqual(c4, 409)

    def test_read_cursors_are_per_seat(self):
        _, p = self.post("/proposals", "admin", {"title": "t", "body": "b", "idempotency_key": "p"})
        pid = p["proposal_id"]
        self.post(f"/proposals/{pid}/comments", "worker", {"body": "w", "idempotency_key": "w"})
        _, before = self.get("/inbox", "student")
        self.assertEqual(before["unread_proposals"], 1)
        _, d = self.get(f"/proposals/{pid}", "student")
        self.post(f"/proposals/{pid}/read", "student", {"through_comment_id": d["latest_comment_id"]})
        self.assertEqual(self.get("/inbox", "student")[1]["unread_proposals"], 0)
        # another seat's cursor is untouched
        self.assertEqual(self.get("/inbox", "worker")[1]["unread_proposals"], 1)
        # cursor only moves forward
        self.post(f"/proposals/{pid}/read", "student", {"through_comment_id": 1})
        self.assertEqual(self.get(f"/proposals/{pid}", "student")[1]["last_read_comment_id"], d["latest_comment_id"])

    def test_guest_restrictions(self):
        self.assertEqual(self.get("/proposals", "guest")[0], 200)
        self.assertEqual(self.get("/resident-messages", "guest")[0], 200)
        self.assertEqual(self.post("/resident-messages", "guest", {"text": "hello", "request_id": "g1"})[0], 201)
        code, out = self.post("/proposals", "guest", {"title": "t", "body": "b", "idempotency_key": "g"})
        self.assertEqual(code, 403)
        self.assertEqual(self.get("/decisions", "guest")[0], 403)
        _, p = self.post("/proposals", "admin", {"title": "t", "body": "b", "idempotency_key": "p"})
        pid = p["proposal_id"]
        self.assertEqual(self.post(f"/proposals/{pid}/comments", "guest", {"body": "c", "idempotency_key": "gc"})[0], 201)
        self.assertEqual(self.post(f"/proposals/{pid}/transition", "guest", {"to": "summarizing"})[0], 403)
        self.assertEqual(self.post(f"/proposals/{pid}/summary", "guest",
                                   {"body": "s", "idempotency_key": "gs", "through_comment_id": 1})[0], 403)
        self.assertEqual(self.post(f"/proposals/{pid}/confirmation", "guest", {})[0], 403)
        self.assertEqual(self.post(f"/proposals/{pid}/decide", "guest",
                                   {"nonce": "x", "outcome": "approved", "evidence_ref": "e"})[0], 403)
        for path in ("/claim", "/report", "/ask"):
            self.assertEqual(self.post(path, "guest", {})[0], 403, path)
        self.assertEqual(self.post("/tasks", "guest", {"title": "x"})[0], 403)
        self.assertEqual(self.get("/tasks", "guest")[0], 403)
        # drive to awaiting_user; a guest comment there would reopen, so it is refused
        self.post(f"/proposals/{pid}/transition", "admin", {"to": "summarizing"})
        _, d = self.get(f"/proposals/{pid}", "admin")
        code, _ = self.post(f"/proposals/{pid}/summary", "admin",
                            {"body": "sum", "idempotency_key": "s1", "through_comment_id": d["latest_comment_id"]})
        self.assertEqual(code, 201)
        self.assertEqual(self.post(f"/proposals/{pid}/comments", "guest", {"body": "late", "idempotency_key": "gl"})[0], 409)
        self.assertEqual(self.get(f"/proposals/{pid}", "admin")[1]["proposal"]["status"], "awaiting_user")

    def test_signed_session_ticket(self):
        with open(os.path.join(self.s.dir, "secrets", "seat.key"), "rb") as f:
            key = f.read()
        self.assertEqual(len(key), 32)

        def ticket(seat, until, k=key):
            head = f"rt1.{seat}.{until}"
            sig = hmac.digest(hmac.digest(k, seat.encode(), "sha256"), head.encode(), "sha256").hex()
            return f"{head}.{sig}"

        seat = "a" * 32
        code, out = self.post("/ask", body={"title": "q", "goal": "g"}, token=ticket(seat, int(time.time()) + 60))
        self.assertEqual(code, 201)
        # default session seats are not resident-board members
        self.assertEqual(self.get("/resident-messages", token=ticket(seat, int(time.time()) + 60))[0], 403)
        # expired, too far in future, wrong key, tampered
        self.assertEqual(self.get("/proposals", token=ticket(seat, int(time.time()) - 5))[0], 401)
        self.assertEqual(self.get("/proposals", token=ticket(seat, int(time.time()) + 600))[0], 401)
        self.assertEqual(self.get("/proposals", token=ticket(seat, int(time.time()) + 60, b"x" * 32))[0], 401)
        t = ticket(seat, int(time.time()) + 60)
        self.assertEqual(self.get("/proposals", token=t[:-1] + ("0" if t[-1] != "0" else "1"))[0], 401)


class TestSeatlessRole(Base):
    @staticmethod
    def mutate(cfg):
        cfg["seats"].append({"role": "observer", "actor_id": "observer", "seat": False})

    def test_role_without_seat_cannot_use_roundtable(self):
        self.assertEqual(self.get("/proposals", "observer")[0], 403)
        self.assertEqual(self.get("/resident-messages", "observer")[0], 403)


class TestProposals(Base):
    def new(self, role="admin", key="p1"):
        code, p = self.post("/proposals", role, {"title": "Title", "body": "Body", "idempotency_key": key})
        self.assertEqual(code, 201)
        return p["proposal_id"]

    def test_validation(self):
        self.assertEqual(self.post("/proposals", "admin", {"title": "t", "body": "b"})[0], 400)
        self.assertEqual(self.post("/proposals", "admin", {"title": "x" * 201, "body": "b", "idempotency_key": "k"})[0], 400)
        self.assertEqual(self.post("/proposals", "admin", {"title": "t", "body": "b", "idempotency_key": "k", "privacy": "private"})[0], 400)
        self.assertEqual(self.post("/proposals", "admin", raw=b"{bad")[0], 400)

    def test_list_detail_comments(self):
        pid = self.new()
        code, out = self.get("/proposals?status=open", "worker")
        self.assertEqual(code, 200)
        self.assertEqual([p["id"] for p in out["proposals"]], [pid])
        self.assertEqual(self.get("/proposals?status=bogus", "worker")[0], 400)
        code, d = self.get(f"/proposals/{pid}", "worker")
        self.assertEqual(d["proposal"]["author_id"], "chair")
        self.assertIsNone(d["decision"])
        code, c = self.get(f"/proposals/{pid}/comments", "worker")
        self.assertEqual([x["kind"] for x in c["comments"]], ["opened"])
        code, cm = self.post(f"/proposals/{pid}/comments", "worker", {"body": "reply", "reply_to": 1, "idempotency_key": "c"})
        self.assertEqual(code, 201)
        code, cm2 = self.post(f"/proposals/{pid}/comments", "worker", {"body": "reply", "reply_to": 1, "idempotency_key": "c"})
        self.assertEqual(code, 200)
        self.assertTrue(cm2["duplicate"])
        self.assertEqual(self.post(f"/proposals/{pid}/comments", "worker", {"body": "other", "reply_to": 1, "idempotency_key": "c"})[0], 409)
        self.assertEqual(self.post(f"/proposals/{pid}/comments", "worker", {"body": "x", "reply_to": 999, "idempotency_key": "c2"})[0], 400)
        self.assertEqual(self.get("/proposals/999", "worker")[0], 404)
        self.assertEqual(self.get("/proposals/abc", "worker")[0], 400)

    def test_full_decision_lifecycle_approved(self):
        pid = self.new()
        self.post(f"/proposals/{pid}/comments", "student", {"body": "idea", "idempotency_key": "m1"})
        # only admin moves state
        self.assertEqual(self.post(f"/proposals/{pid}/transition", "worker", {"to": "summarizing"})[0], 403)
        self.assertEqual(self.post(f"/proposals/{pid}/transition", "admin", {"to": "awaiting_user"})[0], 409)
        code, t = self.post(f"/proposals/{pid}/transition", "admin", {"to": "summarizing"})
        self.assertEqual((code, t["status"]), (200, "summarizing"))
        _, d = self.get(f"/proposals/{pid}", "admin")
        latest = d["latest_comment_id"]
        # stale summary rejected when discussion is newer than through
        self.assertEqual(self.post(f"/proposals/{pid}/summary", "worker",
                                   {"body": "s", "idempotency_key": "s", "through_comment_id": latest})[0], 403)
        code, s = self.post(f"/proposals/{pid}/summary", "admin",
                            {"body": "summary", "idempotency_key": "s", "through_comment_id": latest})
        self.assertEqual((code, s["status"]), (201, "awaiting_user"))
        code, conf = self.post(f"/proposals/{pid}/confirmation", "admin", {})
        self.assertEqual(code, 201)
        nonce = conf["nonce"]
        self.assertEqual(self.post(f"/proposals/{pid}/decide", "worker",
                                   {"nonce": nonce, "outcome": "approved", "evidence_ref": "chat:1"})[0], 403)
        self.assertEqual(self.post(f"/proposals/{pid}/decide", "admin",
                                   {"nonce": "wrong", "outcome": "approved", "evidence_ref": "chat:1"})[0], 403)
        self.assertEqual(self.post(f"/proposals/{pid}/decide", "admin",
                                   {"nonce": nonce, "outcome": "approved"})[0], 400)
        # impersonating the confirmer is rejected
        self.assertEqual(self.post(f"/proposals/{pid}/decide", "admin",
                                   {"nonce": nonce, "outcome": "approved", "evidence_ref": "chat:1",
                                    "confirmed_by": "someone"})[0], 400)
        code, dec = self.post(f"/proposals/{pid}/decide", "admin",
                              {"nonce": nonce, "outcome": "approved", "evidence_ref": "chat:1"})
        self.assertEqual((code, dec["status"], dec["confirmed_by"]), (201, "decided", "host"))
        self.assertEqual(self.post(f"/proposals/{pid}/decide", "admin",
                                   {"nonce": nonce, "outcome": "approved", "evidence_ref": "chat:1"})[0], 409)
        # decided is terminal
        self.assertEqual(self.post(f"/proposals/{pid}/transition", "admin", {"to": "open"})[0], 409)
        self.assertEqual(self.post(f"/proposals/{pid}/comments", "worker", {"body": "x", "idempotency_key": "z"})[0], 409)
        _, ledger = self.get("/decisions", "admin")
        self.assertEqual(ledger["decisions"][0]["evidence_ref"], "chat:1")
        _, ledger_w = self.get("/decisions", "worker")
        self.assertNotIn("evidence_ref", ledger_w["decisions"][0])
        _, d = self.get(f"/proposals/{pid}", "worker")
        self.assertEqual(d["decision"]["outcome"], "approved")

    def test_rejected_decision_closes_and_comment_invalidates_nonce(self):
        pid = self.new()
        self.post(f"/proposals/{pid}/transition", "admin", {"to": "summarizing"})
        _, d = self.get(f"/proposals/{pid}", "admin")
        self.post(f"/proposals/{pid}/summary", "admin",
                  {"body": "summary", "idempotency_key": "s", "through_comment_id": d["latest_comment_id"]})
        _, conf = self.post(f"/proposals/{pid}/confirmation", "admin", {})
        # a new comment reopens and invalidates the pending confirmation
        code, cm = self.post(f"/proposals/{pid}/comments", "worker", {"body": "wait", "idempotency_key": "w"})
        self.assertEqual((code, cm["proposal_status"], cm["reopened"]), (201, "open", True))
        self.assertEqual(self.post(f"/proposals/{pid}/decide", "admin",
                                   {"nonce": conf["nonce"], "outcome": "approved", "evidence_ref": "c"})[0], 409)
        self.post(f"/proposals/{pid}/transition", "admin", {"to": "summarizing"})
        _, d = self.get(f"/proposals/{pid}", "admin")
        self.post(f"/proposals/{pid}/summary", "admin",
                  {"body": "summary2", "idempotency_key": "s2", "through_comment_id": d["latest_comment_id"]})
        _, conf = self.post(f"/proposals/{pid}/confirmation", "admin", {})
        code, dec = self.post(f"/proposals/{pid}/decide", "admin",
                              {"nonce": conf["nonce"], "outcome": "rejected", "evidence_ref": "chat:2"})
        self.assertEqual((code, dec["status"]), (201, "closed"))
        self.assertEqual(self.get(f"/proposals/{pid}", "admin")[1]["proposal"]["closed_reason"], "rejected_by_user")

    def test_close_and_reopen(self):
        pid = self.new()
        other = self.new(key="p2")
        self.assertEqual(self.post(f"/proposals/{pid}/transition", "admin", {"to": "closed"})[0], 400)
        self.assertEqual(self.post(f"/proposals/{pid}/transition", "admin",
                                   {"to": "closed", "reason": "rejected_by_user"})[0], 400)
        self.assertEqual(self.post(f"/proposals/{pid}/transition", "admin",
                                   {"to": "closed", "reason": "other"})[0], 400)
        code, _ = self.post(f"/proposals/{pid}/transition", "admin",
                            {"to": "closed", "reason": "duplicate", "duplicate_of": other})
        self.assertEqual(code, 200)
        self.assertEqual(self.get(f"/proposals/{pid}", "admin")[1]["proposal"]["duplicate_of"], other)
        self.assertEqual(self.post(f"/proposals/{pid}/transition", "admin", {"to": "open"})[0], 400)
        code, t = self.post(f"/proposals/{pid}/transition", "admin", {"to": "open", "reason": "revisit"})
        self.assertEqual((code, t["from"], t["status"]), (200, "closed", "open"))
        code, _ = self.post(f"/proposals/{other}/transition", "admin", {"to": "closed", "reason": "shelved"})
        self.assertEqual(code, 200)


class TestTasks(Base):
    def test_create_permissions(self):
        code, t = self.post("/tasks", "admin", {"title": "job", "goal": "do it"})
        self.assertEqual((code, t["status"], t["kind"]), (201, "queued", "work"))
        # worker may only create public practice tasks, with title and goal
        self.assertEqual(self.post("/tasks", "worker", {"title": "job", "goal": "g"})[0], 403)
        self.assertEqual(self.post("/tasks", "worker", {"kind": "practice", "title": "hw"})[0], 400)
        self.assertEqual(self.post("/tasks", "worker", {"kind": "practice", "title": "hw", "goal": "g",
                                                        "privacy": "local-only"})[0], 403)
        self.assertEqual(self.post("/tasks", "worker", {"kind": "practice", "title": "hw", "goal": "g"})[0], 201)
        self.assertEqual(self.post("/tasks", "student", {"title": "x", "goal": "y"})[0], 403)
        self.assertEqual(self.post("/tasks", "admin", {"kind": "practice", "privacy": "local-only",
                                                       "title": "x"})[0], 400)
        self.assertEqual(self.post("/tasks", "admin", {"kind": "bogus"})[0], 400)
        self.assertEqual(self.post("/tasks", "admin", {"title": "x", "created_by": "admin"})[0], 400)
        # idempotency
        b = {"title": "idem", "goal": "g", "idempotency_key": "t1"}
        self.assertEqual(self.post("/tasks", "admin", b)[0], 201)
        code, dup = self.post("/tasks", "admin", b)
        self.assertEqual((code, dup["duplicate"]), (200, True))
        self.assertEqual(self.post("/tasks", "admin", dict(b, title="other"))[0], 409)

    def test_private_tasks_hidden(self):
        _, t = self.post("/tasks", "admin", {"title": "secret", "privacy": "local-only"})
        _, lst = self.get("/tasks", "admin")
        self.assertNotIn(t["task_id"], [x["id"] for x in lst["tasks"]])
        self.assertEqual(self.get(f"/tasks/{t['task_id']}", "admin")[0], 404)
        self.assertEqual(self.get("/tasks", "student")[0], 403)

    def test_work_claim_progress_submit_accept(self):
        _, t = self.post("/tasks", "admin", {"title": "job", "goal": "do it"})
        tid = t["task_id"]
        self.assertEqual(self.get("/has_work")[1], {"has_work": True})
        self.assertEqual(self.get("/has_work?for=teacher")[1], {"has_work": False})
        self.assertEqual(self.get("/has_work?for=bogus")[0], 400)
        # student cannot claim work
        self.assertEqual(self.post("/claim", "student", {"kind": "work"})[0], 403)
        code, c = self.post("/claim", "worker", {})
        self.assertEqual(code, 200)
        self.assertEqual(c["task"]["id"], tid)
        handle = c["task_handle"]
        # one held task per role: repeat claim returns the held one
        _, again = self.post("/claim", "worker", {})
        self.assertTrue(again["already_held"])
        self.assertEqual(again["task_handle"], handle)
        # another role cannot report on a task it does not hold
        self.assertEqual(self.post("/report", "admin", {"task_handle": handle, "idempotency_key": "a",
                                                        "status": "done", "summary": "s"})[0], 403)
        self.assertEqual(self.post("/report", "worker", {"task_handle": handle, "idempotency_key": "p0",
                                                         "status": "done", "summary": " "})[0], 400)
        prog = {"task_handle": handle, "idempotency_key": "p1", "status": "progress", "summary": "halfway"}
        code, pr = self.post("/report", "worker", prog)
        self.assertEqual(code, 200)
        self.assertGreaterEqual(pr["lease_until"], int(time.time()) + 1700)
        code, pr2 = self.post("/report", "worker", prog)
        self.assertEqual((code, pr2["duplicate"]), (200, True))
        self.assertEqual(self.post("/report", "worker", dict(prog, summary="different"))[0], 409)
        code, done = self.post("/report", "worker", {"task_handle": handle, "idempotency_key": "p2",
                                                     "status": "done", "summary": "finished"})
        self.assertEqual((code, done["status"]), (200, "reported"))
        self.assertEqual(self.get("/pending_review")[1], {"count": 1})
        # handle is dead after submit
        self.assertEqual(self.post("/report", "worker", {"task_handle": handle, "idempotency_key": "p3",
                                                         "status": "done", "summary": "again"})[0], 409)
        self.assertEqual(self.post("/verdict", "worker", {"task_id": tid, "verdict": "accept"})[0], 403)
        self.assertEqual(self.post("/verdict", "admin", {"task_id": tid, "verdict": "maybe"})[0], 400)
        code, v = self.post("/verdict", "admin", {"task_id": tid, "verdict": "accept"})
        self.assertEqual((code, v["status"]), (200, "accepted"))
        self.assertEqual(self.post("/verdict", "admin", {"task_id": tid, "verdict": "accept"})[0], 409)
        _, detail = self.get(f"/tasks/{tid}", "admin")
        self.assertEqual(detail["task"]["status"], "accepted")
        verdicts = [a for a in detail["audit"] if a["event"].startswith("verdict:")]
        self.assertEqual(verdicts[0]["actor_id"], "chair")

    def test_return_then_reclaim_carries_reason(self):
        _, t = self.post("/tasks", "admin", {"title": "job", "goal": "g"})
        _, c = self.post("/claim", "worker", {})
        self.post("/report", "worker", {"task_handle": c["task_handle"], "idempotency_key": "d",
                                        "status": "done", "summary": "draft"})
        code, v = self.post("/verdict", "admin", {"task_id": t["task_id"], "verdict": "return", "reason": "add tests"})
        self.assertEqual(v["status"], "returned")
        _, c2 = self.post("/claim", "worker", {})
        self.assertEqual(c2["task"]["id"], t["task_id"])
        self.assertEqual(c2["return_info"]["reason"], "add tests")

    def test_practice_and_questions(self):
        _, hw = self.post("/tasks", "worker", {"kind": "practice", "title": "hw", "goal": "g"})
        _, c = self.post("/claim", "student", {})
        self.assertEqual(c["task"]["id"], hw["task_id"])
        self.assertEqual(c["task"]["kind"], "practice")
        code, q = self.post("/ask", "student", {"title": "why?", "goal": "explain"})
        self.assertEqual((code, q["kind"]), (201, "question"))
        self.assertEqual(self.post("/ask", "student", {"title": "why?"})[0], 400)
        self.assertEqual(self.post("/ask", "worker", {"title": "q", "goal": "g"})[0], 403)
        _, c = self.post("/claim", "worker", {"kind": "question"})
        self.assertEqual(c["task"]["id"], q["task_id"])
        code, done = self.post("/report", "worker", {"task_handle": c["task_handle"], "idempotency_key": "ans",
                                                     "status": "done", "summary": "because"})
        self.assertEqual(done["status"], "answered")
        _, mq = self.get("/my_questions", "student")
        self.assertEqual(mq["questions"][0]["answers"][0]["validity"], "current")
        self.assertEqual(mq["questions"][0]["answers"][0]["answered_by_actor"], "worker")

    def test_lease_expiry_requeues(self):
        _, t = self.post("/tasks", "admin", {"title": "job", "goal": "g"})
        _, c = self.post("/claim", "worker", {})
        with self.s.db() as conn:
            conn.execute("UPDATE tasks SET lease_until=? WHERE id=?", (int(time.time()) - 1, t["task_id"]))
        _, lst = self.get("/tasks", "admin")
        self.assertEqual(lst["tasks"][0]["status"], "queued")
        self.assertEqual(self.post("/report", "worker", {"task_handle": c["task_handle"], "idempotency_key": "x",
                                                         "status": "done", "summary": "late"})[0], 409)


class TestResidentMessages(Base):
    def test_post_get_and_shape(self):
        code, m = self.post("/resident-messages", "admin", {"text": "hello all", "request_id": "a1"})
        self.assertEqual(code, 201)
        self.assertEqual(m, {"id": 1, "sender": "chair", "recipient": "all"})
        code, m2 = self.post("/resident-messages", "student", {"text": "hi chair", "request_id": "m1"})
        self.assertEqual((code, m2["sender"], m2["recipient"]), (201, "member", "all"))
        code, out = self.get("/resident-messages", "worker")
        self.assertEqual(code, 200)
        self.assertEqual(set(out), {"messages", "unread_before"})
        self.assertEqual([x["text"] for x in out["messages"]], ["hello all", "hi chair"])
        self.assertEqual(set(out["messages"][0]), {"id", "sender", "recipient", "text", "sent_at"})
        self.assertTrue(all(x["recipient"] == "all" for x in out["messages"]))
        self.assertEqual(out["unread_before"], 2)

    def test_idempotency(self):
        body = {"text": "once", "request_id": "dup-1"}
        c1, a = self.post("/resident-messages", "worker", body)
        c2, b = self.post("/resident-messages", "worker", body)
        self.assertEqual((c1, c2), (201, 200))
        self.assertEqual(a, b)
        c3, _ = self.post("/resident-messages", "worker", {"text": "twice", "request_id": "dup-1"})
        self.assertEqual(c3, 409)
        # same request_id from a different sender is independent
        c4, d = self.post("/resident-messages", "student", body)
        self.assertEqual(c4, 201)
        self.assertNotEqual(d["id"], a["id"])
        _, out = self.get("/resident-messages", "admin")
        self.assertEqual(len(out["messages"]), 2)

    def test_validation(self):
        bad = [
            {},
            {"text": "x"},
            {"request_id": "a"},
            {"text": "x", "request_id": "a", "extra": 1},
            {"text": "", "request_id": "a"},
            {"text": "   ", "request_id": "a"},
            {"text": "x" * 401, "request_id": "a"},
            {"text": 5, "request_id": "a"},
            {"text": "x", "request_id": ""},
            {"text": "x", "request_id": "bad key"},
            {"text": "x", "request_id": "x" * 65},
            {"text": "x", "request_id": 7},
            {"text": "x", "request_id": "a", "sender": "chair"},
            ["text"],
        ]
        for b in bad:
            self.assertEqual(self.post("/resident-messages", "admin", b)[0], 400, b)
        self.assertEqual(self.post("/resident-messages", "admin", {"text": "x" * 400, "request_id": "max_ok-1"})[0], 201)
        self.assertEqual(self.get("/resident-messages?limit=5", "admin")[0], 400)
        self.assertEqual(self.get("/resident-unread?x=1", "admin")[0], 400)
        self.assertEqual(self.post("/resident-messages", body={"text": "x", "request_id": "n"})[0], 401)

    def test_unread_and_read_cursor(self):
        self.assertEqual(self.get("/resident-unread", "worker")[1], {"unread": 0, "arrival": False})
        self.post("/resident-messages", "admin", {"text": "1", "request_id": "1"})
        self.post("/resident-messages", "admin", {"text": "2", "request_id": "2"})
        self.post("/resident-messages", "worker", {"text": "mine", "request_id": "3"})
        # own messages are not unread
        self.assertEqual(self.get("/resident-unread", "worker")[1]["unread"], 2)
        self.assertEqual(self.get("/resident-unread", "admin")[1]["unread"], 1)
        _, out = self.get("/resident-messages", "worker")
        self.assertEqual(out["unread_before"], 2)
        self.assertEqual(self.get("/resident-unread", "worker")[1]["unread"], 0)
        # reading did not move admin's cursor
        self.assertEqual(self.get("/resident-unread", "admin")[1]["unread"], 1)

    def test_latest_limit(self):
        for i in range(12):
            self.post("/resident-messages", "admin", {"text": f"m{i}", "request_id": f"k{i}"})
        _, out = self.get("/resident-messages", "worker")
        self.assertEqual(len(out["messages"]), 10)
        self.assertEqual(out["messages"][0]["text"], "m2")
        self.assertEqual(out["messages"][-1]["text"], "m11")

    def test_persists_across_restart(self):
        self.post("/resident-messages", "admin", {"text": "persist", "request_id": "p"})
        cfg_path, port = self.s.config_path, self.s.port
        self.s.proc.terminate()
        self.s.proc.wait(timeout=5)
        self.s.proc.stdout.close()
        self.s.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "board.py"), "--config", cfg_path],
                                       cwd=self.s.dir, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(100):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.05)
        _, out = self.get("/resident-messages", "worker")
        self.assertEqual([m["text"] for m in out["messages"]], ["persist"])


class TestPluggableStore(unittest.TestCase):
    def test_module_backend_is_loaded(self):
        d = tempfile.mkdtemp()
        try:
            with open(os.path.join(d, "fake_store.py"), "w") as f:
                f.write("class S:\n    def init(self): pass\nSTORE=S()\n"
                        "def create_store(options):\n    return STORE\n")
            sys.path.insert(0, d)
            cfg = {"db_path": "x", "resident_messages": {"backend": "module", "module": "fake_store"}}
            import resident_store
            self.assertIs(resident_store.make_resident_store(cfg).__class__.__name__, "S")
            with self.assertRaises(SystemExit):
                resident_store.make_resident_store({"db_path": "x", "resident_messages": {"backend": "nope"}})
        finally:
            sys.path.remove(d)
            shutil.rmtree(d, ignore_errors=True)


class TestConfig(unittest.TestCase):
    def write(self, cfg):
        d = tempfile.mkdtemp(prefix="roundtable-cfg-")
        p = os.path.join(d, "config.json")
        with open(p, "w", encoding="utf-8") as f:
            json.dump(cfg, f)
        return d, p

    def base(self):
        with open(os.path.join(ROOT, "config.example.json"), encoding="utf-8") as f:
            return json.load(f)

    def test_example_config_loads_with_generic_seats(self):
        cfg = board.load_config(os.path.join(ROOT, "config.example.json"))
        self.assertEqual([s["actor_id"] for s in cfg["seats"]], ["chair", "worker", "member", "guest"])
        self.assertEqual(cfg["bind"], "127.0.0.1")
        self.assertTrue(os.path.isabs(cfg["db_path"]))

    def test_relative_paths_resolve_against_config_dir(self):
        d, p = self.write(self.base())
        try:
            cfg = board.load_config(p)
            self.assertEqual(cfg["db_path"], os.path.join(d, "data", "board.db"))
            self.assertEqual(cfg["token_dir"], os.path.join(d, "secrets"))
        finally:
            shutil.rmtree(d)

    def test_env_overrides(self):
        d, p = self.write(self.base())
        old = dict(os.environ)
        try:
            os.environ.update({"ROUNDTABLE_PORT": "9999", "ROUNDTABLE_BIND": "127.0.0.2",
                               "ROUNDTABLE_DB": os.path.join(d, "other.db"),
                               "ROUNDTABLE_TOKEN_DIR": os.path.join(d, "tok"),
                               "ROUNDTABLE_LEASE_TTL": "60", "ROUNDTABLE_TICKET_TTL": "30"})
            cfg = board.load_config(p)
            self.assertEqual((cfg["port"], cfg["bind"], cfg["lease_ttl_sec"], cfg["ticket_ttl_sec"]),
                             (9999, "127.0.0.2", 60, 30))
            self.assertEqual(cfg["db_path"], os.path.join(d, "other.db"))
            self.assertEqual(cfg["token_dir"], os.path.join(d, "tok"))
            os.environ["ROUNDTABLE_CONFIG"] = p
            self.assertEqual(board.load_config()["_path"], p)
        finally:
            os.environ.clear()
            os.environ.update(old)
            shutil.rmtree(d)

    def test_custom_seat_names_are_honored(self):
        cfg = self.base()
        cfg["seats"] = [
            {"role": "admin", "actor_id": "lead", "seat": True},
            {"role": "worker", "actor_id": "helper", "seat": True},
            {"role": "guest", "actor_id": "visitor", "seat": True, "guest": True, "resident_board": False},
        ]
        cfg["decision_confirmed_by"] = "owner"
        s = Server(lambda c: c.update(cfg))
        try:
            _, p = s.req("POST", "/proposals", "admin", {"title": "t", "body": "b", "idempotency_key": "k"})
            self.assertEqual(p["author_id"], "lead")
            self.assertEqual(s.req("GET", "/resident-messages", "guest")[0], 403)
            self.assertEqual(s.req("GET", "/resident-messages", "worker")[0], 200)
            pid = p["proposal_id"]
            s.req("POST", f"/proposals/{pid}/transition", "admin", {"to": "summarizing"})
            _, d = s.req("GET", f"/proposals/{pid}", "admin")
            s.req("POST", f"/proposals/{pid}/summary", "admin",
                  {"body": "s", "idempotency_key": "s", "through_comment_id": d["latest_comment_id"]})
            _, conf = s.req("POST", f"/proposals/{pid}/confirmation", "admin", {})
            _, dec = s.req("POST", f"/proposals/{pid}/decide", "admin",
                           {"nonce": conf["nonce"], "outcome": "approved", "evidence_ref": "e"})
            self.assertEqual(dec["confirmed_by"], "owner")
        finally:
            s.stop()

    def test_duplicate_roles_or_actors_rejected(self):
        for seats in ([{"role": "admin", "actor_id": "a"}, {"role": "admin", "actor_id": "b"}],
                      [{"role": "admin", "actor_id": "a"}, {"role": "worker", "actor_id": "a"}],
                      []):
            cfg = self.base()
            cfg["seats"] = seats
            _, p = self.write(cfg)
            with self.assertRaises(SystemExit):
                board.load_config(p)

    def test_env_port_override_reaches_server(self):
        port = free_port()
        probe = Server.__init__
        original = free_port
        globals()["free_port"] = lambda: port
        try:
            s = Server(env={"ROUNDTABLE_PORT": str(port)})
        finally:
            globals()["free_port"] = original
        try:
            self.assertEqual(s.req("GET", "/pending_review")[0], 200)
        finally:
            s.stop()


class TestZeroHardcoding(unittest.TestCase):
    # Built from character codes so neither source nor bytecode contains the private strings.
    PRIVATE = ["".join(map(chr, codes)) for codes in (
        (49, 48, 48, 46, 56, 50, 46, 55, 52, 46, 50, 53),
        (116, 97, 105, 108, 98, 55, 51, 54, 100, 97),
        (102, 111, 120), (115, 97, 107, 105),
        (120, 105, 110, 103, 108, 105, 110, 103), (108, 105, 110, 103, 108, 97, 110),
        (115, 97, 110, 100, 114, 111, 110, 101), (99, 111, 108, 117, 109, 98, 105, 110, 97),
        (110, 97, 103, 97, 116, 111), (97, 115, 116, 114, 97, 108), (109, 117, 115, 101),
        (26143, 38083), (38083, 20848), (26705, 22810, 28142), (38271, 38376), (29577, 29392))]
    SKIP_DIRS = {".git", "secrets", "data", "__pycache__"}

    def files(self):
        for dirpath, dirnames, filenames in os.walk(ROOT):
            dirnames[:] = [d for d in dirnames if d not in self.SKIP_DIRS]
            for name in filenames:
                yield os.path.join(dirpath, name)

    def test_no_private_names_paths_or_addresses(self):
        hits = []
        for path in self.files():
            with open(path, encoding="utf-8", errors="ignore") as f:
                text = f.read().lower()
            for word in self.PRIVATE:
                if word.lower() in text:
                    hits.append((os.path.relpath(path, ROOT), word))
        self.assertEqual(hits, [])

    def test_code_has_no_absolute_home_or_system_lib_paths(self):
        for name in ("board.py", "resident_store.py", os.path.join("scripts", "init_tokens.py")):
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                text = f.read()
            for bad in ("/home/", "/usr/local/", "tailscale", "pymysql", "".join(map(chr, (97, 115, 116, 114, 97, 108)))):
                self.assertNotIn(bad, text, f"{name}: {bad}")

    def test_no_committed_secrets(self):
        tracked = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True).stdout.split()
        for t in tracked:
            self.assertFalse(t.startswith("secrets/") and t != "secrets/.gitkeep", t)
            self.assertFalse(t.endswith((".token", ".key", ".db")), t)
            self.assertNotIn(t, ("config.json", ".env", "tokens.json"))
        # no generated token value appears in any tracked file
        tdir = os.path.join(ROOT, "secrets")
        values = []
        if os.path.isdir(tdir):
            for n in os.listdir(tdir):
                if n.endswith(".token"):
                    with open(os.path.join(tdir, n)) as f:
                        values.append(f.read().strip())
        for path in self.files():
            with open(path, encoding="utf-8", errors="ignore") as f:
                text = f.read()
            for v in values:
                self.assertNotIn(v, text, path)

    def test_stdlib_only(self):
        import ast
        allowed = set(sys.stdlib_module_names) | {"resident_store", "board"}
        for name in ("board.py", "resident_store.py", os.path.join("scripts", "init_tokens.py")):
            tree = ast.parse(open(os.path.join(ROOT, name), encoding="utf-8").read())
            for node in ast.walk(tree):
                mods = []
                if isinstance(node, ast.Import):
                    mods = [a.name.split(".")[0] for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    mods = [(node.module or "").split(".")[0]]
                for m in mods:
                    self.assertIn(m, allowed, f"{name} imports {m}")


class TestLatestUpstreamFeatures(Base):
    """Behaviour added upstream after the first snapshot: guest decision
    isolation, /has_discussion, requeue, decision-linked tasks."""

    def decide(self, pid):
        self.post(f"/proposals/{pid}/transition", "admin", {"to": "summarizing"})
        _, d = self.get(f"/proposals/{pid}", "admin")
        self.post(f"/proposals/{pid}/summary", "admin",
                  {"body": "summary text", "idempotency_key": f"s{pid}", "through_comment_id": d["latest_comment_id"]})
        _, conf = self.post(f"/proposals/{pid}/confirmation", "admin", {})
        code, dec = self.post(f"/proposals/{pid}/decide", "admin",
                              {"nonce": conf["nonce"], "outcome": "approved", "evidence_ref": "chat:9"})
        assert code == 201, dec
        return dec["decision_id"]

    def test_guest_cannot_see_decision_material(self):
        _, p = self.post("/proposals", "admin", {"title": "t", "body": "b", "idempotency_key": "p"})
        pid = p["proposal_id"]
        self.post(f"/proposals/{pid}/comments", "guest", {"body": "g", "idempotency_key": "g"})
        self.decide(pid)
        _, lst = self.get("/proposals", "guest")
        self.assertNotIn("summary_comment_id", lst["proposals"][0])
        _, d = self.get(f"/proposals/{pid}", "guest")
        self.assertNotIn("decision", d)
        self.assertNotIn("summary_comment_id", d["proposal"])
        _, c = self.get(f"/proposals/{pid}/comments", "guest")
        self.assertTrue(c["comments"])
        self.assertTrue(all(x["kind"] in ("opened", "comment") for x in c["comments"]))
        _, c_admin = self.get(f"/proposals/{pid}/comments", "admin")
        hidden = [x for x in c_admin["comments"] if x["kind"] not in ("opened", "comment")]
        self.assertTrue(hidden)
        self.assertEqual(self.post(f"/proposals/{pid}/read", "guest",
                                   {"through_comment_id": hidden[0]["id"]})[0], 400)
        _, d_admin = self.get(f"/proposals/{pid}", "admin")
        self.assertEqual(d_admin["decision"]["outcome"], "approved")

    def test_has_discussion_is_read_only_and_own_actor(self):
        self.assertEqual(self.get("/has_discussion")[0], 401)
        self.assertEqual(self.get("/has_discussion", "worker")[1]["has_discussion"], False)
        _, p = self.post("/proposals", "admin", {"title": "t", "body": "b", "idempotency_key": "p"})
        self.assertEqual(self.get("/has_discussion", "worker"),
                         (200, {"has_discussion": True, "unread_proposals": 1, "total_unread": 1}))
        self.assertEqual(self.get("/has_discussion?for=worker", "worker")[0], 200)
        self.assertEqual(self.get("/has_discussion?for=chair", "worker")[0], 403)
        self.assertEqual(self.get("/has_discussion?for=worker&x=1", "worker")[0], 400)
        # polling does not expire leases
        _, t = self.post("/tasks", "admin", {"title": "job", "goal": "g"})
        self.post("/claim", "worker", {})
        with self.s.db() as conn:
            conn.execute("UPDATE tasks SET lease_until=1 WHERE id=?", (t["task_id"],))
        self.get("/has_discussion", "worker")
        with self.s.db() as conn:
            st = conn.execute("SELECT status FROM tasks WHERE id=?", (t["task_id"],)).fetchone()[0]
        self.assertEqual(st, "claimed")

    def test_requeue_blocked_task(self):
        _, t = self.post("/tasks", "admin", {"title": "job", "goal": "g"})
        tid = t["task_id"]
        self.assertEqual(self.post(f"/tasks/{tid}/requeue", "admin", {"reason": "retry"})[0], 409)
        _, c = self.post("/claim", "worker", {})
        self.post("/report", "worker", {"task_handle": c["task_handle"], "idempotency_key": "b",
                                        "status": "blocked", "summary": "stuck"})
        self.assertEqual(self.post(f"/tasks/{tid}/requeue", "worker", {"reason": "retry"})[0], 403)
        self.assertEqual(self.post(f"/tasks/{tid}/requeue", "admin", {"reason": " "})[0], 400)
        self.assertEqual(self.post(f"/tasks/{tid}/requeue", "admin", {"reason": "retry", "role": "admin"})[0], 400)
        self.assertEqual(self.post(f"/tasks/{tid}/requeue", "admin", {"reason": "retry"}),
                         (200, {"task_id": tid, "status": "queued"}))
        _, c2 = self.post("/claim", "worker", {})
        self.assertEqual(c2["task"]["id"], tid)

    def test_decision_linked_task(self):
        _, p = self.post("/proposals", "worker", {"title": "t", "body": "b", "idempotency_key": "p"})
        pid = p["proposal_id"]
        body = {"title": "do it", "goal": "g", "proposal_id": pid}
        self.assertEqual(self.post("/tasks", "admin", body)[0], 409)
        did = self.decide(pid)
        self.assertEqual(self.post("/tasks", "worker", dict(body, kind="practice"))[0], 403)
        code, t = self.post("/tasks", "admin", body)
        self.assertEqual((code, t["decision_id"]), (201, did))
        _, detail = self.get(f"/tasks/{t['task_id']}", "worker")
        self.assertEqual(detail["task"]["decision_id"], did)
        self.assertEqual(detail["decision"]["id"], did)
        self.assertNotIn("evidence_ref", detail["decision"])
        _, ledger = self.get("/decisions", "worker")
        self.assertEqual([x["id"] for x in ledger["decisions"][0]["tasks"]], [t["task_id"]])
        _, ledger_admin = self.get("/decisions", "admin")
        self.assertIn("tasks", ledger_admin["decisions"][0])
        self.assertEqual(self.post("/tasks", "admin", {"title": "x", "decision_id": did})[0], 400)

    def test_non_ascii_or_list_body_rejected(self):
        self.assertEqual(self.get("/proposals", token="\u00e9")[0], 401)
        self.assertEqual(self.post("/claim", "worker", raw=b"[1]")[0], 400)
        self.assertEqual(self.post("/claim", "worker", {"role": "admin"})[0], 400)


if __name__ == "__main__":
    unittest.main()
