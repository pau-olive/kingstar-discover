# requirements: playwright
# tier: 2
# domain: 127.0.0.1
"""Script de scraping (formato B) para la Tienda Demo local.

Es el mismo formato que usan los scrapers reales de scripts/tierN/: la fase
de verificación llama a extract_products(page) sobre cada listado descubierto.
"""
import json
import re
from urllib.parse import urljoin


def _precio(texto: str) -> float | None:
    m = re.search(r"(\d+(?:[.,]\d{1,2})?)", texto or "")
    return float(m.group(1).replace(",", ".")) if m else None


async def extract_products(page):
    productos = []
    for card in await page.query_selector_all("li.product-card"):
        nombre = await card.query_selector("h3.product-name")
        precio = await card.query_selector("span.price")
        img = await card.query_selector("img")
        enlace = await card.query_selector("a[href]")
        productos.append({
            "nombre": (await nombre.inner_text()).strip() if nombre else "",
            "precio": _precio(await precio.inner_text()) if precio else None,
            "imagen": urljoin(page.url, await img.get_attribute("src") or "") if img else "",
            "url": urljoin(page.url, await enlace.get_attribute("href") or "") if enlace else "",
            "ean": await card.get_attribute("data-ean") or "",
            "sku": await card.get_attribute("data-sku") or "",
        })
    return productos


if __name__ == "__main__":
    import asyncio
    import sys

    from playwright.async_api import async_playwright

    async def _main(url):
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            page = await browser.new_page()
            await page.goto(url, wait_until="domcontentloaded")
            print(json.dumps(await extract_products(page), ensure_ascii=False, indent=2))
            await browser.close()

    asyncio.run(_main(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8777/c/auriculares"))
