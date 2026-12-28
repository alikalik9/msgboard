"""Transactional outbox for an explicitly configured recipient. No message text leaves the board."""
import asyncio
import logging
import os
from pathlib import Path
import time
import uuid

import httpx

from msgboard import store, tasks
from . import canvas


def first(conn, sql, *args):
    return conn.execute(sql, args).fetchone()


class Delivery:
    def __init__(self, conn):
        self.target = int(os.environ["MSGBOARD_WAKE_ID"])
        self.url = os.environ["MSGBOARD_WEBHOOK_URL"]
        self.key = Path(os.environ["MSGBOARD_WEBHOOK_SECRET_FILE"]).read_text().strip()
        if not self.key:
            raise ValueError("Missing webhook credential")
        self.signal = asyncio.Event()
        conn.execute("""CREATE TABLE IF NOT EXISTS wake_outbox (
            event TEXT PRIMARY KEY, kind TEXT NOT NULL, channel INTEGER NOT NULL,
            message INTEGER NOT NULL, root INTEGER NOT NULL, created REAL NOT NULL,
            attempts INTEGER DEFAULT 0, due REAL NOT NULL, delivered REAL)""")
        conn.execute("CREATE INDEX IF NOT EXISTS wake_due ON wake_outbox(delivered,due)")

    def record(self, conn, fn, args, result):
        target = self.target
        if fn is canvas.update:
            if result["owner"].casefold().lstrip("@") != self.handle(conn):
                return
            mid = result["id"]
            channel = args[1]
            root, kind = mid, "assignment"
        else:
            if fn is store.post_message:
                msg, created = result
                if not created:
                    return
            elif fn is tasks.action:
                _, msg, _ = result
                if not msg:
                    return
            else:
                return
            mid, channel = msg["id"], msg["channel_id"]
            root = msg["thread_id"] or mid
            if fn is tasks.action and first(conn, "SELECT 1 FROM task_items WHERE id=? AND agent_id=?", args[1], target):
                kind = "answer"
            elif first(conn, """SELECT 1 FROM channels c JOIN channel_members m ON c.id=m.channel_id
                        WHERE c.kind='dm' AND c.id=? AND m.principal_id=?""", channel, target):
                kind = "dm"
            elif first(conn, """SELECT 1 FROM message_mentions WHERE message_id=? AND principal_id=?
                          AND lower(ltrim(mentioned_as,'@'))=?""", mid, target, self.handle(conn)):
                kind = "mention"
            else:
                return
        actor = args[0]
        if actor.id == target:
            return
        recipient = store._principal_row(conn, target)
        if not recipient or recipient["disabled"] or recipient["suspended_at"] is not None:
            return
        if not store._can_ping_agent(conn, store._principal_row(conn, actor.id), recipient):
            return
        if not store.can_see(conn, store._principal_obj(recipient), first(conn, "SELECT * FROM channels WHERE id=?", channel)):
            return
        now = time.time()
        if kind == "assignment" and first(conn, """SELECT 1 FROM wake_outbox
                WHERE root=? AND kind='mention' AND created>?""", root, now-20):
            return
        conn.execute("DELETE FROM wake_outbox WHERE delivered IS NOT NULL AND delivered<?", (now-30*86400,))
        conn.execute("""INSERT INTO wake_outbox(event,kind,channel,message,root,created,due)
                        VALUES(?,?,?,?,?,?,?)""", (uuid.uuid4().hex,kind,channel,mid,root,now,now+1))

    def handle(self, conn):
        return store._principal_row(conn, self.target)["external_id"].casefold()

    @staticmethod
    def relevant(fn):
        return fn in (store.post_message, tasks.action, canvas.update)

    def capture(self, conn, fn, args):
        if fn is not canvas.update:
            return self.relevant(fn)
        data = args[2]
        if not isinstance(data, dict) or not isinstance(data.get("owner"), str) or type(data.get("id")) is not int:
            return False
        if not 0 < data["id"] < 2**63 or not data["owner"].strip():
            return False
        if not first(conn, "SELECT 1 FROM sqlite_master WHERE name='canvas_cards'"):
            return True
        old = first(conn, "SELECT owner FROM canvas_cards WHERE id=?", data["id"])
        return not old or old["owner"].casefold().lstrip("@") != data["owner"].strip().casefold().lstrip("@")

    @staticmethod
    def next_item(conn):
        return first(conn, "SELECT * FROM wake_outbox WHERE delivered IS NULL ORDER BY due LIMIT 1")

    @staticmethod
    def finish(conn, event, success):
        if success:
            conn.execute("UPDATE wake_outbox SET delivered=? WHERE event=?", (time.time(),event))
        else:
            conn.execute("""UPDATE wake_outbox SET attempts=attempts+1,
                         due=?+min(900,10*(1 << min(attempts,7))) WHERE event=?""", (time.time(),event))

    async def run(self, db):
        async with httpx.AsyncClient(timeout=75, trust_env=False, follow_redirects=False) as client:
            while True:
                try:
                    self.signal.clear()
                    row = await db.read(self.next_item)
                    if not row:
                        await self.signal.wait()
                        continue
                    delay = row["due"] - time.time()
                    if delay > 0:
                        try:
                            await asyncio.wait_for(self.signal.wait(), delay)
                        except TimeoutError:
                            pass
                        continue
                    data = {k: row[k] for k in ("event","kind","channel","message","root")}
                    try:
                        response = await client.post(self.url, json=data, headers={"X-Board-Delivery": self.key})
                        ok = response.is_success
                    except httpx.HTTPError:
                        ok = False
                    if not ok:
                        logging.warning("Webhook delivery failed, retry scheduled")
                    await db.write(self.finish, row["event"], ok)
                except Exception:
                    logging.error("Webhook worker unavailable, retrying")
                    await asyncio.sleep(10)
