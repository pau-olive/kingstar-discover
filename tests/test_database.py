import json

import models.database as db
from models.provider import Phase


def test_flujo_basico_proveedor_y_urls():
    db.init_db()
    p = db.create_provider("Tienda", "https://www.tienda.example")
    assert p.phase == Phase.PLAN and p.domain == "tienda.example"
    db.replace_seed_urls(p.id, [{"url": "https://www.tienda.example/c/a", "title": "A"}])
    assert len(db.list_seed_urls(p.id)) == 1
    n = db.add_urls_batch(p.id, [("https://www.tienda.example/c/a?page=1", "A1"),
                                 ("https://www.tienda.example/c/a?page=2", "A2"),
                                 ("https://www.tienda.example/c/a?page=2", "duplicada")])
    assert n == 2
    u = db.get_urls(p.id)[0]
    db.update_url_validity(u.id, True, "", json.dumps([{"nombre": "x", "precio": 1.0}]))
    c = db.get_url_counts(p.id)
    assert c["total"] == 2 and c["valid"] == 1 and c["pending"] == 1
    db.update_provider(p.id, phase=Phase.DONE)
    assert db.get_provider(p.id).phase == Phase.DONE
