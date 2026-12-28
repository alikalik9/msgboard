"""One private channel, one card per root message. Replies stay native."""
from pathlib import Path
import time

from fastapi import Request
from fastapi.responses import FileResponse
from msgboard import store
from msgboard.errors import bad_request, conflict, not_found

STAGES = ("inbox", "doing", "questions", "review", "done")


def cards(conn, p, channel):
    ch = store.channel_for(conn, p, channel)
    meta = {}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='canvas_cards'").fetchone():
        meta = {r["id"]: dict(r) for r in conn.execute(
            "SELECT c.* FROM canvas_cards c JOIN messages m ON m.id=c.id WHERE m.channel_id=?", (channel,))}
    rows = conn.execute("""
        SELECT m.id, substr(m.body,1,420) AS body, m.created_at, p.external_id AS author,
        (SELECT COUNT(*) FROM messages r WHERE r.thread_id=m.id) AS replies,
        (SELECT MAX(created_at) FROM messages r WHERE r.thread_id=m.id) AS last_reply
        FROM messages m JOIN principals p ON p.id=m.sender_id
        WHERE m.channel_id=? AND m.thread_id IS NULL ORDER BY m.id DESC
    """, (channel,))
    return {"channel": channel, "name": ch["name"], "writable": store.can_post(conn, p, ch),
            "cards": [dict({"stage": "inbox", "owner": "", "version": 0}, **dict(row),
                           **{k: v for k,v in meta.get(row["id"], {}).items() if k != "id"}) for row in rows]}


def update(conn, p, channel, data):
    store.channel_for(conn, p, channel, "messages:write")
    if not isinstance(data, dict) or set(data) - {"id", "version", "stage", "owner"}:
        raise bad_request("Invalid card fields")
    if any(type(data.get(k)) is not int or not 0 <= data[k] < 2**63 for k in ("id", "version")):
        raise bad_request("Expected id and version")
    mid = data["id"]
    if not conn.execute("SELECT 1 FROM messages WHERE channel_id=? AND id=? AND thread_id IS NULL",
                        (channel, mid)).fetchone():
        raise not_found("Card not found")
    conn.execute("""CREATE TABLE IF NOT EXISTS canvas_cards(
        id INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
        stage TEXT NOT NULL, owner TEXT NOT NULL, version INTEGER NOT NULL, updated REAL NOT NULL)""")
    row = conn.execute("SELECT * FROM canvas_cards WHERE id=?", (mid,)).fetchone()
    stage = data.get("stage", row["stage"] if row else "inbox")
    owner = data.get("owner", row["owner"] if row else "")
    if stage not in STAGES or not isinstance(owner, str) or len(owner) > 48 or not (owner or " ").isprintable():
        raise bad_request("Invalid stage or owner")
    if (row["version"] if row else 0) != data["version"]:
        raise conflict("stale_card", "Karte wurde geändert. Bitte neu laden.")
    now = time.time()
    conn.execute("INSERT OR REPLACE INTO canvas_cards VALUES (?,?,?,?,?)",
                 (mid, stage, owner.strip(), data["version"]+1, now))
    store.audit(conn, p.id, "canvas.update", f"message:{mid}", {"stage": stage, "owner": owner}, now)
    return dict(conn.execute("SELECT * FROM canvas_cards WHERE id=?", (mid,)).fetchone())


def attach(app, authn, db, channel, parse):
    @app.get("/canvas", include_in_schema=False)
    async def canvas(request: Request):
        await db.read(store.channel_for, await authn(request), channel)
        return FileResponse(Path(__file__).with_name("canvas.html"), headers={"Cache-Control": "no-store"})

    @app.get("/v1/canvas")
    async def read_canvas(request: Request):
        return await db.read(cards, await authn(request), channel)

    @app.patch("/v1/canvas")
    async def move_card(request: Request):
        return await db.write(update, await authn(request), channel, await parse(request, 2048))
