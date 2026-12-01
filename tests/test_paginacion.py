from workers.pagination_pattern import analyze_pagination_urls, describe_pattern, generate_category_page_urls


def test_detecta_offset():
    p = analyze_pagination_urls(["https://t.example/c", "https://t.example/c?offset=24", "https://t.example/c?offset=48"])
    assert p["type"] == "query_param" and p["param"] == "offset" and p["step"] == 24
    assert describe_pattern(p)


def test_genera_paginas_para_otra_categoria():
    p = analyze_pagination_urls(["https://t.example/a?page=1", "https://t.example/a?page=2", "https://t.example/a?page=3"])
    urls = generate_category_page_urls("https://t.example/b", p, max_pages=3)
    assert len(urls) == 3
    assert urls[1].endswith("page=2")
