"""Product read models (the new UI's data) answer for each role. Skips unless TEST_DATABASE_URL is set."""
import os
import time

import pytest

DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="needs TEST_DATABASE_URL")


def test_product_endpoints(tmp_path):
    os.environ.update(SUPABASE_URL="http://x", DATABASE_URL=DB, SUPABASE_JWT_SECRET="test-secret", LOCAL_STORAGE_DIR=str(tmp_path))
    import jwt
    import psycopg
    from fastapi.testclient import TestClient

    from app.config import get_settings
    from app.main import app
    get_settings.cache_clear()
    raw = psycopg.connect(DB, autocommit=True)
    uid = {e: str(i) for i, e in raw.execute("select id, email from auth.users").fetchall()}
    c = TestClient(app)
    for who in ("owner@demo.in", "desk@demo.in"):
        h = {"Authorization": "Bearer " + jwt.encode({"sub": uid[who], "aud": "authenticated", "exp": time.time() + 3600}, "test-secret")}
        room = c.get("/product/engine-room", headers=h)
        assert room.status_code == 200, room.text
        d = room.json()
        assert set(d["engines"]) == {"ingestion", "record", "scrubber", "resolution", "tracking", "query", "knowledge"}
        assert {"feed", "statuses", "kpis", "loops", "needs_total"} <= set(d)
        assert c.get("/product/needs", headers=h).status_code == 200
        for name in ("record", "scrubber", "resolution", "tracking", "audit", "access"):
            r = c.get(f"/product/screen/{name}", headers=h)
            want = 403 if who == "desk@demo.in" and name in ("audit", "access") else 200
            assert r.status_code == want, (name, r.text)
        assert c.get("/product/screen/nope", headers=h).status_code == 404
        for scope in ("live", "history", "all"):
            r = c.get(f"/product/claims?scope={scope}", headers=h)
            assert r.status_code == 200, r.text
        claims = r.json()["claims"]
        if claims:
            one = c.get(f"/product/claims/{claims[0]['id']}", headers=h)
            assert one.status_code == 200, one.text
            assert {"steps", "next", "events", "documents", "versions"} <= set(one.json())
    assert c.get("/product/claims/00000000-0000-0000-0000-000000000000", headers=h).status_code == 404
