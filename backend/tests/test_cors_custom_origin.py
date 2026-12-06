"""DEC05-INFRA-01: an origin listed in CORS_ORIGINS must actually be accepted.

It used to be logged at startup but _is_allowed_origin only consulted
DEFAULT_CORS_ORIGINS, so the configured frontend got a 405 login preflight.
CORS_ORIGINS is read at import time, so the app is imported in a fresh
subprocess with the env var set."""
import json
import os
import subprocess
import sys

BACKEND = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

_PROBE = r"""
import json
from fastapi.testclient import TestClient
from api.main import app, _is_allowed_origin
c = TestClient(app)
out = {}
for o in ["http://127.0.0.1:19630", "http://localhost:3000", "https://untrusted.invalid", "https://evil.vercel.app", "*"]:
    pre = c.options("/api/v1/auth/login", headers={
        "Origin": o, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "content-type,x-request-id"})
    get = c.get("/health", headers={"Origin": o})
    out[o] = {"allowed": _is_allowed_origin(o), "pre": pre.status_code,
              "pre_acao": pre.headers.get("access-control-allow-origin"),
              "pre_acac": pre.headers.get("access-control-allow-credentials"),
              "pre_acah": pre.headers.get("access-control-allow-headers"),
              "get_acao": get.headers.get("access-control-allow-origin")}
print("RESULT=" + json.dumps(out))
"""


def _run(cors_origins):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST")}
    env.update(JWT_SECRET_KEY="test", ENVIRONMENT="test", CORS_ORIGINS=cors_origins,
               VERCEL_PREVIEW_SUFFIX="-avinashs-projects-b3cb6df8.vercel.app")
    for k in ("MONGODB_URL", "MONGO_URL", "MONGO_HOST", "REDIS_URL"):
        env.pop(k, None)
    p = subprocess.run([sys.executable, "-c", _PROBE], cwd=BACKEND, env=env,
                       capture_output=True, text=True, timeout=300)
    line = [ln for ln in p.stdout.splitlines() if ln.startswith("RESULT=")]
    assert line, p.stdout[-2000:] + p.stderr[-4000:]
    return json.loads(line[0][len("RESULT="):])


def test_configured_custom_origin_accepted_defaults_kept_untrusted_refused():
    # Trailing slash is sanitized away; "*" must NOT become a wildcard.
    r = _run("http://127.0.0.1:19630/,*")

    custom = r["http://127.0.0.1:19630"]
    assert custom["allowed"] is True
    assert custom["pre"] == 200
    assert custom["pre_acao"] == "http://127.0.0.1:19630"
    assert custom["pre_acac"] == "true"
    assert custom["pre_acah"] == "content-type,x-request-id"
    assert custom["get_acao"] == "http://127.0.0.1:19630"

    default = r["http://localhost:3000"]
    assert default["pre"] == 200 and default["pre_acao"] == "http://localhost:3000"

    for bad in ("https://untrusted.invalid", "https://evil.vercel.app", "*"):
        assert r[bad]["allowed"] is False, bad
        assert r[bad]["pre"] != 200 and r[bad]["pre_acao"] is None, bad
        assert r[bad]["get_acao"] is None, bad

