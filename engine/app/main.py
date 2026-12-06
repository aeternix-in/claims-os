from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import state_machine as sm
from .auth import User, current_user
from .bank import router as bank_router
from .billing import router as billing_router
from .cases import router as cases_router
from .checks import router as checks_router
from .documents import router as documents_router
from .letters import router as letters_router
from .nhcx import gateway as nhcx_gateway
from .nhcx import router as nhcx_router
from .querydesk import router as queries_router
from .reports import router as reports_router
from .setup import router as setup_router
from .ui_store import router as ui_router
from .ui_files import router as ui_files_router
from .config import get_settings
from .gateway import router as gateway_router
from .versions import router as versions_router
from .clinical_defence import router as defence_router
from .resolution import router as resolution_router
from .ui_bridge import router as bridge_router
from .run_mode import router as run_mode_router
from .flags import router as flags_router
from .query_engine import router as query_engine_router
from .jobs import router as jobs_router
from .replay import router as replay_router
from .rules_engine import router as rules_router
from .packets import router as packets_router
from .knowledge import router as knowledge_router
from .tariffs import router as tariffs_router
from .prompt_eval import router as models_router
from .inbox import router as inbox_router
from .whatsapp import router as whatsapp_router
from .card import router as card_router
from .product import router as product_router
from .product_screens import router as product_screens_router
from .people import router as people_router
from .product_drop import router as product_drop_router
from . import alerts as _alerts  # noqa: F401  (job handlers)

app = FastAPI(title="Aeternix Claims Engine", version="0.1.0")
from .access_log import AccessLog
from .privacy import install_log_filter
install_log_filter()              # logs carry ids, never names, numbers or page text
from . import gateway as _gw
_gw.check_region()                # production refuses to start with a model endpoint outside India
app.add_middleware(AccessLog)
app.add_middleware(CORSMiddleware,
                   allow_origins=[o.strip() for o in get_settings().cors_origins.split(",")],
                   allow_methods=["*"], allow_headers=["*"])
app.include_router(cases_router)
app.include_router(billing_router)
app.include_router(documents_router)
app.include_router(checks_router)
app.include_router(queries_router)
app.include_router(letters_router)
app.include_router(bank_router)
app.include_router(reports_router)
app.include_router(nhcx_router)
app.include_router(setup_router)
app.include_router(ui_router)
app.include_router(ui_files_router)
app.include_router(nhcx_gateway)
app.include_router(gateway_router)
app.include_router(versions_router)
app.include_router(defence_router)
app.include_router(resolution_router)
app.include_router(bridge_router)
app.include_router(run_mode_router)
app.include_router(flags_router)
app.include_router(query_engine_router)
app.include_router(jobs_router)
app.include_router(replay_router)
app.include_router(rules_router)
app.include_router(packets_router)
app.include_router(knowledge_router)
app.include_router(tariffs_router)
app.include_router(models_router)
app.include_router(inbox_router)
app.include_router(whatsapp_router)
app.include_router(card_router)
app.include_router(product_router)
app.include_router(product_screens_router)
app.include_router(people_router)
app.include_router(product_drop_router)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/me")
def me(user: User = Depends(current_user)):
    return user


@app.get("/meta/stages")
def stages():
    return {"stages": sm.STAGES,
            "transitions": [{"event": t.event, "from": sorted(t.sources), "to": t.target,
                             "roles": sorted(t.roles)} for t in sm.TRANSITIONS]}
