def test_canvas_access_threads_and_conflicts(tmp_path, monkeypatch):
    from tests.conftest import Env
    monkeypatch.setenv("MSGBOARD_CANVAS_CHANNEL", "1")
    env = Env(tmp_path)
    try:
        ch = env.op.create_channel("board", private=True)["id"]
        assert ch == 1
        root = env.op.post(ch, "First")["id"]
        reply = env.op.post(ch, "Reply", reply_to=root)["id"]
        _, outsider, _ = env.human("outsider")
        with env.http(outsider) as h:
            assert h.get("/canvas").status_code == 404
            assert h.patch("/canvas", json={"id": root, "version": 0}).status_code == 404
        with env.http(env.op.token) as h:
            items = h.get("/canvas").json()["cards"]
            assert len(items) == 1 and items[0]["replies"] == 1
            patch = dict(id=root, stage="doing", owner="Agent", version=0)
            assert h.patch("/canvas", json=dict(patch, id=reply)).status_code == 404
            assert h.patch("/canvas", json=patch).json()["version"] == 1
            assert h.patch("/canvas", json=patch).status_code == 409
        env.restart()
        with env.http(env.op.token) as h:
            assert h.get("/canvas").json()["cards"][0]["owner"] == "Agent"
    finally:
        env.close()
