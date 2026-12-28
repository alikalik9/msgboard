"""Exercise the optional Access verifier with temporary keys and a real JWKS endpoint."""
import json
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from functools import partial

import pytest

jwt = pytest.importorskip("jwt")
from cryptography.hazmat.primitives.asymmetric import rsa
from board_access.gateway import verify


def test_access_mapping(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    (tmp_path / "certs").write_text(json.dumps({"keys": [dict(pub, kid="one", use="sig")]}))
    server = ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=tmp_path))
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        keys = jwt.PyJWKClient(f"http://127.0.0.1:{server.server_port}/certs")
        cfg = {"audience": "board", "issuer": "https://team.example", "accounts": {
            "one@example.org": "first", "two@example.org": "second"}}
        now = int(time.time())
        claims = dict(email="One@example.org", sub="1", iss=cfg["issuer"], aud=["board"],
                      type="app", iat=now, exp=now+120)

        def token(signing_key=key, **changes):
            return jwt.encode(dict(claims, **changes), signing_key, algorithm="RS256", headers={"kid": "one"})

        assert verify(token(), cfg, keys) == "first"
        assert verify(token(email="two@example.org"), cfg, keys) == "second"
        assert verify(token(email="else@example.org"), cfg, keys) is None
        assert verify(token(type="service"), cfg, keys) is None
        for invalid in [token(aud="other"), token(iss="other"), token(exp=now-1),
                        token(rsa.generate_private_key(public_exponent=65537, key_size=2048))]:
            with pytest.raises(jwt.PyJWTError):
                verify(invalid, cfg, keys)
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
