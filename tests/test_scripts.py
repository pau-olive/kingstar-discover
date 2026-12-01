import asyncio
import json
import os

from utils.format_guide import validate_normalize_rules, validate_scrape_script
from utils.scrape_runner import declared_functions, run_script_function

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _leer(rel):
    with open(os.path.join(ROOT, rel), encoding="utf-8") as f:
        return f.read()


def test_script_demo_es_valido():
    script = _leer("demo/script_tienda_demo.py")
    assert validate_scrape_script(script) == []
    assert "extract_products" in declared_functions(script)


def test_script_sin_funciones_es_invalido():
    assert validate_scrape_script("x = 1\n")


def test_normalize_invalido():
    assert validate_normalize_rules("[1, 2]")
    assert validate_normalize_rules('{"precio": ["take_first_price"]}') == []


def test_run_script_function_sync_y_async():
    script = "def a(x):\n    return x * 2\n\nasync def b(x):\n    return x + 1\n"
    assert asyncio.run(run_script_function(script, "a", 3)) == 6
    assert asyncio.run(run_script_function(script, "b", 3)) == 4


def test_registro_de_scrapers_coherente():
    reg = json.loads(_leer("scripts/_registry.json"))
    assert len(reg) > 400
    for dominio, entrada in reg.items():
        ruta = entrada.get("script_path")
        if ruta:
            assert not ruta.startswith("/"), dominio
            assert os.path.exists(os.path.join(ROOT, ruta)), ruta
