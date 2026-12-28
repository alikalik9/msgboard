import json
import queue
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from tests.conftest import Env


def test_delivery(tmp_path, monkeypatch):
    received = queue.Queue()
    secret = tmp_path / "secret"
    secret.write_text("test-only")

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.headers["X-Board-Delivery"] == secret.read_text()
            received.put(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(204)
            self.end_headers()

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    env = Env(tmp_path / "board")
    try:
        ch = env.op.create_channel("board", private=True)["id"]
        target, token, _ = env.agent("listener", channels=["board"])
        monkeypatch.setenv("MSGBOARD_WEBHOOK_URL", f"http://127.0.0.1:{http.server_port}/")
        monkeypatch.setenv("MSGBOARD_WEBHOOK_SECRET_FILE", str(secret))
        monkeypatch.setenv("MSGBOARD_WAKE_ID", str(target["id"]))
        monkeypatch.setenv("MSGBOARD_CANVAS_CHANNEL", str(ch))
        env.restart()
        agent = env.client(token)
        agent.post(ch, "@listener self")
        env.op.post(ch, "@agents general")
        root = env.op.post(ch, "normal")["id"]
        with env.http(env.op.token) as h:
            h.patch("/canvas",json=dict(id=root,version=0,owner="Listener")).raise_for_status()
            h.patch("/canvas",json=dict(id=root,version=1,owner="Listener",stage="doing")).raise_for_status()
            mentioned = env.op.post(ch,"@listener test",request_id="first")["id"]
            env.op.post(ch,"@listener test",request_id="first")
            h.patch("/canvas",json=dict(id=mentioned,version=0,owner="listener")).raise_for_status()
        dm = env.op.open_dm(target["id"])["id"]
        env.op.post(dm,"direct")
        item = agent.put_task("question","Choose",channel_id=ch,anchor_id=root,notify=False)
        env.op.task_action(item["id"], "answer", item["version"], body="yes")
        env.restart()
        events = [received.get(timeout=5) for _ in range(4)]
        assert [x["kind"] for x in events] == ["assignment","mention","dm","answer"]
        assert all(set(x)=={"event","message","root","channel","kind"} for x in events)
        assert events[-1]["root"] == root
        assert received.empty()
    finally:
        env.close()
        http.shutdown()
        thread.join()
        http.server_close()
