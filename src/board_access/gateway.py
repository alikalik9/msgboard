"""Optional, private forward-auth service. Never publish this listener."""
import json
from functools import cache
from pathlib import Path

import jwt
from fastapi import FastAPI, Request, Response

app = FastAPI(openapi_url=None)


@cache
def settings():
    cfg = json.loads(Path("/run/access.json").read_text())
    return cfg, jwt.PyJWKClient(cfg["issuer"] + "/cdn-cgi/access/certs", timeout=5)


def verify(assertion, cfg, keys):
    if not assertion or len(assertion) > 16384:
        return None
    key = keys.get_signing_key_from_jwt(assertion)
    claims = jwt.decode(assertion, key.key, algorithms=["RS256"], issuer=cfg["issuer"],
                        audience=cfg["audience"], options={"require": ["exp", "iat", "sub", "email"]})
    if claims.get("type") != "app":
        return None
    email = claims["email"]
    return cfg["accounts"].get(email.casefold()) if isinstance(email, str) else None


@app.get("/check")
def check(request: Request):
    cfg, keys = settings()
    assertions = request.headers.getlist("cf-access-jwt-assertion")
    if len(assertions) != 1:
        return Response(status_code=403)
    try:
        token = verify(assertions[0], cfg, keys)
    except jwt.PyJWKClientConnectionError:
        return Response(status_code=503)
    except (jwt.PyJWTError, ValueError, TypeError):
        return Response(status_code=403)
    if not token:
        return Response(status_code=403)
    return Response(status_code=204, headers={"X-Msgboard-Token": token, "Cache-Control": "no-store"})
