"""Format guide and validator for KingStar Discover scripts and normalize rules.

Run directly from the kingstar-discover folder to validate a file:

    python utils/format_guide.py myfile.py
    python utils/format_guide.py myplan.json
    python utils/format_guide.py mynorm.json --normalize
    python utils/format_guide.py --help

Exit code 0 = valid, 1 = errors found.
"""
from __future__ import annotations

import ast
import json
import sys
from typing import Any

# ── Public documentation ───────────────────────────────────────────────────

SCRIPT_FORMAT_DOC = """\
══════════════════════════════════════════════════════════════════════════════
  FORMATO DE SCRIPT DE SCRAPING — KingStar Discover
══════════════════════════════════════════════════════════════════════════════

Existen DOS formatos válidos para el campo "scrape_script" de un proveedor:

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
FORMATO A — Plan JSON  (recomendado para webs estándar como Carrefour)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

El fichero es un objeto JSON válido:

{
  "selectores": {                         ← OBLIGATORIO
    "nombre":  ".css-selector",           ← OBLIGATORIO. CSS del nombre del producto.
    "precio":  ".css-selector",           ← OBLIGATORIO. CSS o lista de CSS del precio.
    "imagen":  "img.css-selector",        ← opcional. CSS de la imagen (atributo src).
    "url":     "a.css-selector",          ← opcional. CSS del enlace al producto.
    "descripcion": ".css-selector"        ← opcional. CSS de descripción corta.
  },
  "apartados": [".product-card"],         ← OBLIGATORIO. Lista de selectores CSS;
                                            cada match representa UN producto completo.
  "scroll": true,                         ← opcional (bool). Hacer scroll para lazy-load.
  "click_mas": "span.next-btn",          ← opcional (string). CSS del botón «Siguiente».
  "paginador": {                          ← opcional. Paginación automática por URL.
    "tipo":       "offset",              ← "offset" | "page" | "cursor"
    "incremento": 24,                    ← productos por página (int).
    "formato":    "offset={OFFSET}"      ← querystring que se añade a la URL base;
                                            {OFFSET} se sustituye por el valor calculado.
  }
}

Notas:
  • "precio" puede ser string o lista:  [".price-now", ".price-sale"]
    (se toma el primero que exista en la página).
  • tipo="offset" → OFFSET arranca en 0 y suma "incremento" en cada página.
  • tipo="page"   → OFFSET arranca en 1 y suma 1.
  • tipo="cursor" → el valor lo decide el scraper leyendo la respuesta (avanzado).
  • "click_mas" y "paginador" se excluyen; si ambos están definidos se usa "click_mas".

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
FORMATO B — Script Python  (para webs complejas, SPAs o con anti-bot)
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

El fichero es Python puro. Debe definir AL MENOS una de estas funciones:

  ┌────────────────────────────────────────────────────────────────────────┐
  │  discover_listing_urls(page, cat_url) → list[str]                     │
  │                                                                        │
  │  Recibe:   page    → playwright.async_api.Page (ya en cat_url)        │
  │            cat_url → str, URL de la categoría actual                  │
  │  Devuelve: lista de URLs (str) de páginas de listado de productos.    │
  │  Puede ser sync o async.                                               │
  │                                                                        │
  │  Ejemplo:                                                              │
  │      async def discover_listing_urls(page, cat_url):                  │
  │          urls = []                                                     │
  │          links = await page.query_selector_all("a.product-link")      │
  │          for l in links:                                               │
  │              href = await l.get_attribute("href")                     │
  │              if href:                                                  │
  │                  urls.append(href)                                    │
  │          return urls                                                   │
  └────────────────────────────────────────────────────────────────────────┘

  ┌────────────────────────────────────────────────────────────────────────┐
  │  extract_products(page) → list[dict]                                   │
  │                                                                        │
  │  Recibe:   page → playwright.async_api.Page (ya en la URL verificada) │
  │  Devuelve: lista de dicts con al menos:                                │
  │              {"nombre": str, "precio": str, "imagen": str, "url": str}│
  │  Puede ser sync o async.                                               │
  │                                                                        │
  │  Ejemplo:                                                              │
  │      async def extract_products(page):                                 │
  │          items = []                                                    │
  │          for card in await page.query_selector_all(".product-card"):  │
  │              nombre = await card.inner_text(".title") or ""           │
  │              precio = await card.inner_text(".price") or ""           │
  │              items.append({"nombre": nombre, "precio": precio})       │
  │          return items                                                  │
  └────────────────────────────────────────────────────────────────────────┘

Reglas del script Python:
  • Se ejecuta con exec() en Python. No usar globals maliciosos ni __import__.
  • Puede importar re, json, urllib, asyncio y playwright sin restricción.
  • El objeto `page` es playwright.async_api.Page. NUNCA cerrarlo.
  • Si devuelve None o [] se trata como "sin productos/URLs".
  • discover_listing_urls se usa en la fase DISCOVER (descubrimiento de URLs).
  • extract_products se usa en la fase VERIFY (comprobación de selectores).
  • Se puede definir ambas en el mismo fichero.

══════════════════════════════════════════════════════════════════════════════
"""

NORMALIZE_FORMAT_DOC = """\
══════════════════════════════════════════════════════════════════════════════
  FORMATO DE REGLAS DE NORMALIZACIÓN — KingStar Discover
══════════════════════════════════════════════════════════════════════════════

El fichero es un objeto JSON cuya clave raíz mapea nombre-de-campo → lista
de operaciones a aplicar en orden:

{
  "<campo>": [ <operacion>, <operacion>, ... ],
  ...
}

Cada <operacion> es:
  • Un string corto:  "strip"            (atajo sin parámetros)
  • Un dict:          {"op": "strip"}    (forma canónica)

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
OPERACIONES DISPONIBLES
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

  op: "strip"
      Elimina espacios/saltos de línea al inicio y al final.
      Sin parámetros.
      Ejemplo: {"op": "strip"}

  op: "collapse_spaces"
      Sustituye múltiples espacios/tabs/saltos por un único espacio.
      Sin parámetros.
      Ejemplo: {"op": "collapse_spaces"}

  op: "strip_emojis"
      Elimina caracteres emoji (Unicode ≥ U+10000).
      Sin parámetros.
      Ejemplo: {"op": "strip_emojis"}

  op: "take_first_price"
      Extrae el primer número que parezca un precio del texto.
      Normaliza separadores decimales → devuelve p.ej. "12.99" o "1299".
      Sin símbolo monetario.
      Sin parámetros.
      Ejemplo: {"op": "take_first_price"}

  op: "remove_chars"
      Elimina del valor todos los caracteres listados en "chars".
      Parámetros:
        "chars" (string, OBLIGATORIO): caracteres a borrar uno a uno.
      Ejemplo: {"op": "remove_chars", "chars": " \u00a0€$"}

  op: "truncate"
      Recorta el valor a un máximo de N caracteres.
      Parámetros:
        "length" (int > 0, OBLIGATORIO): longitud máxima.
      Ejemplo: {"op": "truncate", "length": 200}

  op: "regex_replace"
      Realiza re.sub(pattern, repl, valor).
      Parámetros:
        "pattern"     (string, OBLIGATORIO): expresión regular.
        "repl"        (string): reemplazo (soporta \\1, \\2...). Default "".
        "replacement" (string): alias de "repl".
        "flags"       (string|list): "i" | "m" | "s" o lista de ellos.
      Ejemplo: {"op": "regex_replace", "pattern": "\\s*€\\s*$", "repl": ""}

  op: "regex_extract"
      Realiza re.search(pattern, valor) y devuelve el grupo capturado.
      Si no hay match devuelve cadena vacía.
      Parámetros:
        "pattern" (string, OBLIGATORIO): expresión regular con grupo(s).
        "group"   (int, default 0): índice del grupo a devolver (0 = todo).
        "flags"   (string|list): igual que regex_replace.
      Ejemplo: {"op": "regex_extract", "pattern": "(\\d+[.,]\\d+)", "group": 1}

━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
EJEMPLO COMPLETO
━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

{
  "nombre": [
    {"op": "strip"},
    {"op": "collapse_spaces"},
    {"op": "strip_emojis"}
  ],
  "precio": [
    {"op": "remove_chars", "chars": " \u00a0€"},
    {"op": "take_first_price"}
  ],
  "descripcion": [
    {"op": "strip"},
    {"op": "truncate", "length": 300}
  ]
}

Notas:
  • Las operaciones se aplican en orden, encadenadas sobre el mismo campo.
  • Si el campo no existe en el producto escrapado, se ignora sin error.
  • El JSON raíz DEBE ser un objeto {}, nunca un array [] ni un valor primitivo.
  • Los campos que no aparecen en las reglas se pasan sin modificar.

══════════════════════════════════════════════════════════════════════════════
"""

# ── Internal constants ────────────────────────────────────────────────────

_VALID_OPS: frozenset[str] = frozenset({
    "strip", "collapse_spaces", "strip_emojis", "take_first_price",
    "remove_chars", "truncate", "regex_replace", "regex_extract",
})

_OP_REQUIRED_PARAMS: dict[str, tuple[str, ...]] = {
    "remove_chars":  ("chars",),
    "truncate":      ("length",),
    "regex_replace": ("pattern",),
    "regex_extract": ("pattern",),
}

_PLAN_TOP_KEYS: frozenset[str] = frozenset(
    {"selectores", "apartados", "scroll", "click_mas", "paginador"}
)

_REQUIRED_SCRIPT_FUNCTIONS: frozenset[str] = frozenset(
    {"discover_listing_urls", "extract_products"}
)


# ── Public validators ─────────────────────────────────────────────────────

def validate_scrape_script(text: str) -> list[str]:
    """Validate a scrape script (Python or JSON plan).

    Returns a list of human-readable error strings.
    An empty list means the content is valid.
    """
    errors: list[str] = []
    src = (text or "").strip()
    if not src:
        errors.append("El script está vacío.")
        return errors

    # ── Try JSON plan first ───────────────────────────────────────────────
    try:
        plan = json.loads(src)
        errors.extend(_validate_json_plan(plan))
        return errors
    except (json.JSONDecodeError, ValueError):
        pass

    # ── Try Python script ─────────────────────────────────────────────────
    try:
        tree = ast.parse(src)
    except SyntaxError as exc:
        errors.append(f"Error de sintaxis Python en línea {exc.lineno}: {exc.msg}")
        return errors

    declared: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            declared.add(node.name)

    # Aceptar también scripts standalone (formato Open Profit worker):
    # tienen bloque __main__ pero no las funciones Discover.
    has_main_block = any(
        isinstance(node, ast.If)
        and isinstance(node.test, ast.Compare)
        and isinstance(node.test.left, ast.Name)
        and node.test.left.id == "__name__"
        for node in ast.walk(tree)
    )
    if not (declared & _REQUIRED_SCRIPT_FUNCTIONS) and not has_main_block:
        errors.append(
            "El script Python debe definir al menos una de estas funciones: "
            + ", ".join(sorted(_REQUIRED_SCRIPT_FUNCTIONS))
            + " — o incluir un bloque 'if __name__ == \"__main__\"' (formato worker standalone). "
            + "Funciones encontradas: "
            + (", ".join(sorted(declared)) if declared else "ninguna")
            + "."
        )

    return errors


def validate_normalize_rules(raw: "str | dict | None") -> list[str]:
    """Validate normalize rules JSON.

    Returns a list of human-readable error strings.
    An empty list means the content is valid (or empty = disabled).
    """
    errors: list[str] = []

    if raw is None:
        return errors
    if isinstance(raw, str):
        stripped = raw.strip()
        if not stripped or stripped in ("{}", "[]"):
            return errors  # empty / disabled → OK
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError as exc:
            errors.append(f"JSON inválido: {exc}")
            return errors
    else:
        parsed = raw

    if not isinstance(parsed, dict):
        errors.append(
            "El JSON de normalización debe ser un objeto {} en la raíz, "
            "no un array [] ni un valor primitivo."
        )
        return errors

    for field, ops in parsed.items():
        ops_list = ops if isinstance(ops, list) else [ops]
        for i, op_spec in enumerate(ops_list):
            prefix = f"Campo '{field}', operación #{i + 1}"
            if isinstance(op_spec, str):
                op_name = op_spec.strip().lower()
                if op_name not in _VALID_OPS:
                    errors.append(
                        f"{prefix}: operación desconocida '{op_spec}'. "
                        f"Válidas: {', '.join(sorted(_VALID_OPS))}."
                    )
            elif isinstance(op_spec, dict):
                op_name = str(op_spec.get("op") or "").strip().lower()
                if not op_name:
                    errors.append(f"{prefix}: falta la clave 'op'.")
                elif op_name not in _VALID_OPS:
                    errors.append(
                        f"{prefix}: operación desconocida '{op_name}'. "
                        f"Válidas: {', '.join(sorted(_VALID_OPS))}."
                    )
                else:
                    for param in _OP_REQUIRED_PARAMS.get(op_name, ()):
                        if param not in op_spec:
                            errors.append(
                                f"{prefix} (op='{op_name}'): "
                                f"falta el parámetro obligatorio '{param}'."
                            )
            else:
                errors.append(
                    f"{prefix}: debe ser string o dict, "
                    f"no {type(op_spec).__name__}."
                )

    return errors


# ── Internal helpers ──────────────────────────────────────────────────────

def _validate_json_plan(plan: Any) -> list[str]:
    errors: list[str] = []

    if not isinstance(plan, dict):
        errors.append("El plan JSON debe ser un objeto {} en la raíz.")
        return errors

    # Required top-level keys
    for key in ("selectores", "apartados"):
        if key not in plan:
            errors.append(f"Falta la clave obligatoria '{key}'.")

    # selectores
    sels = plan.get("selectores")
    if sels is not None:
        if not isinstance(sels, dict):
            errors.append("'selectores' debe ser un objeto dict.")
        else:
            for req in ("nombre", "precio"):
                if req not in sels:
                    errors.append(f"'selectores.{req}' es obligatorio.")
            for key, val in sels.items():
                if not isinstance(val, (str, list)):
                    errors.append(
                        f"'selectores.{key}' debe ser string o lista de strings, "
                        f"no {type(val).__name__}."
                    )
                elif isinstance(val, list) and not all(isinstance(v, str) for v in val):
                    errors.append(
                        f"'selectores.{key}': todos los elementos de la lista deben ser strings."
                    )

    # apartados
    apts = plan.get("apartados")
    if apts is not None:
        if not isinstance(apts, list) or len(apts) == 0:
            errors.append("'apartados' debe ser una lista no vacía de selectores CSS.")
        elif not all(isinstance(a, str) for a in apts):
            errors.append("Todos los elementos de 'apartados' deben ser strings CSS.")

    # paginador (optional)
    pag = plan.get("paginador")
    if pag is not None:
        if not isinstance(pag, dict):
            errors.append("'paginador' debe ser un objeto dict.")
        else:
            for pkey in ("tipo", "incremento", "formato"):
                if pkey not in pag:
                    errors.append(
                        f"'paginador.{pkey}' es obligatorio cuando se define 'paginador'."
                    )
            tipo = pag.get("tipo")
            if tipo and tipo not in ("offset", "page", "cursor"):
                errors.append(
                    f"'paginador.tipo' debe ser 'offset', 'page' o 'cursor'. "
                    f"Valor recibido: {tipo!r}."
                )
            fmt = pag.get("formato")
            if isinstance(fmt, str) and "{OFFSET}" not in fmt:
                errors.append(
                    "'paginador.formato' debe contener '{OFFSET}' como marcador de posición."
                )
            incremento = pag.get("incremento")
            if incremento is not None and (
                not isinstance(incremento, int) or incremento <= 0
            ):
                errors.append(
                    f"'paginador.incremento' debe ser un entero positivo. Valor: {incremento!r}."
                )

    # scroll (optional bool)
    if "scroll" in plan and not isinstance(plan["scroll"], bool):
        errors.append(
            f"'scroll' debe ser true o false, no {type(plan['scroll']).__name__}."
        )

    # click_mas (optional string)
    if "click_mas" in plan and not isinstance(plan["click_mas"], str):
        errors.append(
            f"'click_mas' debe ser un string CSS selector, "
            f"no {type(plan['click_mas']).__name__}."
        )

    return errors


# ── CLI entry point ───────────────────────────────────────────────────────

def _banner(title: str) -> None:
    print("\n" + "═" * 72)
    print(f"  {title}")
    print("═" * 72)


if __name__ == "__main__":
    # Force UTF-8 output so box-drawing chars work on Windows terminals
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    args = sys.argv[1:]

    if not args or "--help" in args or "-h" in args:
        _banner("GUÍA DE FORMATOS — KingStar Discover")
        print(SCRIPT_FORMAT_DOC)
        print(NORMALIZE_FORMAT_DOC)
        print("Uso:")
        print("  python utils/format_guide.py <archivo.py>            → valida script Python")
        print("  python utils/format_guide.py <archivo.json>          → auto-detecta plan/normalize")
        print("  python utils/format_guide.py <archivo.json> --normalize  → fuerza modo normalize")
        print("  python utils/format_guide.py --help                  → esta ayuda\n")
        sys.exit(0)

    path = args[0]
    force_normalize = "--normalize" in args

    try:
        with open(path, encoding="utf-8-sig") as fh:
            content = fh.read()
    except OSError as exc:
        print(f"\n● No se pudo abrir '{path}': {exc}\n")
        sys.exit(1)

    # Auto-detect mode for .json files
    if force_normalize:
        mode = "normalize"
    elif path.lower().endswith(".py"):
        mode = "script"
    else:
        # .json: heuristic — if top-level keys overlap with plan keys → plan
        mode = "normalize"
        try:
            parsed = json.loads(content)
            if isinstance(parsed, dict) and _PLAN_TOP_KEYS & set(parsed.keys()):
                mode = "script"
        except Exception:
            mode = "script"  # unparseable JSON → validate as script (will fail with clear error)

    if mode == "normalize":
        _banner(f"Validando REGLAS DE NORMALIZACIÓN: {path}")
        errors = validate_normalize_rules(content)
    else:
        _banner(f"Validando SCRIPT DE SCRAPING: {path}")
        errors = validate_scrape_script(content)

    if errors:
        print(f"\n● {len(errors)} error(es) de formato:\n")
        for i, err in enumerate(errors, 1):
            print(f"  {i}. {err}")
        print()
        sys.exit(1)
    else:
        print(f"\n✓ Formato válido — sin errores.\n")
        sys.exit(0)
