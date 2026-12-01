from __future__ import annotations

import ast
import hashlib
import inspect
import json
import os
import re
import subprocess
import sys
import tempfile


_SCRIPT_CACHE: dict[str, dict[str, object]] = {}


def declared_functions(script: str) -> set[str]:
    if not str(script or "").strip():
        return set()

    try:
        tree = ast.parse(script)
    except SyntaxError:
        return set()

    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            names.add(node.name)
    return names


def has_declared_function(script: str, fn_name: str) -> bool:
    return fn_name in declared_functions(script)


def _load_namespace(script: str) -> dict[str, object]:
    source = str(script or "")
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    cached = _SCRIPT_CACHE.get(digest)
    if cached is not None:
        return cached

    namespace: dict[str, object] = {
        "__builtins__": __builtins__,
        "__name__": f"ks_script_{digest[:8]}",
    }
    exec(compile(source, f"<ks_script_{digest[:8]}>", "exec"), namespace, namespace)
    _SCRIPT_CACHE[digest] = namespace
    return namespace


def get_script_function(script: str, fn_name: str):
    if not str(script or "").strip():
        return None
    namespace = _load_namespace(script)
    fn = namespace.get(fn_name)
    return fn if callable(fn) else None


async def run_script_function(script: str, fn_name: str, *args, **kwargs):
    fn = get_script_function(script, fn_name)
    if fn is None:
        return None

    result = fn(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


def is_standalone_script(script: str) -> bool:
    """True si el script tiene bloque __main__ pero no funciones Discover."""
    src = str(script or "").strip()
    if not src:
        return False
    if has_declared_function(src, "discover_listing_urls") or has_declared_function(src, "extract_products"):
        return False
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return False
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == "__name__"
        ):
            return True
    return False


async def run_standalone_script(script: str, url: str) -> list[dict]:
    """Ejecuta un script standalone (formato worker Open Profit) como subprocess.
    Devuelve lista de productos parseada del stdout JSON.
    """
    # Instalar dependencias si hay línea # requirements:
    req_match = re.search(r"^#\s*requirements:\s*(.+)$", script, re.IGNORECASE | re.MULTILINE)
    if req_match:
        reqs = [r.strip() for r in req_match.group(1).split(",") if r.strip()]
        if reqs:
            try:
                subprocess.check_call(
                    [sys.executable, "-m", "pip", "install", "--quiet"] + reqs,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )
            except Exception:
                pass

    fd, path = tempfile.mkstemp(suffix=".py", prefix="ks_standalone_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(script)
        proc = await asyncio.create_subprocess_exec(
            sys.executable, path, url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=90)
        out = stdout.decode("utf-8", errors="ignore").strip()
        idx = out.find("[")
        if idx >= 0:
            out = out[idx:]
        data = json.loads(out) if out else []
        return data if isinstance(data, list) else []
    except Exception as exc:
        raise RuntimeError(f"Script standalone falló: {exc}") from exc
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


import asyncio  # noqa: E402 — after function definitions to avoid circular at module top