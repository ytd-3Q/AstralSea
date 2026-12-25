"""Resident message board storage.

Default backend: SQLite, in the same database file as the board ledger.
Optional backend: any importable module exposing ``create_store(options)``
that returns an object with the three methods below (e.g. a MySQL adapter).

Contract (kept identical to the original /resident-messages API):
  letters(actor) -> {"messages": [{id, sender, recipient, text, sent_at}, ...],
                     "unread_before": int}
      Returns the latest ``limit`` messages oldest-first and advances the
      actor's read cursor to the newest message returned.
  post(actor, text, request_id, at) -> (fresh: bool, {id, sender, recipient})
      Idempotent per (sender, request_id). Raises ValueError when the same
      request_id is reused by the same sender with different text.
  unread(actor) -> {"unread": int, "arrival": bool}
      Counts messages newer than the actor's cursor and not sent by the
      actor. Does not move the cursor.
"""
import importlib
import sqlite3


class SqliteResidentStore:
    def __init__(self, db_path, limit=10):
        self.db_path = db_path
        self.limit = int(limit)

    def _connect(self):
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def init(self):
        with self._connect() as c:
            c.executescript("""
            CREATE TABLE IF NOT EXISTS resident_messages(
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              sender TEXT NOT NULL,
              recipient TEXT NOT NULL DEFAULT 'all',
              text TEXT NOT NULL,
              request_id TEXT NOT NULL,
              sent_at INTEGER NOT NULL,
              UNIQUE(sender, request_id));
            CREATE TABLE IF NOT EXISTS resident_reads(
              actor TEXT PRIMARY KEY,
              through_id INTEGER NOT NULL DEFAULT 0);
            """)

    def _seen(self, c, actor):
        r = c.execute("SELECT through_id FROM resident_reads WHERE actor=?",
                      (actor,)).fetchone()
        return int(r["through_id"]) if r else 0

    def _unread(self, c, actor, seen):
        return c.execute("SELECT COUNT(*) n FROM resident_messages"
                         " WHERE id>? AND sender<>?", (seen, actor)).fetchone()["n"]

    def letters(self, actor):
        with self._connect() as c:
            c.execute("BEGIN IMMEDIATE")
            rows = c.execute(
                "SELECT id,sender,recipient,text,sent_at FROM resident_messages"
                " ORDER BY id DESC LIMIT ?", (self.limit,)).fetchall()
            seen = self._seen(c, actor)
            unread = self._unread(c, actor, seen)
            if rows:
                c.execute(
                    "INSERT INTO resident_reads(actor,through_id) VALUES(?,?)"
                    " ON CONFLICT(actor) DO UPDATE SET"
                    " through_id=MAX(through_id, excluded.through_id)",
                    (actor, rows[0]["id"]))
            c.commit()
        return dict(messages=[dict(r) for r in rows[::-1]], unread_before=unread)

    def post(self, actor, text, request_id, at):
        with self._connect() as c:
            c.execute("BEGIN IMMEDIATE")
            try:
                cur = c.execute(
                    "INSERT INTO resident_messages(sender,recipient,text,request_id,sent_at)"
                    " VALUES(?,'all',?,?,?)", (actor, text, request_id, at))
                mid, fresh = cur.lastrowid, True
            except sqlite3.IntegrityError:
                old = c.execute(
                    "SELECT id,text FROM resident_messages WHERE sender=? AND request_id=?",
                    (actor, request_id)).fetchone()
                if not old or old["text"] != text:
                    raise ValueError("conflict")
                mid, fresh = old["id"], False
            c.commit()
        return fresh, dict(id=mid, sender=actor, recipient="all")

    def unread(self, actor):
        with self._connect() as c:
            seen = self._seen(c, actor)
            unread = self._unread(c, actor, seen)
        return dict(unread=unread, arrival=False)


def make_resident_store(cfg):
    rc = cfg.get("resident_messages") or {}
    backend = rc.get("backend", "sqlite")
    if backend == "sqlite":
        return SqliteResidentStore(cfg["db_path"], rc.get("limit", 10))
    if backend == "module":
        mod = importlib.import_module(rc["module"])
        return mod.create_store(dict(rc.get("options") or {}, db_path=cfg["db_path"]))
    raise SystemExit(f"config: unknown resident_messages backend {backend!r}")
