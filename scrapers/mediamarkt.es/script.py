# requirements: playwright
import asyncio, json, sys
from playwright.async_api import async_playwright

SEL_CONTAINER = "div.sc-ee634e24-0"
SEL_NOMBRE    = "div.sc-a332ac2c-0"
SEL_PRECIO    = "div.mms-ui-jciMSz"

BASE = "https://www.mediamarkt.es"

async def extract_products(page):
    """Llamada por el worker de KingStar con la página Playwright activa."""
    productos = []
    containers = await page.query_selector_all(SEL_CONTAINER) if SEL_CONTAINER else []
    scope = containers if containers else [page]
    for el in scope:
        nombre = precio = imagen = url = ""
        if SEL_NOMBRE:
            n = await el.query_selector(SEL_NOMBRE)
            if n: nombre = (await n.inner_text()).strip()
        if SEL_PRECIO:
            p = await el.query_selector(SEL_PRECIO)
            if p: precio = (await p.inner_text()).strip()
        img = await el.query_selector("img[src]")
        if img: imagen = await img.get_attribute("src") or ""
        a = await el.query_selector("a[href]")
        if a:
            href = await a.get_attribute("href") or ""
            url = href if href.startswith("http") else BASE + href
        if nombre or precio:
            productos.append({"nombre": nombre, "precio": precio,
                              "imagen": imagen, "url": url})
    return productos

async def _main():
    if len(sys.argv) < 2:
        print(json.dumps([]))
        return
    url = sys.argv[1]
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage"]
        )
        page = await browser.new_page()
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)
        await page.wait_for_timeout(2000)
        prods = await extract_products(page)
        print(json.dumps(prods, ensure_ascii=False))
        await browser.close()

if __name__ == "__main__":
    asyncio.run(_main())
