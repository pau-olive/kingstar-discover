from utils.normalize import apply_normalize_rules, apply_normalize_rules_batch


def test_precio_europeo_y_espacios():
    reglas = {"nombre": ["strip", "collapse_spaces"], "precio": ["take_first_price"]}
    out = apply_normalize_rules({"nombre": "  Freidora   de aire  ", "precio": "1.299,95 €"}, reglas)
    assert out == {"nombre": "Freidora de aire", "precio": "1299.95"}


def test_regex_extract_y_truncate():
    reglas = {"ean": [{"op": "regex_extract", "pattern": r"(\d{13})", "group": 1}],
              "nombre": [{"op": "truncate", "length": 5}]}
    out = apply_normalize_rules({"ean": "EAN: 2940000000014", "nombre": "Auriculares"}, reglas)
    assert out["ean"] == "2940000000014"
    assert out["nombre"] == "Auric"


def test_sin_reglas_devuelve_copia():
    muestra = {"nombre": "x"}
    assert apply_normalize_rules(muestra, "") == muestra
    assert apply_normalize_rules_batch([muestra], None) == [muestra]
