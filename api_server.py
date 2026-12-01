"""
Kingstar Discover — REST API Server
====================================
Expone todo el flujo de Kingstar Discover vía HTTP para que cualquier IA
o herramienta externa pueda usarlo sin tocar la GUI.

FLUJO COMPLETO (igual que la app):
  1. POST /api/v1/providers                    → crear proveedor
  2. POST /api/v1/providers/{id}/plan/save     → guardar selectores + semillas (fase PLAN→DISCOVER)
  3. POST /api/v1/providers/{id}/workers/discover/start → lanzar descubrimiento (Chrome real)
  4. GET  /api/v1/providers/{id}/workers/status         → seguir progreso
  5. GET  /api/v1/providers/{id}/urls/count             → cuántas URLs encontradas
  6. PUT  /api/v1/providers/{id}/script                 → guardar script de scraping
  7. POST /api/v1/script/validate                       → validar sintaxis
  8. POST /api/v1/script/run                            → probar función con datos
  9. PUT  /api/v1/providers/{id}/normalize              → guardar reglas de normalización
 10. POST /api/v1/normalize/apply                       → probar normalización sobre muestras
 11. POST /api/v1/providers/{id}/workers/verify/start  → lanzar verificación
 12. GET  /api/v1/providers/{id}/urls?valid_only=true   → resultados finales con datos extraídos
 13. POST /api/v1/providers/{id}/publish               → publicar URLs a Open Profit

Arranque:
    python3 api_server.py [--port 7420] [--host 127.0.0.1]

Swagger UI: http://localhost:7420/docs
Catálogo:   http://localhost:7420/api/v1/info
"""
from __future__ import annotations

import argparse
import ast
import json
import os
import signal
import subprocess
import sys
from typing import Any, Dict, List, Optional

# ── Root en sys.path ──────────────────────────────────────────────────────────
_ROOT = os.path.dirname(os.path.abspath(__file__))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from demo import activar_si_demo

activar_si_demo()

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
import uvicorn

import models.database as db
from models.provider import Phase, Status
from utils.normalize import (
    apply_normalize_rules,
    apply_normalize_rules_batch,
    load_normalize_rules,
)
from utils.scrape_runner import declared_functions, get_script_function

db.init_db()

# ── Procesos de workers en curso: {"discover_3": Popen, "verify_3": Popen} ───
_procs: Dict[str, subprocess.Popen] = {}

app = FastAPI(
    title="Kingstar Discover API",
    description="REST API completa para el flujo Plan→Discover→Script→Verify de Kingstar Discover",
    version="2.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ═══════════════════════════════════════════════════════════════════════════════
# UTILIDADES
# ═══════════════════════════════════════════════════════════════════════════════

def _provider_to_dict(p) -> dict:
    return {
        "id": p.id,
        "name": p.name,
        "url": p.url,
        "domain": p.domain,
        "phase": p.phase.value,
        "phase_label": p.phase_label,
        "status": p.status.value,
        "selectors": p.selectors,
        "pagination": p.pagination,
        "crawl_state": p.crawl_state,
        "scrape_script": p.scrape_script,
        "scrape_script_version": p.scrape_script_version,
        "scrape_script_name": p.scrape_script_name,
        "normalize_rules": p.normalize_rules,
        "normalize_json_name": p.normalize_json_name,
        "has_scrape_script": p.has_scrape_script,
        "has_normalize_rules": p.has_normalize_rules,
        "error_msg": p.error_msg,
        "created_at": p.created_at,
        "updated_at": p.updated_at,
    }


def _url_to_dict(u) -> dict:
    return {
        "id": u.id,
        "provider_id": u.provider_id,
        "url": u.url,
        "description": u.description,
        "is_valid": u.is_valid,
        "error_msg": u.error_msg,
        "selected": u.selected,
        "samples": u.samples,
        "created_at": u.created_at,
    }


def _get_provider_or_404(provider_id: int):
    p = db.get_provider(provider_id)
    if not p:
        raise HTTPException(404, f"Provider {provider_id} no encontrado")
    return p


def _worker_key(mode: str, provider_id: int) -> str:
    return f"{mode}_{provider_id}"


def _proc_running(key: str) -> bool:
    proc = _procs.get(key)
    return proc is not None and proc.poll() is None


# ═══════════════════════════════════════════════════════════════════════════════
# INFO / CATÁLOGO
# ═══════════════════════════════════════════════════════════════════════════════

@app.get("/api/v1/info", tags=["Info"])
def api_info():
    """Catálogo completo de endpoints — primer punto de entrada para cualquier IA."""
    return {
        "name": "Kingstar Discover API",
        "version": "2.0.0",
        "db_path": db.DB_PATH,
        "flow": [
            "1. POST /api/v1/providers  →  crear proveedor",
            "2. POST /api/v1/providers/{id}/plan/save  →  guardar selectores CSS + URLs semilla (fase PLAN→DISCOVER)",
            "3. POST /api/v1/providers/{id}/workers/discover/start  →  lanzar Chrome, descubrir URLs de listados",
            "4. GET  /api/v1/providers/{id}/workers/status  →  seguir progreso (logs, URLs encontradas)",
            "5. GET  /api/v1/providers/{id}/urls/count  →  ver cuántas URLs descubiertas",
            "6. PUT  /api/v1/providers/{id}/script  →  guardar script Python de scraping",
            "7. POST /api/v1/script/validate  →  validar sintaxis del script",
            "8. POST /api/v1/script/run  →  probar función del script con datos de prueba",
            "9. PUT  /api/v1/providers/{id}/normalize  →  guardar reglas de normalización",
            "10. POST /api/v1/normalize/apply  →  probar normalización sobre muestras",
            "11. POST /api/v1/providers/{id}/workers/verify/start  →  verificar URLs + extraer productos",
            "12. GET  /api/v1/providers/{id}/urls?valid_only=true  →  resultados finales con productos extraídos",
        ],
        "endpoints": [
            # ── Proveedores
            {"method": "GET",    "path": "/api/v1/providers",                                  "description": "Listar todos los proveedores"},
            {"method": "POST",   "path": "/api/v1/providers",                                  "description": "Crear proveedor {name, url}"},
            {"method": "GET",    "path": "/api/v1/providers/{id}",                             "description": "Obtener proveedor"},
            {"method": "PATCH",  "path": "/api/v1/providers/{id}",                             "description": "Actualizar campos del proveedor"},
            {"method": "DELETE", "path": "/api/v1/providers/{id}",                             "description": "Eliminar proveedor"},
            # ── Plan
            {"method": "POST",   "path": "/api/v1/providers/{id}/plan/save",                   "description": "FASE PLAN: guardar selectores CSS + URLs semilla, avanza a DISCOVER. Body: {selectors: {...}, seeds: [{url, title?}], pagination?: {...}}"},
            # ── Workers
            {"method": "POST",   "path": "/api/v1/providers/{id}/workers/discover/start",      "description": "FASE DISCOVER: lanzar worker de descubrimiento (Chrome real). Body: {verify_mode?: 'local'|'headless'}"},
            {"method": "POST",   "path": "/api/v1/providers/{id}/workers/discover/stop",       "description": "Parar worker de descubrimiento"},
            {"method": "POST",   "path": "/api/v1/providers/{id}/workers/verify/start",        "description": "FASE VERIFY: lanzar worker de verificación+scraping. Body: {verify_mode?: 'local'|'headless'|'docker'}"},
            {"method": "POST",   "path": "/api/v1/providers/{id}/workers/verify/stop",         "description": "Parar worker de verificación"},
            {"method": "GET",    "path": "/api/v1/providers/{id}/workers/status",              "description": "Estado de workers en curso (running/idle) + últimos logs"},
            # ── URLs descubiertas
            {"method": "GET",    "path": "/api/v1/providers/{id}/urls",                        "description": "Listar URLs descubiertas. Query: valid_only, invalid_only, limit, offset"},
            {"method": "GET",    "path": "/api/v1/providers/{id}/urls/count",                  "description": "Estadísticas de URLs (total/valid/invalid/pending/selected)"},
            {"method": "POST",   "path": "/api/v1/providers/{id}/urls",                        "description": "Añadir URL individual {url, description?}"},
            {"method": "POST",   "path": "/api/v1/providers/{id}/urls/batch",                  "description": "Añadir URLs en bloque [{url, description?}]"},
            {"method": "DELETE", "path": "/api/v1/providers/{id}/urls/{url_id}",               "description": "Eliminar URL"},
            {"method": "POST",   "path": "/api/v1/providers/{id}/urls/dedupe",                 "description": "Eliminar URLs duplicadas"},
            {"method": "POST",   "path": "/api/v1/providers/{id}/urls/reset-validity",         "description": "Resetear validez de todas las URLs"},
            {"method": "PUT",    "path": "/api/v1/providers/{id}/urls/{url_id}/validity",      "description": "Marcar URL como válida/inválida"},
            {"method": "PUT",    "path": "/api/v1/providers/{id}/urls/{url_id}/selected",      "description": "Activar/desactivar selección de URL"},
            # ── Script
            {"method": "GET",    "path": "/api/v1/providers/{id}/script",                      "description": "Obtener script de scraping guardado"},
            {"method": "PUT",    "path": "/api/v1/providers/{id}/script",                      "description": "Guardar script de scraping {code, name?}"},
            {"method": "POST",   "path": "/api/v1/script/validate",                            "description": "Validar sintaxis Python {code}"},
            {"method": "POST",   "path": "/api/v1/script/run",                                 "description": "Ejecutar función del script {code, fn_name, kwargs?}"},
            # ── Normalización
            {"method": "GET",    "path": "/api/v1/providers/{id}/normalize",                   "description": "Obtener reglas de normalización guardadas"},
            {"method": "PUT",    "path": "/api/v1/providers/{id}/normalize",                   "description": "Guardar reglas de normalización {rules: dict, name?}"},
            {"method": "POST",   "path": "/api/v1/normalize/apply",                            "description": "Aplicar reglas a muestra(s). {sample?: dict, samples?: list, rules: dict}"},
            # ── Semillas
            {"method": "GET",    "path": "/api/v1/providers/{id}/seeds",                       "description": "Listar URLs semilla/categorías"},
            {"method": "PUT",    "path": "/api/v1/providers/{id}/seeds",                       "description": "Reemplazar URLs semilla [{url, title?}]"},
            # ── Logs
            {"method": "GET",    "path": "/api/v1/providers/{id}/logs",                        "description": "Obtener logs del worker. Query: level, limit"},
            {"method": "POST",   "path": "/api/v1/providers/{id}/logs/clear",                  "description": "Limpiar logs del proveedor"},
            {"method": "POST",   "path": "/api/v1/logs/add",                                   "description": "Añadir entrada de log {provider_id, level, message, data?}"},
            # ── Publicación
            {"method": "POST",   "path": "/api/v1/providers/{id}/publish",                     "description": "Publicar URLs válidas a Open Profit (uploaded_at IS NULL). Devuelve {uploaded, skipped, errors}"},
        ],
        "selectors_reference": {
            "sel_container": "Selector CSS del elemento raíz de cada producto en la página de listado",
            "sel_name": "Selector CSS del nombre del producto (dentro del contenedor)",
            "sel_price": "Selector CSS del precio",
            "sel_image": "Selector CSS de la imagen",
            "sel_link": "Selector CSS del enlace al detalle",
            "next_page_selector": "Selector CSS del botón 'siguiente página'",
        },
        "normalize_operations": [
            "strip", "collapse_spaces", "strip_emojis", "take_first_price",
            "regex_replace", "regex_extract", "remove_chars", "truncate",
        ],
        "phase_values": [p.value for p in Phase],
        "status_values": [s.value for s in Status],
    }


# ═══════════════════════════════════════════════════════════════════════════════
# PROVEEDORES
# ═══════════════════════════════════════════════════════════════════════════════

class CreateProviderBody(BaseModel):
    name: str
    url: str


class UpdateProviderBody(BaseModel):
    name: Optional[str] = None
    url: Optional[str] = None
    phase: Optional[str] = None
    status: Optional[str] = None
    selectors_json: Optional[str] = None
    pagination_json: Optional[str] = None
    crawl_state_json: Optional[str] = None
    error_msg: Optional[str] = None


@app.get("/api/v1/providers", tags=["Providers"])
def list_providers():
    """Listar todos los proveedores con sus estadísticas."""
    providers = db.list_providers()
    result = []
    for p in providers:
        d = _provider_to_dict(p)
        d["url_counts"] = db.get_url_counts(p.id)
        result.append(d)
    return {"providers": result, "total": len(result)}


@app.post("/api/v1/providers", tags=["Providers"], status_code=201)
def create_provider(body: CreateProviderBody):
    """Crear un nuevo proveedor. Comienza en fase PLAN."""
    p = db.create_provider(body.name.strip(), body.url.strip())
    return _provider_to_dict(p)


@app.get("/api/v1/providers/{provider_id}", tags=["Providers"])
def get_provider(provider_id: int):
    """Obtener un proveedor con estadísticas y semillas."""
    p = _get_provider_or_404(provider_id)
    d = _provider_to_dict(p)
    d["url_counts"] = db.get_url_counts(provider_id)
    d["seeds"] = db.list_seed_urls(provider_id)
    return d


@app.patch("/api/v1/providers/{provider_id}", tags=["Providers"])
def update_provider(provider_id: int, body: UpdateProviderBody):
    """Actualizar campos del proveedor. Solo envía los que quieras cambiar."""
    _get_provider_or_404(provider_id)
    fields: Dict[str, Any] = {}
    if body.name is not None:
        fields["name"] = body.name
    if body.url is not None:
        fields["url"] = body.url
    if body.phase is not None:
        try:
            fields["phase"] = Phase(body.phase)
        except ValueError:
            raise HTTPException(400, f"Phase inválida: {body.phase!r}. Válidas: {[p.value for p in Phase]}")
    if body.status is not None:
        try:
            fields["status"] = Status(body.status)
        except ValueError:
            raise HTTPException(400, f"Status inválido: {body.status!r}. Válidos: {[s.value for s in Status]}")
    for attr in ("selectors_json", "pagination_json", "crawl_state_json", "error_msg"):
        val = getattr(body, attr, None)
        if val is not None:
            fields[attr] = val
    p = db.update_provider(provider_id, **fields)
    return _provider_to_dict(p)


@app.delete("/api/v1/providers/{provider_id}", tags=["Providers"])
def delete_provider(provider_id: int):
    """Eliminar proveedor y todos sus datos."""
    _get_provider_or_404(provider_id)
    db.delete_provider(provider_id)
    return {"deleted": True, "id": provider_id}


# ═══════════════════════════════════════════════════════════════════════════════
# FASE PLAN — guardar selectores + semillas sin abrir navegador
# ═══════════════════════════════════════════════════════════════════════════════

class SavePlanBody(BaseModel):
    selectors: Dict[str, str] = Field(
        ...,
        description=(
            "Selectores CSS del proveedor. Claves estándar: "
            "sel_container, sel_name, sel_price, sel_image, sel_link, next_page_selector"
        ),
        example={
            "sel_container": "li.product",
            "sel_name": "h2.product-title",
            "sel_price": "span.price",
            "next_page_selector": "a.next-page",
        },
    )
    seeds: List[Dict[str, str]] = Field(
        ...,
        description="URLs semilla (categorías) a crawlear. [{url, title?}]",
        example=[{"url": "https://tienda.com/categoria/monitores", "title": "Monitores"}],
    )
    pagination: Optional[Dict[str, Any]] = Field(
        None,
        description=(
            "Patrón de paginación (opcional). Si no se envía, el worker lo detecta solo. "
            "Ejemplo query_param: {type: 'query_param', param: 'page', start: 1} | "
            "Ejemplo path_segment: {type: 'path_segment', start: 2}"
        ),
    )


@app.post("/api/v1/providers/{provider_id}/plan/save", tags=["Plan"])
def save_plan(provider_id: int, body: SavePlanBody):
    """
    FASE PLAN (vía API, sin navegador).

    Guarda los selectores CSS y las URLs semilla directamente en la base de datos
    y avanza el proveedor a la fase DISCOVER. Usa este endpoint cuando ya sabes
    los selectores (p.ej. los analizaste tú mismo o los tienes de antes).

    Selectores comunes:
    - sel_container      → elemento raíz de cada producto en el listado
    - sel_name           → nombre del producto
    - sel_price          → precio
    - sel_image          → imagen
    - sel_link           → enlace al detalle del producto
    - next_page_selector → botón de siguiente página (si hay paginación por click)
    """
    _get_provider_or_404(provider_id)

    if not body.seeds:
        raise HTTPException(400, "Debes proporcionar al menos una URL semilla en 'seeds'")
    if not body.selectors.get("sel_container") and not body.selectors.get("sel_link"):
        raise HTTPException(400, "selectors debe incluir al menos 'sel_container' o 'sel_link'")

    crawl_state = {
        "seed_categories": body.seeds,
        "completed_cat_idx": -1,
        "listing_pages": [],
    }

    fields: Dict[str, Any] = {
        "selectors_json": json.dumps(body.selectors, ensure_ascii=False),
        "crawl_state_json": json.dumps(crawl_state, ensure_ascii=False),
        "phase": Phase.DISCOVER,
        "status": Status.IDLE,
        "error_msg": "",
    }
    if body.pagination:
        fields["pagination_json"] = json.dumps(body.pagination, ensure_ascii=False)

    db.replace_seed_urls(provider_id, body.seeds)
    p = db.update_provider(provider_id, **fields)
    return {
        "ok": True,
        "phase": p.phase.value,
        "seeds_saved": len(body.seeds),
        "selectors": body.selectors,
        "pagination": body.pagination,
        "next_step": f"POST /api/v1/providers/{provider_id}/workers/discover/start",
    }


# ═══════════════════════════════════════════════════════════════════════════════
# WORKERS — Discover y Verify
# ═══════════════════════════════════════════════════════════════════════════════

class StartWorkerBody(BaseModel):
    verify_mode: str = Field(
        "local",
        description="Modo de navegador: 'local' (Chrome real), 'headless' (Chromium sin ventana), 'docker'",
    )


def _start_worker(provider_id: int, mode: str, verify_mode: str = "local"):
    """Lanza api_runner.py como subproceso. Devuelve el Popen."""
    cmd = [
        sys.executable,
        os.path.join(_ROOT, "api_runner.py"),
        "--mode", mode,
        "--provider_id", str(provider_id),
    ]
    if mode == "verify":
        cmd += ["--verify_mode", verify_mode]

    # Heredar el entorno pero forzar PYTHONPATH al root del proyecto
    env = os.environ.copy()
    env["PYTHONPATH"] = _ROOT + os.pathsep + env.get("PYTHONPATH", "")

    proc = subprocess.Popen(
        cmd,
        cwd=_ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return proc


@app.post("/api/v1/providers/{provider_id}/workers/discover/start", tags=["Workers"])
def start_discover(provider_id: int, body: StartWorkerBody = StartWorkerBody()):
    """
    FASE DISCOVER: lanza el worker de descubrimiento.

    El worker abre Chrome real, navega por las URLs semilla con paginación y
    guarda las URLs de listados de productos en la base de datos.

    Requisitos previos:
    - El proveedor debe estar en fase DISCOVER (haber pasado por plan/save).
    - Las URLs semilla deben estar configuradas.

    Sigue el progreso con:
    - GET /api/v1/providers/{id}/workers/status
    - GET /api/v1/providers/{id}/logs
    - GET /api/v1/providers/{id}/urls/count
    """
    p = _get_provider_or_404(provider_id)
    key = _worker_key("discover", provider_id)

    if _proc_running(key):
        raise HTTPException(409, "El worker de descubrimiento ya está en marcha")

    if p.phase not in (Phase.PLAN, Phase.DISCOVER, Phase.SCRIPT):
        raise HTTPException(
            400,
            f"El proveedor está en fase '{p.phase.value}'. Para descubrir debe estar en 'discover'. "
            f"Usa POST /api/v1/providers/{provider_id}/plan/save primero."
        )

    seeds = db.list_seed_urls(provider_id)
    if not seeds:
        raise HTTPException(
            400,
            "No hay URLs semilla configuradas. "
            f"Usa POST /api/v1/providers/{provider_id}/plan/save para añadirlas."
        )

    proc = _start_worker(provider_id, "discover", body.verify_mode)
    _procs[key] = proc
    db.add_worker_log(provider_id, "info", f"Worker discover lanzado (PID={proc.pid})")

    return {
        "started": True,
        "pid": proc.pid,
        "provider_id": provider_id,
        "seeds": len(seeds),
        "follow_up": {
            "status":    f"GET /api/v1/providers/{provider_id}/workers/status",
            "logs":      f"GET /api/v1/providers/{provider_id}/logs",
            "url_count": f"GET /api/v1/providers/{provider_id}/urls/count",
        },
    }


@app.post("/api/v1/providers/{provider_id}/workers/discover/stop", tags=["Workers"])
def stop_discover(provider_id: int):
    """Detener el worker de descubrimiento (envía SIGTERM al proceso)."""
    _get_provider_or_404(provider_id)
    key = _worker_key("discover", provider_id)
    proc = _procs.get(key)
    if proc is None or proc.poll() is not None:
        return {"stopped": False, "reason": "El worker no estaba en marcha"}
    proc.send_signal(signal.SIGTERM)
    return {"stopped": True, "pid": proc.pid}


@app.post("/api/v1/providers/{provider_id}/workers/verify/start", tags=["Workers"])
def start_verify(provider_id: int, body: StartWorkerBody = StartWorkerBody()):
    """
    FASE VERIFY: lanza el worker de verificación y scraping.

    El worker visita cada URL descubierta, ejecuta el script de scraping
    y guarda los productos extraídos en la base de datos.

    Requisitos previos:
    - El proveedor debe tener URLs descubiertas.
    - El proveedor debe tener un script de scraping guardado (PUT /script).

    Modos:
    - 'local'    → Chrome real (anti-detección completa)
    - 'headless' → Chromium sin ventana (más rápido, menos stealth)
    - 'docker'   → Contenedor Docker dedicado

    Sigue el progreso con GET /api/v1/providers/{id}/workers/status
    """
    p = _get_provider_or_404(provider_id)
    key = _worker_key("verify", provider_id)

    if _proc_running(key):
        raise HTTPException(409, "El worker de verificación ya está en marcha")

    counts = db.get_url_counts(provider_id)
    if counts["total"] == 0:
        raise HTTPException(
            400,
            "No hay URLs descubiertas. Ejecuta el worker de descubrimiento primero."
        )

    if not p.has_scrape_script:
        raise HTTPException(
            400,
            f"El proveedor no tiene script de scraping. "
            f"Usa PUT /api/v1/providers/{provider_id}/script para guardarlo."
        )

    proc = _start_worker(provider_id, "verify", body.verify_mode)
    _procs[key] = proc
    db.add_worker_log(provider_id, "info", f"Worker verify lanzado (PID={proc.pid}, mode={body.verify_mode})")

    return {
        "started": True,
        "pid": proc.pid,
        "provider_id": provider_id,
        "urls_to_verify": counts["pending"],
        "verify_mode": body.verify_mode,
        "follow_up": {
            "status":  f"GET /api/v1/providers/{provider_id}/workers/status",
            "logs":    f"GET /api/v1/providers/{provider_id}/logs",
            "results": f"GET /api/v1/providers/{provider_id}/urls?valid_only=true",
        },
    }


@app.post("/api/v1/providers/{provider_id}/workers/verify/stop", tags=["Workers"])
def stop_verify(provider_id: int):
    """Detener el worker de verificación."""
    _get_provider_or_404(provider_id)
    key = _worker_key("verify", provider_id)
    proc = _procs.get(key)
    if proc is None or proc.poll() is not None:
        return {"stopped": False, "reason": "El worker no estaba en marcha"}
    proc.send_signal(signal.SIGTERM)
    return {"stopped": True, "pid": proc.pid}


@app.get("/api/v1/providers/{provider_id}/workers/status", tags=["Workers"])
def worker_status(provider_id: int, log_limit: int = Query(20, ge=1, le=500)):
    """
    Estado actual de los workers para este proveedor.

    Devuelve si están corriendo, últimos logs y estadísticas de URLs.
    Úsalo para hacer polling mientras el worker trabaja.
    """
    p = _get_provider_or_404(provider_id)
    discover_key = _worker_key("discover", provider_id)
    verify_key = _worker_key("verify", provider_id)

    return {
        "provider_id": provider_id,
        "phase": p.phase.value,
        "status": p.status.value,
        "workers": {
            "discover": {
                "running": _proc_running(discover_key),
                "pid": _procs[discover_key].pid if discover_key in _procs else None,
            },
            "verify": {
                "running": _proc_running(verify_key),
                "pid": _procs[verify_key].pid if verify_key in _procs else None,
            },
        },
        "url_counts": db.get_url_counts(provider_id),
        "recent_logs": db.list_worker_logs(provider_id=provider_id, limit=log_limit),
    }


# ═══════════════════════════════════════════════════════════════════════════════
# URLs DESCUBIERTAS
# ═══════════════════════════════════════════════════════════════════════════════

class AddUrlBody(BaseModel):
    url: str
    description: str = ""


class AddUrlsBatchBody(BaseModel):
    urls: List[Dict[str, str]]


class SetValidityBody(BaseModel):
    is_valid: bool
    error_msg: str = ""
    sample_json: str = "{}"


class SetSelectedBody(BaseModel):
    selected: bool


@app.get("/api/v1/providers/{provider_id}/urls", tags=["URLs"])
def list_urls(
    provider_id: int,
    valid_only: bool = Query(False),
    invalid_only: bool = Query(False),
    limit: Optional[int] = Query(None, ge=1),
    offset: int = Query(0, ge=0),
):
    """
    Listar URLs descubiertas. Con valid_only=true devuelve solo las verificadas
    con sus datos de productos extraídos (campo 'samples').
    """
    _get_provider_or_404(provider_id)
    urls = db.get_urls(provider_id, valid_only=valid_only, invalid_only=invalid_only)
    if offset:
        urls = urls[offset:]
    if limit is not None:
        urls = urls[:limit]
    return {"urls": [_url_to_dict(u) for u in urls], "total": len(urls)}


@app.get("/api/v1/providers/{provider_id}/urls/count", tags=["URLs"])
def count_urls(provider_id: int):
    """Estadísticas de URLs: total / valid / invalid / pending / selected."""
    _get_provider_or_404(provider_id)
    return db.get_url_counts(provider_id)


@app.post("/api/v1/providers/{provider_id}/urls", tags=["URLs"], status_code=201)
def add_url(provider_id: int, body: AddUrlBody):
    """Añadir una URL descubierta manualmente."""
    _get_provider_or_404(provider_id)
    result = db.add_url(provider_id, body.url.strip(), body.description)
    if result is None:
        raise HTTPException(409, "URL ya existe para este proveedor")
    return _url_to_dict(result)


@app.post("/api/v1/providers/{provider_id}/urls/batch", tags=["URLs"])
def add_urls_batch(provider_id: int, body: AddUrlsBatchBody):
    """Añadir múltiples URLs de golpe. Los duplicados se ignoran silenciosamente."""
    _get_provider_or_404(provider_id)
    pairs = [
        (item.get("url", "").strip(), item.get("description", ""))
        for item in body.urls if item.get("url")
    ]
    added = db.add_urls_batch(provider_id, pairs)
    return {"added": added, "submitted": len(pairs)}


@app.delete("/api/v1/providers/{provider_id}/urls/{url_id}", tags=["URLs"])
def delete_url(provider_id: int, url_id: int):
    """Eliminar una URL descubierta."""
    _get_provider_or_404(provider_id)
    db.delete_url(url_id)
    return {"deleted": True, "id": url_id}


@app.post("/api/v1/providers/{provider_id}/urls/dedupe", tags=["URLs"])
def dedupe_urls(provider_id: int):
    """Eliminar URLs duplicadas para este proveedor."""
    _get_provider_or_404(provider_id)
    removed = db.remove_duplicate_urls(provider_id)
    return {"removed": removed}


@app.post("/api/v1/providers/{provider_id}/urls/reset-validity", tags=["URLs"])
def reset_validity(provider_id: int):
    """Resetear todas las flags de validez a 'sin comprobar' (para re-verificar)."""
    _get_provider_or_404(provider_id)
    db.reset_url_validity(provider_id)
    return {"ok": True}


@app.put("/api/v1/providers/{provider_id}/urls/{url_id}/validity", tags=["URLs"])
def set_validity(provider_id: int, url_id: int, body: SetValidityBody):
    """Marcar una URL como válida o inválida manualmente."""
    _get_provider_or_404(provider_id)
    db.update_url_validity(url_id, body.is_valid, body.error_msg, body.sample_json)
    return {"ok": True}


@app.put("/api/v1/providers/{provider_id}/urls/{url_id}/selected", tags=["URLs"])
def set_selected(provider_id: int, url_id: int, body: SetSelectedBody):
    """Activar o desactivar la selección de una URL."""
    _get_provider_or_404(provider_id)
    db.toggle_url_selected(url_id, body.selected)
    return {"ok": True}


# ═══════════════════════════════════════════════════════════════════════════════
# SCRIPT DE SCRAPING
# ═══════════════════════════════════════════════════════════════════════════════

class SaveScriptBody(BaseModel):
    code: str
    name: str = ""


class ValidateScriptBody(BaseModel):
    code: str


class RunScriptBody(BaseModel):
    code: str
    fn_name: str = Field("scrape", description="Nombre de la función a ejecutar dentro del script")
    kwargs: Dict[str, Any] = Field(
        default_factory=dict,
        description="Argumentos para la función (p.ej. {html: '<html>...', url: 'https://...'})",
    )


@app.get("/api/v1/providers/{provider_id}/script", tags=["Script"])
def get_script(provider_id: int):
    """Obtener el script de scraping guardado para el proveedor."""
    p = _get_provider_or_404(provider_id)
    return {
        "code": p.scrape_script,
        "name": p.scrape_script_name,
        "version": p.scrape_script_version,
        "functions": sorted(declared_functions(p.scrape_script)),
    }


@app.put("/api/v1/providers/{provider_id}/script", tags=["Script"])
def save_script(provider_id: int, body: SaveScriptBody):
    """
    Guardar el script de scraping. Valida la sintaxis antes de guardar.

    El script debe exponer la función `scrape(page, url)` que recibe una
    página Playwright y devuelve un dict con los campos del producto.
    Opcionalmente puede exponer `discover_listing_urls(page, cat_url) -> list[str]`.
    """
    p = _get_provider_or_404(provider_id)
    try:
        ast.parse(body.code)
    except SyntaxError as e:
        raise HTTPException(400, f"Error de sintaxis: {e}")
    fns = sorted(declared_functions(body.code))
    new_version = p.scrape_script_version + 1
    db.update_provider(
        provider_id,
        scrape_script=body.code,
        scrape_script_version=new_version,
        scrape_script_name=body.name or p.scrape_script_name,
    )
    return {"ok": True, "version": new_version, "functions": fns}


@app.post("/api/v1/script/validate", tags=["Script"])
def validate_script(body: ValidateScriptBody):
    """Validar la sintaxis Python de un script sin guardarlo."""
    try:
        ast.parse(body.code)
        fns = sorted(declared_functions(body.code))
        return {"valid": True, "functions": fns}
    except SyntaxError as e:
        return {"valid": False, "error": str(e), "line": e.lineno}


@app.post("/api/v1/script/run", tags=["Script"])
def run_script(body: RunScriptBody):
    """
    Ejecutar una función del script con los kwargs proporcionados (sin navegador).

    Útil para probar funciones de parsing puro (que reciben HTML como string).
    Para scraping con navegador real, usa el worker de verificación.

    Ejemplo — probar una función que parsea HTML:
        {
          "code": "from bs4 import BeautifulSoup\\ndef parse(html):\\n  soup = BeautifulSoup(html,'html.parser')\\n  return {'title': soup.h1.text}",
          "fn_name": "parse",
          "kwargs": {"html": "<html><h1>Producto</h1></html>"}
        }
    """
    if not body.code.strip():
        raise HTTPException(400, "El código no puede estar vacío")
    try:
        ast.parse(body.code)
    except SyntaxError as e:
        raise HTTPException(400, f"Error de sintaxis: {e}")

    fn = get_script_function(body.code, body.fn_name)
    if fn is None:
        fns = sorted(declared_functions(body.code))
        raise HTTPException(404, f"Función '{body.fn_name}' no encontrada. Disponibles: {fns}")

    try:
        result = fn(**body.kwargs)
    except Exception as e:
        raise HTTPException(500, f"El script lanzó {type(e).__name__}: {e}")

    return {"ok": True, "result": result}


# ═══════════════════════════════════════════════════════════════════════════════
# NORMALIZACIÓN
# ═══════════════════════════════════════════════════════════════════════════════

class SaveNormalizeBody(BaseModel):
    rules: Dict[str, Any]
    name: str = ""


class ApplyNormalizeBody(BaseModel):
    rules: Dict[str, Any] = Field(
        ...,
        description="Reglas de normalización. Clave=campo, valor=operación o lista de operaciones.",
        example={
            "price": "take_first_price",
            "name": ["strip", "collapse_spaces"],
            "sku": [{"op": "regex_extract", "pattern": "\\d+"}],
        },
    )
    sample: Optional[Dict[str, Any]] = Field(None, description="Un único producto a normalizar")
    samples: Optional[List[Dict[str, Any]]] = Field(None, description="Lista de productos a normalizar")


@app.get("/api/v1/providers/{provider_id}/normalize", tags=["Normalize"])
def get_normalize(provider_id: int):
    """Obtener las reglas de normalización guardadas."""
    p = _get_provider_or_404(provider_id)
    return {"rules": p.normalize_rules, "name": p.normalize_json_name}


@app.put("/api/v1/providers/{provider_id}/normalize", tags=["Normalize"])
def save_normalize(provider_id: int, body: SaveNormalizeBody):
    """Guardar reglas de normalización para el proveedor."""
    _get_provider_or_404(provider_id)
    try:
        load_normalize_rules(body.rules)
    except Exception as e:
        raise HTTPException(400, f"Reglas inválidas: {e}")
    db.update_provider(
        provider_id,
        normalize_json=json.dumps(body.rules, ensure_ascii=False),
        normalize_json_name=body.name,
    )
    return {"ok": True}


@app.post("/api/v1/normalize/apply", tags=["Normalize"])
def apply_normalize(body: ApplyNormalizeBody):
    """
    Aplicar reglas de normalización a uno o varios productos (sin guardar).

    Operaciones disponibles:
    - strip                → quitar espacios al inicio/fin
    - collapse_spaces      → colapsar espacios múltiples en uno
    - strip_emojis         → eliminar emojis
    - take_first_price     → extraer el primer número de precio (devuelve "19.99")
    - regex_replace        → {op, pattern, repl, flags?}
    - regex_extract        → {op, pattern, group?, flags?}
    - remove_chars         → {op, chars: "€$"}
    - truncate             → {op, length: 100}
    """
    try:
        load_normalize_rules(body.rules)
    except Exception as e:
        raise HTTPException(400, f"Reglas inválidas: {e}")

    if body.samples is not None:
        result = apply_normalize_rules_batch(body.samples, body.rules)
        return {"results": result}
    if body.sample is not None:
        result = apply_normalize_rules(body.sample, body.rules)
        return {"result": result}
    raise HTTPException(400, "Proporciona 'sample' (dict) o 'samples' (list)")


# ═══════════════════════════════════════════════════════════════════════════════
# SEMILLAS / CATEGORÍAS
# ═══════════════════════════════════════════════════════════════════════════════

class ReplaceSeedsBody(BaseModel):
    seeds: List[Dict[str, str]]


@app.get("/api/v1/providers/{provider_id}/seeds", tags=["Seeds"])
def list_seeds(provider_id: int):
    """Listar las URLs semilla (categorías) del proveedor."""
    _get_provider_or_404(provider_id)
    return {"seeds": db.list_seed_urls(provider_id)}


@app.put("/api/v1/providers/{provider_id}/seeds", tags=["Seeds"])
def replace_seeds(provider_id: int, body: ReplaceSeedsBody):
    """Reemplazar todas las URLs semilla del proveedor."""
    _get_provider_or_404(provider_id)
    saved = db.replace_seed_urls(provider_id, body.seeds)
    return {"saved": saved}


# ═══════════════════════════════════════════════════════════════════════════════
# LOGS
# ═══════════════════════════════════════════════════════════════════════════════

class AddLogBody(BaseModel):
    provider_id: int
    level: str = "info"
    message: str
    data: Dict[str, Any] = Field(default_factory=dict)


@app.get("/api/v1/providers/{provider_id}/logs", tags=["Logs"])
def get_logs(
    provider_id: int,
    level: Optional[str] = Query(None, description="Filtrar por nivel: info, warn, error, all"),
    limit: int = Query(200, ge=1, le=2000),
):
    """Obtener los logs del worker para este proveedor."""
    _get_provider_or_404(provider_id)
    logs = db.list_worker_logs(provider_id=provider_id, level=level, limit=limit)
    return {"logs": logs, "total": len(logs)}


@app.post("/api/v1/providers/{provider_id}/logs/clear", tags=["Logs"])
def clear_logs(provider_id: int):
    """Limpiar todos los logs del proveedor."""
    _get_provider_or_404(provider_id)
    db.clear_worker_logs(provider_id)
    return {"ok": True}


@app.post("/api/v1/logs/add", tags=["Logs"])
def add_log(body: AddLogBody):
    """Añadir una entrada de log (para workers externos)."""
    _get_provider_or_404(body.provider_id)
    db.add_worker_log(
        body.provider_id,
        body.level,
        body.message,
        json.dumps(body.data, ensure_ascii=False),
    )
    return {"ok": True}


# ═══════════════════════════════════════════════════════════════════════════════
# PUBLICACIÓN A OPEN PROFIT
# ═══════════════════════════════════════════════════════════════════════════════

@app.post("/api/v1/providers/{provider_id}/publish", tags=["Publish"])
def publish_urls(provider_id: int):
    """Publicar URLs y productos del proveedor a Open Profit.

    Sube en chunks de 200 todas las URLs con `uploaded_at IS NULL` y los
    productos inline (sample_json) extraídos durante el discover.
    Requiere que `server_url` esté configurado en Ajustes (o env KS_DISCOVER_SERVER_URL).

    Devuelve: `{uploaded, skipped, productos_subidos, errors, pending_before, pending_after}`
    """
    import json as _json
    from workers.url_uploader import (
        _get_token, _post_urls, _post_productos,
        _ensure_provider_exists, _CHUNK_SIZE,
    )
    from utils.domain_config import get_server_url

    p = _get_provider_or_404(provider_id)

    server_url = get_server_url()
    if not server_url:
        raise HTTPException(
            400,
            "No hay server_url configurado. "
            "Defínelo en Ajustes o con la variable de entorno KS_DISCOVER_SERVER_URL.",
        )

    pending = db.get_pending_upload_urls(provider_id)
    pending_before = len(pending)
    if not pending:
        return {"uploaded": 0, "skipped": 0, "productos_subidos": 0, "errors": [], "pending_before": 0, "pending_after": 0}

    token = _get_token(server_url)
    if not token:
        raise HTTPException(502, "No se pudo obtener token de Open Profit: revisa OPEN_PROFIT_USER y OPEN_PROFIT_PASSWORD y que el backend esté activo.")

    domain = p.domain or p.name

    if not _ensure_provider_exists(server_url, token, domain):
        raise HTTPException(502, f"No se pudo crear/verificar el proveedor '{domain}' en Open Profit.")

    uploaded = 0
    errors: list[str] = []

    for i in range(0, len(pending), _CHUNK_SIZE):
        chunk = pending[i : i + _CHUNK_SIZE]
        urls = [u.url for u in chunk]
        try:
            n = _post_urls(server_url, token, domain, urls)
            uploaded += n
        except Exception as exc:
            errors.append(f"urls chunk {i}–{i + len(chunk)}: {exc}")

    db.mark_urls_uploaded([u.id for u in pending])

    # ── Subir productos inline (sample_json) ──────────────────────────
    productos: list[dict] = []
    for url_obj in pending:
        try:
            samples = _json.loads(url_obj.sample_json) if url_obj.sample_json else []
            if isinstance(samples, dict) and samples:
                samples = [samples]
            if isinstance(samples, list):
                for s in samples:
                    if isinstance(s, dict) and s.get("nombre") and s.get("url"):
                        productos.append({
                            "nombre": s.get("nombre", ""),
                            "precio": s.get("precio", ""),
                            "imagen": s.get("imagen", ""),
                            "url": s.get("url", url_obj.url),
                            "proveedor": domain,
                        })
        except Exception:
            continue

    productos_subidos = 0
    if productos:
        for i in range(0, len(productos), _CHUNK_SIZE):
            chunk = productos[i : i + _CHUNK_SIZE]
            try:
                productos_subidos += _post_productos(server_url, token, domain, chunk)
            except Exception as exc:
                errors.append(f"productos chunk {i}–{i + len(chunk)}: {exc}")

    skipped = pending_before - uploaded
    pending_after = len(db.get_pending_upload_urls(provider_id))

    db.add_worker_log(
        provider_id, "info",
        f"Publicación API: {uploaded} URLs, {productos_subidos} productos subidos, {skipped} skipped, {len(errors)} errores",
    )

    return {
        "uploaded": uploaded,
        "skipped": skipped,
        "productos_subidos": productos_subidos,
        "errors": errors,
        "pending_before": pending_before,
        "pending_after": pending_after,
    }


# ═══════════════════════════════════════════════════════════════════════════════
# ARRANQUE
# ═══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Kingstar Discover API Server")
    parser.add_argument("--host", default="127.0.0.1", help="Usa 0.0.0.0 solo en una red de confianza: la API no tiene autenticación")
    parser.add_argument("--port", type=int, default=7420)
    parser.add_argument("--reload", action="store_true", help="Modo dev: recarga al modificar código")
    args = parser.parse_args()

    print(f"\n  Kingstar Discover API v2")
    print(f"  Swagger: http://{args.host}:{args.port}/docs")
    print(f"  Catálogo: http://{args.host}:{args.port}/api/v1/info\n")

    uvicorn.run(
        "api_server:app",
        host=args.host,
        port=args.port,
        reload=args.reload,
    )
