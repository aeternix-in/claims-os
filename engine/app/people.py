"""People and roles, managed by the hospital's owner from the product UI (no more editing Supabase by hand).

Adding a person: if they already have a Supabase login, they just get a profile in this hospital. Otherwise a login is
created through Supabase's admin API (needs SUPABASE_SERVICE_ROLE_KEY on the engine) with a one-time password that the
owner passes on; the person changes it after signing in. Removing a person deletes their profile, which ends their
access to this hospital; their login and everything they did stay on record.
"""
from __future__ import annotations

import secrets

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .auth import User, current_user
from .config import get_settings
from .db import tx

router = APIRouter(prefix="/people", tags=["people"])
ROLES = ("desk", "doctor", "accounts", "owner", "admin")


def _owner(user: User):
    if user.role not in ("owner", "admin"):
        raise HTTPException(403, "Only the hospital owner or an admin manages people")


def _check_role(role: str, user: User):
    if role not in ROLES:
        raise HTTPException(422, f"role must be one of {', '.join(ROLES)}")
    if role == "admin" and user.role != "admin":
        raise HTTPException(403, "Only an admin can make another admin")


def admin_create(email: str, password: str) -> str:
    """Creates a Supabase login and returns its user id. Replaced in tests."""
    s = get_settings()
    if not s.supabase_service_role_key:
        raise HTTPException(503, {"code": "no_service_key", "message": "This person has no login yet, and the engine can't create one: "
                                  "set SUPABASE_SERVICE_ROLE_KEY in engine/.env, or create the login in Supabase first and add them again."})
    k = s.supabase_service_role_key
    r = httpx.post(f"{s.supabase_url.rstrip('/')}/auth/v1/admin/users", timeout=20,
                   headers={"apikey": k, "Authorization": f"Bearer {k}"},
                   json={"email": email, "password": password, "email_confirm": True})
    if r.status_code >= 300:
        raise HTTPException(502, f"Supabase refused to create the login: {r.text[:200]}")
    return r.json()["id"]


class PersonIn(BaseModel):
    email: str = Field(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    full_name: str = Field(min_length=2)
    role: str


class PersonPatch(BaseModel):
    full_name: str | None = Field(default=None, min_length=2)
    role: str | None = None


@router.post("", status_code=201)
def add(body: PersonIn, user: User = Depends(current_user)):
    _owner(user)
    _check_role(body.role, user)
    email = body.email.strip().lower()
    password = None
    with tx() as c:
        row = c.execute("select id from auth.users where lower(email)=%s", (email,)).fetchone()
    if row:
        uid = str(row["id"])
    else:
        password = "Ax-" + secrets.token_urlsafe(9)
        uid = admin_create(email, password)
    with tx() as c:
        other = c.execute("select hospital_id from profiles where user_id=%s", (uid,)).fetchone()
        if other and str(other["hospital_id"]) != user.hospital_id:
            raise HTTPException(409, "This login already belongs to another hospital")
        c.execute("""insert into profiles (user_id, hospital_id, full_name, role) values (%s,%s,%s,%s)
                     on conflict (user_id) do update set full_name=excluded.full_name, role=excluded.role""",
                  (uid, user.hospital_id, body.full_name.strip(), body.role))
    return {"user_id": uid, "email": email, "role": body.role, "temporary_password": password}


@router.patch("/{user_id}")
def change(user_id: str, body: PersonPatch, user: User = Depends(current_user)):
    _owner(user)
    if body.role:
        _check_role(body.role, user)
    with tx() as c:
        p = c.execute("select role from profiles where user_id=%s and hospital_id=%s for update", (user_id, user.hospital_id)).fetchone()
        if not p:
            raise HTTPException(404, "No such person in this hospital")
        if p["role"] == "admin" and user.role != "admin":
            raise HTTPException(403, "Only an admin can change an admin")
        if body.role and body.role not in ("owner", "admin") and p["role"] in ("owner", "admin"):
            _keep_an_owner(c, user.hospital_id, user_id)
        c.execute("update profiles set full_name=coalesce(%s, full_name), role=coalesce(%s::user_role, role) where user_id=%s",
                  (body.full_name, body.role, user_id))
    return {"ok": True}


@router.delete("/{user_id}")
def remove(user_id: str, user: User = Depends(current_user)):
    _owner(user)
    if user_id == user.id:
        raise HTTPException(422, "You can't remove yourself")
    with tx() as c:
        p = c.execute("select role from profiles where user_id=%s and hospital_id=%s for update", (user_id, user.hospital_id)).fetchone()
        if not p:
            raise HTTPException(404, "No such person in this hospital")
        if p["role"] == "admin" and user.role != "admin":
            raise HTTPException(403, "Only an admin can remove an admin")
        if p["role"] in ("owner", "admin"):
            _keep_an_owner(c, user.hospital_id, user_id)
        c.execute("delete from profiles where user_id=%s", (user_id,))
    return {"ok": True}


def _keep_an_owner(c, hospital_id: str, leaving: str):
    n = c.execute("select count(*) n from profiles where hospital_id=%s and role in ('owner','admin') and user_id<>%s",
                  (hospital_id, leaving)).fetchone()["n"]
    if not n:
        raise HTTPException(422, "The hospital must keep at least one owner")
