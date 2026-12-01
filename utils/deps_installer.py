from __future__ import annotations

import importlib
import importlib.util
import os
import re
import subprocess
import sys


_INSTALLED_CACHE: set[str] = set()
_REQUIRES_RE = re.compile(r"^\s*#\s*requires\s*:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
_COMMON_IMPORT_NAMES = {
    "beautifulsoup4": "bs4",
    "python-levenshtein": "Levenshtein",
    "python_dateutil": "dateutil",
    "python-dateutil": "dateutil",
    "pillow": "PIL",
    "pyyaml": "yaml",
}


def _guess_import_name(package_spec: str) -> str:
    base = re.split(r"[<>=!~]", package_spec, 1)[0].strip()
    base = re.sub(r"\[.*\]", "", base)
    return _COMMON_IMPORT_NAMES.get(base.lower(), base.replace("-", "_"))


def parse_requires(script: str) -> list[tuple[str, str]]:
    requirements: list[tuple[str, str]] = []
    for match in _REQUIRES_RE.findall(str(script or "")):
        for chunk in match.split(","):
            item = chunk.strip()
            if not item:
                continue
            if "@" in item:
                package_spec, import_name = [part.strip() for part in item.split("@", 1)]
            else:
                package_spec = item
                import_name = _guess_import_name(package_spec)
            requirements.append((package_spec, import_name))
    return requirements


def _log(logger, message: str):
    if logger is None:
        return
    if callable(logger):
        logger(message)
        return
    emit = getattr(logger, "emit", None)
    if callable(emit):
        emit(message)


def _module_available(module_name: str) -> bool:
    try:
        return importlib.util.find_spec(module_name) is not None
    except Exception:
        return False


def _in_virtualenv() -> bool:
    return bool(getattr(sys, "base_prefix", sys.prefix) != sys.prefix or hasattr(sys, "real_prefix"))


def ensure_dependencies(script: str, logger=None) -> list[str]:
    requirements = parse_requires(script)
    if not requirements:
        return []

    target = str(os.getenv("KS_PYTHON_DEPS_TARGET") or "").strip()
    if target and target not in sys.path:
        sys.path.insert(0, target)

    installed_now: list[str] = []
    for package_spec, import_name in requirements:
        cache_key = f"{package_spec}|{import_name}|{target}"
        if cache_key in _INSTALLED_CACHE:
            continue
        if _module_available(import_name):
            _INSTALLED_CACHE.add(cache_key)
            continue

        cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check"]
        if target:
            os.makedirs(target, exist_ok=True)
            cmd.extend(["--target", target])
        elif not _in_virtualenv():
            cmd.append("--user")
        cmd.append(package_spec)

        _log(logger, f"Instalando dependencia: {package_spec}")
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise RuntimeError((result.stderr or result.stdout or "").strip() or f"No se pudo instalar {package_spec}")

        importlib.invalidate_caches()
        if target and target not in sys.path:
            sys.path.insert(0, target)

        _INSTALLED_CACHE.add(cache_key)
        installed_now.append(package_spec)
        _log(logger, f"✓ Dependencia instalada: {package_spec}")

    return installed_now