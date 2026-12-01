# Scraper: mediamarkt.es

## Tipo de sitio

Tienda de electrónica que renderiza sus páginas de categoría completamente con JavaScript (React/Next.js con clases generadas dinámicamente). Los selectores CSS usan nombres de clase con hash (`sc-ee634e24-0`, `sc-a332ac2c-0`, `mms-ui-jciMSz`), lo que significa que **pueden cambiar entre deploys**.

La página de listado carga los productos vía JS tras el domcontentloaded. Con `wait_until='domcontentloaded'` + 2s de espera adicional es suficiente — no hace falta esperar `networkidle`.

## Problema inicial y corrección

La plantilla de KingStar funcionó con los selectores correctamente desde el primer intento. Sin embargo, al probar contra el worker real de Open Profit (`/admin/test-scrape-script`), se detectó que las URLs de producto salían **relativas** (`/es/product/...`) en vez de absolutas.

**Corrección aplicada**: se añadió la constante `BASE = "https://www.mediamarkt.es"` y la lógica `url = href if href.startswith("http") else BASE + href`. Tras la corrección todos los campos salen correctos y absolutos.

## Selectores CSS clave

| Campo     | Selector                | Notas                                              |
|-----------|-------------------------|----------------------------------------------------|
| Contenedor | `div.sc-ee634e24-0`   | Un div por producto en el grid                     |
| Nombre    | `div.sc-a332ac2c-0`     | Dentro del contenedor, texto completo del producto |
| Precio    | `div.mms-ui-jciMSz`     | Devuelve el precio como número decimal (`1841.63`) |
| Imagen    | `img[src]`              | Primera imagen dentro del contenedor               |
| URL       | `a[href]`               | Primer enlace dentro del contenedor, ya absoluto   |

## Formato del precio

El selector de precio devuelve el número decimal directamente, ej: `"1841.63"`. No incluye el símbolo `€` ni separadores de miles. El normalize_json aplica `take_first_price` para limpiar cualquier texto extra si lo hubiera en el futuro.

## Particularidades

- Las URLs de productos ya son absolutas (`https://www.mediamarkt.es/es/product/...`).
- Las imágenes van a `assets.mmsrg.com` con parámetros de resize ya incluidos.
- Cada página de listado devuelve exactamente **12 productos**.
- Las páginas inválidas (más allá del total de la categoría) devuelven 0 productos — el verify worker las marca como inválidas correctamente.
- El sitio no bloquea Playwright en modo Docker con la imagen `mcr.microsoft.com/playwright/python:v1.53.0-jammy`.

## Alerta de mantenimiento

Los selectores con hash (`sc-ee634e24-0`, etc.) son generados por CSS-in-JS y **pueden cambiar** si MediaMarkt hace un redeploy del frontend. Si el scraper deja de funcionar, inspeccionar el HTML actual y actualizar los tres selectores `SEL_*`.
