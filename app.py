"""
Servidor FastAPI — integración ePagos cobros recurrentes.

Iniciar:
    uvicorn app:app --host 0.0.0.0 --port 8000 --reload
"""

import logging
import os

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import RedirectResponse

from db import init_db
from dashboard import router as dashboard_router, _seed_admin

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

if not os.getenv("WEBHOOK_SECRET"):
    raise RuntimeError(
        "WEBHOOK_SECRET no está configurado. Generá uno con "
        "python -c \"import secrets; print(secrets.token_hex(32))\" "
        "y definilo en el .env antes de arrancar el servicio."
    )

app = FastAPI(title="ePagos - Cobros Recurrentes", version="1.0.0")

# Inicializar BD y montar dashboard
init_db()
_seed_admin()
app.include_router(dashboard_router)


@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/dashboard")


@app.get("/health")
def health():
    return {"status": "ok", "entorno": os.getenv("EPAGOS_ENTORNO", "produccion")}
