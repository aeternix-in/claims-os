"""The owner adds, changes and removes people; the rules that keep a hospital safe hold. Skips unless TEST_DATABASE_URL is set."""
import os
import time
import uuid

import pytest

DB = os.environ.get("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not DB, reason="needs TEST_DATABASE_URL")


def test_people(tmp_path, monkeypatch):
    os.environ.update(SUPABASE_URL="http://x", DATABASE_URL=DB, SUPABASE_JWT_SECRET="test-secret", LOCAL_STORAGE_DIR=str(tmp_path))
    import jwt
    import psycopg
    from fastapi.testclient import TestClient

    from app import people
    from app.config import get_settings
    from app.main import app
    get_settings.cache_clear()
    raw = psycopg.connect(DB, autocommit=True)
    uid = {e: str(i) for i, e in raw.execute("select id, email from auth.users").fetchall()}
    H = lambda e: {"Authorization": "Bearer " + jwt.encode({"sub": uid[e], "aud": "authenticated", "exp": time.time() + 3600}, "test-secret")}
    c = TestClient(app)
    made = []

    def fake_create(email, password):
        i = str(uuid.uuid4())
        raw.execute("insert into auth.users (id, email) values (%s, %s)", (i, email))
        made.append((email, password))
        return i
    monkeypatch.setattr(people, "admin_create", fake_create)
    tag = str(time.time_ns())[-6:]

    # only the owner manages people
    assert c.post("/people", headers=H("desk@demo.in"), json={"email": f"x{tag}@h.in", "full_name": "Nope", "role": "desk"}).status_code == 403
    # a new login gets a one-time password
    r = c.post("/people", headers=H("owner@demo.in"), json={"email": f"Nurse{tag}@H.in", "full_name": "Nurse Asha", "role": "desk"})
    assert r.status_code == 201, r.text
    new = r.json()
    assert new["temporary_password"] and made[-1][0] == f"nurse{tag}@h.in"
    # the new person can use the engine as desk
    uid[f"nurse{tag}@h.in"] = new["user_id"]
    assert c.get("/me", headers=H(f"nurse{tag}@h.in")).json()["role"] == "desk"
    # owner cannot make an admin; role change works
    assert c.patch(f"/people/{new['user_id']}", headers=H("owner@demo.in"), json={"role": "admin"}).status_code == 403
    assert c.patch(f"/people/{new['user_id']}", headers=H("owner@demo.in"), json={"role": "doctor"}).status_code == 200
    assert c.get("/me", headers=H(f"nurse{tag}@h.in")).json()["role"] == "doctor"
    # an existing login is added without a password
    r = c.post("/people", headers=H("owner@demo.in"), json={"email": f"nurse{tag}@h.in", "full_name": "Asha N", "role": "accounts"})
    assert r.status_code == 201 and r.json()["temporary_password"] is None
    # you can't remove yourself, and the last owner stays
    assert c.delete(f"/people/{uid['owner@demo.in']}", headers=H("owner@demo.in")).status_code == 422
    # removing ends access
    assert c.delete(f"/people/{new['user_id']}", headers=H("owner@demo.in")).status_code == 200
    assert c.get("/me", headers=H(f"nurse{tag}@h.in")).status_code == 403


def test_no_service_key_says_what_to_do(monkeypatch):
    os.environ.update(SUPABASE_URL="http://x", DATABASE_URL=DB, SUPABASE_JWT_SECRET="test-secret")
    os.environ.pop("SUPABASE_SERVICE_ROLE_KEY", None)
    from fastapi import HTTPException

    from app import people
    from app.config import get_settings
    get_settings.cache_clear()
    with pytest.raises(HTTPException) as e:
        people.admin_create("a@b.in", "x")
    assert e.value.status_code == 503 and "SUPABASE_SERVICE_ROLE_KEY" in e.value.detail["message"]
