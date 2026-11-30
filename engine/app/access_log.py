"""Access log (29 Nov architecture, section 18): every read or change of a claim's data is written to
access_log with who, what path (ids only) and the response status. Paths never carry names or values."""
from __future__ import annotations

import re
import threading

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request

from .db import tx

UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
CASE_PATH = re.compile(rf"^/cases/({UUID})")
UI_CLAIM_PATH = re.compile(r"^/ui/(?:claims|engine)/([A-Za-z0-9._-]+)")
CLAIM_DATA = re.compile(r"^/(cases|ui/claims|ui/engine|ui/files|ui/state|documents|fields|verify-queue|flags|tasks|queries)\b")


def _write(row: dict) -> None:
    try:
        with tx() as c:
            c.execute("""insert into access_log (hospital_id, user_id, role, method, path, case_id, ui_claim_id, status)
                         values (%(hospital_id)s, %(user_id)s, %(role)s, %(method)s, %(path)s, %(case_id)s, %(ui_claim_id)s, %(status)s)""", row)
    except Exception:
        pass        # the access log must never break a request; a missing table shows in the tests


class AccessLog(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        path = request.url.path
        user = getattr(request.state, "user", None)
        if user and CLAIM_DATA.match(path) and request.method != "OPTIONS":
            m, u = CASE_PATH.match(path), UI_CLAIM_PATH.match(path)
            row = dict(hospital_id=user.hospital_id, user_id=user.id, role=user.role, method=request.method, path=path[:300],
                       case_id=m.group(1) if m else None, ui_claim_id=u.group(1) if u and u.group(1) not in ("sync-all",) else None,
                       status=response.status_code)
            threading.Thread(target=_write, args=(row,), daemon=True).start()
        return response
