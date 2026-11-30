"""Verifies the Supabase access token the browser sends, then loads the
caller's hospital and role. Every route scopes its queries by `user.hospital_id`."""
from dataclasses import dataclass
from functools import lru_cache

import jwt
from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .config import get_settings
from .db import pool

bearer = HTTPBearer()


@dataclass
class User:
    id: str
    hospital_id: str
    role: str
    full_name: str
    staff_role: str | None = None      # Aeternix staff: operator | reviewer | clinical_admin


# Aeternix staff act inside one granted hospital at a time (header X-Hospital). Their role maps onto the
# hospital roles the routes already check: operator acts like admin (imports, runs, settings), reviewer like the
# desk (review queue, linking, labels), clinical_admin like the treating doctor (clinical items, rule approval).
STAFF_ROLE_AS = {"operator": "admin", "reviewer": "desk", "clinical_admin": "doctor"}


@lru_cache
def _jwks() -> jwt.PyJWKClient:
    return jwt.PyJWKClient(f"{get_settings().supabase_url.strip().rstrip('/')}/auth/v1/.well-known/jwks.json")


def _decode(token: str) -> dict:
    """Supabase signs tokens either with the project's shared JWT secret (HS256, older projects) or with
    its signing keys (ES256/RS256, the default for newer projects). Go by what the token says it is,
    so the engine works whether or not SUPABASE_JWT_SECRET is set."""
    s = get_settings()
    opts = dict(audience="authenticated")
    alg = jwt.get_unverified_header(token).get("alg")
    if alg == "HS256":
        if not s.supabase_jwt_secret:
            raise jwt.InvalidTokenError("token is HS256 but SUPABASE_JWT_SECRET is not set on the engine")
        return jwt.decode(token, s.supabase_jwt_secret.strip(), algorithms=["HS256"], **opts)
    if alg not in ("ES256", "RS256"):
        raise jwt.InvalidTokenError(f"unsupported token algorithm {alg}")
    if not s.supabase_url:
        raise jwt.InvalidTokenError("SUPABASE_URL is not set on the engine")
    key = _jwks().get_signing_key_from_jwt(token).key
    return jwt.decode(token, key, algorithms=[alg], **opts)


def current_user(request: Request, cred: HTTPAuthorizationCredentials = Depends(bearer)) -> User:
    try:
        claims = _decode(cred.credentials)
    except jwt.PyJWTError as e:
        print(f"auth: rejected token: {type(e).__name__}", flush=True)  # shows in the host's logs (Render → Logs)
        raise HTTPException(401, f"Invalid token: {e}")
    with pool().connection() as c:
        row = c.execute("select hospital_id, role, full_name from profiles where user_id = %s",
                        (claims["sub"],)).fetchone()
        staff = None if row else c.execute("select full_name, role from aeternix_staff where user_id=%s and active",
                                           (claims["sub"],)).fetchone()
        named = c.execute("""select g.hospital_id as id, h.name from staff_grants g join hospitals h on h.id=g.hospital_id
                             where g.user_id=%s order by h.name""", (claims["sub"],)).fetchall() if staff else []
        grants = [str(g["id"]) for g in named]
    if row:
        user = User(claims["sub"], str(row["hospital_id"]), row["role"], row["full_name"])
    elif staff:
        want = request.headers.get("x-hospital") or (grants[0] if len(grants) == 1 else None)
        if not want:
            raise HTTPException(400, {"code": "choose_hospital", "message": "Choose a hospital (X-Hospital header)",
                                         "grants": [{"id": str(g["id"]), "name": g["name"]} for g in named]})
        if want not in grants:
            raise HTTPException(403, {"code": "no_grant", "message": "You have no grant for that hospital"})
        user = User(claims["sub"], want, STAFF_ROLE_AS[staff["role"]], staff["full_name"], staff_role=staff["role"])
    else:
        raise HTTPException(403, "No profile: ask an admin to add you to a hospital")
    request.state.user = user          # read by the access-log middleware after the response
    return user
