"""Private-chat membership and one-time invitations. The owner comes from config."""
import hashlib
import secrets
import time


class Access:
    def __init__(self, db, owner):
        self.db = db
        self.owner = owner
        db.executescript("""
            CREATE TABLE IF NOT EXISTS members (
                user_id INTEGER PRIMARY KEY, name TEXT NOT NULL, username TEXT,
                joined_at INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1,
                subscribed INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS invitations (
                digest TEXT PRIMARY KEY, expires_at INTEGER NOT NULL,
                used_by INTEGER, used_at INTEGER
            );
            CREATE TABLE IF NOT EXISTS event_fanout (event_id INTEGER PRIMARY KEY);
            CREATE TABLE IF NOT EXISTS deliveries (
                event_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                done INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                next_attempt INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (event_id, user_id)
            );
        """)
        for table, column in (("members", "expires_at"), ("invitations", "access_seconds")):
            if column not in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}:
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} INTEGER")
        db.commit()

    def allowed(self, user_id, now=None):
        now = int(time.time()) if now is None else now
        return user_id == self.owner or self.db.execute(
            "SELECT 1 FROM members WHERE user_id=? AND active=1 AND (expires_at IS NULL OR expires_at>?)",
            (user_id, now)
        ).fetchone() is not None

    def create_invite(self, now=None, access_seconds=None):
        if access_seconds is not None and not (60 <= access_seconds <= 365*86400):
            raise ValueError("Недопустимый срок доступа")
        now = int(time.time()) if now is None else now
        token = secrets.token_urlsafe(32)
        with self.db:
            self.db.execute("INSERT INTO invitations(digest,expires_at,access_seconds) VALUES (?,?,?)",
                            (hashlib.sha256(token.encode()).hexdigest(), now + 86400, access_seconds))
        return token

    def accept(self, token, user_id, name, username="", now=None):
        if user_id <= 0 or user_id == self.owner or len(token) > 64:
            return False
        now = int(time.time()) if now is None else now
        digest = hashlib.sha256(token.encode()).hexdigest()
        with self.db:
            result = self.db.execute("""
                UPDATE invitations SET used_by=?,used_at=?
                WHERE digest=? AND used_by IS NULL AND expires_at>?
            """, (user_id, now, digest, now))
            if result.rowcount != 1:
                return False
            seconds = self.db.execute(
                "SELECT access_seconds FROM invitations WHERE digest=?", (digest,)).fetchone()[0]
            expires = now + seconds if seconds is not None else None
            self.db.execute("""
                INSERT INTO members(user_id,name,username,joined_at,active,subscribed,expires_at)
                VALUES (?,?,?,?,1,1,?)
                ON CONFLICT(user_id) DO UPDATE SET name=excluded.name,
                    username=excluded.username,joined_at=excluded.joined_at,active=1,subscribed=1,
                    expires_at=excluded.expires_at
            """, (user_id, str(name or "Пользователь")[:80], str(username or "")[:80], now, expires))
        return True

    def members(self):
        return self.db.execute("""
            SELECT user_id,name,username,subscribed,expires_at FROM members
            WHERE active=1 AND (expires_at IS NULL OR expires_at>?)
            ORDER BY joined_at,user_id
        """, (int(time.time()),)).fetchall()

    def expiry(self, user_id):
        row = self.db.execute("SELECT expires_at FROM members WHERE user_id=?", (user_id,)).fetchone()
        return row[0] if row else None

    def set_duration(self, user_id, seconds, now=None):
        now = int(time.time()) if now is None else now
        if user_id == self.owner or not self.allowed(user_id, now):
            return False
        if seconds is not None and not (60 <= seconds <= 365*86400):
            return False
        with self.db:
            result = self.db.execute(
                "UPDATE members SET expires_at=? WHERE user_id=? AND active=1",
                (now+seconds if seconds is not None else None, user_id))
        return result.rowcount == 1

    def revoke(self, user_id):
        if user_id == self.owner:
            return False
        with self.db:
            result = self.db.execute(
                "UPDATE members SET active=0,subscribed=0 WHERE user_id=? AND active=1", (user_id,))
            self.db.execute("UPDATE deliveries SET done=1 WHERE user_id=?", (user_id,))
        return result.rowcount == 1

    def cancel_invites(self):
        with self.db:
            return self.db.execute(
                "UPDATE invitations SET expires_at=0 WHERE used_by IS NULL AND expires_at>0"
            ).rowcount

    def toggle_notifications(self, user_id):
        if not self.allowed(user_id):
            return False
        with self.db:
            self.db.execute(
                "UPDATE members SET subscribed=1-subscribed WHERE user_id=? AND active=1", (user_id,))
        row = self.db.execute(
            "SELECT subscribed FROM members WHERE user_id=? AND active=1", (user_id,)).fetchone()
        return bool(row and row[0])

    def fanout(self, event_id, stamp):
        with self.db:
            inserted = self.db.execute(
                "INSERT OR IGNORE INTO event_fanout(event_id) VALUES (?)", (event_id,))
            if inserted.rowcount:
                recipients = [self.owner] + [row[0] for row in self.db.execute("""
                    SELECT user_id FROM members
                    WHERE active=1 AND subscribed=1 AND joined_at<=?
                      AND (expires_at IS NULL OR expires_at>?)
                """, (stamp, int(time.time())))]
                self.db.executemany(
                    "INSERT OR IGNORE INTO deliveries(event_id,user_id) VALUES (?,?)",
                    [(event_id, uid) for uid in recipients])

    def subscribed(self, user_id):
        if user_id == self.owner:
            return True
        return self.db.execute(
            "SELECT 1 FROM members WHERE user_id=? AND active=1 AND subscribed=1 "
            "AND (expires_at IS NULL OR expires_at>?)",
            (user_id, int(time.time()))).fetchone() is not None
