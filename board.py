#!/usr/bin/env python3
"""agent-roundtable: minimal task board + roundtable discussion layer.
Roles: admin (chair) / worker / student (member) / guest. Seats, actor
ids, labels and permissions are configured in JSON, not in code.
Kinds: work (worker) / practice (student, admin verdict) / question
(student asks via /ask, worker or admin answers; done -> answered).
Roundtable step 1: public proposals + append-only comments + read cursors.
Step 2: four-state proposal machine (open/summarizing/awaiting_user/closed)
+ admin summaries. Step 3: decision ledger + chat confirmation.
Admin presents the frozen summary plus a one-time nonce (short code)
to the user in chat; the user approves/rejects there, and admin
registers the decision here with a chat-message reference as evidence.
No discussion wake-up.
 Binds 127.0.0.1 by default (configurable). SQLite ledger, append-only audit."""
import re, hashlib, hmac, json, os, secrets, sqlite3, sys, threading, time, argparse, importlib
from contextlib import closing
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse, quote, unquote
from contextlib import contextmanager
import stat

from resident_store import make_resident_store

BASE = os.path.dirname(os.path.abspath(__file__))


def _resolve(path, root):
    path = os.path.expanduser(str(path))
    return path if os.path.isabs(path) else os.path.normpath(os.path.join(root, path))


def load_config(path=None):
    """Load the JSON config. Order: explicit path > ROUNDTABLE_CONFIG >
    ./config.json > config.example.json next to this file. Relative paths
    inside the config are resolved against the config file's directory."""
    path = path or os.environ.get("ROUNDTABLE_CONFIG")
    if not path:
        local = os.path.join(os.getcwd(), "config.json")
        path = local if os.path.exists(local) else os.path.join(BASE, "config.example.json")
    path = os.path.abspath(path)
    with open(path, encoding="utf-8") as f:
        cfg = json.load(f)
    root = os.path.dirname(path)
    env = os.environ
    cfg["bind"] = env.get("ROUNDTABLE_BIND", cfg.get("bind", "127.0.0.1"))
    cfg["port"] = int(env.get("ROUNDTABLE_PORT", cfg.get("port", 8787)))
    cfg["db_path"] = _resolve(env.get("ROUNDTABLE_DB", cfg.get("db_path", "data/board.db")), root)
    cfg["token_dir"] = _resolve(env.get("ROUNDTABLE_TOKEN_DIR", cfg.get("token_dir", "secrets")), root)
    cfg["lease_ttl_sec"] = int(env.get("ROUNDTABLE_LEASE_TTL", cfg.get("lease_ttl_sec", 1800)))
    cfg["confirm_ttl_sec"] = int(env.get("ROUNDTABLE_CONFIRM_TTL", cfg.get("confirm_ttl_sec", 72 * 3600)))
    cfg["ticket_ttl_sec"] = int(env.get("ROUNDTABLE_TICKET_TTL", cfg.get("ticket_ttl_sec", 120)))
    cfg.setdefault("decision_confirmed_by", "host")
    cfg.setdefault("legacy_null_claimer_role", "worker")
    cfg.setdefault("tokens_file", "tokens.json")
    cfg.setdefault("seat_key_file", "seat.key")
    seats = cfg.get("seats")
    if not isinstance(seats, list) or not seats:
        raise SystemExit("config: 'seats' must be a non-empty list")
    roles = [s["role"] for s in seats]
    for seat in seats:
        role = seat["role"]
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,63}", role):
            raise SystemExit("config: invalid role")
        if seat.get("guest") and (role in ("admin", "worker", "student")
                                  or role.startswith("practice-")):
            raise SystemExit("config: guest requires a dedicated role")
    if len(set(roles)) != len(roles):
        raise SystemExit("config: duplicate seat role")
    actors = [s.get("actor_id", s["role"]) for s in seats]
    if len(set(actors)) != len(actors):
        raise SystemExit("config: duplicate actor_id")
    cfg["_path"] = path
    return cfg


def apply_config(cfg):
    global CONFIG, DB_PATH, TOKEN_DIR, TOKENS_PATH, SEAT_KEY_PATH, PORT, BIND
    global LEASE_SEC, CONFIRM_TTL_SEC, TICKET_TTL_SEC, RESIDENTS, SEAT_ROLES
    global RESIDENT_ACTORS, DECISION_CONFIRMED_BY, LEGACY_NULL_CLAIMER, RESIDENT_STORE
    CONFIG = cfg
    DB_PATH = cfg["db_path"]
    TOKEN_DIR = cfg["token_dir"]
    TOKENS_PATH = os.path.join(TOKEN_DIR, cfg["tokens_file"])
    SEAT_KEY_PATH = os.path.join(TOKEN_DIR, cfg["seat_key_file"])
    PORT = cfg["port"]
    BIND = cfg["bind"]
    LEASE_SEC = cfg["lease_ttl_sec"]
    CONFIRM_TTL_SEC = cfg["confirm_ttl_sec"]
    TICKET_TTL_SEC = cfg["ticket_ttl_sec"]
    DECISION_CONFIRMED_BY = cfg["decision_confirmed_by"]
    LEGACY_NULL_CLAIMER = cfg["legacy_null_claimer_role"]
    RESIDENTS = {}
    for s in cfg["seats"]:
        RESIDENTS[s["role"]] = {
            "actor_id": s.get("actor_id", s["role"]),
            "seat": bool(s.get("seat", False)),
            "guest": bool(s.get("guest", False)),
            "resident_board": bool(s.get("resident_board", s.get("seat", False))),
            "label": s.get("label", s["role"]),
            "token_file": s.get("token_file", s["role"] + ".token"),
        }
    SEAT_ROLES = tuple(RESIDENTS)
    RESIDENT_ACTORS = {v["actor_id"] for v in RESIDENTS.values() if v["resident_board"]}
    for m in (cfg.get("session_tickets") or {}).get("seats", {}).values():
        if m.get("resident_board"):
            RESIDENT_ACTORS.add(m["actor_id"])
    RESIDENT_STORE = make_resident_store(cfg)


LOCK = threading.Lock()
KINDS = ("work", "practice", "question")
# claim routing: which kinds each role may claim. One held task per role
# (across kinds), as before for the single worker.
CLAIM_KINDS = {"worker": ("work", "question"),
               "student": ("practice",),
               "admin": ("question",)}
# /has_work?for=... -> kind probed (no param = work, the original probe)
HAS_WORK_KIND = {None: "work", "worker": "work",
                 "student": "practice", "teacher": "question"}
# Identity split: stable resident id + work role + roundtable seat are
# separate. Tokens authenticate a role; the resident behind it and seat
# membership live here, server-side. New residents default to no seat.
# The user's decision identity is not in any resident credential.
# RESIDENTS (role -> actor_id, seat, guest, resident_board, label) is
# built from the config file by apply_config(). Guest seats may read the
# public resident board, post messages and comment on proposals, but are
# not binding decision seats: no proposal creation, no state transitions,
# no summaries/decisions, no tasks.
# cloud roles (admin/worker run off-box) only ever see public tasks
CLOUD_ROLES = ("admin", "worker")
PROPOSAL_STATUSES = ("open", "summarizing", "awaiting_user", "closed",
                     "decided")
# legal transitions via /transition; summarizing->awaiting_user is NOT here:
# it happens only by posting a summary, so awaiting always has a frozen text.
TRANSITIONS = {"open": ("summarizing", "closed"),
               "summarizing": ("open", "closed"),
               "awaiting_user": ("open", "closed"),
               "closed": ("open",),
               "decided": ()}  # terminal; reached only via /decide
CLOSED_REASONS = ("decided_executed", "shelved", "duplicate",
                  "withdrawn", "rejected_by_user", "other")
CONFIRM_TTL_SEC = 72 * 3600
# client-supplied authority fields are rejected outright, never honored
FORBIDDEN_FIELDS = ("author", "author_id", "kind", "status", "confirmed_by",
                    "recorded_by", "decision_id", "seat", "role", "actor_id", "residentId", "sessionId")

def bind_ip():
    return BIND

def load_tokens():
    """role -> bearer token. tokens.json ({role: token}) if present, plus
    per-seat <token_file> files in the token dir (file wins if both)."""
    tokens = {}
    try:
        with open(TOKENS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            tokens.update({k: v for k, v in data.items() if isinstance(v, str)})
    except (OSError, ValueError):
        pass
    for role, res in RESIDENTS.items():
        if res["guest"]:
            continue
        try:
            with open(os.path.join(TOKEN_DIR, res["token_file"]), encoding="utf-8") as f:
                val = f.read().strip()
            if val:
                tokens[role] = val
        except OSError:
            pass
    return tokens


def now():
    return int(time.time())

def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def init_db():
    with db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS guest_credentials(
          role TEXT PRIMARY KEY, digest TEXT, expires_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS guest_audit(
          actor TEXT NOT NULL, operation TEXT NOT NULL, ts INTEGER NOT NULL, result TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS artifacts(
          id TEXT PRIMARY KEY, filename TEXT NOT NULL, size INTEGER NOT NULL,
          sha256 TEXT NOT NULL, uploader TEXT NOT NULL, created_at INTEGER NOT NULL,
          task_id INTEGER REFERENCES tasks(id));
        CREATE TABLE IF NOT EXISTS tasks(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          title TEXT, goal TEXT, materials TEXT, acceptance TEXT,
          deadline TEXT, privacy TEXT NOT NULL DEFAULT 'public',
          quota_policy TEXT, status TEXT NOT NULL DEFAULT 'queued',
          kind TEXT NOT NULL DEFAULT 'work', claimed_by TEXT, created_by TEXT,
          handle TEXT, lease_until INTEGER, claimed_at INTEGER,
          has_progress INTEGER NOT NULL DEFAULT 0,
          created_at INTEGER, updated_at INTEGER);
        CREATE TABLE IF NOT EXISTS reports(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          task_id INTEGER NOT NULL, idempotency_key TEXT NOT NULL UNIQUE,
          content_hash TEXT NOT NULL, status TEXT NOT NULL, summary TEXT,
          artifacts TEXT, evidence TEXT, quota_note TEXT, created_at INTEGER,
          role TEXT);
        CREATE TABLE IF NOT EXISTS audit(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          ts INTEGER, role TEXT, event TEXT, task_id INTEGER, detail TEXT);
        """)
        # migrate pre-kind ledgers in place; old tasks are work
        cols = {r[1] for r in c.execute("PRAGMA table_info(tasks)")}
        for col, ddl in (
            ("kind", "ALTER TABLE tasks ADD COLUMN kind TEXT NOT NULL DEFAULT 'work'"),
            ("claimed_by", "ALTER TABLE tasks ADD COLUMN claimed_by TEXT"),
            ("created_by", "ALTER TABLE tasks ADD COLUMN created_by TEXT")):
            if col not in cols:
                c.execute(ddl)
        rcols = {r[1] for r in c.execute("PRAGMA table_info(reports)")}
        if "role" not in rcols:
            c.execute("ALTER TABLE reports ADD COLUMN role TEXT")
        c.execute("UPDATE tasks SET kind='work' WHERE kind IS NULL OR kind=''")
        # roundtable step 1: discussion layer + reserved decision link.
        # tasks.decision_id is reserved only; nothing writes decisions yet.
        if "decision_id" not in cols:
            c.execute("ALTER TABLE tasks ADD COLUMN decision_id INTEGER")
        if "idempotency_key" not in cols:
            c.execute("ALTER TABLE tasks ADD COLUMN idempotency_key TEXT")
        c.execute("CREATE UNIQUE INDEX IF NOT EXISTS tasks_idem"
                  " ON tasks(idempotency_key)"
                  " WHERE idempotency_key IS NOT NULL")
        acols = {r[1] for r in c.execute("PRAGMA table_info(audit)")}
        for col in ("proposal_id", "actor_id"):
            if col not in acols:
                c.execute(f"ALTER TABLE audit ADD COLUMN {col} "
                          + ("INTEGER" if col == "proposal_id" else "TEXT"))
        c.executescript("""
        CREATE TABLE IF NOT EXISTS proposals(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          author_id TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
          status TEXT NOT NULL DEFAULT 'open'
            CHECK(status IN ('open','summarizing','awaiting_user','closed',
            'decided')),
          privacy TEXT NOT NULL DEFAULT 'public' CHECK(privacy='public'),
          summary_comment_id INTEGER, summary_through_id INTEGER,
          closed_reason TEXT, closed_reason_text TEXT,
          duplicate_of INTEGER,
          idempotency_key TEXT NOT NULL, content_hash TEXT NOT NULL,
          created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
          UNIQUE(author_id, idempotency_key));
        CREATE TABLE IF NOT EXISTS comments(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          proposal_id INTEGER NOT NULL REFERENCES proposals(id),
          author_id TEXT NOT NULL,
          kind TEXT NOT NULL CHECK(kind IN
            ('opened','comment','summary','status','state','decision_notice')),
          body TEXT NOT NULL, reply_to INTEGER,
          idempotency_key TEXT NOT NULL, content_hash TEXT NOT NULL,
          created_at INTEGER NOT NULL,
          UNIQUE(author_id, idempotency_key));
        CREATE INDEX IF NOT EXISTS comments_proposal
          ON comments(proposal_id, id);
        CREATE INDEX IF NOT EXISTS proposals_status
          ON proposals(status, updated_at);
        CREATE TABLE IF NOT EXISTS read_cursors(
          actor_id TEXT NOT NULL, proposal_id INTEGER NOT NULL
            REFERENCES proposals(id),
          last_read_comment_id INTEGER NOT NULL DEFAULT 0,
          updated_at INTEGER NOT NULL,
          PRIMARY KEY(actor_id, proposal_id));
        CREATE TABLE IF NOT EXISTS confirmation_requests(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          proposal_id INTEGER NOT NULL REFERENCES proposals(id),
          summary_comment_id INTEGER NOT NULL,
          summary_hash TEXT NOT NULL,
          nonce_hash TEXT NOT NULL,
          expires_at INTEGER NOT NULL,
          used_at INTEGER, invalidated_at INTEGER,
          created_at INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS decisions(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          proposal_id INTEGER NOT NULL REFERENCES proposals(id),
          summary_comment_id INTEGER NOT NULL,
          summary_hash TEXT NOT NULL,
          outcome TEXT NOT NULL CHECK(outcome IN ('approved','rejected')),
          confirmation_method TEXT NOT NULL DEFAULT 'chat',
          evidence_ref TEXT,
          nonce_hash TEXT NOT NULL,
          confirmed_by TEXT NOT NULL DEFAULT 'host',
          created_at INTEGER NOT NULL);
        """)
        # step 2/3 migration: add columns, and rebuild tables whose
        # CHECK lacks 'decided' (step 3) / kind 'status' (step 2).
        pcols = {r[1] for r in c.execute("PRAGMA table_info(proposals)")}
        for col in ("summary_through_id", "closed_reason",
                    "closed_reason_text"):
            if col not in pcols:
                c.execute(f"ALTER TABLE proposals ADD COLUMN {col} "
                          + ("INTEGER" if col == "summary_through_id"
                             else "TEXT"))
        schema = {r[0]: (r[1] or "") for r in c.execute(
            "SELECT name, sql FROM sqlite_master WHERE type='table'"
            " AND name IN ('proposals','comments')")}
        if "'decided'" not in schema.get("proposals", ""):
            c.execute("PRAGMA foreign_keys=OFF")
            c.executescript("""
            CREATE TABLE proposals_new(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              author_id TEXT NOT NULL, title TEXT NOT NULL,
              body TEXT NOT NULL,
              status TEXT NOT NULL DEFAULT 'open'
                CHECK(status IN
                  ('open','summarizing','awaiting_user','closed',
                   'decided')),
              privacy TEXT NOT NULL DEFAULT 'public'
                CHECK(privacy='public'),
              summary_comment_id INTEGER, summary_through_id INTEGER,
              closed_reason TEXT, closed_reason_text TEXT,
              duplicate_of INTEGER,
              idempotency_key TEXT NOT NULL, content_hash TEXT NOT NULL,
              created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,
              UNIQUE(author_id, idempotency_key));
            INSERT INTO proposals_new SELECT id,author_id,title,body,
              status,
              privacy,summary_comment_id,summary_through_id,closed_reason,
              closed_reason_text,duplicate_of,idempotency_key,content_hash,
              created_at,updated_at FROM proposals;
            DROP TABLE proposals;
            ALTER TABLE proposals_new RENAME TO proposals;
            CREATE INDEX IF NOT EXISTS proposals_status
              ON proposals(status, updated_at);
            """)
            c.execute("PRAGMA foreign_keys=ON")
        if "'status'" not in schema.get("comments", ""):
            c.execute("PRAGMA foreign_keys=OFF")
            c.executescript("""
            CREATE TABLE comments_new(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              proposal_id INTEGER NOT NULL REFERENCES proposals(id),
              author_id TEXT NOT NULL,
              kind TEXT NOT NULL CHECK(kind IN
                ('opened','comment','summary','status','state',
                 'decision_notice')),
              body TEXT NOT NULL, reply_to INTEGER,
              idempotency_key TEXT NOT NULL, content_hash TEXT NOT NULL,
              created_at INTEGER NOT NULL,
              UNIQUE(author_id, idempotency_key));
            INSERT INTO comments_new SELECT * FROM comments;
            DROP TABLE comments;
            ALTER TABLE comments_new RENAME TO comments;
            CREATE INDEX IF NOT EXISTS comments_proposal
              ON comments(proposal_id, id);
            """)
            c.execute("PRAGMA foreign_keys=ON")

def audit(c, role, event, task_id, detail="", proposal_id=None, actor_id=None):
    c.execute("INSERT INTO audit(ts,role,event,task_id,detail,proposal_id,actor_id)"
              " VALUES(?,?,?,?,?,?,?)",
              (now(), role, event, task_id, detail, proposal_id, actor_id))

def content_hash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True,
                                     ensure_ascii=False).encode()).hexdigest()

def proposal_view(r, guest=False):
    keys = set(r.keys())
    if guest:
        return {k: r[k] for k in ("id", "author_id", "title", "body", "status",
                                   "privacy", "created_at", "updated_at")}
    return {k: (r[k] if k in keys else None)
            for k in ("id", "author_id", "title", "body", "status",
                      "privacy", "summary_comment_id", "summary_through_id",
                      "closed_reason", "closed_reason_text", "duplicate_of",
                      "created_at", "updated_at")}

def status_event(c, pid, actor_id, frm, to, reason=""):
    """State changes join the comment stream so every seat sees who moved
    the agenda, when, and why."""
    body = f"{frm} -> {to}" + (f": {reason}" if reason else "")
    cur = c.execute(
        "INSERT INTO comments(proposal_id,author_id,kind,body,"
        "idempotency_key,content_hash,created_at)"
        " VALUES(?,?,'status',?,?,?,?)",
        (pid, actor_id, body,
         f"status:{pid}:{secrets.token_urlsafe(12)}",
         content_hash({"status": body, "pid": pid}), now()))
    return cur.lastrowid

def summary_hash_of(c, summary_comment_id):
    r = c.execute("SELECT body FROM comments WHERE id=? AND kind='summary'",
                  (summary_comment_id,)).fetchone()
    if not r:
        return None
    return hashlib.sha256(r["body"].encode()).hexdigest()

def invalidate_confirmations(c, pid):
    """A stale summary must not be confirmable: kill live nonces."""
    c.execute("UPDATE confirmation_requests SET invalidated_at=?"
              " WHERE proposal_id=? AND used_at IS NULL"
              " AND invalidated_at IS NULL", (now(), pid))

def decision_view(r, admin=False):
    out = {k: r[k] for k in ("id", "proposal_id", "summary_comment_id",
           "outcome", "confirmation_method", "confirmed_by", "created_at")}
    if admin:
        out["evidence_ref"] = r["evidence_ref"]
        out["summary_hash"] = r["summary_hash"]
    return out

def linked_decision(c, row, role):
    if row is None:
        return None
    result = decision_view(row, role == "admin")
    if role in CLOUD_ROLES:
        tasks = c.execute("SELECT id,kind,status,updated_at FROM tasks"
                          " WHERE decision_id=? AND privacy='public' ORDER BY id",
                          (row["id"],))
        result["tasks"] = [dict(t) for t in tasks]
    return result

def latest_substantive(c, pid):
    """Latest discussion-bearing event (opened/comment/summary); status
    events are bookkeeping and need not be covered by a summary."""
    r = c.execute("SELECT MAX(id) m FROM comments WHERE proposal_id=?"
                  " AND kind IN ('opened','comment','summary')",
                  (pid,)).fetchone()
    return r["m"] or 0

def return_info(c, tid):
    """Latest verdict for a task, so a re-claim after return carries the
    rework reason back to the holder (H1)."""
    a = c.execute("SELECT * FROM audit WHERE task_id=? AND event LIKE"
                  " 'verdict:%' ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
    if not a:
        return None
    verdict = a["event"].split(":", 1)[1]
    last = c.execute("SELECT summary FROM reports WHERE task_id=?"
                     " AND status='done' ORDER BY id DESC LIMIT 1",
                     (tid,)).fetchone()
    return {"verdict": verdict, "reason": a["detail"] or "",
            "at": a["ts"],
            "last_summary": last["summary"] if last else None}

def comment_view(r):
    return {k: r[k] for k in ("id", "proposal_id", "author_id", "kind", "body",
            "reply_to", "created_at")}

def expire(c):
    rows = c.execute("SELECT * FROM tasks WHERE status='claimed' AND lease_until<?",
                     (now(),)).fetchall()
    for r in rows:
        new = "frozen" if r["has_progress"] else "queued"
        c.execute("UPDATE tasks SET status=?,handle=NULL,lease_until=NULL,claimed_by=NULL,updated_at=? WHERE id=?",
                  (new, now(), r["id"]))
        audit(c, "system", "expire", r["id"], f"claimed->{new}")

def task_view(r):
    keys = set(r.keys())
    return {k: (r[k] if k in keys else None)
            for k in ("id","kind","title","goal","materials","acceptance","deadline",
                      "privacy","quota_policy","status","claimed_by","created_by",
                      "lease_until","created_at","updated_at","decision_id")}

def json_maybe(v):
    try:
        return json.loads(v)
    except Exception:
        return v

# Summary text, status reasons and decision notices belong to the same
# restricted stream. Apply visibility before pagination and cursor arithmetic.
def visible_comments(ident):
    return " AND kind IN ('opened','comment')" if ident.get("guest") else ""

def discussion_counts(c, ident, inbox=False):
    actor = ident["actor_id"]
    projection = "p.id proposal_id, p.title, p.status, p.updated_at last_activity," if inbox else ""
    groups = ("SELECT " + projection + " COUNT(cm.id) unread FROM proposals p"
              " LEFT JOIN read_cursors rc ON rc.proposal_id=p.id AND rc.actor_id=?"
              " JOIN comments cm ON cm.proposal_id=p.id"
              " AND cm.id > COALESCE(rc.last_read_comment_id,0)"
              " AND cm.author_id != ?" + visible_comments(ident) +
              " GROUP BY p.id")
    if inbox:
        return [dict(r) for r in c.execute(groups + " ORDER BY p.id", (actor, actor))]
    n, total = c.execute("SELECT COUNT(*), COALESCE(SUM(unread),0) FROM (" +
                         groups + ")", (actor, actor)).fetchone()
    return {"has_discussion": bool(n), "unread_proposals": n, "total_unread": total}

# Keep credentials out of the public ledger projections. A missing row, NULL
# verifier or expired timestamp always denies access, including after restart.
def enroll_guest(role, token, expires_at, actor="operator"):
    if not RESIDENTS[role].get("guest") or not token or expires_at <= now():
        raise ValueError("invalid enrollment")
    with closing(db()) as c, c:
        inserted = c.execute(
            "INSERT OR IGNORE INTO guest_credentials(role,digest,expires_at) VALUES(?,?,?)",
            (role, hashlib.sha256(token.encode()).hexdigest(), expires_at)).rowcount
        if inserted:
            c.execute("INSERT INTO guest_audit VALUES(?,?,?,?)",
                      (actor, "enroll", now(), "ok"))
        return bool(inserted)


def readonly():
    uri = Path(DB_PATH).resolve().as_uri() + "?mode=ro"
    c = sqlite3.connect(uri, uri=True)
    c.row_factory = sqlite3.Row
    c.execute("BEGIN")
    return c


def guest_role(token):
    digest = hashlib.sha256(token.encode()).hexdigest()
    with closing(readonly()) as c:
        for row in c.execute("SELECT * FROM guest_credentials WHERE digest IS NOT NULL"):
            if (RESIDENTS.get(row["role"], {}).get("guest") and
                    hmac.compare_digest(digest, row["digest"]) and now() < row["expires_at"]):
                return row["role"]
    return None


def overview(c, ident):
    counts = discussion_counts(c, ident, inbox=True)
    unread = {r["proposal_id"]: r["unread"] for r in counts}
    seats = [dict(role=k, actor_id=v["actor_id"], guest=bool(v.get("guest")))
             for k, v in RESIDENTS.items() if v["seat"]]
    proposals = [dict(r, unread=unread.get(r["id"], 0)) for r in c.execute(
        "SELECT id,title,author_id,status,updated_at FROM proposals"
        " WHERE privacy='public' ORDER BY updated_at DESC,id DESC")]
    result = dict(actor_id=ident["actor_id"], seats=seats, proposals=proposals,
                  unread=dict(unread_proposals=len(unread), total_unread=sum(unread.values())))
    if not ident.get("guest"):
        result["decisions"] = [decision_view(r, ident["role"] == "admin")
                               for r in c.execute("SELECT * FROM decisions ORDER BY id DESC")]
        if ident["role"] in CLOUD_ROLES:
            result["tasks"] = [dict(r) for r in c.execute(
                "SELECT id,title,kind,status,decision_id FROM tasks"
                " WHERE privacy='public' ORDER BY id DESC")]
    return result


MAX_ARTIFACT = 10 * 1024 * 1024
ARTIFACT_ID = re.compile(r"/artifacts/([a-f0-9]{32})")
GUEST_ACTION = re.compile(r"/guests/([A-Za-z0-9_.-]{1,64})/(rotate|revoke)")


@contextmanager
def artifact_dir():
    root = Path(DB_PATH).parent / "artifacts"
    root.mkdir(mode=0o700, exist_ok=True)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise PermissionError("unsafe artifact directory")
        yield fd
    finally:
        os.close(fd)


def artifact_name(value):
    name = unquote(value).strip()
    if not name or "/" in name or "\\" in name or ".." in name or ":" in name:
        return None
    return re.sub(r"[^\w .-]", "_", name).strip(" .")[:150] or None


def artifact_reader(ident):
    return not ident.get("guest") and ident["role"] in ("admin", "worker", "student")


# Never interpolate untrusted path segments (including unknown routes) in logs.
STATIC_PATHS = frozenset(("/", "/overview", "/artifacts", "/has_work", "/pending_review", "/has_discussion",
    "/my_questions", "/tasks", "/decisions", "/proposals", "/resident-unread",
    "/resident-messages", "/inbox", "/ask", "/claim", "/report", "/verdict"))
DETAIL_PATH = re.compile(r"/(?:tasks/[0-9]+(?:/requeue)?|proposals/[0-9]+"
                         r"(?:/(?:comments|transition|summary|confirmation|decide|read))?)")

def access_path(target):
    path = target.partition("?")[0]
    if ARTIFACT_ID.fullmatch(path):
        return "/artifacts/<id>"
    action = GUEST_ACTION.fullmatch(path)
    if action:
        return "/guests/<role>/" + action[2]
    if path in STATIC_PATHS:
        return path
    if DETAIL_PATH.fullmatch(path):
        return re.sub("[0-9]+", "<id>", path)
    return "/<unknown>"

def resident_unread(actor):
    return RESIDENT_STORE.unread(actor)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        # BaseHTTPRequestHandler's default includes the raw request line.
        pass

    def log_request(self, code="-", size="-"):
        try:
            ident = self.identity() if hasattr(self, "headers") else None
        except (OSError, ValueError):
            ident = None
        role = ident["role"] if ident else "anonymous"
        if role not in RESIDENTS and role != "anonymous":
            role = "practice"
        entry = dict(time=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                     role=role, path=access_path(getattr(self, "path", "")),
                     status=int(code))
        sys.stderr.write(json.dumps(entry) + "\n")
        sys.stderr.flush()

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def identity(self):
        if not hasattr(self, "_request_identity"):
            self._request_identity = self.authenticate()
        return self._request_identity

    def authenticate(self):
        """-> {role, actor_id, seat} or None. Seat defaults off for any
        role not explicitly configured in RESIDENTS."""
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return None
        tok = auth[7:].strip()
        if not tok or not tok.isascii():
            return None
        # Host-issued session seats have a separate authority and a fixed role.
        if tok.startswith("rt1."):
            match = re.fullmatch(r"rt1\.([a-f0-9]{32})\.([0-9]{10})\.([a-f0-9]{64})", tok)
            if not match: return None
            seat, until, signature = match.groups()
            if not now() <= int(until) <= now() + TICKET_TTL_SEC: return None
            try:
                with open(SEAT_KEY_PATH, "rb") as f:
                    key = f.read()
            except OSError:
                return None
            if len(key) != 32 or not hmac.compare_digest(signature,
                    hmac.digest(hmac.digest(key, seat.encode(), 'sha256'), tok.rsplit(".", 1)[0].encode(), "sha256").hex()):
                return None
            # Only the operator adapter can request this signed resident/session pair.
            st = CONFIG.get("session_tickets") or {}
            if not st.get("enabled", True):
                return None
            mapped = (st.get("seats") or {}).get(seat)
            if mapped:
                return {"role": mapped.get("role", "practice-" + seat),
                        "actor_id": mapped["actor_id"],
                        "seat": bool(mapped.get("seat", True)),
                        "guest": bool(mapped.get("guest", False))}
            d = st.get("default") or {}
            return {"role": d.get("role_prefix", "practice-") + seat,
                    "actor_id": d.get("actor_prefix", "guest-") + seat,
                    "seat": bool(d.get("seat", True)),
                    "guest": bool(d.get("guest", False))}
        tokens = load_tokens()
        for role, res in RESIDENTS.items():
            if res.get("guest"):
                continue
            stored = tokens.get(role)
            if stored and hmac.compare_digest(tok, stored):
                return dict(role=role, actor_id=res["actor_id"], seat=res["seat"], guest=False)
        role = guest_role(tok)
        if role:
            res = RESIDENTS[role]
            return dict(role=role, actor_id=res["actor_id"], seat=res["seat"], guest=True)
        return None

    def role(self):
        ident = self.identity()
        return ident["role"] if ident else None

    def require_seat(self):
        ident = self.identity()
        if ident is None:
            self.send_json(401, {"error": "unauthorized"})
            return None
        if not ident["seat"]:
            self.send_json(403, {"error": "no roundtable seat"})
            return None
        return ident

    def reject_forbidden(self, data):
        bad = [k for k in FORBIDDEN_FIELDS if k in data]
        if bad:
            self.send_json(400, {"error": f"fields not accepted: {','.join(bad)}"})
            return True
        return False

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n == 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode())
        except Exception:
            return None

    def require_any(self, roles):
        r = self.role()
        if r is None:
            self.send_json(401, {"error": "unauthorized"})
            return None
        if r not in roles:
            want = roles[0] if len(roles) == 1 else "one of " + "|".join(roles)
            self.send_json(403, {"error": f"requires {want}"})
            return None
        return r

    def practice_role(self, *others):
        ident = self.identity()
        if ident and ident["role"].startswith("practice-"):
            return ident["role"]
        return self.require_any(("student", *others))

    def require(self, role):
        return self.require_any((role,)) is not None

    def resident_actor(self):
        ident = self.require_seat()
        if not ident: return None
        actor = ident["actor_id"]
        if actor not in RESIDENT_ACTORS:
            self.send_json(403, {"error":"resident seat required"})
            return None
        return actor

    def page(self):
        html = Path(BASE, "overview.html").read_bytes()
        nonce = secrets.token_hex(16)
        html = html.replace(b"__NONCE__", nonce.encode())
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         f"default-src 'none'; script-src 'nonce-{nonce}'; "
                         f"style-src 'nonce-{nonce}'; connect-src 'self'; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.send_header("Content-Length", str(len(html)))
        self.end_headers()
        self.wfile.write(html)

    def change_guest(self, role, action):
        ident = self.identity()
        if not ident:
            return self.send_json(401, {"error": "unauthorized"})
        if ident["role"] != "admin" or ident.get("guest"):
            return self.send_json(403, {"error": "admin only"})
        n = self.headers.get("Content-Length", "0")
        data = self.body() if re.fullmatch("[0-9]{1,4}", n) else None
        status, reply = 400, {"error": "invalid request"}
        with closing(db()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            ts = now()
            if not RESIDENTS.get(role, {}).get("guest"):
                status, reply = 404, {"error": "unknown guest"}
            elif action == "revoke" and data == {}:
                c.execute("INSERT OR REPLACE INTO guest_credentials VALUES(?,NULL,?)",
                          (role, ts))
                status, reply = 200, {"revoked": True}
            elif action == "rotate" and isinstance(data, dict) and set(data) == {"expires_at"}:
                expiry = data["expires_at"]
                if type(expiry) is int and ts < expiry < 2**63:
                    token = secrets.token_urlsafe(32)
                    c.execute("INSERT OR REPLACE INTO guest_credentials VALUES(?,?,?)",
                              (role, hashlib.sha256(token.encode()).hexdigest(), expiry))
                    status, reply = 200, dict(token=token, expires_at=expiry)
            c.execute("INSERT INTO guest_audit VALUES(?,?,?,?)",
                      (ident["actor_id"], action, ts, "ok" if status == 200 else "denied"))
        return self.send_json(status, reply)

    def artifacts(self, method):
        ident = self.require_seat()
        if not ident:
            return
        owner = ident["actor_id"]
        all_files = artifact_reader(ident)
        if not all_files and not ident.get("guest"):
            return self.send_json(403, {"error": "artifact access denied"})
        match = ARTIFACT_ID.fullmatch(self.path)
        missing = {"error": "not found"}
        if not match and self.path != "/artifacts":
            return self.send_json(404, missing)
        if method == "POST" and not match:
            return self.upload(ident)
        if method == "POST" or (method == "DELETE" and not match):
            return self.send_json(405, {"error": "method not allowed"})
        with closing(readonly()) as c:
            if not match:
                rows = c.execute("SELECT * FROM artifacts WHERE ? OR uploader=?"
                                 " ORDER BY created_at DESC,id", (all_files, owner))
                return self.send_json(200, {"artifacts": [dict(r) for r in rows]})
            key = match[1]
            row = c.execute("SELECT * FROM artifacts WHERE id=?", (key,)).fetchone()
        if not row or (row["uploader"] != owner and not all_files):
            return self.send_json(404, missing)
        if method == "DELETE" and row["uploader"] != owner and ident["role"] != "admin":
            return self.send_json(403, {"error": "owner or admin only"})
        try:
            with artifact_dir() as root:
                fd = os.open(key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
                with os.fdopen(fd, "rb") as src:
                    info = os.fstat(fd)
                    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                            info.st_size != row["size"] or info.st_size > MAX_ARTIFACT):
                        return self.send_json(404, missing)
                    blob = src.read(MAX_ARTIFACT + 1)
                if hashlib.sha256(blob).hexdigest() != row["sha256"]:
                    return self.send_json(404, missing)
                if method == "DELETE":
                    with closing(db()) as c, c:
                        c.execute("DELETE FROM artifacts WHERE id=?", (key,))
                        os.unlink(key, dir_fd=root)
                    return self.send_json(200, {"deleted": True})
        except OSError:
            return self.send_json(404, missing)
        self.send_response(200)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" +
                         quote(row["filename"], safe=""))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(blob)))
        self.end_headers()
        self.wfile.write(blob)

    def upload(self, ident):
        name = artifact_name(self.headers.get("X-Filename", ""))
        length = self.headers.get("Content-Length", "")
        task = self.headers.get("X-Task-ID")
        if (self.headers.get_all("Transfer-Encoding") or not name or
                len(self.headers.get_all("Content-Length", [])) != 1 or
                not re.fullmatch("[0-9]{1,18}", length)):
            return self.send_json(400, {"error": "invalid name or length"})
        size = int(length)
        if size > MAX_ARTIFACT:
            return self.send_json(413, {"error": "file too large"})
        if task is not None:
            if ident.get("guest") or ident["role"] not in CLOUD_ROLES:
                return self.send_json(403, {"error": "task access denied"})
            if not re.fullmatch("[1-9][0-9]{0,17}", task):
                return self.send_json(400, {"error": "invalid task"})
            task = int(task)
            with closing(readonly()) as c:
                if not c.execute("SELECT 1 FROM tasks WHERE id=? AND privacy='public'",
                                 (task,)).fetchone():
                    return self.send_json(404, {"error": "unknown task"})
        blob = self.rfile.read(size)
        if len(blob) != size:
            return self.send_json(400, {"error": "incomplete file"})
        key = secrets.token_hex(16)
        meta = dict(id=key, filename=name, size=size, sha256=hashlib.sha256(blob).hexdigest(),
                    uploader=ident["actor_id"], created_at=now(), task_id=task)
        try:
            with artifact_dir() as root:
                fd = os.open(key, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                             0o600, dir_fd=root)
                try:
                    with os.fdopen(fd, "wb") as dst:
                        dst.write(blob)
                    with closing(db()) as c, c:
                        c.execute("INSERT INTO artifacts VALUES"
                                  "(:id,:filename,:size,:sha256,:uploader,:created_at,:task_id)", meta)
                except Exception:
                    os.unlink(key, dir_fd=root)
                    raise
        except (OSError, sqlite3.Error):
            return self.send_json(503, {"error": "storage unavailable"})
        return self.send_json(201, meta)

    def do_DELETE(self):
        self.__dict__.pop("_request_identity", None)
        return self.artifacts("DELETE")

    def do_GET(self):
        self.__dict__.pop("_request_identity", None)
        parsed = urlparse(self.path)
        path, qs = parsed.path, parse_qs(parsed.query)
        if path == "/":
            return self.page()
        if path == "/overview":
            ident = self.require_seat()
            if not ident: return
            if self.path != "/overview":
                return self.send_json(400, {"error": "unexpected query"})
            with closing(readonly()) as c:
                result = overview(c, ident)
            return self.send_json(200, result)
        if path == "/artifacts" or path.startswith("/artifacts/"):
            return self.artifacts("GET")
        if path == "/has_discussion":
            ident = self.require_seat()
            if not ident: return
            params = parse_qs(parsed.query, keep_blank_values=True)
            if parsed.query and (set(params) != {"for"} or len(params["for"]) != 1):
                return self.send_json(400, {"error": "invalid query"})
            if params and params["for"][0] != ident["actor_id"]:
                return self.send_json(403, {"error": "own actor only"})
            # Bypass db() and expire(): polling must never mutate any ledger.
            uri = Path(DB_PATH).resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as c:
                return self.send_json(200, discussion_counts(c, ident))
        if path == "/resident-unread":
            actor = self.resident_actor()
            if not actor: return
            if parsed.query:
                return self.send_json(400, {"error":"unexpected query"})
            try:
                result=resident_unread(actor)
            except Exception:
                return self.send_json(503, {"error":"public board unavailable"})
            return self.send_json(200,result)
        with LOCK, db() as c:
            expire(c); c.commit()
            if path == "/has_work":
                # unauthenticated within tailnet: bool only, for hook detectors (no secrets in hooks)
                who = (qs.get("for") or [None])[0]
                if who not in HAS_WORK_KIND:
                    return self.send_json(400, {"error": "for must be worker|student|teacher"})
                row = c.execute("SELECT COUNT(*) n FROM tasks WHERE status IN ('queued','returned')"
                                " AND privacy='public' AND kind=?",
                                (HAS_WORK_KIND[who],)).fetchone()
                self.send_json(200, {"has_work": row["n"] > 0})
            elif path == "/pending_review":
                # unauthenticated within tailnet: count only, for hook detectors
                row = c.execute("SELECT COUNT(*) n FROM tasks WHERE status='reported'").fetchone()
                self.send_json(200, {"count": row["n"]})
            elif path == "/my_questions":
                role = self.practice_role()
                if not role: return
                rows = c.execute("SELECT * FROM tasks WHERE kind='question'"
                                 " AND created_by=? ORDER BY id", (role,)).fetchall()
                out = []
                for r in rows:
                    reps = c.execute("SELECT * FROM reports WHERE task_id=?"
                                     " AND status='done' ORDER BY id",
                                     (r["id"],)).fetchall()
                    # validity (AN2): only the latest done report can be
                    # current, and only while the task stands answered/
                    # accepted; returned/rejected history stays labelled
                    answers = []
                    for i, x in enumerate(reps):
                        latest = i == len(reps) - 1
                        if not latest:
                            validity = "superseded"
                        elif r["status"] in ("answered", "accepted"):
                            validity = "current"
                        elif r["status"] == "rejected":
                            validity = "rejected"
                        else:
                            validity = "returned"
                        answers.append(
                            {"report_id": x["id"], "summary": x["summary"],
                             "evidence": json_maybe(x["evidence"]),
                             "answered_by": x["role"],
                             "answered_by_actor":
                                 RESIDENTS.get(x["role"], {}).get(
                                     "actor_id", x["role"]),
                             "validity": validity,
                             "created_at": x["created_at"]})
                    out.append({**task_view(r), "answers": answers})
                self.send_json(200, {"questions": out})
            elif path == "/tasks":
                # admin+worker (both cloud residents): non-public tasks are
                # invisible to either; worker lists to check recent practice
                # homework before assigning. student unchanged (403).
                if self.require_any(("admin", "worker")) is None: return
                kind = (qs.get("kind") or [None])[0]
                if kind is not None and kind not in KINDS:
                    return self.send_json(400, {"error": "bad kind"})
                rows = c.execute("SELECT * FROM tasks WHERE privacy='public'"
                                 " AND (? IS NULL OR kind=?) ORDER BY id",
                                 (kind, kind)).fetchall()
                self.send_json(200, {"tasks": [task_view(r) for r in rows]})
            elif path.startswith("/tasks/"):
                # worker may read public task detail (own homework reports);
                # non-public stays 404 for both cloud roles
                if self.require_any(("admin", "worker")) is None: return
                try:
                    tid = int(path.split("/")[2])
                except Exception:
                    return self.send_json(400, {"error": "bad id"})
                r = c.execute("SELECT * FROM tasks WHERE id=? AND privacy='public'",
                              (tid,)).fetchone()
                if not r:
                    return self.send_json(404, {"error": "no such task"})
                reps = c.execute("SELECT * FROM reports WHERE task_id=? ORDER BY id", (tid,)).fetchall()
                aud = c.execute("SELECT * FROM audit WHERE task_id=? ORDER BY id", (tid,)).fetchall()
                decision = None
                if r["decision_id"] is not None:
                    d = c.execute("SELECT * FROM decisions WHERE id=?",
                                  (r["decision_id"],)).fetchone()
                    if d:
                        decision = decision_view(d, self.role() == "admin")
                self.send_json(200, {"task": task_view(r), "decision": decision,
                                     "reports": [dict(x) for x in reps],
                                     "audit": [dict(x) for x in aud]})
            elif path == "/decisions":
                ident = self.require_seat()
                if ident is None: return
                if ident.get("guest"):
                    return self.send_json(403, {"error": "guest seat has no decision ledger access"})
                rows = c.execute("SELECT * FROM decisions ORDER BY id").fetchall()
                self.send_json(200, {"decisions":
                    [linked_decision(c, r, ident["role"]) for r in rows]})
            elif path == "/proposals":
                ident = self.require_seat()
                if ident is None: return
                status = (qs.get("status") or [None])[0]
                if status is not None and status not in PROPOSAL_STATUSES:
                    return self.send_json(400, {"error": "bad status"})
                try:
                    limit = min(int((qs.get("limit") or [50])[0]), 200)
                    offset = int((qs.get("offset") or [0])[0])
                except Exception:
                    return self.send_json(400, {"error": "bad limit/offset"})
                rows = c.execute(
                    "SELECT * FROM proposals WHERE (? IS NULL OR status=?)"
                    " ORDER BY id LIMIT ? OFFSET ?",
                    (status, status, limit, offset)).fetchall()
                self.send_json(200, {"proposals": [proposal_view(r, ident.get("guest")) for r in rows]})
            elif path == "/resident-messages":
                actor = self.resident_actor()
                if not actor: return
                if parsed.query:
                    return self.send_json(400, {"error":"unexpected query"})
                try:
                    result=RESIDENT_STORE.letters(actor)
                    # The legacy SQL pair constraint is internal. Every resident sees every message.
                    for message in result["messages"]:
                        message["recipient"]="all"
                except Exception:
                    return self.send_json(503, {"error":"public board unavailable"})
                self.send_json(200,result)
            elif path == "/inbox":
                ident = self.require_seat()
                if ident is None: return
                items = discussion_counts(c, ident, inbox=True)
                self.send_json(200, {"items": items[:50],
                                     "unread_proposals": len(items),
                                     "total_unread": sum(i["unread"] for i in items)})
            elif path.startswith("/proposals/"):
                ident = self.require_seat()
                if ident is None: return
                parts = path.split("/")
                try:
                    pid = int(parts[2])
                except Exception:
                    return self.send_json(400, {"error": "bad id"})
                p = c.execute("SELECT * FROM proposals WHERE id=?", (pid,)).fetchone()
                if not p:
                    return self.send_json(404, {"error": "no such proposal"})
                if len(parts) == 3:
                    cur = c.execute(
                        "SELECT last_read_comment_id FROM read_cursors"
                        " WHERE actor_id=? AND proposal_id=?",
                        (ident["actor_id"], pid)).fetchone()
                    last = cur["last_read_comment_id"] if cur else 0
                    visible = visible_comments(ident)
                    unread, first_unread = c.execute(
                        "SELECT COUNT(*), MIN(id) FROM comments WHERE proposal_id=?"
                        " AND id>? AND author_id!=?" + visible,
                        (pid, last, ident["actor_id"])).fetchone()
                    latest = c.execute(
                        "SELECT MAX(id) FROM comments WHERE proposal_id=?" + visible,
                        (pid,)).fetchone()[0]
                    guest = ident.get("guest")
                    result = dict(proposal=proposal_view(p, guest), unread=unread,
                                  first_unread_comment_id=first_unread,
                                  latest_comment_id=latest or 0,
                                  last_read_comment_id=last)
                    if not guest:
                        dec = c.execute("SELECT * FROM decisions WHERE proposal_id=?"
                                        " ORDER BY id DESC LIMIT 1", (pid,)).fetchone()
                        result["decision"] = linked_decision(c, dec, ident["role"])
                    self.send_json(200, result)
                elif len(parts) == 4 and parts[3] == "comments":
                    try:
                        after = int((qs.get("after_id") or [0])[0])
                        limit = max(1, min(int((qs.get("limit") or [50])[0]), 200))
                    except Exception:
                        return self.send_json(400, {"error": "bad after_id/limit"})
                    rows = c.execute(
                        "SELECT * FROM comments WHERE proposal_id=? AND id>?" + visible_comments(ident) +
                        " ORDER BY id LIMIT ?", (pid, after, limit + 1)).fetchall()
                    has_more = len(rows) > limit
                    rows = rows[:limit]
                    self.send_json(200, {"comments": [comment_view(r) for r in rows],
                                         "has_more": has_more,
                                         "through_id": rows[-1]["id"] if rows else after})
                else:
                    self.send_json(404, {"error": "not found"})
            else:
                self.send_json(404, {"error": "not found"})

    def do_POST(self):
        self.__dict__.pop("_request_identity", None)
        if self.path.startswith("/artifacts"):
            return self.artifacts("POST")
        action = GUEST_ACTION.fullmatch(self.path)
        if action:
            return self.change_guest(*action.groups())
        data = self.body()
        if not isinstance(data, dict):
            return self.send_json(400, {"error": "bad json"})
        if self.path in ("/ask", "/claim", "/report", "/verdict") and any(
                k in data for k in ("actor_id", "role", "author", "author_id",
                                    "residentId", "sessionId", "seat", "created_by",
                                    "claimed_by", "decision_id", "proposal_id")):
            return self.send_json(400, {"error": "identity and binding fields not accepted"})
        requeue = re.fullmatch(r"/tasks/([0-9]{1,19})/requeue", self.path)
        if requeue:
            if not self.require("admin"): return
            tid = int(requeue[1])
            reason = data.get("reason")
            if (not 0 < tid < 2**63 or set(data) != {"reason"} or
                    not isinstance(reason, str) or not reason.strip() or len(reason) > 1000):
                return self.send_json(400, {"error": "need valid task and reason (1-1000)"})
            with LOCK, db() as c:
                row = c.execute("SELECT status FROM tasks WHERE id=? AND privacy='public'",
                                (tid,)).fetchone()
                if not row:
                    return self.send_json(404, {"error": "no such task"})
                old = row["status"]
                if old not in ("frozen", "blocked"):
                    return self.send_json(409, {"error": "task must be frozen or blocked"})
                changed = c.execute(
                    "UPDATE tasks SET status='queued',handle=NULL,lease_until=NULL,"
                    " claimed_at=NULL,claimed_by=NULL,has_progress=0,updated_at=?"
                    " WHERE id=? AND status=? AND privacy='public'", (now(), tid, old))
                if changed.rowcount != 1:
                    return self.send_json(409, {"error": "task changed"})
                audit(c, "admin", "requeue", tid, f"{old}->queued: {reason.strip()}",
                      actor_id=self.identity()["actor_id"])
                c.commit()
            return self.send_json(200, {"task_id": tid, "status": "queued"})
        with LOCK, db() as c:
            expire(c)
            if self.path == "/tasks":
                role = self.require_any(("admin", "worker"))
                if role is None: return
                # kind is a legitimate field here; every other authority
                # field is rejected outright, never honored
                bad = [k for k in FORBIDDEN_FIELDS
                       if k != "kind" and k in data]
                bad.extend(k for k in ("created_by", "claimed_by") if k in data)
                if bad:
                    return self.send_json(400, {"error":
                        f"fields not accepted: {','.join(bad)}"})
                kind = data.get("kind") or "work"
                if kind not in KINDS:
                    return self.send_json(400, {"error": "kind must be work|practice|question"})
                privacy = data.get("privacy") or "public"
                if privacy not in ("public", "private-lan", "local-only"):
                    return self.send_json(400, {"error": "bad privacy"})
                if role == "worker" and (kind != "practice"
                                         or privacy != "public"):
                    # worker may only post public practice
                    # homework for the student; everything else is admin's
                    return self.send_json(403, {"error":
                        "worker may only create public practice tasks"})
                if role == "worker" and (not data.get("title")
                                         or not data.get("goal")):
                    return self.send_json(400, {"error":
                        "need title and goal"})
                if kind in ("practice", "question") and privacy != "public":
                    # never silently downgrade privacy; claimable kinds are
                    # public-only, anything else is refused at creation
                    return self.send_json(400, {"error":
                        "practice/question must be public"})
                pid = did = None
                if "proposal_id" in data:
                    if role != "admin":
                        return self.send_json(403, {"error": "admin required for decision tasks"})
                    pid = data["proposal_id"]
                    if (type(pid) is not int or not 0 < pid < 2**63 or privacy != "public"
                            or not all(isinstance(data.get(k), str) and data[k].strip()
                                       for k in ("title", "goal"))):
                        return self.send_json(400, {"error": "need public task, title, goal and proposal_id"})
                    row = c.execute(
                        "SELECT p.status,d.id,d.outcome FROM proposals p"
                        " LEFT JOIN decisions d ON d.proposal_id=p.id"
                        " AND d.summary_comment_id=p.summary_comment_id"
                        " WHERE p.id=? ORDER BY d.id DESC LIMIT 1", (pid,)).fetchone()
                    if not row:
                        return self.send_json(404, {"error": "no such proposal"})
                    if row["status"] != "decided" or row["outcome"] != "approved":
                        return self.send_json(409, {"error": "approved decision required"})
                    did = row["id"]
                idem_key = data.get("idempotency_key")
                stored_key = f"{role}:{idem_key}" if idem_key else None
                if stored_key:
                    prev = c.execute("SELECT * FROM tasks WHERE"
                                     " idempotency_key=?",
                                     (stored_key,)).fetchone()
                    if prev:
                        same = (prev["decision_id"] == did
                                and prev["title"] == data.get("title")
                                and prev["goal"] == data.get("goal")
                                and prev["kind"] == kind
                                and prev["privacy"] == privacy)
                        if not same:
                            return self.send_json(409, {"error":
                                "idempotency key reused with different content"})
                        return self.send_json(200, {"task_id": prev["id"],
                            "status": prev["status"], "kind": prev["kind"], "decision_id": did,
                            "duplicate": True})
                cur = c.execute(
                    "INSERT INTO tasks(title,goal,materials,acceptance,deadline,privacy,quota_policy,status,kind,created_by,created_at,updated_at,idempotency_key,decision_id)"
                    " VALUES(?,?,?,?,?,?,?,'queued',?,?,?,?,?,?)",
                    (data.get("title"), data.get("goal"), data.get("materials"),
                     data.get("acceptance"), data.get("deadline"), privacy,
                     data.get("quota_policy"), kind, role, now(), now(),
                     stored_key, did))
                tid = cur.lastrowid
                ident = self.identity()
                audit(c, role, "create", tid,
                      f"kind={kind} privacy={privacy} title={data.get('title')}"
                      + (f" decision_id={did}" if did else ""), proposal_id=pid,
                      actor_id=ident["actor_id"] if ident else None)
                c.commit()
                self.send_json(201, {"task_id": tid, "status": "queued", "kind": kind,
                                     "decision_id": did})

            elif self.path == "/ask":
                role = self.practice_role()
                if not role: return
                title = (data.get("title") or "").strip()
                goal = (data.get("goal") or "").strip()
                if not title or not goal:
                    return self.send_json(400, {"error": "need title and goal"})
                if len(title) > 200 or len(goal) > 4000 or "\n" in title:
                    return self.send_json(400, {"error":
                        "title one line <=200, goal <=4000"})
                idem_key = data.get("idempotency_key")
                stored_key = f"{role}:{idem_key}" if idem_key else None
                if stored_key:
                    prev = c.execute("SELECT * FROM tasks WHERE"
                                     " idempotency_key=?",
                                     (stored_key,)).fetchone()
                    if prev:
                        if prev["title"] != title or prev["goal"] != goal:
                            return self.send_json(409, {"error":
                                "idempotency key reused with different content"})
                        return self.send_json(200, {"task_id": prev["id"],
                            "status": prev["status"], "kind": "question",
                            "duplicate": True})
                cur = c.execute(
                    "INSERT INTO tasks(title,goal,privacy,status,kind,created_by,created_at,updated_at,idempotency_key)"
                    " VALUES(?,?,'public','queued','question',?,?,?,?)",
                    (title, goal, role, now(), now(), stored_key))
                tid = cur.lastrowid
                audit(c, role, "ask", tid, f"title={title}",
                      actor_id=self.identity()["actor_id"])
                c.commit()
                self.send_json(201, {"task_id": tid, "status": "queued", "kind": "question"})

            elif self.path == "/claim":
                role = self.practice_role("worker", "admin")
                if role is None: return
                want = data.get("kind")
                if want is not None and want not in CLAIM_KINDS.get(role, ("practice",)):
                    return self.send_json(403, {"error": f"{role} cannot claim kind {want}"})
                kinds = (want,) if want else CLAIM_KINDS.get(role, ("practice",))
                # one held task per role across kinds (legacy NULL claimer = worker)
                held = c.execute(
                    "SELECT * FROM tasks WHERE status='claimed' AND (claimed_by=?"
                    " OR (claimed_by IS NULL AND ?=?)) ORDER BY id LIMIT 1",
                    (role, role, LEGACY_NULL_CLAIMER)).fetchone()
                if held:
                    return self.send_json(200, {"task": task_view(held),
                                                "task_handle": held["handle"],
                                                "lease_until": held["lease_until"],
                                                "return_info": return_info(c, held["id"]),
                                                "already_held": True})
                marks = ",".join("?" * len(kinds))
                r = c.execute("SELECT * FROM tasks WHERE status IN ('queued','returned')"
                              f" AND privacy='public' AND kind IN ({marks})"
                              " ORDER BY id LIMIT 1", kinds).fetchone()
                if not r:
                    return self.send_json(200, {"task": None})
                handle = secrets.token_urlsafe(32)
                lease = now() + LEASE_SEC
                c.execute("UPDATE tasks SET status='claimed',handle=?,lease_until=?,claimed_at=?,claimed_by=?,has_progress=0,updated_at=? WHERE id=?",
                          (handle, lease, now(), role, now(), r["id"]))
                ident = self.identity()
                audit(c, role, "claim", r["id"],
                      f"from={r['status']} kind={r['kind']}",
                      actor_id=ident["actor_id"] if ident else None)
                c.commit()
                r = c.execute("SELECT * FROM tasks WHERE id=?", (r["id"],)).fetchone()
                self.send_json(200, {"task": task_view(r), "task_handle": handle,
                                     "return_info": return_info(c, r["id"]),
                                     "lease_until": lease})

            elif self.path == "/report":
                role = self.practice_role("worker", "admin")
                if role is None: return
                handle = data.get("task_handle")
                key = data.get("idempotency_key")
                status = data.get("status")
                if not handle or not key or status not in ("progress", "done", "blocked"):
                    return self.send_json(400, {"error": "need task_handle, idempotency_key, status in progress|done|blocked"})
                if not str(data.get("summary") or "").strip():
                    return self.send_json(400, {"error": "summary must not be empty"})
                content = json.dumps({k: data.get(k) for k in
                    ("status","summary","artifacts","evidence","quota_note")},
                    sort_keys=True, ensure_ascii=False)
                chash = hashlib.sha256(content.encode()).hexdigest()
                # Namespace the global UNIQUE column, retaining old retries for legacy roles.
                if not isinstance(key, str) or not isinstance(handle, str):
                    return self.send_json(400, {"error":"invalid report key"})
                legacy = key
                key = "rt1:" + content_hash([role, handle, key])
                prev = c.execute("SELECT * FROM reports WHERE idempotency_key=? AND role=?", (key, role)).fetchone()
                if not prev and role in RESIDENTS and not legacy.startswith("rt1:"):
                    prev = c.execute("SELECT * FROM reports WHERE idempotency_key=? AND role=?", (legacy, role)).fetchone()
                if prev:
                    if prev["content_hash"] == chash:
                        t = c.execute("SELECT status, lease_until FROM tasks"
                                      " WHERE id=?", (prev["task_id"],)).fetchone()
                        return self.send_json(200, {"report_id": prev["id"],
                            "task_id": prev["task_id"], "duplicate": True,
                            "report_status": prev["status"],
                            "task_status": t["status"] if t else None,
                            "lease_until": t["lease_until"] if t else None})
                    return self.send_json(409, {"error": "idempotency key reused with different content"})
                r = c.execute("SELECT * FROM tasks WHERE handle=? AND status='claimed'", (handle,)).fetchone()
                if not r:
                    return self.send_json(409, {"error": "handle invalid or lease expired"})
                if (r["claimed_by"] or LEGACY_NULL_CLAIMER) != role:
                    return self.send_json(403, {"error": "task held by another role"})
                cur = c.execute(
                    "INSERT INTO reports(task_id,idempotency_key,content_hash,status,summary,artifacts,evidence,quota_note,created_at,role)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (r["id"], key, chash, status, data.get("summary"),
                     json.dumps(data.get("artifacts") or [], ensure_ascii=False),
                     json.dumps(data.get("evidence") or [], ensure_ascii=False),
                     data.get("quota_note"), now(), role))
                rid = cur.lastrowid
                if status == "progress":
                    lease = now() + LEASE_SEC
                    c.execute("UPDATE tasks SET lease_until=?,has_progress=1,updated_at=? WHERE id=?",
                              (lease, now(), r["id"]))
                    audit(c, role, "report:progress", r["id"], f"report_id={rid}", actor_id=self.identity()["actor_id"])
                    c.commit()
                    self.send_json(200, {"report_id": rid, "task_id": r["id"], "lease_until": lease})
                else:
                    # a question's done report is the answer: terminal 'answered',
                    # not queued for admin review (verdict can still return it)
                    if status == "done":
                        new = "answered" if r["kind"] == "question" else "reported"
                    else:
                        new = "blocked"
                    c.execute("UPDATE tasks SET status=?,handle=NULL,lease_until=NULL,claimed_by=NULL,updated_at=? WHERE id=?",
                              (new, now(), r["id"]))
                    audit(c, role, f"report:{status}", r["id"], f"report_id={rid}", actor_id=self.identity()["actor_id"])
                    c.commit()
                    self.send_json(200, {"report_id": rid, "task_id": r["id"], "status": new})

            elif self.path == "/verdict":
                if not self.require("admin"): return
                tid, verdict = data.get("task_id"), data.get("verdict")
                if verdict not in ("accept", "return", "reject"):
                    return self.send_json(400, {"error": "verdict must be accept|return|reject"})
                r = c.execute("SELECT * FROM tasks WHERE id=? AND privacy='public'",
                              (tid,)).fetchone()
                if not r:
                    return self.send_json(404, {"error": "no such task"})
                if r["status"] != "reported" and not (
                        r["kind"] == "question" and r["status"] == "answered"):
                    return self.send_json(409, {"error": f"cannot verdict task in status {r['status']}"})
                new = {"accept": "accepted", "return": "returned", "reject": "rejected"}[verdict]
                c.execute("UPDATE tasks SET status=?,updated_at=? WHERE id=?", (new, now(), tid))
                audit(c, "admin", f"verdict:{verdict}", tid,
                      data.get("reason") or "", actor_id=self.identity()["actor_id"])
                c.commit()
                self.send_json(200, {"task_id": tid, "status": new})

            elif self.path == "/resident-messages":
                actor = self.resident_actor()
                if not actor: return
                if (not isinstance(data,dict) or set(data)!={"text","request_id"}
                    or type(data["text"])!=str or not data["text"].strip() or len(data["text"])>400
                    or type(data["request_id"])!=str or not re.fullmatch("[a-zA-Z0-9_-]{1,64}",data["request_id"])):
                    return self.send_json(400, {"error":"invalid message"})
                key = data["request_id"]
                try:
                    fresh,result=RESIDENT_STORE.post(actor,data["text"],key,now())
                    result["recipient"]="all"
                except ValueError:
                    return self.send_json(409, {"error":"request id reused"})
                except Exception:
                    return self.send_json(503, {"error":"public board unavailable"})
                self.send_json(201 if fresh else 200,result)
            elif self.path == "/proposals":
                ident = self.require_seat()
                if ident is None: return
                if ident.get("guest"):
                    return self.send_json(403, {"error": "guest seat may comment, not open proposals"})
                if self.reject_forbidden(data): return
                if data.get("privacy") not in (None, "public"):
                    return self.send_json(400, {"error": "proposals are public only"})
                title, body, key = data.get("title"), data.get("body"), data.get("idempotency_key")
                if not title or not body or not key:
                    return self.send_json(400, {"error": "need title, body, idempotency_key"})
                if len(title) > 200 or len(body) > 10000:
                    return self.send_json(400, {"error":
                        "title <=200, body <=10000"})
                chash = content_hash({"title": title, "body": body})
                prev = c.execute("SELECT * FROM proposals WHERE author_id=?"
                                 " AND idempotency_key=?",
                                 (ident["actor_id"], key)).fetchone()
                if prev:
                    if prev["content_hash"] == chash:
                        return self.send_json(200, {"proposal_id": prev["id"],
                            "status": prev["status"], "author_id": prev["author_id"],
                            "privacy": prev["privacy"], "duplicate": True})
                    return self.send_json(409, {"error": "idempotency key reused with different content"})
                cur = c.execute(
                    "INSERT INTO proposals(author_id,title,body,status,privacy,"
                    "idempotency_key,content_hash,created_at,updated_at)"
                    " VALUES(?,?,?,'open','public',?,?,?,?)",
                    (ident["actor_id"], title, body, key, chash, now(), now()))
                pid = cur.lastrowid
                # opened event shares the comment sequence so unread math is one stream
                c.execute(
                    "INSERT INTO comments(proposal_id,author_id,kind,body,"
                    "idempotency_key,content_hash,created_at)"
                    " VALUES(?,?,'opened',?,?,?,?)",
                    (pid, ident["actor_id"], title, f"opened:{pid}",
                     content_hash({"opened": pid, "title": title}), now()))
                audit(c, ident["role"], "proposal:create", None,
                      f"title={title}", proposal_id=pid, actor_id=ident["actor_id"])
                c.commit()
                self.send_json(201, {"proposal_id": pid, "status": "open",
                                     "author_id": ident["actor_id"],
                                     "privacy": "public"})

            elif self.path.startswith("/proposals/"):
                ident = self.require_seat()
                if ident is None: return
                parts = self.path.split("/")
                try:
                    pid = int(parts[2])
                except Exception:
                    return self.send_json(400, {"error": "bad id"})
                p = c.execute("SELECT * FROM proposals WHERE id=?", (pid,)).fetchone()
                if not p:
                    return self.send_json(404, {"error": "no such proposal"})
                if len(parts) == 4 and parts[3] == "comments":
                    if self.reject_forbidden(data): return
                    body, key = data.get("body"), data.get("idempotency_key")
                    reply_to = data.get("reply_to")
                    if not body or not key:
                        return self.send_json(400, {"error": "need body, idempotency_key"})
                    if len(body) > 4000:
                        return self.send_json(400, {"error": "body <=4000"})
                    if reply_to is not None:
                        rt = c.execute("SELECT id FROM comments WHERE id=?"
                                       " AND proposal_id=?" + visible_comments(ident),
                                       (reply_to, pid)).fetchone()
                        if not rt:
                            return self.send_json(400, {"error": "reply_to not in proposal"})
                    chash = content_hash({"proposal_id": pid, "body": body,
                                          "reply_to": reply_to})
                    prev = c.execute("SELECT * FROM comments WHERE author_id=?"
                                     " AND idempotency_key=?",
                                     (ident["actor_id"], key)).fetchone()
                    if prev:
                        # replay resolves even if the proposal has since
                        # closed: the comment did land (ID2)
                        if prev["content_hash"] == chash:
                            return self.send_json(200, {"comment_id": prev["id"],
                                "proposal_id": pid, "author_id": prev["author_id"],
                                "kind": prev["kind"], "duplicate": True,
                                "proposal_status": p["status"]})
                        return self.send_json(409, {"error": "idempotency key reused with different content"})
                    if p["status"] in ("closed", "decided"):
                        return self.send_json(409, {"error":
                            f"proposal {p['status']}"})
                    if ident.get("guest") and p["status"] == "awaiting_user":
                        # a comment here would reopen the proposal and
                        # stale the frozen summary: that is a state move,
                        # which guest seats may not make
                        return self.send_json(409, {"error":
                            "guest seat cannot comment while awaiting_user"})
                    cur = c.execute(
                        "INSERT INTO comments(proposal_id,author_id,kind,body,"
                        "reply_to,idempotency_key,content_hash,created_at)"
                        " VALUES(?,?,'comment',?,?,?,?,?)",
                        (pid, ident["actor_id"], body, reply_to, key, chash, now()))
                    cid = cur.lastrowid
                    new_status = p["status"]
                    if p["status"] == "awaiting_user":
                        # discussion stays open, but a frozen summary no
                        # longer covers the thread: back to open, summary
                        # kept as history (summary_through_id < cid = stale)
                        new_status = "open"
                        invalidate_confirmations(c, pid)
                        c.execute("UPDATE proposals SET status='open',"
                                  "updated_at=? WHERE id=?", (now(), pid))
                        status_event(c, pid, ident["actor_id"],
                                     "awaiting_user", "open",
                                     f"new comment {cid} after summary; "
                                     "summary is stale")
                    else:
                        c.execute("UPDATE proposals SET updated_at=? WHERE id=?",
                                  (now(), pid))
                    audit(c, ident["role"], "proposal:comment", None,
                          f"comment_id={cid}", proposal_id=pid,
                          actor_id=ident["actor_id"])
                    c.commit()
                    self.send_json(201, {"comment_id": cid, "proposal_id": pid,
                                         "author_id": ident["actor_id"],
                                         "kind": "comment",
                                         "reopened": new_status != p["status"],
                                         "summary_stale": new_status != p["status"],
                                         "proposal_status": new_status})
                elif len(parts) == 4 and parts[3] == "transition":
                    if self.reject_forbidden(data): return
                    if ident["role"] != "admin":
                        return self.send_json(403, {"error":
                            "only admin moves proposal state"})
                    to = data.get("to")
                    reason = data.get("reason")
                    reason_text = data.get("reason_text")
                    dup = data.get("duplicate_of")
                    if to not in PROPOSAL_STATUSES:
                        return self.send_json(400, {"error":
                            "to must be open|summarizing|awaiting_user|closed"
                            " (decided only via /decide)"})
                    frm = p["status"]
                    if to not in TRANSITIONS.get(frm, ()):
                        hint = ("; post a summary to reach awaiting_user"
                                if to == "awaiting_user" else "")
                        return self.send_json(409, {"error":
                            f"illegal transition {frm} -> {to}{hint}"})
                    if to == "closed":
                        if reason == "rejected_by_user":
                            return self.send_json(400, {"error":
                                "rejected_by_user only via /decide"})
                        if reason not in CLOSED_REASONS:
                            return self.send_json(400, {"error":
                                "closing needs reason in "
                                + "|".join(CLOSED_REASONS)})
                        if reason == "duplicate":
                            if not isinstance(dup, int) or dup == pid:
                                return self.send_json(400, {"error":
                                    "duplicate needs duplicate_of other proposal"})
                            tgt = c.execute("SELECT id FROM proposals"
                                            " WHERE id=?", (dup,)).fetchone()
                            if not tgt:
                                return self.send_json(400, {"error":
                                    "duplicate_of not found"})
                        elif dup is not None:
                            return self.send_json(400, {"error":
                                "duplicate_of only with reason=duplicate"})
                        if reason == "other" and not reason_text:
                            return self.send_json(400, {"error":
                                "reason=other needs reason_text"})
                    elif frm == "closed":  # reopen
                        if not reason:
                            return self.send_json(400, {"error":
                                "reopen needs reason"})
                        if dup is not None:
                            return self.send_json(400, {"error":
                                "duplicate_of only when closing as duplicate"})
                    elif dup is not None:
                        return self.send_json(400, {"error":
                            "duplicate_of only when closing as duplicate"})
                    if frm == "awaiting_user":
                        invalidate_confirmations(c, pid)
                    note = reason or ""
                    if reason_text:
                        note = f"{note}: {reason_text}" if note else reason_text
                    if to == "closed" and reason == "duplicate":
                        note = f"duplicate of proposal {dup}"
                    if to == "closed":
                        c.execute("UPDATE proposals SET status='closed',"
                                  "closed_reason=?,closed_reason_text=?,"
                                  "duplicate_of=?,updated_at=? WHERE id=?",
                                  (reason, reason_text,
                                   dup if reason == "duplicate" else None,
                                   now(), pid))
                    elif frm == "closed":
                        c.execute("UPDATE proposals SET status=?,"
                                  "closed_reason=NULL,closed_reason_text=NULL,"
                                  "duplicate_of=NULL,updated_at=? WHERE id=?",
                                  (to, now(), pid))
                    else:
                        c.execute("UPDATE proposals SET status=?,"
                                  "updated_at=? WHERE id=?", (to, now(), pid))
                    eid = status_event(c, pid, ident["actor_id"], frm, to, note)
                    audit(c, ident["role"], "proposal:transition", None,
                          f"{frm}->{to} {note}", proposal_id=pid,
                          actor_id=ident["actor_id"])
                    c.commit()
                    self.send_json(200, {"proposal_id": pid, "from": frm,
                                         "status": to,
                                         "status_event_id": eid})
                elif len(parts) == 4 and parts[3] == "summary":
                    if self.reject_forbidden(data): return
                    if ident["role"] != "admin":
                        return self.send_json(403, {"error":
                            "only admin posts summaries"})
                    body, key = data.get("body"), data.get("idempotency_key")
                    through = data.get("through_comment_id")
                    if not body or not key or not isinstance(through, int):
                        return self.send_json(400, {"error":
                            "need body, idempotency_key, through_comment_id"})
                    chash = content_hash({"proposal_id": pid, "body": body,
                                          "through": through,
                                          "kind": "summary"})
                    prev = c.execute("SELECT * FROM comments WHERE author_id=?"
                                     " AND idempotency_key=?",
                                     (ident["actor_id"], key)).fetchone()
                    if prev:
                        if prev["content_hash"] == chash:
                            return self.send_json(200, {
                                "comment_id": prev["id"], "proposal_id": pid,
                                "kind": "summary", "duplicate": True,
                                "summary_through_id":
                                    p["summary_through_id"],
                                "status": p["status"]})
                        return self.send_json(409, {"error":
                            "idempotency key reused with different content"})
                    if p["status"] != "summarizing":
                        return self.send_json(409, {"error":
                            f"summary needs summarizing state, now {p['status']}"})
                    ok = c.execute("SELECT id FROM comments WHERE id=?"
                                   " AND proposal_id=?",
                                   (through, pid)).fetchone()
                    if not ok:
                        return self.send_json(400, {"error":
                            "through_comment_id not in proposal"})
                    if through < (p["summary_through_id"] or 0):
                        return self.send_json(400, {"error":
                            "through_comment_id before previous summary"})
                    if len(body) > 8000:
                        return self.send_json(400, {"error": "body <=8000"})
                    latest = latest_substantive(c, pid)
                    if latest > through:
                        # S1: discussion landed while the summary was
                        # being prepared; freezing now would silently
                        # drop it from what the user confirms
                        return self.send_json(409, {"error":
                            "stale summary: new discussion after "
                            f"through_comment_id {through}; re-read and "
                            "re-summarize",
                            "latest_comment_id": latest})
                    cur = c.execute(
                        "INSERT INTO comments(proposal_id,author_id,kind,body,"
                        "idempotency_key,content_hash,created_at)"
                        " VALUES(?,?,'summary',?,?,?,?)",
                        (pid, ident["actor_id"], body, key, chash, now()))
                    sid = cur.lastrowid
                    c.execute("UPDATE proposals SET status='awaiting_user',"
                              "summary_comment_id=?,summary_through_id=?,"
                              "updated_at=? WHERE id=?",
                              (sid, through, now(), pid))
                    eid = status_event(c, pid, ident["actor_id"],
                                       "summarizing", "awaiting_user",
                                       f"summary {sid} through comment {through}")
                    audit(c, ident["role"], "proposal:summary", None,
                          f"summary_id={sid} through={through}",
                          proposal_id=pid, actor_id=ident["actor_id"])
                    c.commit()
                    self.send_json(201, {"comment_id": sid, "proposal_id": pid,
                                         "kind": "summary",
                                         "summary_through_id": through,
                                         "status": "awaiting_user",
                                         "status_event_id": eid})
                elif len(parts) == 4 and parts[3] == "confirmation":
                    if self.reject_forbidden(data): return
                    if ident["role"] != "admin":
                        return self.send_json(403, {"error":
                            "only admin requests confirmation"})
                    if p["status"] != "awaiting_user":
                        return self.send_json(409, {"error":
                            "confirmation needs awaiting_user state, "
                            f"now {p['status']}"})
                    if latest_substantive(c, pid) > (p["summary_through_id"] or 0) \
                            and latest_substantive(c, pid) != p["summary_comment_id"]:
                        return self.send_json(409, {"error":
                            "summary does not cover latest discussion; "
                            "re-summarize"})
                    sid = p["summary_comment_id"]
                    shash = summary_hash_of(c, sid) if sid else None
                    if not shash:
                        return self.send_json(409, {"error":
                            "no frozen summary to confirm"})
                    # one live request per proposal; a new one kills the old
                    invalidate_confirmations(c, pid)
                    nonce = secrets.token_urlsafe(16)  # 128-bit
                    expires = now() + CONFIRM_TTL_SEC
                    c.execute(
                        "INSERT INTO confirmation_requests(proposal_id,"
                        "summary_comment_id,summary_hash,nonce_hash,"
                        "expires_at,created_at) VALUES(?,?,?,?,?,?)",
                        (pid, sid, shash,
                         hashlib.sha256(nonce.encode()).hexdigest(),
                         expires, now()))
                    audit(c, ident["role"], "proposal:confirmation", None,
                          f"summary_id={sid} expires_at={expires}",
                          proposal_id=pid, actor_id=ident["actor_id"])
                    c.commit()
                    # plaintext nonce returned once, to present in chat;
                    # never stored, never logged
                    self.send_json(201, {"proposal_id": pid, "nonce": nonce,
                                         "summary_comment_id": sid,
                                         "summary_hash": shash,
                                         "expires_at": expires})
                elif len(parts) == 4 and parts[3] == "decide":
                    if self.reject_forbidden(data): return
                    if ident["role"] != "admin":
                        return self.send_json(403, {"error":
                            "only admin registers decisions"})
                    nonce = data.get("nonce")
                    outcome = data.get("outcome")
                    evidence = data.get("evidence_ref")
                    if not nonce or outcome not in ("approved", "rejected") \
                            or not evidence:
                        return self.send_json(400, {"error":
                            "need nonce, outcome approved|rejected, "
                            "evidence_ref"})
                    nhash = hashlib.sha256(str(nonce).encode()).hexdigest()
                    req_row = c.execute(
                        "SELECT * FROM confirmation_requests"
                        " WHERE proposal_id=? AND nonce_hash=?"
                        " ORDER BY id DESC LIMIT 1",
                        (pid, nhash)).fetchone()
                    if not req_row:
                        return self.send_json(403, {"error": "bad nonce"})
                    if req_row["used_at"] is not None:
                        return self.send_json(409, {"error": "nonce used"})
                    if req_row["invalidated_at"] is not None:
                        return self.send_json(409, {"error":
                            "confirmation request invalidated"})
                    if req_row["expires_at"] < now():
                        return self.send_json(409, {"error": "nonce expired"})
                    if p["status"] != "awaiting_user":
                        return self.send_json(409, {"error":
                            f"proposal not awaiting_user, now {p['status']}"})
                    if latest_substantive(c, pid) not in (
                            p["summary_comment_id"],
                            p["summary_through_id"] or 0) and \
                            latest_substantive(c, pid) > (p["summary_through_id"] or 0):
                        return self.send_json(409, {"error":
                            "summary does not cover latest discussion"})
                    if p["summary_comment_id"] != req_row["summary_comment_id"] \
                            or summary_hash_of(c, p["summary_comment_id"]) \
                            != req_row["summary_hash"]:
                        return self.send_json(409, {"error":
                            "summary changed since confirmation request"})
                    cur = c.execute(
                        "INSERT INTO decisions(proposal_id,"
                        "summary_comment_id,summary_hash,outcome,"
                        "confirmation_method,evidence_ref,nonce_hash,"
                        "confirmed_by,created_at)"
                        " VALUES(?,?,?,?,'chat',?,?,?,?)",
                        (pid, req_row["summary_comment_id"],
                         req_row["summary_hash"], outcome, evidence,
                         nhash, DECISION_CONFIRMED_BY, now()))
                    did = cur.lastrowid
                    c.execute("UPDATE confirmation_requests SET used_at=?"
                              " WHERE id=?", (now(), req_row["id"]))
                    if outcome == "approved":
                        to = "decided"
                        c.execute("UPDATE proposals SET status='decided',"
                                  "updated_at=? WHERE id=?", (now(), pid))
                    else:
                        to = "closed"
                        c.execute("UPDATE proposals SET status='closed',"
                                  "closed_reason='rejected_by_user',"
                                  "closed_reason_text=NULL,duplicate_of=NULL,"
                                  "updated_at=? WHERE id=?", (now(), pid))
                    eid = status_event(
                        c, pid, ident["actor_id"], "awaiting_user", to,
                        f"confirmed in chat, outcome={outcome}, "
                        f"decision_id={did}")
                    audit(c, ident["role"], "proposal:decide", None,
                          f"outcome={outcome} decision_id={did}",
                          proposal_id=pid, actor_id=ident["actor_id"])
                    c.commit()
                    self.send_json(201, {"decision_id": did,
                                         "proposal_id": pid,
                                         "outcome": outcome, "status": to,
                                         "confirmed_by": DECISION_CONFIRMED_BY,
                                         "confirmation_method": "chat",
                                         "status_event_id": eid})
                elif len(parts) == 4 and parts[3] == "read":
                    if self.reject_forbidden(data): return
                    through = data.get("through_comment_id")
                    if not isinstance(through, int):
                        return self.send_json(400, {"error": "need through_comment_id"})
                    ok = c.execute("SELECT id FROM comments WHERE id=?"
                                   " AND proposal_id=?" + visible_comments(ident),
                                   (through, pid)).fetchone()
                    if not ok:
                        return self.send_json(400, {"error": "through_comment_id not in proposal"})
                    # cursor only ever moves forward
                    c.execute(
                        "INSERT INTO read_cursors(actor_id,proposal_id,"
                        "last_read_comment_id,updated_at) VALUES(?,?,?,?)"
                        " ON CONFLICT(actor_id,proposal_id) DO UPDATE SET"
                        " last_read_comment_id=MAX(last_read_comment_id,"
                        " excluded.last_read_comment_id),"
                        " updated_at=excluded.updated_at",
                        (ident["actor_id"], pid, through, now()))
                    c.commit()
                    cur = c.execute("SELECT last_read_comment_id FROM read_cursors"
                                    " WHERE actor_id=? AND proposal_id=?",
                                    (ident["actor_id"], pid)).fetchone()
                    self.send_json(200, {"proposal_id": pid,
                        "last_read_comment_id": cur["last_read_comment_id"]})
                else:
                    self.send_json(404, {"error": "not found"})
            else:
                self.send_json(404, {"error": "not found"})

def main(argv=None):
    ap = argparse.ArgumentParser(description="agent-roundtable board server")
    ap.add_argument("--config", help="path to JSON config (default: $ROUNDTABLE_CONFIG, ./config.json, or config.example.json)")
    ap.add_argument("--bind", help="override bind address")
    ap.add_argument("--port", type=int, help="override port")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    if args.bind:
        cfg["bind"] = args.bind
    if args.port:
        cfg["port"] = args.port
    apply_config(cfg)
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    init_db()
    RESIDENT_STORE.init()
    ip = bind_ip()
    print(f"agent-roundtable listening on {ip}:{PORT}", flush=True)
    ThreadingHTTPServer((ip, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
