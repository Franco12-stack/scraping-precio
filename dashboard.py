"""
Dashboard web para gestión de cobros ePagos.
"""
import hashlib
import io
import json
import os
import secrets
import threading
import uuid
from calendar import month_abbr
from datetime import date, datetime, timedelta
from typing import Optional

from dateutil.relativedelta import relativedelta
from dotenv import load_dotenv
import pandas as pd
from fastapi import APIRouter, Request, Form, Depends, UploadFile, File, status
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import URLSafeTimedSerializer, BadSignature
from sqlalchemy import func, extract, or_
from sqlalchemy.orm import Session

from db import Cliente, Cuenta, Cobro, Usuario, get_session, init_db
from epagos import EpagosClient, EpagosError

load_dotenv()

router = APIRouter()
templates = Jinja2Templates(directory="templates")

_SECRET = os.environ["DASHBOARD_SECRET"]
_ADMIN_USER = os.getenv("DASHBOARD_USER")
_ADMIN_PASS = os.getenv("DASHBOARD_PASSWORD")
_WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")
_signer = URLSafeTimedSerializer(_SECRET)
_SESSION_MAX_AGE = 60 * 60 * 8  # 8 horas

# Jobs de cobros masivos en memoria: el proceso corre en un hilo del propio
# servidor y sobrevive aunque el navegador cierre la pestaña o pierda la
# conexión. El frontend consulta el progreso por polling en vez de mantener
# una conexión SSE abierta durante horas.
_COBROS_JOBS: dict[str, dict] = {}
_COBROS_JOBS_LOCK = threading.Lock()
_COBROS_JOBS_MAX = 20  # cuántos jobs terminados se conservan como máximo

# Feriados nacionales y días no laborables de Argentina — se usan para
# calcular la primera fecha de débito válida (ePagos exige 72 hs hábiles de
# anticipación, confirmado directamente con ellos, y confirmado también en
# la práctica: el 9 y el 10 de julio de 2026 fueron rechazados). Esta lista
# hay que revisarla/actualizarla cada año — no hay una API oficial que la
# provea, se arma a mano con el calendario publicado por el Gobierno.
FERIADOS_ARGENTINA = {
    2026: [
        date(2026, 1, 1),   # Año Nuevo
        date(2026, 2, 16),  # Carnaval
        date(2026, 2, 17),  # Carnaval
        date(2026, 3, 23),  # Día no laborable (puente)
        date(2026, 3, 24),  # Día de la Memoria por la Verdad y la Justicia
        date(2026, 4, 2),   # Día del Veterano y los Caídos en Malvinas
        date(2026, 4, 3),   # Viernes Santo
        date(2026, 5, 1),   # Día del Trabajador
        date(2026, 5, 25),  # Día de la Revolución de Mayo
        date(2026, 6, 15),  # Paso a la Inmortalidad del Gral. Güemes (trasladado)
        date(2026, 6, 20),  # Paso a la Inmortalidad del Gral. Belgrano
        date(2026, 7, 9),   # Día de la Independencia
        date(2026, 7, 10),  # Día no laborable (puente)
        date(2026, 8, 17),  # Paso a la Inmortalidad del Gral. San Martín
        date(2026, 10, 12), # Día del Respeto a la Diversidad Cultural
        date(2026, 11, 23), # Día de la Soberanía Nacional (trasladado)
        date(2026, 12, 7),  # Día no laborable (puente)
        date(2026, 12, 8),  # Inmaculada Concepción de María
        date(2026, 12, 25), # Navidad
    ],
}


def _es_habil(d: date) -> bool:
    """True si `d` es un día hábil bancario: no es sábado/domingo ni feriado."""
    if d.weekday() >= 5:  # 5=sábado, 6=domingo
        return False
    return d not in FERIADOS_ARGENTINA.get(d.year, [])


def _fecha_minima_debito(desde: Optional[date] = None, dias_habiles: int = 3) -> date:
    """Primera fecha hábil válida para un débito, contando `dias_habiles`
    días hábiles hacia adelante desde `desde` (por defecto hoy) — el
    equivalente a las 72 hs hábiles de anticipación que exige ePagos."""
    d = desde or date.today()
    contados = 0
    while contados < dias_habiles:
        d += timedelta(days=1)
        if _es_habil(d):
            contados += 1
    return d


# Un cobro que ePagos nunca confirma se queda en "pendiente" para siempre si
# nadie lo mira a mano. Después de este plazo (bastante más que el ciclo
# normal de acreditación, ~1 semana) se considera que no se va a resolver
# solo, y pasa a "vencido" — un estado final, distinto de "pendiente", que no
# se cuenta como dinero en camino.
_VENCIMIENTO_PENDIENTE_DIAS = 35


def _vencer_cobros_antiguos(db) -> int:
    """Pasa a 'vencido' los cobros en 'pendiente' creados hace más de
    _VENCIMIENTO_PENDIENTE_DIAS días. Se llama antes de mostrar listados o
    estadísticas para que 'pendiente' no acumule cobros que en la práctica
    ya no se van a confirmar."""
    limite = datetime.now() - timedelta(days=_VENCIMIENTO_PENDIENTE_DIAS)
    actualizados = (
        db.query(Cobro)
        .filter(Cobro.estado == "pendiente", Cobro.creado_en < limite)
        .update({"estado": "vencido"}, synchronize_session=False)
    )
    if actualizados:
        db.commit()
    return actualizados


# ---------------------------------------------------------------------------
# Password helpers
# ---------------------------------------------------------------------------

def _hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100_000)
    return f"{salt}${h.hex()}"


def _check_password(password: str, hash_str: str) -> bool:
    try:
        salt, h = hash_str.split("$")
        expected = hashlib.pbkdf2_hmac("sha256", password.encode(), salt.encode(), 100_000)
        return secrets.compare_digest(expected.hex(), h)
    except Exception:
        return False


def _seed_admin():
    """Crea el usuario admin inicial si no existe ninguno."""
    with get_session() as db:
        if db.query(func.count(Usuario.id)).scalar() == 0:
            if not _ADMIN_USER or not _ADMIN_PASS:
                print("[seed_admin] No se creó usuario admin — definí DASHBOARD_USER y "
                      "DASHBOARD_PASSWORD en el .env y reiniciá el servicio.", flush=True)
                return
            db.add(Usuario(
                username=_ADMIN_USER,
                password_hash=_hash_password(_ADMIN_PASS),
                rol="admin",
                activo=True,
            ))
            db.commit()


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def _set_session(response, username: str):
    token = _signer.dumps(username)
    response.set_cookie("session", token, httponly=True, max_age=_SESSION_MAX_AGE)


def _get_current_user(request: Request) -> Optional[str]:
    token = request.cookies.get("session")
    if not token:
        return None
    try:
        return _signer.loads(token, max_age=_SESSION_MAX_AGE)
    except BadSignature:
        return None


def _get_usuario(request: Request) -> Optional[Usuario]:
    username = _get_current_user(request)
    if not username:
        return None
    with get_session() as db:
        return db.query(Usuario).filter(Usuario.username == username, Usuario.activo == True).first()


def _require_auth(request: Request):
    if not _get_current_user(request):
        raise _redirect_login()


def _redirect_login():
    return RedirectResponse("/login", status_code=302)


def _epagos() -> EpagosClient:
    return EpagosClient()


# ---------------------------------------------------------------------------
# Login / logout
# ---------------------------------------------------------------------------

@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    if _get_current_user(request):
        return RedirectResponse("/dashboard", status_code=302)
    return templates.TemplateResponse("login.html", {"request": request, "error": None})


@router.post("/login", response_class=HTMLResponse)
def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
):
    with get_session() as db:
        usuario = db.query(Usuario).filter(
            Usuario.username == username,
            Usuario.activo == True,
        ).first()
    if usuario and _check_password(password, usuario.password_hash):
        resp = RedirectResponse("/dashboard", status_code=302)
        _set_session(resp, username)
        return resp
    return templates.TemplateResponse("login.html", {"request": request, "error": "Usuario o contraseña incorrectos"})


@router.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie("session")
    return resp


# ---------------------------------------------------------------------------
# Dashboard principal
# ---------------------------------------------------------------------------

@router.get("/dashboard", response_class=HTMLResponse)
def dashboard_home(request: Request):
    if not _get_current_user(request):
        return _redirect_login()
    with get_session() as db:
        total_clientes = db.query(func.count(Cliente.id)).scalar()
        total_cuentas  = db.query(func.count(Cuenta.id)).scalar()
        total_cobros   = db.query(func.count(Cobro.id)).scalar()
        monto_total    = db.query(func.sum(Cobro.importe)).filter(
            Cobro.estado == "acreditado"
        ).scalar() or 0.0
        ultimos_cobros = (
            db.query(Cobro)
            .join(Cliente)
            .order_by(Cobro.creado_en.desc())
            .limit(10)
            .all()
        )
        return templates.TemplateResponse("dashboard/index.html", {
            "request": request,
            "total_clientes": total_clientes,
            "total_cuentas":  total_cuentas,
            "total_cobros":   total_cobros,
            "monto_total":    monto_total,
            "ultimos_cobros": ultimos_cobros,
            "entorno":        os.getenv("EPAGOS_ENTORNO", "sandbox"),
        })


# ---------------------------------------------------------------------------
# Clientes
# ---------------------------------------------------------------------------

@router.get("/dashboard/clientes", response_class=HTMLResponse)
def listar_clientes(request: Request):
    if not _get_current_user(request):
        return _redirect_login()
    with get_session() as db:
        clientes = db.query(Cliente).order_by(Cliente.apellido).all()
        return templates.TemplateResponse("dashboard/clientes.html", {
            "request": request,
            "clientes": clientes,
        })


@router.post("/dashboard/clientes")
def crear_cliente(
    request: Request,
    nombre:               str = Form(...),
    apellido:             str = Form(...),
    email:                str = Form(...),
    dni:                  int = Form(...),
    cuit:                 int = Form(...),
    identificador_cliente: str = Form(...),
):
    if not _get_current_user(request):
        return _redirect_login()
    with get_session() as db:
        if len(identificador_cliente) < 6:
            return templates.TemplateResponse("dashboard/clientes.html", {
                "request": request,
                "clientes": db.query(Cliente).all(),
                "error": "El identificador debe tener al menos 6 caracteres",
            })
        cliente = Cliente(
            identificador_cliente=identificador_cliente,
            nombre=nombre,
            apellido=apellido,
            email=email,
            dni=dni,
            cuit=cuit,
        )
        db.add(cliente)
        db.commit()
    return RedirectResponse("/dashboard/clientes", status_code=302)



@router.get("/dashboard/clientes/{cliente_id}", response_class=HTMLResponse)
def detalle_cliente(request: Request, cliente_id: int):
    if not _get_current_user(request):
        return _redirect_login()
    with get_session() as db:
        cliente = db.get(Cliente, cliente_id)
        if not cliente:
            return RedirectResponse("/dashboard/clientes", status_code=302)
        cobros = (
            db.query(Cobro)
            .filter(Cobro.cliente_id == cliente_id)
            .order_by(Cobro.creado_en.desc())
            .all()
        )
        return templates.TemplateResponse("dashboard/cliente_detalle.html", {
            "request": request,
            "cliente": cliente,
            "cobros": cobros,
            "hoy": date.today().isoformat(),
        })


@router.post("/dashboard/clientes/{cliente_id}/sync_cbu")
def sincronizar_cbu(request: Request, cliente_id: int):
    """Trae las cuentas CBU del cliente desde ePagos y las guarda localmente."""
    if not _get_current_user(request):
        return _redirect_login()
    with get_session() as db:
        cliente = db.get(Cliente, cliente_id)
        if not cliente:
            return RedirectResponse("/dashboard/clientes", status_code=302)
        try:
            ep = _epagos()
            cuentas_api = ep.obtener_cuentas_cliente(cliente.identificador_cliente)
            nuevas = 0
            for c in cuentas_api:
                id_cuenta = str(c.get("identificador_cuenta", ""))
                if not id_cuenta:
                    continue
                existe = db.query(Cuenta).filter(
                    Cuenta.identificador_cuenta == id_cuenta
                ).first()
                if not existe:
                    db.add(Cuenta(
                        cliente_id=cliente_id,
                        identificador_cuenta=id_cuenta,
                        alias=c.get("alias") or c.get("descripcion") or "",
                        cbu=c.get("cbu") or c.get("numero_cuenta") or "",
                    ))
                    nuevas += 1
            db.commit()
        except EpagosError:
            pass
    return RedirectResponse(f"/dashboard/clientes/{cliente_id}", status_code=302)


@router.post("/dashboard/clientes/{cliente_id}/eliminar")
def eliminar_cliente(request: Request, cliente_id: int):
    if not _get_current_user(request):
        return _redirect_login()
    with get_session() as db:
        cliente = db.get(Cliente, cliente_id)
        if cliente:
            db.delete(cliente)
            db.commit()
    return RedirectResponse("/dashboard/clientes", status_code=302)


# ---------------------------------------------------------------------------
# Cobros
# ---------------------------------------------------------------------------

@router.get("/dashboard/cobros", response_class=HTMLResponse)
def historial_cobros(request: Request):
    if not _get_current_user(request):
        return _redirect_login()
    with get_session() as db:
        cobros = (
            db.query(Cobro)
            .join(Cliente)
            .order_by(Cobro.creado_en.desc())
            .limit(200)
            .all()
        )
        return templates.TemplateResponse("dashboard/cobros.html", {
            "request": request,
            "cobros": cobros,
        })


@router.get("/dashboard/rendiciones", response_class=HTMLResponse)
def page_rendiciones(request: Request):
    if not _get_current_user(request):
        return _redirect_login()
    return templates.TemplateResponse("dashboard/rendiciones.html", {"request": request})


def _fecha_str(v) -> str:
    """Convierte date/datetime/str de ePagos a 'YYYY-MM-DD' (o '' si no hay)."""
    if not v:
        return ""
    if isinstance(v, (date, datetime)):
        return v.strftime("%Y-%m-%d")
    return str(v)[:10]


# Nombre del medio de pago por número de convenio (info de ePagos, mail 8/6/2026).
# Permite mostrar "Débito Directo (Debin)" en vez del número suelto en Rendiciones.
MEDIOS_PAGO_POR_CONVENIO = {
    21642: "Convenio Billetera",
    22643: "Transferencias 3.0",
    23642: "Tarjetas de Crédito",
    24642: "Tarjetas de Débito",
    25642: "Redes de Pago",
    26642: "Bancos",
    27642: "Recaudación por CVU",
    28642: "Débito Directo (Debin)",
    29642: "HomeBanking",
}

# Comisión que ePagos retiene sobre lo percibido. Las donaciones recurrentes
# se cobran por Débito Directo (Debin, convenio 28642): 0,80% + IVA 21% sobre
# esa comisión (según mail de ePagos del 8-jun-2026). Efectivo = 0,968%.
COMISION_DEBIN_PCT = 0.80          # comisión base, sin IVA
IVA_PCT            = 21.0          # IVA aplicado sobre la comisión
# Tasa efectiva sobre el monto cobrado: 0,008 * 1,21 = 0,00968
COMISION_EFECTIVA  = (COMISION_DEBIN_PCT / 100.0) * (1 + IVA_PCT / 100.0)


def _coerce_date(v) -> Optional[date]:
    """Devuelve un date a partir de date/datetime/str, o None."""
    if not v:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return datetime.strptime(str(v)[:10], "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _iter_detalles(det):
    """Recorre el detalle de una rendición sin importar su forma exacta
    (lista de dicts, dict con la lista adentro, o un único detalle)."""
    if not det:
        return
    if isinstance(det, dict):
        if "Numero_operacion" in det or "Codigo_unico_transaccion" in det:
            yield det
            return
        for v in det.values():
            if isinstance(v, list):
                yield from v
        return
    if isinstance(det, list):
        for item in det:
            if isinstance(item, dict):
                yield item


@router.get("/api/rendiciones")
def api_rendiciones(request: Request, dias: int = 30):
    """Lista las rendiciones (liquidaciones) de ePagos de los últimos `dias`.
    Incluye los contracargos y devoluciones cruzados con el donante."""
    err = _api_require_auth(request)
    if err:
        return err

    fecha_hasta = date.today()
    fecha_desde = fecha_hasta - timedelta(days=max(1, min(dias, 365)))

    ep = _epagos()
    try:
        crudo = ep.obtener_rendiciones(fecha_desde, fecha_hasta)
    except EpagosError as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    except Exception as exc:
        return JSONResponse({"error": f"Error al consultar ePagos: {exc}"}, status_code=500)

    rendiciones = []
    # (codigo_unico_transaccion, monto, numero_rendicion, tipo)
    movimientos_raw: list[tuple] = []
    for r in crudo:
        numrend = r.get("Numero")
        rendiciones.append({
            "numero":                  numrend,
            "secuencia":               r.get("Secuencia"),
            "convenio":                r.get("Convenio"),
            "medio_pago":              MEDIOS_PAGO_POR_CONVENIO.get(r.get("Convenio"), ""),
            "estado":                  r.get("Estado"),
            "fecha_desde":             _fecha_str(r.get("Fecha_desde")),
            "fecha_hasta":             _fecha_str(r.get("Fecha_hasta")),
            "fecha_estimada_deposito": _fecha_str(r.get("Fecha_estimada_deposito")),
            "fecha_deposito":          _fecha_str(r.get("Fecha_deposito")),
            "monto":                   float(r.get("Monto") or 0),
            "monto_depositado":        float(r.get("Monto_depositado") or 0),
            "monto_comision":          float(r.get("Monto_comision") or 0),
            "cantidad":                r.get("Cantidad") or 0,
        })
        for d in _iter_detalles(r.get("Contracargos")):
            cut = str(d.get("Codigo_unico_transaccion") or "").strip()
            movimientos_raw.append((cut, float(d.get("Monto") or 0), numrend, "contracargo"))
        for d in _iter_detalles(r.get("Devoluciones")):
            cut = str(d.get("Codigo_unico_transaccion") or "").strip()
            movimientos_raw.append((cut, float(d.get("Monto") or 0), numrend, "devolucion"))

    # Más recientes primero
    rendiciones.sort(key=lambda x: (x["fecha_hasta"], x["numero"] or 0), reverse=True)

    # Cruzar contracargos/devoluciones con el donante (por id_transaccion)
    contracargos = []
    if movimientos_raw:
        cuts = {m[0] for m in movimientos_raw if m[0]}
        info = {}
        with get_session() as db:
            filas = (
                db.query(Cobro.id_transaccion, Cobro.numero_operacion,
                         Cliente.nombre, Cliente.apellido, Cliente.cuit)
                .join(Cliente)
                .filter(Cobro.id_transaccion.in_(list(cuts)))
                .all()
            )
            for f in filas:
                info[str(f.id_transaccion)] = {
                    "cliente":          f"{f.nombre} {f.apellido}",
                    "cuit":             f.cuit,
                    "numero_operacion": f.numero_operacion,
                }
        for cut, monto, numrend, tipo in movimientos_raw:
            det = info.get(cut, {})
            contracargos.append({
                "tipo":             tipo,
                "id_transaccion":   cut,
                "monto":            monto,
                "numero_rendicion": numrend,
                "cliente":          det.get("cliente", "(no encontrado en la base)"),
                "cuit":             det.get("cuit"),
                "numero_operacion": det.get("numero_operacion"),
            })

    total_percibido  = sum(r["monto"] for r in rendiciones)
    total_depositado = sum(r["monto_depositado"] for r in rendiciones)
    total_contracargos = sum(c["monto"] for c in contracargos)

    return {
        "rendiciones":        rendiciones,
        "total":              len(rendiciones),
        "total_percibido":    total_percibido,
        "total_depositado":   total_depositado,
        "contracargos":       contracargos,
        "total_contracargos": total_contracargos,
        "desde":              fecha_desde.strftime("%Y-%m-%d"),
        "hasta":              fecha_hasta.strftime("%Y-%m-%d"),
    }


@router.post("/dashboard/cobros/nuevo")
def nuevo_cobro(
    request: Request,
    cliente_id:   int   = Form(...),
    cuenta_id:    int   = Form(...),
    importe:      float = Form(...),
    descripcion:  str   = Form("fundcolab"),
    tipo:         str   = Form("inmediato"),   # inmediato | programado
    fecha_cobro:  Optional[str] = Form(None),
):
    if not _get_current_user(request):
        return _redirect_login()

    with get_session() as db:
        cliente = db.get(Cliente, cliente_id)
        cuenta  = db.get(Cuenta, cuenta_id)
        if not cliente or not cuenta:
            return RedirectResponse(f"/dashboard/clientes/{cliente_id}", status_code=302)

        numero_op = f"OP-{uuid.uuid4().hex[:12].upper()}"
        cobro = Cobro(
            cliente_id=cliente_id,
            cuenta_id=cuenta_id,
            numero_operacion=numero_op,
            importe=importe,
            descripcion=descripcion,
            tipo=tipo,
            fecha_cobro=date.fromisoformat(fecha_cobro) if fecha_cobro else None,
            estado="enviado",
        )
        db.add(cobro)
        db.flush()  # get cobro.id before commit

        try:
            ep = _epagos()
            if tipo == "programado" and fecha_cobro:
                resultado = ep.solicitud_pago_recurrente_suscripcion(
                    identificador_cliente=cliente.identificador_cliente,
                    identificador_cuenta=cuenta.identificador_cuenta,
                    importe=importe,
                    numero_operacion=numero_op,
                    fecha_cobro=date.fromisoformat(fecha_cobro),
                    nombre_pagador=cliente.nombre,
                    apellido_pagador=cliente.apellido,
                    email_pagador=cliente.email,
                    dni_pagador=cliente.dni,
                    cuit_pagador=cliente.cuit,
                    descripcion=descripcion,
                )
                cobro.id_transaccion = str(resultado.get("id_transaccion") or "")
                cobro.estado = "programado"
            else:
                resultado = ep.solicitud_pago_recurrente(
                    identificador_cliente=cliente.identificador_cliente,
                    identificador_cuenta=cuenta.identificador_cuenta,
                    importe=importe,
                    numero_operacion=numero_op,
                    nombre_pagador=cliente.nombre,
                    apellido_pagador=cliente.apellido,
                    email_pagador=cliente.email,
                    dni_pagador=cliente.dni,
                    cuit_pagador=cliente.cuit,
                    descripcion=descripcion,
                )
                cobro.id_transaccion = str(resultado.get("id_transaccion", ""))
                cobro.estado = "pendiente"
        except EpagosError as e:
            cobro.estado = "error"
            cobro.error = str(e)

        db.commit()
    return RedirectResponse(f"/dashboard/clientes/{cliente_id}", status_code=302)


@router.post("/dashboard/webhook_estado")
async def webhook_actualizar_estado(request: Request):
    """Recibe el webhook de ePagos y actualiza el estado del cobro en la BD."""
    token = request.headers.get("X-Webhook-Token", "")
    if not _WEBHOOK_SECRET or not secrets.compare_digest(token, _WEBHOOK_SECRET):
        return JSONResponse({"ok": False, "error": "No autorizado"}, status_code=401)
    data = await request.json()
    id_op  = data.get("numero_operacion") or data.get("id_transaccion") or data.get("id_operacion", "")
    estado = data.get("estado", "")
    if not id_op or not estado:
        return JSONResponse({"ok": False, "error": "Faltan campos"}, status_code=400)
    with get_session() as db:
        cobro = db.query(Cobro).filter(
            (Cobro.numero_operacion == id_op) | (Cobro.id_transaccion == id_op)
        ).first()
        if cobro:
            cobro.estado = estado
            db.commit()
    return {"ok": True}


# ---------------------------------------------------------------------------
# JSON API — /api/*
# ---------------------------------------------------------------------------

def _api_require_auth(request: Request):
    if not _get_current_user(request):
        return JSONResponse({"error": "No autorizado"}, status_code=401)
    return None


def _api_require_role(request: Request, *roles: str):
    """Como _api_require_auth, pero además exige que el usuario tenga uno de
    los roles indicados (ej: _api_require_role(request, "admin"))."""
    usuario = _get_usuario(request)
    if not usuario:
        return JSONResponse({"error": "No autorizado"}, status_code=401)
    if usuario.rol not in roles:
        return JSONResponse({"error": "No tenés permisos para esta acción"}, status_code=403)
    return None


_MESES_ES = ["Ene", "Feb", "Mar", "Abr", "May", "Jun",
             "Jul", "Ago", "Sep", "Oct", "Nov", "Dic"]


@router.get("/api/stats")
def api_stats(request: Request):
    err = _api_require_auth(request)
    if err:
        return err
    with get_session() as db:
        _vencer_cobros_antiguos(db)
        total_clientes = db.query(func.count(Cliente.id)).scalar() or 0
        total_cuentas  = db.query(func.count(Cuenta.id)).scalar() or 0
        total_cobros   = db.query(func.count(Cobro.id)).scalar() or 0
        monto_acreditado = db.query(func.sum(Cobro.importe)).filter(
            Cobro.estado == "acreditado"
        ).scalar() or 0.0
        monto_acreditado = float(monto_acreditado)
        # Lo que queda neto a la fundación, descontando la comisión de ePagos
        # (Débito Directo / Debin: 0,80% + IVA 21% = 0,968% efectivo).
        monto_comision = monto_acreditado * COMISION_EFECTIVA
        monto_neto     = monto_acreditado - monto_comision

        # Cobros por estado
        rows = db.query(Cobro.estado, func.count(Cobro.id)).group_by(Cobro.estado).all()
        cobros_por_estado = {estado: cnt for estado, cnt in rows}

        # Cobros por mes — últimos 6 meses
        hoy = date.today()
        cobros_por_mes = []
        for i in range(5, -1, -1):
            mes_dt = hoy - relativedelta(months=i)
            mes_num = mes_dt.month
            anio = mes_dt.year
            total_mes = db.query(func.count(Cobro.id)).filter(
                extract("month", Cobro.creado_en) == mes_num,
                extract("year",  Cobro.creado_en) == anio,
            ).scalar() or 0
            monto_mes = db.query(func.sum(Cobro.importe)).filter(
                extract("month", Cobro.creado_en) == mes_num,
                extract("year",  Cobro.creado_en) == anio,
            ).scalar() or 0.0
            cobros_por_mes.append({
                "mes":   _MESES_ES[mes_num - 1],
                "total": total_mes,
                "monto": round(float(monto_mes), 2),
            })

        return {
            "total_clientes":   total_clientes,
            "total_cuentas":    total_cuentas,
            "total_cobros":     total_cobros,
            "monto_acreditado": round(monto_acreditado, 2),
            "monto_comision":   round(monto_comision, 2),
            "monto_neto":       round(monto_neto, 2),
            "comision_pct":     round(COMISION_EFECTIVA * 100, 3),
            "cobros_por_estado": cobros_por_estado,
            "cobros_por_mes":   cobros_por_mes,
        }


@router.get("/api/clientes")
def api_listar_clientes(request: Request):
    err = _api_require_auth(request)
    if err:
        return err
    with get_session() as db:
        _vencer_cobros_antiguos(db)
        clientes = db.query(Cliente).order_by(Cliente.apellido).all()

        # Total acreditado por cliente (una sola consulta agrupada)
        total_por_cliente: dict[int, float] = {}
        filas_total = (
            db.query(Cobro.cliente_id, func.sum(Cobro.importe))
            .filter(Cobro.estado == "acreditado")
            .group_by(Cobro.cliente_id)
            .all()
        )
        for cid, total in filas_total:
            total_por_cliente[cid] = float(total or 0.0)

        # Conjunto de estados de cobro por cliente (una sola consulta agrupada)
        estados_por_cliente: dict[int, set[str]] = {}
        filas_estado = (
            db.query(Cobro.cliente_id, Cobro.estado)
            .group_by(Cobro.cliente_id, Cobro.estado)
            .all()
        )
        for cid, estado in filas_estado:
            estados_por_cliente.setdefault(cid, set()).add(estado or "")

        # Fecha del cobro acreditado más reciente por cliente, para distinguir
        # "se le cobró recientemente" de "se le cobró una sola vez hace meses
        # y desde entonces todo falló" (este último no debe figurar como
        # "Cobrado" en verde).
        VENTANA_ACTIVO_DIAS = 35  # algo más de un mes, para no penalizar el día del corte
        limite_activo = datetime.now() - timedelta(days=VENTANA_ACTIVO_DIAS)
        ultimo_acreditado_en: dict[int, datetime] = {}
        filas_ultimo = (
            db.query(Cobro.cliente_id, func.max(Cobro.creado_en))
            .filter(Cobro.estado == "acreditado")
            .group_by(Cobro.cliente_id)
            .all()
        )
        for cid, ultima_fecha in filas_ultimo:
            if ultima_fecha:
                ultimo_acreditado_en[cid] = ultima_fecha

        def _estado_cliente(cid: int) -> str:
            estados = estados_por_cliente.get(cid)
            if not estados:
                return "sin_cobro"          # nunca se le hizo un cobro
            if "devuelto" in estados:
                return "contracargo"        # tuvo contracargo/devolución
            ultima = ultimo_acreditado_en.get(cid)
            if ultima and ultima >= limite_activo:
                return "acreditado"         # se le cobró y se acreditó recientemente
            if ultima:
                return "inactivo"           # se le acreditó alguna vez, pero no en los últimos 35 días
            return "pendiente"              # tiene cobros pero ninguno se acreditó nunca

        result = []
        for cl in clientes:
            result.append({
                "id":                    cl.id,
                "nombre":                cl.nombre,
                "apellido":              cl.apellido,
                "email":                 cl.email,
                "dni":                   cl.dni,
                "cuit":                  cl.cuit,
                "identificador_cliente": cl.identificador_cliente,
                "num_cuentas":           len(cl.cuentas),
                "total_cobrado":         round(total_por_cliente.get(cl.id, 0.0), 2),
                "estado_cobro":          _estado_cliente(cl.id),
                "creado_en":             cl.creado_en.isoformat(),
            })
        return result


@router.post("/api/clientes")
async def api_crear_cliente(request: Request):
    err = _api_require_auth(request)
    if err:
        return err
    data = await request.json()
    nombre                = data.get("nombre", "").strip()
    apellido              = data.get("apellido", "").strip()
    email                 = data.get("email", "").strip()
    dni                   = data.get("dni")
    cuit                  = data.get("cuit")
    identificador_cliente = data.get("identificador_cliente", "").strip()

    if not all([nombre, apellido, email, dni, cuit, identificador_cliente]):
        return JSONResponse({"error": "Faltan campos obligatorios"}, status_code=422)
    if len(identificador_cliente) < 6:
        return JSONResponse(
            {"error": "El identificador debe tener al menos 6 caracteres"}, status_code=422
        )
    with get_session() as db:
        existe = db.query(Cliente).filter(
            Cliente.identificador_cliente == identificador_cliente
        ).first()
        if existe:
            return JSONResponse({"error": "El identificador ya existe"}, status_code=409)
        existe_cuit = db.query(Cliente).filter(Cliente.cuit == int(cuit)).first()
        if existe_cuit:
            return JSONResponse(
                {"error": f"Ese CUIT ya está registrado (cliente: "
                          f"{existe_cuit.apellido}, {existe_cuit.nombre})"},
                status_code=409,
            )
        cliente = Cliente(
            identificador_cliente=identificador_cliente,
            nombre=nombre,
            apellido=apellido,
            email=email,
            dni=int(dni),
            cuit=int(cuit),
        )
        db.add(cliente)
        db.commit()
        db.refresh(cliente)
        return JSONResponse({
            "id":                    cliente.id,
            "nombre":                cliente.nombre,
            "apellido":              cliente.apellido,
            "email":                 cliente.email,
            "dni":                   cliente.dni,
            "cuit":                  cliente.cuit,
            "identificador_cliente": cliente.identificador_cliente,
            "num_cuentas":           0,
            "total_cobrado":         0.0,
            "creado_en":             cliente.creado_en.isoformat(),
        }, status_code=201)


@router.get("/api/clientes/{cliente_id}")
def api_detalle_cliente(request: Request, cliente_id: int):
    err = _api_require_auth(request)
    if err:
        return err
    with get_session() as db:
        cliente = db.get(Cliente, cliente_id)
        if not cliente:
            return JSONResponse({"error": "Cliente no encontrado"}, status_code=404)
        cobros = (
            db.query(Cobro)
            .filter(Cobro.cliente_id == cliente_id)
            .order_by(Cobro.creado_en.desc())
            .all()
        )
        cuentas_data = [
            {
                "id":                   c.id,
                "identificador_cuenta": c.identificador_cuenta,
                "alias":                c.alias or "",
                "cbu":                  c.cbu or "",
                "sincronizado_en":      c.sincronizado_en.isoformat(),
            }
            for c in cliente.cuentas
        ]
        cobros_data = [
            {
                "id":               co.id,
                "numero_operacion": co.numero_operacion,
                "importe":          co.importe,
                "descripcion":      co.descripcion,
                "tipo":             co.tipo,
                "fecha_cobro":      co.fecha_cobro.isoformat() if co.fecha_cobro else None,
                "estado":           co.estado,
                "id_transaccion":   co.id_transaccion or "",
                "error":            co.error or "",
                "creado_en":        co.creado_en.isoformat(),
                "cuenta_id":        co.cuenta_id,
            }
            for co in cobros
        ]
        return {
            "id":                    cliente.id,
            "nombre":                cliente.nombre,
            "apellido":              cliente.apellido,
            "email":                 cliente.email,
            "dni":                   cliente.dni,
            "cuit":                  cliente.cuit,
            "identificador_cliente": cliente.identificador_cliente,
            "creado_en":             cliente.creado_en.isoformat(),
            "cuentas":               cuentas_data,
            "cobros":                cobros_data,
        }


@router.delete("/api/clientes/{cliente_id}")
def api_eliminar_cliente(request: Request, cliente_id: int):
    err = _api_require_role(request, "admin")
    if err:
        return err
    with get_session() as db:
        cliente = db.get(Cliente, cliente_id)
        if not cliente:
            return JSONResponse({"error": "Cliente no encontrado"}, status_code=404)
        db.delete(cliente)
        db.commit()
    return {"ok": True, "id": cliente_id}


@router.post("/api/clientes/{cliente_id}/sync_cbu")
def api_sync_cbu(request: Request, cliente_id: int):
    err = _api_require_auth(request)
    if err:
        return err
    with get_session() as db:
        cliente = db.get(Cliente, cliente_id)
        if not cliente:
            return JSONResponse({"error": "Cliente no encontrado"}, status_code=404)
        try:
            ep = _epagos()
            cuentas_api = ep.obtener_cuentas_cliente(cliente.identificador_cliente)
            nuevas = 0
            for c in cuentas_api:
                id_cuenta = str(c.get("identificador_cuenta", ""))
                if not id_cuenta:
                    continue
                existe = db.query(Cuenta).filter(
                    Cuenta.identificador_cuenta == id_cuenta
                ).first()
                if not existe:
                    db.add(Cuenta(
                        cliente_id=cliente_id,
                        identificador_cuenta=id_cuenta,
                        alias=c.get("alias") or c.get("descripcion") or "",
                        cbu=c.get("cbu") or c.get("numero_cuenta") or "",
                    ))
                    nuevas += 1
            db.commit()
            db.refresh(cliente)
            cuentas_data = [
                {
                    "id":                   c.id,
                    "identificador_cuenta": c.identificador_cuenta,
                    "alias":                c.alias or "",
                    "cbu":                  c.cbu or "",
                    "sincronizado_en":      c.sincronizado_en.isoformat(),
                }
                for c in cliente.cuentas
            ]
            return {"ok": True, "nuevas": nuevas, "cuentas": cuentas_data}
        except EpagosError as e:
            return JSONResponse({"error": str(e)}, status_code=502)
        except Exception as exc:
            return JSONResponse({"error": f"Error al conectar con ePagos: {exc}"}, status_code=502)


@router.post("/api/clientes/{cliente_id}/link_adhesion")
def api_link_adhesion(request: Request, cliente_id: int):
    err = _api_require_auth(request)
    if err:
        return err
    with get_session() as db:
        cliente = db.get(Cliente, cliente_id)
        if not cliente:
            return JSONResponse({"error": "Cliente no encontrado"}, status_code=404)
        try:
            ep = _epagos()
            url = ep.generar_link_adhesion(
                identificador_cliente = cliente.identificador_cliente,
                email_pagador         = cliente.email or "sin@email.com",
                importe               = 1.0,
                descripcion           = "Adhesión débito directo",
            )
            return {"ok": True, "url": url}
        except EpagosError as e:
            return JSONResponse({"error": str(e)}, status_code=502)
        except Exception as exc:
            return JSONResponse({"error": f"Error al conectar con ePagos: {exc}"}, status_code=502)


@router.post("/api/clientes/{cliente_id}/agregar_cbu")
async def api_agregar_cbu(request: Request, cliente_id: int):
    err = _api_require_auth(request)
    if err:
        return err
    body = await request.json()
    cbu = (body.get("cbu") or "").strip().replace(" ", "")
    alias = (body.get("alias") or "").strip()
    id_manual = (body.get("identificador_cuenta") or "").strip()
    if not cbu or len(cbu) != 22 or not cbu.isdigit():
        return JSONResponse({"error": "El CBU debe tener exactamente 22 dígitos"}, status_code=400)
    with get_session() as db:
        cliente = db.get(Cliente, cliente_id)
        if not cliente:
            return JSONResponse({"error": "Cliente no encontrado"}, status_code=404)
        existe = db.query(Cuenta).filter(Cuenta.cbu == cbu).first()
        if existe:
            return JSONResponse({"error": "Ese CBU ya está registrado"}, status_code=409)

        # Si el usuario ingresó el ID manual, usarlo directamente
        if id_manual:
            id_cuenta = id_manual
            epagos_ok = True
            epagos_advertencia = None
            print(f"[agregar_cbu] ID manual: {id_cuenta}", flush=True)
        else:
            # Registrar en ePagos v2.1
            epagos_advertencia = None
            epagos_id_cuenta = None
            try:
                ep = _epagos()
                resultado = ep.registrar_cuenta_cliente(
                    identificador_cliente=cliente.identificador_cliente,
                    cbu=cbu,
                    cuit=cliente.cuit,
                )
                epagos_id_cuenta = resultado.get("identificador_cuenta") or None
                print(f"[agregar_cbu] ePagos OK → identificador_cuenta={epagos_id_cuenta}", flush=True)
            except (EpagosError, Exception) as exc:
                epagos_advertencia = str(exc)
                print(f"[agregar_cbu] ePagos FALLÓ: {exc}", flush=True)
            id_cuenta = epagos_id_cuenta or f"CBU-{cbu}"
            epagos_ok = epagos_id_cuenta is not None
        nueva = Cuenta(
            cliente_id=cliente_id,
            identificador_cuenta=id_cuenta,
            alias=alias or f"CBU {cbu[-4:]}",
            cbu=cbu,
        )
        db.add(nueva)
        db.commit()
        db.refresh(nueva)
        return {
            "ok": True,
            "epagos_ok": epagos_ok,
            "advertencia": epagos_advertencia,
            "cuenta": {
                "id": nueva.id,
                "identificador_cuenta": nueva.identificador_cuenta,
                "alias": nueva.alias,
                "cbu": nueva.cbu,
                "sincronizado_en": nueva.sincronizado_en.isoformat(),
            }
        }


@router.delete("/api/cuentas/{cuenta_id}")
def api_eliminar_cuenta(request: Request, cuenta_id: int):
    err = _api_require_role(request, "admin")
    if err:
        return err
    with get_session() as db:
        cuenta = db.get(Cuenta, cuenta_id)
        if not cuenta:
            return JSONResponse({"error": "Cuenta no encontrada"}, status_code=404)
        db.delete(cuenta)
        db.commit()
    return {"ok": True}


def _es_uuid_epagos(identificador: str) -> bool:
    """True si el identificador parece un UUID asignado por ePagos (contiene guiones)."""
    return "-" in identificador and len(identificador) > 30


@router.get("/api/cuentas/pendientes_epagos")
def api_cuentas_pendientes(request: Request):
    """Cuenta cuántos CBU no tienen UUID de ePagos todavía."""
    err = _api_require_auth(request)
    if err:
        return err
    with get_session() as db:
        cuentas = db.query(Cuenta).all()
        pendientes = [c for c in cuentas if not _es_uuid_epagos(c.identificador_cuenta or "")]
        return {"total": len(pendientes), "pendientes": len(pendientes)}


@router.post("/api/cuentas/re_registrar_pendientes")
def api_re_registrar_pendientes(request: Request):
    """Re-intenta registrar en ePagos todos los CBU que no tienen UUID."""
    err = _api_require_auth(request)
    if err:
        return err

    ep = _epagos()
    ok = fallidos = saltados = 0
    errores = []

    with get_session() as db:
        cuentas = (
            db.query(Cuenta)
            .join(Cliente)
            .filter(Cuenta.cbu.isnot(None))
            .all()
        )
        pendientes = [c for c in cuentas if not _es_uuid_epagos(c.identificador_cuenta or "")]

    total = len(pendientes)
    print(f"[re_registrar] Iniciando re-registro de {total} CBU pendientes", flush=True)

    for idx, cuenta in enumerate(pendientes, 1):
        if not cuenta.cbu:
            saltados += 1
            continue
        # Cargar cliente en sesión corta
        with get_session() as db:
            cliente = db.get(Cliente, cuenta.cliente_id)
            if not cliente:
                saltados += 1
                continue
            id_cliente_ep = cliente.identificador_cliente
            cuit = cliente.cuit
            nombre_log = f"{cliente.apellido}"

        # Llamar ePagos FUERA de sesión DB
        try:
            res = ep.registrar_cuenta_cliente(
                identificador_cliente=id_cliente_ep,
                cbu=cuenta.cbu,
                cuit=cuit,
            )
            nuevo_id = res.get("identificador_cuenta")
            if nuevo_id and _es_uuid_epagos(nuevo_id):
                with get_session() as db:
                    c = db.get(Cuenta, cuenta.id)
                    if c:
                        c.identificador_cuenta = nuevo_id
                        db.commit()
                ok += 1
                print(f"[re_registrar] {idx}/{total} OK {nombre_log} ({id_cliente_ep}) → {nuevo_id}", flush=True)
            else:
                fallidos += 1
                msg = f"sin UUID en respuesta"
                errores.append(f"Cuenta {cuenta.id} (CBU {cuenta.cbu}): {msg}")
                print(f"[re_registrar] {idx}/{total} FALLO {nombre_log} ({id_cliente_ep}): {msg}", flush=True)
        except (EpagosError, Exception) as exc:
            fallidos += 1
            errores.append(f"Cuenta {cuenta.id} (CBU {cuenta.cbu}): {exc}")
            print(f"[re_registrar] {idx}/{total} ERROR {nombre_log} ({id_cliente_ep}): {exc}", flush=True)

    print(f"[re_registrar] FIN — total={total} ok={ok} fallidos={fallidos} saltados={saltados}", flush=True)

    return {
        "total_pendientes": len(pendientes),
        "ok": ok,
        "fallidos": fallidos,
        "saltados": saltados,
        "errores": errores[:20],  # Máx 20 errores para no sobrecargar la respuesta
    }


@router.get("/api/cobros")
def api_listar_cobros(
    request: Request,
    estado:    Optional[str] = None,
    busqueda:  Optional[str] = None,
    page:      int = 1,
    per_page:  int = 100,
):
    err = _api_require_auth(request)
    if err:
        return err
    page     = max(1, page)
    per_page = max(1, min(500, per_page))
    with get_session() as db:
        _vencer_cobros_antiguos(db)
        q = db.query(Cobro).join(Cliente)
        if estado:
            q = q.filter(Cobro.estado == estado)
        if busqueda:
            b = f"%{busqueda}%"
            q = q.filter(or_(
                Cliente.nombre.ilike(b),
                Cliente.apellido.ilike(b),
                Cobro.numero_operacion.ilike(b),
                Cobro.id_transaccion.ilike(b),
            ))
        total  = q.count()
        pages  = max(1, (total + per_page - 1) // per_page)
        page   = min(page, pages)
        cobros = q.order_by(Cobro.creado_en.desc()).offset((page - 1) * per_page).limit(per_page).all()
        return {
            "cobros": [
                {
                    "id":               co.id,
                    "cliente_id":       co.cliente_id,
                    "cliente_nombre":   f"{co.cliente.apellido}, {co.cliente.nombre}",
                    "numero_operacion": co.numero_operacion,
                    "importe":          co.importe,
                    "descripcion":      co.descripcion,
                    "tipo":             co.tipo,
                    "fecha_cobro":      co.fecha_cobro.isoformat() if co.fecha_cobro else None,
                    "estado":           co.estado,
                    "id_transaccion":   co.id_transaccion or "",
                    "error":            co.error or "",
                    "creado_en":        co.creado_en.isoformat(),
                }
                for co in cobros
            ],
            "total":    total,
            "page":     page,
            "per_page": per_page,
            "pages":    pages,
        }


@router.post("/api/cobros")
async def api_crear_cobro(request: Request):
    err = _api_require_auth(request)
    if err:
        return err
    data = await request.json()
    cliente_id  = data.get("cliente_id")
    cuenta_id   = data.get("cuenta_id")
    importe     = data.get("importe")
    descripcion = data.get("descripcion", "fundcolab")
    tipo        = data.get("tipo", "inmediato")
    fecha_cobro = data.get("fecha_cobro")

    if not all([cliente_id, cuenta_id, importe]):
        return JSONResponse({"error": "Faltan campos obligatorios"}, status_code=422)

    with get_session() as db:
        cliente = db.get(Cliente, int(cliente_id))
        cuenta  = db.get(Cuenta, int(cuenta_id))
        if not cliente or not cuenta:
            return JSONResponse({"error": "Cliente o cuenta no encontrados"}, status_code=404)

        numero_op = f"OP-{uuid.uuid4().hex[:12].upper()}"
        cobro = Cobro(
            cliente_id=int(cliente_id),
            cuenta_id=int(cuenta_id),
            numero_operacion=numero_op,
            importe=float(importe),
            descripcion=descripcion,
            tipo=tipo,
            fecha_cobro=date.fromisoformat(fecha_cobro) if fecha_cobro else None,
            estado="enviado",
        )
        db.add(cobro)
        db.flush()

        try:
            ep = _epagos()
            if tipo == "programado" and fecha_cobro:
                resultado = ep.solicitud_pago_recurrente_suscripcion(
                    identificador_cliente=cliente.identificador_cliente,
                    identificador_cuenta=cuenta.identificador_cuenta,
                    importe=float(importe),
                    numero_operacion=numero_op,
                    fecha_cobro=date.fromisoformat(fecha_cobro),
                    nombre_pagador=cliente.nombre,
                    apellido_pagador=cliente.apellido,
                    email_pagador=cliente.email,
                    dni_pagador=cliente.dni,
                    cuit_pagador=cliente.cuit,
                    descripcion=descripcion,
                )
                cobro.id_transaccion = str(resultado.get("id_transaccion") or "")
                cobro.estado = "programado"
            else:
                resultado = ep.solicitud_pago_recurrente(
                    identificador_cliente=cliente.identificador_cliente,
                    identificador_cuenta=cuenta.identificador_cuenta,
                    importe=float(importe),
                    numero_operacion=numero_op,
                    nombre_pagador=cliente.nombre,
                    apellido_pagador=cliente.apellido,
                    email_pagador=cliente.email,
                    dni_pagador=cliente.dni,
                    cuit_pagador=cliente.cuit,
                    descripcion=descripcion,
                )
                cobro.id_transaccion = str(resultado.get("id_transaccion", ""))
                cobro.estado = "pendiente"
        except EpagosError as e:
            cobro.estado = "error"
            cobro.error = str(e)
        except Exception as exc:
            cobro.estado = "error"
            cobro.error = f"Error al conectar con ePagos: {exc}"

        db.commit()
        return JSONResponse({
            "id":               cobro.id,
            "numero_operacion": cobro.numero_operacion,
            "importe":          cobro.importe,
            "estado":           cobro.estado,
            "tipo":             cobro.tipo,
            "creado_en":        cobro.creado_en.isoformat(),
            "error":            cobro.error or "",
        }, status_code=201)


# ---------------------------------------------------------------------------
# Cobros masivos
# ---------------------------------------------------------------------------

@router.get("/dashboard/cobros/masivo", response_class=HTMLResponse)
def cobros_masivo_page(request: Request):
    if not _get_current_user(request):
        return _redirect_login()
    with get_session() as db:
        clientes = db.query(Cliente).order_by(Cliente.apellido).all()
        clientes_data = [
            {
                "id":                    cl.id,
                "nombre":                cl.nombre,
                "apellido":              cl.apellido,
                "email":                 cl.email,
                "identificador_cliente": cl.identificador_cliente,
                "cuentas": [
                    {
                        "id":                   ct.id,
                        "identificador_cuenta": ct.identificador_cuenta,
                        "alias":                ct.alias or "",
                        "cbu":                  ct.cbu or "",
                    }
                    for ct in cl.cuentas
                ],
            }
            for cl in clientes
        ]
    return templates.TemplateResponse("dashboard/cobros_masivo.html", {
        "request":  request,
        "clientes": clientes_data,
    })


@router.get("/api/cobros/fecha_minima_debito")
def api_fecha_minima_debito(request: Request):
    """Primera fecha de débito válida (72 hs hábiles desde hoy, saltando
    fines de semana y feriados). El frontend la usa para completar la
    fecha de débito automáticamente en vez de dejarla vacía."""
    err = _api_require_auth(request)
    if err:
        return err
    fecha = _fecha_minima_debito()
    return {"fecha_minima": fecha.isoformat()}


@router.post("/api/cobros/masivo")
async def api_cobros_masivo(request: Request):
    """Genera cobros en lote (SSE). Body: {descripcion, tipo, fecha_cobro, cobros:[{cliente_id,cuenta_id,importe}]}"""
    err = _api_require_role(request, "admin")
    if err:
        return err

    data         = await request.json()
    descripcion  = data.get("descripcion", "fundcolab")
    tipo         = data.get("tipo", "inmediato")
    fecha_cobro  = data.get("fecha_cobro")
    fecha_debito = data.get("fecha_debito")   # fecha de intento de débito para tipo inmediato
    items        = data.get("cobros", [])

    if not items:
        return JSONResponse({"error": "No hay cobros para procesar"}, status_code=422)

    total_items = len(items)
    print(f"[cobros_masivo] Iniciando lote de {total_items} cobros", flush=True)

    def _sse(obj: dict) -> str:
        return f"data: {json.dumps(obj)}\n\n"

    def generate():
        exitosos = 0
        fallidos = 0
        ep = _epagos()

        for idx, item in enumerate(items, 1):
            cliente_id = item.get("cliente_id")
            cuenta_id  = item.get("cuenta_id")
            importe    = item.get("importe")
            result_row = {
                "cliente_id": cliente_id, "cliente_nombre": "—",
                "estado": "error", "numero_operacion": None,
                "importe": importe, "error": None,
            }

            if not all([cliente_id, cuenta_id, importe]):
                result_row["error"] = "Faltan datos"
                fallidos += 1
                yield _sse({"type": "progress", "idx": idx, "total": total_items,
                            "exitosos": exitosos, "fallidos": fallidos, "result": result_row})
                continue

            # Cargar cliente/cuenta y registrar CBU si hace falta (sesión corta)
            id_cliente = id_cuenta = nombre = apellido = email = dni = cuit = cbu = None
            try:
                with get_session() as db:
                    cliente = db.get(Cliente, int(cliente_id))
                    cuenta  = db.get(Cuenta,  int(cuenta_id))
                    if not cliente or not cuenta:
                        result_row["error"] = "Cliente o cuenta no encontrados"
                        fallidos += 1
                        yield _sse({"type": "progress", "idx": idx, "total": total_items,
                                    "exitosos": exitosos, "fallidos": fallidos, "result": result_row})
                        continue

                    id_cliente = cliente.identificador_cliente
                    nombre     = cliente.nombre
                    apellido   = cliente.apellido
                    email      = cliente.email
                    dni        = cliente.dni
                    cuit       = cliente.cuit
                    id_cuenta  = cuenta.identificador_cuenta or ""
                    cbu        = cuenta.cbu

                    _id = id_cuenta
                    _necesita_registro = cbu and (
                        _id == cbu
                        or _id.startswith("CBU-")
                        or (len(_id) == 22 and _id.isdigit())
                    )
                    if _necesita_registro:
                        try:
                            res_reg = ep.registrar_cuenta_cliente(
                                identificador_cliente=id_cliente, cbu=cbu, cuit=cuit)
                            nuevo_id = res_reg.get("identificador_cuenta")
                            if nuevo_id:
                                cuenta.identificador_cuenta = nuevo_id
                                id_cuenta = nuevo_id
                        except Exception:
                            pass
                    db.commit()
            except Exception as exc_db:
                result_row["error"] = f"Error DB: {exc_db}"
                fallidos += 1
                yield _sse({"type": "progress", "idx": idx, "total": total_items,
                            "exitosos": exitosos, "fallidos": fallidos, "result": result_row})
                continue

            result_row["cliente_nombre"] = f"{apellido}, {nombre}"
            numero_op = f"OP-{uuid.uuid4().hex[:12].upper()}"
            result_row["numero_operacion"] = numero_op

            # Verificar si ya existe un cobro no-error para esta cuenta hoy (evitar duplicados)
            try:
                with get_session() as db:
                    ya_existe = db.query(Cobro).filter(
                        Cobro.cuenta_id == int(cuenta_id),
                        func.date(Cobro.creado_en) == date.today(),
                        Cobro.estado != "error",
                    ).first()
                if ya_existe:
                    result_row["estado"] = "omitido"
                    result_row["error"] = f"Ya procesado hoy (cobro #{ya_existe.id})"
                    exitosos += 1
                    yield _sse({"type": "progress", "idx": idx, "total": total_items,
                                "exitosos": exitosos, "fallidos": fallidos, "result": result_row})
                    continue
            except Exception:
                pass  # si falla el check, intentar igual

            # Crear cobro en DB estado "enviado" (sesión corta)
            cobro_id = None
            try:
                with get_session() as db:
                    cobro = Cobro(
                        cliente_id=int(cliente_id), cuenta_id=int(cuenta_id),
                        numero_operacion=numero_op, importe=float(importe),
                        descripcion=descripcion, tipo=tipo,
                        fecha_cobro=date.fromisoformat(fecha_cobro) if fecha_cobro else None,
                        estado="enviado",
                    )
                    db.add(cobro)
                    db.commit()
                    cobro_id = cobro.id
            except Exception as exc_db:
                result_row["error"] = f"Error DB cobro: {exc_db}"
                fallidos += 1
                yield _sse({"type": "progress", "idx": idx, "total": total_items,
                            "exitosos": exitosos, "fallidos": fallidos, "result": result_row})
                continue

            # Llamar ePagos fuera de sesión DB
            id_transaccion = ""
            estado_cobro   = "error"
            error_msg      = None
            try:
                if tipo == "programado" and fecha_cobro:
                    res_sus = ep.solicitud_pago_recurrente_suscripcion(
                        identificador_cliente=id_cliente, identificador_cuenta=id_cuenta,
                        importe=float(importe), numero_operacion=numero_op,
                        fecha_cobro=date.fromisoformat(fecha_cobro),
                        nombre_pagador=nombre, apellido_pagador=apellido,
                        email_pagador=email, dni_pagador=dni,
                        cuit_pagador=cuit, descripcion=descripcion)
                    id_transaccion = str(res_sus.get("id_transaccion") or "")
                    estado_cobro = "programado"
                else:
                    res = ep.solicitud_pago_recurrente(
                        identificador_cliente=id_cliente, identificador_cuenta=id_cuenta,
                        importe=float(importe), numero_operacion=numero_op,
                        nombre_pagador=nombre, apellido_pagador=apellido,
                        email_pagador=email, dni_pagador=dni,
                        cuit_pagador=cuit, descripcion=descripcion,
                        fecha_debito=date.fromisoformat(fecha_debito) if fecha_debito else None)
                    id_transaccion = str(res.get("id_transaccion", ""))
                    estado_cobro = "pendiente"
                exitosos += 1
                result_row["estado"] = estado_cobro
                print(f"[cobros_masivo] {idx}/{total_items} OK {apellido} ({id_cliente}) ${importe} → {numero_op}", flush=True)
            except (EpagosError, Exception) as e:
                estado_cobro = "error"
                error_msg    = str(e)
                result_row["estado"] = "error"
                result_row["error"]  = error_msg
                fallidos += 1
                print(f"[cobros_masivo] {idx}/{total_items} FALLO {apellido} ({id_cliente}): {e}", flush=True)

            # Guardar estado final del cobro (sesión corta)
            if cobro_id:
                try:
                    with get_session() as db:
                        c = db.get(Cobro, cobro_id)
                        if c:
                            c.estado = estado_cobro
                            c.id_transaccion = id_transaccion
                            if error_msg:
                                c.error = error_msg
                            db.commit()
                except Exception as exc_db:
                    print(f"[cobros_masivo] {idx} error guardando estado: {exc_db}", flush=True)

            yield _sse({"type": "progress", "idx": idx, "total": total_items,
                        "exitosos": exitosos, "fallidos": fallidos, "result": result_row})

        print(f"[cobros_masivo] FIN — total={total_items} exitosos={exitosos} fallidos={fallidos}", flush=True)
        yield _sse({"type": "done", "total": total_items, "exitosos": exitosos, "fallidos": fallidos})

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _procesar_lote_cobros_job(job_id: str, descripcion: str, tipo: str,
                               fecha_cobro: Optional[str], fecha_debito: Optional[str],
                               items: list) -> None:
    """Procesa un lote de cobros en un hilo de background. El progreso se
    guarda en _COBROS_JOBS[job_id] para que el frontend lo consulte por
    polling — el proceso no depende de que el navegador mantenga una
    conexión abierta durante horas."""
    total_items = len(items)
    exitosos = 0
    fallidos = 0
    resultados_error: list = []
    ep = _epagos()

    def _actualizar(idx):
        with _COBROS_JOBS_LOCK:
            job = _COBROS_JOBS.get(job_id)
            if job is None:
                return
            job["idx"] = idx
            job["exitosos"] = exitosos
            job["fallidos"] = fallidos
            job["resultados"] = resultados_error[-200:]

    # Cuentas que ya tienen un cobro no-fallido creado hoy. Se consulta UNA
    # sola vez y se guarda en memoria: hacer esta consulta por cada cliente
    # obliga a SQLite a recorrer la tabla entera de cobros en cada vuelta, y
    # con decenas de miles de filas el lote se vuelve cada vez más lento.
    hoy = date.today()
    cuentas_cobradas_hoy: set = set()
    try:
        with get_session() as db:
            filas = (
                db.query(Cobro.cuenta_id)
                .filter(
                    Cobro.creado_en >= datetime.combine(hoy, datetime.min.time()),
                    Cobro.estado != "error",
                )
                .all()
            )
            cuentas_cobradas_hoy = {f.cuenta_id for f in filas if f.cuenta_id is not None}
        print(f"[cobros_masivo {job_id[:8]}] {len(cuentas_cobradas_hoy)} cuentas ya cobradas hoy (se omitirán)", flush=True)
    except Exception as exc:
        print(f"[cobros_masivo {job_id[:8]}] no se pudieron precargar los cobros de hoy: {exc}", flush=True)

    for idx, item in enumerate(items, 1):
        cliente_id = item.get("cliente_id")
        cuenta_id  = item.get("cuenta_id")
        importe    = item.get("importe")
        result_row = {
            "cliente_id": cliente_id, "cliente_nombre": "—",
            "estado": "error", "numero_operacion": None,
            "importe": importe, "error": None,
        }

        if not all([cliente_id, cuenta_id, importe]):
            result_row["error"] = "Faltan datos"
            fallidos += 1
            resultados_error.append(result_row)
            _actualizar(idx)
            continue

        id_cliente = id_cuenta = nombre = apellido = email = dni = cuit = cbu = None
        try:
            with get_session() as db:
                cliente = db.get(Cliente, int(cliente_id))
                cuenta  = db.get(Cuenta,  int(cuenta_id))
                if not cliente or not cuenta:
                    result_row["error"] = "Cliente o cuenta no encontrados"
                    fallidos += 1
                    resultados_error.append(result_row)
                    _actualizar(idx)
                    continue

                id_cliente = cliente.identificador_cliente
                nombre     = cliente.nombre
                apellido   = cliente.apellido
                email      = cliente.email
                dni        = cliente.dni
                cuit       = cliente.cuit
                id_cuenta  = cuenta.identificador_cuenta or ""
                cbu        = cuenta.cbu

                _id = id_cuenta
                _necesita_registro = cbu and (
                    _id == cbu
                    or _id.startswith("CBU-")
                    or (len(_id) == 22 and _id.isdigit())
                )
                if _necesita_registro:
                    try:
                        res_reg = ep.registrar_cuenta_cliente(
                            identificador_cliente=id_cliente, cbu=cbu, cuit=cuit)
                        nuevo_id = res_reg.get("identificador_cuenta")
                        if nuevo_id:
                            cuenta.identificador_cuenta = nuevo_id
                            id_cuenta = nuevo_id
                    except Exception:
                        pass
                db.commit()
        except Exception as exc_db:
            result_row["error"] = f"Error DB: {exc_db}"
            fallidos += 1
            resultados_error.append(result_row)
            _actualizar(idx)
            continue

        result_row["cliente_nombre"] = f"{apellido}, {nombre}"
        numero_op = f"OP-{uuid.uuid4().hex[:12].upper()}"
        result_row["numero_operacion"] = numero_op

        # Evitar duplicados: si esta cuenta ya tiene un cobro no-fallido de
        # hoy, se omite. Así relanzar un lote que se cortó a la mitad no le
        # cobra dos veces a nadie.
        if int(cuenta_id) in cuentas_cobradas_hoy:
            result_row["estado"] = "omitido"
            result_row["error"] = "Ya procesado hoy"
            exitosos += 1
            _actualizar(idx)
            continue

        cobro_id = None
        try:
            with get_session() as db:
                cobro = Cobro(
                    cliente_id=int(cliente_id), cuenta_id=int(cuenta_id),
                    numero_operacion=numero_op, importe=float(importe),
                    descripcion=descripcion, tipo=tipo,
                    fecha_cobro=date.fromisoformat(fecha_cobro) if fecha_cobro else None,
                    estado="enviado",
                )
                db.add(cobro)
                db.commit()
                cobro_id = cobro.id
        except Exception as exc_db:
            result_row["error"] = f"Error DB cobro: {exc_db}"
            fallidos += 1
            resultados_error.append(result_row)
            _actualizar(idx)
            continue

        id_transaccion = ""
        estado_cobro   = "error"
        error_msg      = None
        try:
            if tipo == "programado" and fecha_cobro:
                res_sus = ep.solicitud_pago_recurrente_suscripcion(
                    identificador_cliente=id_cliente, identificador_cuenta=id_cuenta,
                    importe=float(importe), numero_operacion=numero_op,
                    fecha_cobro=date.fromisoformat(fecha_cobro),
                    nombre_pagador=nombre, apellido_pagador=apellido,
                    email_pagador=email, dni_pagador=dni,
                    cuit_pagador=cuit, descripcion=descripcion)
                id_transaccion = str(res_sus.get("id_transaccion") or "")
                estado_cobro = "programado"
            else:
                res = ep.solicitud_pago_recurrente(
                    identificador_cliente=id_cliente, identificador_cuenta=id_cuenta,
                    importe=float(importe), numero_operacion=numero_op,
                    nombre_pagador=nombre, apellido_pagador=apellido,
                    email_pagador=email, dni_pagador=dni,
                    cuit_pagador=cuit, descripcion=descripcion,
                    fecha_debito=date.fromisoformat(fecha_debito) if fecha_debito else None)
                id_transaccion = str(res.get("id_transaccion", ""))
                estado_cobro = "pendiente"
            exitosos += 1
            result_row["estado"] = estado_cobro
            cuentas_cobradas_hoy.add(int(cuenta_id))
            print(f"[cobros_masivo {job_id[:8]}] {idx}/{total_items} OK {apellido} ({id_cliente}) ${importe} → {numero_op}", flush=True)
        except (EpagosError, Exception) as e:
            estado_cobro = "error"
            error_msg    = str(e)
            result_row["estado"] = "error"
            result_row["error"]  = error_msg
            fallidos += 1
            resultados_error.append(result_row)
            print(f"[cobros_masivo {job_id[:8]}] {idx}/{total_items} FALLO {apellido} ({id_cliente}): {e}", flush=True)

        if cobro_id:
            try:
                with get_session() as db:
                    c = db.get(Cobro, cobro_id)
                    if c:
                        c.estado = estado_cobro
                        c.id_transaccion = id_transaccion
                        if error_msg:
                            c.error = error_msg
                        db.commit()
            except Exception as exc_db:
                print(f"[cobros_masivo {job_id[:8]}] {idx} error guardando estado: {exc_db}", flush=True)

        _actualizar(idx)

    print(f"[cobros_masivo {job_id[:8]}] FIN — total={total_items} exitosos={exitosos} fallidos={fallidos}", flush=True)
    with _COBROS_JOBS_LOCK:
        job = _COBROS_JOBS.get(job_id)
        if job is not None:
            job["idx"] = total_items
            job["exitosos"] = exitosos
            job["fallidos"] = fallidos
            job["resultados"] = resultados_error[-200:]
            job["done"] = True


@router.post("/api/cobros/masivo_iniciar")
async def api_cobros_masivo_iniciar(request: Request):
    """Inicia un lote de cobros en un hilo de background y devuelve un job_id
    para consultar el progreso con /api/cobros/masivo_estado. A diferencia del
    endpoint SSE anterior, el proceso sigue corriendo en el servidor aunque el
    navegador cierre la pestaña o se corte la conexión (proxy, red, etc.)."""
    err = _api_require_role(request, "admin")
    if err:
        return err

    data         = await request.json()
    descripcion  = data.get("descripcion", "fundcolab")
    tipo         = data.get("tipo", "inmediato")
    fecha_cobro  = data.get("fecha_cobro")
    fecha_debito = data.get("fecha_debito")
    items        = data.get("cobros", [])

    if not items:
        return JSONResponse({"error": "No hay cobros para procesar"}, status_code=422)

    total_items = len(items)
    job_id = uuid.uuid4().hex

    with _COBROS_JOBS_LOCK:
        _COBROS_JOBS[job_id] = {
            "idx": 0, "total": total_items,
            "exitosos": 0, "fallidos": 0,
            "resultados": [], "done": False,
        }
        if len(_COBROS_JOBS) > _COBROS_JOBS_MAX:
            antiguos = [jid for jid, j in _COBROS_JOBS.items() if j["done"]]
            for jid in antiguos[: len(_COBROS_JOBS) - _COBROS_JOBS_MAX]:
                _COBROS_JOBS.pop(jid, None)

    print(f"[cobros_masivo {job_id[:8]}] Iniciando lote de {total_items} cobros (background)", flush=True)

    hilo = threading.Thread(
        target=_procesar_lote_cobros_job,
        args=(job_id, descripcion, tipo, fecha_cobro, fecha_debito, items),
        daemon=True,
    )
    hilo.start()

    return {"job_id": job_id, "total": total_items}


@router.get("/api/cobros/masivo_estado")
def api_cobros_masivo_estado(request: Request, job_id: str):
    """Progreso de un lote de cobros iniciado con /api/cobros/masivo_iniciar."""
    err = _api_require_auth(request)
    if err:
        return err
    with _COBROS_JOBS_LOCK:
        job = _COBROS_JOBS.get(job_id)
        if job is None:
            return JSONResponse(
                {"error": "Job no encontrado (¿se reinició el servidor mientras corría?)"},
                status_code=404,
            )
        return dict(job)


@router.get("/api/cobros/pendientes_reintento")
def api_cobros_pendientes_reintento(request: Request):
    """Cuenta cuántos cobros están en estado error y se pueden reintentar."""
    err = _api_require_auth(request)
    if err:
        return err
    with get_session() as db:
        total = db.query(func.count(Cobro.id)).filter(Cobro.estado == "error").scalar() or 0
        return {"pendientes": total}


@router.post("/api/cobros/sincronizar_estados")
def api_sincronizar_estados(request: Request):
    """Consulta ePagos por pagos acreditados y actualiza el estado en la BD."""
    err = _api_require_auth(request)
    if err:
        return err

    # Rango: desde el cobro más antiguo pendiente hasta hoy
    with get_session() as db:
        cobros_pend = (
            db.query(Cobro.id, Cobro.id_transaccion, Cobro.numero_operacion, Cobro.creado_en)
            .filter(Cobro.estado == "pendiente")
            .all()
        )
        if not cobros_pend:
            return {"actualizados": 0, "mensaje": "No hay cobros pendientes para sincronizar"}

        fecha_min = min(c.creado_en.date() for c in cobros_pend)
        # Índices por id_transaccion y numero_operacion
        por_trans = {str(c.id_transaccion): c.id for c in cobros_pend if c.id_transaccion}
        por_op    = {c.numero_operacion:    c.id for c in cobros_pend if c.numero_operacion}

    # ePagos rechaza rangos de fecha muy anchos ("El rango de fechas supera
    # el límite permitido"), y ese rechazo no siempre se detecta como error
    # (el mensaje no contiene la palabra "error"), por lo que la consulta
    # devolvía 0 resultados en silencio. Se consulta en ventanas de 30 días
    # para no superar ese límite.
    TAMANO_VENTANA_DIAS = 30
    ep = _epagos()
    pagos_epagos: list[dict] = []
    try:
        ventana_desde = fecha_min
        hoy = date.today()
        while ventana_desde <= hoy:
            ventana_hasta = min(ventana_desde + timedelta(days=TAMANO_VENTANA_DIAS - 1), hoy)
            pagina = 1
            while True:
                lote = ep.obtener_pagos(ventana_desde, ventana_hasta, estado="A", pagina=pagina)
                if not lote:
                    break
                pagos_epagos.extend(lote)
                if len(lote) < 100:
                    break
                pagina += 1
            ventana_desde = ventana_hasta + timedelta(days=1)
    except EpagosError as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    except Exception as exc:
        return JSONResponse({"error": f"Error al consultar ePagos: {exc}"}, status_code=500)

    # Loguear estructura del primer registro para depuración
    if pagos_epagos:
        print(f"[sync_estados] Campos de ePagos: {list(pagos_epagos[0].keys())}", flush=True)

    actualizados = 0
    for pago in pagos_epagos:
        # ePagos puede devolver distintos nombres de campo según la versión
        id_trans = str(
            pago.get("id_transaccion") or pago.get("IdTransaccion") or
            pago.get("id_trans") or ""
        ).strip()
        num_op = str(
            pago.get("numero_operacion") or pago.get("NumeroOperacion") or
            pago.get("numero_op") or ""
        ).strip()

        cobro_id = por_trans.get(id_trans) or por_op.get(num_op)
        if not cobro_id:
            continue

        try:
            with get_session() as db:
                c = db.get(Cobro, cobro_id)
                if c and c.estado == "pendiente":
                    c.estado = "acreditado"
                    db.commit()
                    actualizados += 1
        except Exception as exc_db:
            print(f"[sync_estados] error guardando {cobro_id}: {exc_db}", flush=True)

    print(f"[sync_estados] FIN — epagos={len(pagos_epagos)} actualizados={actualizados}", flush=True)
    return {
        "actualizados":  actualizados,
        "total_epagos":  len(pagos_epagos),
        "cobros_pend":   len(cobros_pend),
    }


@router.post("/api/cobros/verificar_debito")
def api_verificar_debito(request: Request):
    """Consulta a ePagos si el banco aceptó o rechazó el intento de débito
    de los cobros pendientes (sin esperar la acreditación completa)."""
    err = _api_require_auth(request)
    if err:
        return err

    with get_session() as db:
        cobros_pend = (
            db.query(Cobro.id, Cobro.id_transaccion, Cobro.numero_operacion)
            .join(Cliente)
            .filter(Cobro.estado == "pendiente", Cobro.id_transaccion.isnot(None))
            .add_columns(Cliente.nombre, Cliente.apellido)
            .all()
        )
        por_id_trans = {
            str(c.id_transaccion): {
                "cobro_id": c.id,
                "numero_operacion": c.numero_operacion,
                "cliente": f"{c.nombre} {c.apellido}",
            }
            for c in cobros_pend if str(c.id_transaccion).isdigit()
        }

    if not por_id_trans:
        return {"resultados": [], "mensaje": "No hay cobros pendientes con id_transaccion numérico para consultar"}

    ep = _epagos()
    try:
        resultados_epagos = ep.obtener_resultados_debito([int(i) for i in por_id_trans])
    except EpagosError as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    except Exception as exc:
        return JSONResponse({"error": f"Error al consultar ePagos: {exc}"}, status_code=500)

    # Diagnóstico: ver qué devuelve ePagos en crudo (campos y primera fila)
    print(f"[verificar_debito] ePagos devolvió {len(resultados_epagos)} filas", flush=True)
    if resultados_epagos:
        print(f"[verificar_debito] Campos: {list(resultados_epagos[0].keys())}", flush=True)
        print(f"[verificar_debito] Primera fila: {resultados_epagos[0]}", flush=True)

    resultados = []
    for r in resultados_epagos:
        # ePagos puede nombrar el campo de la operación de varias formas
        op = str(
            r.get("operacion") or r.get("id_transaccion") or
            r.get("id_trans") or r.get("numero_operacion") or ""
        ).strip()
        info = por_id_trans.get(op)
        if not info:
            continue
        resultados.append({
            "cliente":          info["cliente"],
            "numero_operacion": info["numero_operacion"],
            "codigo":           r.get("codigo"),
            "resultado":        r.get("resultado"),
        })

    print(f"[verificar_debito] FIN — epagos={len(resultados_epagos)} mapeados={len(resultados)}", flush=True)
    return {"resultados": resultados, "consultados": len(por_id_trans)}


@router.post("/api/cobros/conciliar_rendiciones")
def api_conciliar_rendiciones(request: Request, dias: int = 30):
    """Cruza el historial de cobros con las rendiciones de ePagos: toda
    operación que aparece en una rendición fue efectivamente cobrada, así que
    se marca el cobro como 'acreditado' y se completa la fecha de cobro con la
    fecha de depósito de la rendición."""
    err = _api_require_auth(request)
    if err:
        return err

    fecha_hasta = date.today()
    fecha_desde = fecha_hasta - timedelta(days=max(1, min(dias, 365)))

    ep = _epagos()
    try:
        crudo = ep.obtener_rendiciones(fecha_desde, fecha_hasta)
    except EpagosError as e:
        return JSONResponse({"error": str(e)}, status_code=500)
    except Exception as exc:
        return JSONResponse({"error": f"Error al consultar ePagos: {exc}"}, status_code=500)

    # Diagnóstico: ver la forma del primer registro y su detalle
    if crudo:
        r0 = crudo[0]
        print(f"[conciliar] keys rendicion[0]: {list(r0.keys())}", flush=True)
        det0 = r0.get("Detalles")
        print(f"[conciliar] Detalles type={type(det0).__name__} repr={repr(det0)[:400]}", flush=True)
        print(f"[conciliar] Cantidad campo={r0.get('Cantidad')} Numero={r0.get('Numero')}", flush=True)

    # Índices: por numero_operacion y por codigo_unico_transaccion → fecha de depósito
    por_numop: dict[str, Optional[date]] = {}
    por_cut:   dict[str, Optional[date]] = {}
    # Transacciones que tuvieron contracargo o devolución (por codigo_unico_transaccion)
    cut_revertidos: set[str] = set()
    for r in crudo:
        fdep = _coerce_date(
            r.get("Fecha_deposito") or r.get("Fecha_estimada_deposito") or r.get("Fecha_hasta")
        )
        for d in _iter_detalles(r.get("Detalles")):
            op  = str(d.get("Numero_operacion") or "").strip()
            cut = str(d.get("Codigo_unico_transaccion") or "").strip()
            if op:
                por_numop.setdefault(op, fdep)
            if cut and cut.isdigit():
                por_cut.setdefault(cut, fdep)
        for d in _iter_detalles(r.get("Contracargos")):
            cut = str(d.get("Codigo_unico_transaccion") or "").strip()
            if cut:
                cut_revertidos.add(cut)
        for d in _iter_detalles(r.get("Devoluciones")):
            cut = str(d.get("Codigo_unico_transaccion") or "").strip()
            if cut:
                cut_revertidos.add(cut)

    print(f"[conciliar] rendiciones={len(crudo)} ops_numop={len(por_numop)} "
          f"ops_cut={len(por_cut)} revertidos={len(cut_revertidos)}", flush=True)
    if por_numop:
        print(f"[conciliar] muestra numero_operacion ePagos: {list(por_numop)[:3]}", flush=True)

    if not por_numop and not por_cut and not cut_revertidos:
        return {
            "actualizados": 0,
            "cobradas_epagos": 0,
            "contracargos": 0,
            "rendiciones": len(crudo),
            "mensaje": "Las rendiciones del período no traen operaciones para conciliar",
        }

    actualizados = 0
    revertidos = 0
    with get_session() as db:
        cobros = db.query(Cobro).all()
        for c in cobros:
            # Un contracargo/devolución pisa cualquier otro estado: esa plata
            # se cobró y después se revirtió, así que el cobro NO quedó firme.
            if c.id_transaccion and str(c.id_transaccion) in cut_revertidos:
                if c.estado != "devuelto":
                    c.estado = "devuelto"
                    revertidos += 1
                continue
            if c.estado == "acreditado":
                continue
            fdep = None
            matched = False
            if c.numero_operacion and c.numero_operacion in por_numop:
                matched = True
                fdep = por_numop[c.numero_operacion]
            elif c.id_transaccion and str(c.id_transaccion) in por_cut:
                matched = True
                fdep = por_cut[str(c.id_transaccion)]
            if matched:
                c.estado = "acreditado"
                if not c.fecha_cobro and fdep:
                    c.fecha_cobro = fdep
                actualizados += 1
        db.commit()

    print(f"[conciliar] FIN actualizados={actualizados} revertidos={revertidos}", flush=True)
    return {
        "actualizados":    actualizados,
        "contracargos":    revertidos,
        "cobradas_epagos": len(por_numop) + len(por_cut),
        "rendiciones":     len(crudo),
    }


@router.post("/api/cobros/reintentar_fallidos")
def api_reintentar_cobros_fallidos(request: Request):
    """Reintenta todos los cobros que quedaron en estado 'error'."""
    err = _api_require_role(request, "admin")
    if err:
        return err

    with get_session() as db:
        cobros_err = db.query(Cobro).filter(Cobro.estado == "error").all()
        ids = [(c.id, c.cliente_id, c.cuenta_id, c.importe, c.descripcion, c.tipo,
                c.fecha_cobro, c.numero_operacion) for c in cobros_err]

    total = len(ids)
    print(f"[reintentar_cobros] Iniciando reintento de {total} cobros fallidos", flush=True)

    ep = _epagos()
    exitosos = fallidos = 0

    for idx, (cobro_id, cliente_id, cuenta_id, importe, descripcion, tipo,
              fecha_cobro_db, numero_op) in enumerate(ids, 1):
        # Cargar datos cliente/cuenta (sesión corta)
        with get_session() as db:
            cliente = db.get(Cliente, cliente_id)
            cuenta  = db.get(Cuenta, cuenta_id) if cuenta_id else None
            if not cliente or not cuenta:
                fallidos += 1
                continue
            datos_cliente = {
                "identificador_cliente": cliente.identificador_cliente,
                "identificador_cuenta":  cuenta.identificador_cuenta,
                "nombre":   cliente.nombre,
                "apellido": cliente.apellido,
                "email":    cliente.email,
                "dni":      cliente.dni,
                "cuit":     cliente.cuit,
            }

        # Llamar ePagos FUERA de sesión DB
        nuevo_estado = "error"
        nuevo_error  = None
        id_trans     = None
        try:
            if tipo == "programado" and fecha_cobro_db:
                res = ep.solicitud_pago_recurrente_suscripcion(
                    identificador_cliente=datos_cliente["identificador_cliente"],
                    identificador_cuenta=datos_cliente["identificador_cuenta"],
                    importe=float(importe), numero_operacion=numero_op,
                    fecha_cobro=fecha_cobro_db,
                    nombre_pagador=datos_cliente["nombre"],
                    apellido_pagador=datos_cliente["apellido"],
                    email_pagador=datos_cliente["email"],
                    dni_pagador=datos_cliente["dni"],
                    cuit_pagador=datos_cliente["cuit"],
                    descripcion=descripcion or "fundcolab",
                )
                nuevo_estado = "programado"
            else:
                res = ep.solicitud_pago_recurrente(
                    identificador_cliente=datos_cliente["identificador_cliente"],
                    identificador_cuenta=datos_cliente["identificador_cuenta"],
                    importe=float(importe), numero_operacion=numero_op,
                    nombre_pagador=datos_cliente["nombre"],
                    apellido_pagador=datos_cliente["apellido"],
                    email_pagador=datos_cliente["email"],
                    dni_pagador=datos_cliente["dni"],
                    cuit_pagador=datos_cliente["cuit"],
                    descripcion=descripcion or "fundcolab",
                )
                nuevo_estado = "pendiente"
            id_trans = str(res.get("id_transaccion") or "")
            exitosos += 1
            print(f"[reintentar_cobros] {idx}/{total} OK {datos_cliente['apellido']} → {numero_op}", flush=True)
        except (EpagosError, Exception) as exc:
            nuevo_error = str(exc)
            fallidos += 1
            print(f"[reintentar_cobros] {idx}/{total} FALLO {datos_cliente['apellido']}: {exc}", flush=True)

        # Guardar resultado (sesión corta)
        try:
            with get_session() as db:
                c = db.get(Cobro, cobro_id)
                if c:
                    c.estado = nuevo_estado
                    if id_trans:
                        c.id_transaccion = id_trans
                    if nuevo_error:
                        c.error = nuevo_error
                    else:
                        c.error = None
                    db.commit()
        except Exception as exc_db:
            print(f"[reintentar_cobros] {idx}/{total} error guardando DB: {exc_db}", flush=True)

    print(f"[reintentar_cobros] FIN — total={total} exitosos={exitosos} fallidos={fallidos}", flush=True)
    return {"total": total, "exitosos": exitosos, "fallidos": fallidos}


# ---------------------------------------------------------------------------
# Usuarios (solo admin)
# ---------------------------------------------------------------------------

@router.get("/dashboard/usuarios", response_class=HTMLResponse)
def usuarios_page(request: Request):
    usuario = _get_usuario(request)
    if not usuario:
        return _redirect_login()
    if usuario.rol != "admin":
        return RedirectResponse("/dashboard", status_code=302)
    with get_session() as db:
        usuarios = db.query(Usuario).order_by(Usuario.creado_en).all()
        return templates.TemplateResponse("dashboard/usuarios.html", {
            "request": request,
            "usuarios": [{"id": u.id, "username": u.username, "rol": u.rol,
                           "activo": u.activo, "creado_en": u.creado_en.strftime("%d/%m/%Y")}
                          for u in usuarios],
            "usuario_actual": usuario.username,
        })


@router.post("/api/usuarios")
async def api_crear_usuario(request: Request):
    usuario = _get_usuario(request)
    if not usuario or usuario.rol != "admin":
        return JSONResponse({"error": "No autorizado"}, status_code=403)
    body = await request.json()
    username = (body.get("username") or "").strip()
    password = (body.get("password") or "").strip()
    rol      = body.get("rol", "operador")
    if not username or not password:
        return JSONResponse({"error": "Usuario y contraseña son obligatorios"}, status_code=400)
    if len(password) < 6:
        return JSONResponse({"error": "La contraseña debe tener al menos 6 caracteres"}, status_code=400)
    if rol not in ("admin", "operador"):
        rol = "operador"
    with get_session() as db:
        if db.query(Usuario).filter(Usuario.username == username).first():
            return JSONResponse({"error": "El usuario ya existe"}, status_code=409)
        nuevo = Usuario(username=username, password_hash=_hash_password(password), rol=rol, activo=True)
        db.add(nuevo)
        db.commit()
        db.refresh(nuevo)
        return {"ok": True, "id": nuevo.id, "username": nuevo.username, "rol": nuevo.rol,
                "activo": nuevo.activo, "creado_en": nuevo.creado_en.strftime("%d/%m/%Y")}


@router.patch("/api/usuarios/{usuario_id}")
async def api_editar_usuario(request: Request, usuario_id: int):
    usuario = _get_usuario(request)
    if not usuario or usuario.rol != "admin":
        return JSONResponse({"error": "No autorizado"}, status_code=403)
    body = await request.json()
    with get_session() as db:
        u = db.get(Usuario, usuario_id)
        if not u:
            return JSONResponse({"error": "Usuario no encontrado"}, status_code=404)
        if u.username == usuario.username:
            return JSONResponse({"error": "No podés modificar tu propio usuario"}, status_code=400)
        if "activo" in body:
            u.activo = bool(body["activo"])
        if "rol" in body and body["rol"] in ("admin", "operador"):
            u.rol = body["rol"]
        if "password" in body and body["password"]:
            if len(body["password"]) < 6:
                return JSONResponse({"error": "Contraseña muy corta (mín. 6 caracteres)"}, status_code=400)
            u.password_hash = _hash_password(body["password"])
        db.commit()
        return {"ok": True}


@router.delete("/api/usuarios/{usuario_id}")
def api_eliminar_usuario(request: Request, usuario_id: int):
    usuario = _get_usuario(request)
    if not usuario or usuario.rol != "admin":
        return JSONResponse({"error": "No autorizado"}, status_code=403)
    with get_session() as db:
        u = db.get(Usuario, usuario_id)
        if not u:
            return JSONResponse({"error": "Usuario no encontrado"}, status_code=404)
        if u.username == usuario.username:
            return JSONResponse({"error": "No podés eliminar tu propio usuario"}, status_code=400)
        db.delete(u)
        db.commit()
        return {"ok": True}


# ---------------------------------------------------------------------------
# Importación desde Excel / CSV
# ---------------------------------------------------------------------------

@router.get("/dashboard/importar", response_class=HTMLResponse)
def importar_page(request: Request):
    usuario = _get_usuario(request)
    if not usuario:
        return _redirect_login()
    if usuario.rol != "admin":
        return RedirectResponse("/dashboard", status_code=302)
    return templates.TemplateResponse("dashboard/importar.html", {"request": request})


@router.get("/api/importar_clientes/template")
def descargar_template(request: Request):
    """Devuelve un CSV de ejemplo para usar como plantilla de importación."""
    err = _api_require_auth(request)
    if err:
        return err
    contenido = (
        "TITULAR,CUIT/CUIL,CBU,BANCO\n"
        "GARCIA JUAN,20123456789,3220001101000040970011,Banco Nación\n"
        "LOPEZ MARIA,27234567890,0720461088000012345678,Banco Galicia\n"
    )
    return StreamingResponse(
        io.BytesIO(contenido.encode("utf-8-sig")),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=plantilla_clientes.csv"},
    )


def _dni_desde_cuit(cuit_digits: str) -> int:
    """Extrae el DNI de un CUIT/CUIL de persona física (prefijos 20/23/24/27)."""
    if len(cuit_digits) == 11 and cuit_digits[:2] in ("20", "23", "24", "27"):
        return int(cuit_digits[2:10])
    return 0


def _normalizar_cuit(raw: str) -> str:
    """Quita guiones, puntos y espacios y retorna solo los dígitos del CUIT."""
    return "".join(c for c in raw if c.isdigit())


@router.post("/api/importar_clientes")
async def api_importar_clientes(
    request: Request,
    file: UploadFile = File(...),
    registrar_cbu: str = Form("1"),
):
    err = _api_require_role(request, "admin")
    if err:
        return err

    contents = await file.read()
    filename = (file.filename or "").lower()

    try:
        if filename.endswith(".csv"):
            df = pd.read_csv(io.BytesIO(contents), dtype=str, keep_default_na=False)
        else:
            df = pd.read_excel(io.BytesIO(contents), dtype=str, keep_default_na=False)
    except Exception as exc:
        return JSONResponse({"error": f"No se pudo leer el archivo: {exc}"}, status_code=400)

    # Normalizar nombres de columnas
    df.columns = [str(c).strip().lower() for c in df.columns]
    cols = set(df.columns)

    # Aliases para columnas: mapear variantes al nombre canónico
    _alias = {
        "titular":   "nombre",
        "cuit/cuil": "cuit/cuil",  # ya canónico
        "cuit":      "cuit/cuil",
        "cuil":      "cuit/cuil",
        "cvu/cbu":   "cvu/cbu",    # ya canónico
        "cbu":       "cvu/cbu",
        "cvu":       "cvu/cbu",
        "banco":     "banco",
        "nombre":    "nombre",
        "apellido":  "apellido",
        "email":     "email",
        "dni":       "dni",
    }
    rename_map = {col: _alias[col] for col in df.columns if col in _alias and _alias[col] != col}
    if rename_map:
        df = df.rename(columns=rename_map)
    cols = set(df.columns)

    # Detectar formato: nuevo (NOMBRE o TITULAR / CUIT o CUIT/CUIL / CBU o CVU/CBU / BANCO)
    #                   o viejo (nombre / apellido / email / dni / cuit / ...)
    formato_nuevo = "cuit/cuil" in cols or "cvu/cbu" in cols

    if formato_nuevo:
        required_cols = {"nombre", "cuit/cuil", "cvu/cbu"}
    else:
        required_cols = {"nombre", "apellido", "email", "dni", "cuit"}

    missing = required_cols - cols
    if missing:
        encontradas = ", ".join(df.columns.tolist())
        return JSONResponse(
            {"error": f"Columnas faltantes: {', '.join(sorted(missing))}. Encontradas: {encontradas}"},
            status_code=400,
        )

    usar_epagos = registrar_cbu == "1"
    ep = _epagos() if usar_epagos else None

    resultados = []

    for i, row in df.iterrows():
        fila = int(i) + 2  # +1 encabezado +1 base-1

        if formato_nuevo:
            nombre_completo = str(row.get("nombre", "")).strip()
            cuit_raw        = str(row.get("cuit/cuil", "")).strip()
            cbu_raw         = str(row.get("cvu/cbu", "")).strip().replace(" ", "")
            # Manejar representación float de Excel (ej: "1234.0")
            if "." in cbu_raw and not cbu_raw.startswith("0"):
                try:
                    cbu_raw = str(int(float(cbu_raw)))
                except Exception:
                    pass
            cbu   = cbu_raw
            alias = str(row.get("banco", "")).strip()

            if not nombre_completo and not cuit_raw:
                continue

            if not nombre_completo or not cuit_raw:
                resultados.append({
                    "fila": fila, "nombre": nombre_completo,
                    "identificador": "", "estado": "error",
                    "accion_cliente": "", "cbu_estado": "",
                    "error": "NOMBRE y CUIT/CUIL son obligatorios",
                })
                continue

            cuit_digits = _normalizar_cuit(cuit_raw)
            if len(cuit_digits) not in (10, 11):
                resultados.append({
                    "fila": fila, "nombre": nombre_completo,
                    "identificador": "", "estado": "error",
                    "accion_cliente": "", "cbu_estado": "",
                    "error": f"CUIT/CUIL inválido: '{cuit_raw}'",
                })
                continue

            if len(cuit_digits) == 10:
                cuit_digits = cuit_digits.zfill(11)

            cuit       = int(cuit_digits)
            dni        = _dni_desde_cuit(cuit_digits)
            nombre     = ""
            apellido   = nombre_completo
            email      = ""
            id_cliente = f"CLI-{cuit_digits}"

        else:
            nombre     = str(row.get("nombre",   "")).strip()
            apellido   = str(row.get("apellido", "")).strip()
            email      = str(row.get("email",    "")).strip()
            dni_raw    = str(row.get("dni",      "")).strip().rstrip(".0")
            cuit_raw   = str(row.get("cuit",     "")).strip().rstrip(".0")
            id_cliente = str(row.get("identificador_cliente", "")).strip()
            cbu        = str(row.get("cbu",   "")).strip().replace(" ", "").rstrip(".0")
            alias      = str(row.get("alias", "")).strip()

            if not any([nombre, apellido, email, dni_raw, cuit_raw]):
                continue

            if not all([nombre, apellido, email, dni_raw, cuit_raw]):
                resultados.append({
                    "fila": fila, "nombre": f"{apellido}, {nombre}",
                    "identificador": id_cliente, "estado": "error",
                    "accion_cliente": "", "cbu_estado": "",
                    "error": "Campos obligatorios vacíos (nombre, apellido, email, dni, cuit)",
                })
                continue

            try:
                dni  = int(float(dni_raw))
                cuit = int(float(cuit_raw))
            except ValueError:
                resultados.append({
                    "fila": fila, "nombre": f"{apellido}, {nombre}",
                    "identificador": id_cliente, "estado": "error",
                    "accion_cliente": "", "cbu_estado": "",
                    "error": f"DNI '{dni_raw}' o CUIT '{cuit_raw}' no son números válidos",
                })
                continue

            if len(id_cliente) < 6:
                id_cliente = f"CLI-{dni}"

        # ---- Crear o encontrar cliente (sesión corta) ----
        accion_cliente = ""
        cliente_id_db  = None
        id_cliente_ep  = id_cliente
        try:
            with get_session() as db:
                existente = db.query(Cliente).filter(
                    Cliente.identificador_cliente == id_cliente
                ).first()
                if existente:
                    cliente_id_db  = existente.id
                    id_cliente_ep  = existente.identificador_cliente
                    accion_cliente = "ya existía"
                else:
                    por_cuit = db.query(Cliente).filter(Cliente.cuit == cuit).first()
                    if por_cuit:
                        cliente_id_db  = por_cuit.id
                        id_cliente_ep  = por_cuit.identificador_cliente
                        accion_cliente = "ya existía (mismo CUIT)"
                    else:
                        nuevo = Cliente(
                            identificador_cliente=id_cliente,
                            nombre=nombre, apellido=apellido,
                            email=email, dni=dni, cuit=cuit,
                        )
                        db.add(nuevo)
                        db.commit()
                        db.refresh(nuevo)
                        cliente_id_db  = nuevo.id
                        accion_cliente = "creado"
        except Exception as exc_db:
            resultados.append({
                "fila": fila, "nombre": apellido,
                "identificador": id_cliente, "estado": "error",
                "accion_cliente": "", "cbu_estado": "",
                "error": f"Error BD al guardar cliente: {exc_db}",
            })
            continue

        # ---- Registrar CBU (llamada ePagos FUERA de la sesión DB) ----
        cbu_estado = ""
        if cbu and len(cbu) == 22 and cbu.isdigit():
            # Verificar si ya existe (sesión corta de lectura)
            with get_session() as db:
                existe_cbu = db.query(Cuenta).filter(Cuenta.cbu == cbu).first()
                cbu_ya_existe = existe_cbu is not None

            if cbu_ya_existe:
                cbu_estado = "CBU ya registrado"
            else:
                # Llamar ePagos FUERA de cualquier sesión DB
                id_cuenta = f"CBU-{cbu}"
                if ep:
                    try:
                        res_cbu   = ep.registrar_cuenta_cliente(
                            identificador_cliente=id_cliente_ep,
                            cbu=cbu,
                            cuit=cuit,
                        )
                        id_cuenta = res_cbu.get("identificador_cuenta") or id_cuenta
                        cbu_estado = "CBU registrado"
                    except (EpagosError, Exception) as exc_ep:
                        cbu_estado = f"CBU guardado local (ePagos: {exc_ep})"
                else:
                    cbu_estado = "CBU guardado local"

                # Guardar CBU en DB (sesión corta)
                try:
                    with get_session() as db:
                        db.add(Cuenta(
                            cliente_id=cliente_id_db,
                            identificador_cuenta=id_cuenta,
                            alias=alias or f"CBU {cbu[-4:]}",
                            cbu=cbu,
                        ))
                        db.commit()
                except Exception as exc_db2:
                    cbu_estado = f"Error al guardar CBU: {exc_db2}"
        elif cbu and cbu not in ("", "nan", "none"):
            cbu_estado = f"CBU/CVU inválido ({len(cbu)} dígitos)"

        resultados.append({
            "fila": fila,
            "nombre": apellido,
            "identificador": id_cliente,
            "estado": "ok",
            "accion_cliente": accion_cliente,
            "cbu_estado": cbu_estado,
            "error": None,
        })

    total    = len(resultados)
    ok_count = sum(1 for r in resultados if r["estado"] == "ok")
    err_count = total - ok_count

    return {
        "total": total,
        "ok": ok_count,
        "errores": err_count,
        "resultados": resultados,
    }
