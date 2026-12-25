"""A small OpenID provider: real redirects, PKCE check and signed tokens, so nothing in the login is mocked."""
import base64
import hashlib
import secrets
import socket
import threading
import time
from contextlib import contextmanager
from urllib.parse import urlencode

import uvicorn
from fastapi import FastAPI, Form
from fastapi.responses import JSONResponse, RedirectResponse
from joserfc import jwt
from joserfc.jwk import RSAKey


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def serve(app, port):
    server = uvicorn.Server(uvicorn.Config(app, port=port, log_config=None, timeout_graceful_shutdown=2))
    thread = threading.Thread(target=server.run)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:  # say so instead of waiting forever
            server.should_exit = True
            raise RuntimeError("the test server did not start")
        time.sleep(0.02)
    try:
        yield
    finally:
        server.should_exit = True
        thread.join(10)


class IdP:
    def __init__(self):
        self.port = free_port()
        self.url = f"http://localhost:{self.port}"
        self.key = RSAKey.generate_key(2048, {"kid": "k1"})
        self.user = {}        # claims of the person who "types the password" next
        self.override = {}    # to forge claims
        self.signer = self.key
        self.codes = {}
        self.app = FastAPI()
        self.app.get("/.well-known/openid-configuration")(self.metadata)
        self.app.get("/authorize")(self.authorize)
        self.app.post("/token")(self.token)
        self.app.get("/jwks")(lambda: {"keys": [self.key.as_dict(private=False)]})

    def metadata(self):
        return {"issuer": self.url, "authorization_endpoint": self.url + "/authorize", "token_endpoint": self.url + "/token",
                "jwks_uri": self.url + "/jwks", "id_token_signing_alg_values_supported": ["RS256"],
                "code_challenge_methods_supported": ["S256"]}

    def authorize(self, redirect_uri: str, state: str, nonce: str, code_challenge: str, client_id: str):
        code = secrets.token_hex(8)
        self.codes[code] = (nonce, code_challenge, client_id, dict(self.user))
        return RedirectResponse(redirect_uri + "?" + urlencode({"code": code, "state": state}))

    def token(self, code: str = Form(), code_verifier: str = Form()):
        nonce, challenge, client_id, user = self.codes.pop(code)
        digest = base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode()).digest()).rstrip(b"=").decode()
        if digest != challenge:
            return JSONResponse({"error": "invalid_grant"}, 400)
        now = int(time.time())
        claims = {"iss": self.url, "aud": client_id, "nonce": nonce, "iat": now, "exp": now + 300, **user, **self.override}
        out = {"access_token": "at", "token_type": "Bearer",
               "id_token": jwt.encode({"alg": "RS256", "kid": "k1"}, claims, self.signer)}
        if self.override.get("no_id_token"):
            del out["id_token"]
        return out
