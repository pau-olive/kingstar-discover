# Scraper: abacus.coop

Auditado y reescrito el 2026-10-01 (antes: tier 2, version 0, nunca verificado).

## Tipo de sitio

Cooperativa catalana (llibres, papereria, joguines) sobre Salesforce Commerce
Cloud (Demandware). **El listado llega renderizado en el HTML**: no hace falta
navegador. El scraper es ahora **tier 1 (httpx + BeautifulSoup)**.

## Fallos del script anterior y correcciones

| Fallo | Detalle | Corrección |
|---|---|---|
| Precio equivocado | `span.sales` a secas cogía el PRIMER bloque, que es `.priceblock.memberPrice` ("Preu Abacus", precio de socio). Ej. 38,30 € en vez de los 40,30 € que paga cualquiera. | Usar `.priceblock.standardPrice span.sales` (coincide siempre con `data-price`). |
| Scope sin acotar | `div.product-tile` suelto. En las categorías "landing" (p.ej. `/ca/llibres/novelles/juvenil`) no hay grid y devolvía 78 productos de carruseles de recomendación. | Scope a `div.product-grid div.product-tile`; carrusel solo como último recurso si la página no tiene grid. |
| `asin`/`ean` inventados | La copia de `scripts/tier2/` sacaba `asin` con un regex `[-/](\d{5,})` sobre la URL → capturaba el id interno (`1604855`). No hay EAN/GTIN/ISBN en la web. | No se emite ni `ean` ni `asin`. |
| Paginación ciega | Sin `discover_listing_urls`: el worker pedía `?pageNo=81` en una categoría de 79 páginas → 200 OK con 0 productos. | `discover_listing_urls` lee `ul.pagination[data-count-pages]` y genera solo las páginas que existen. |
| `wait_for_timeout` | Causa del error histórico `Page.wait_for_timeout: Target page, context or browser has been closed`. | `extract_products` solo hace `page.content()`; no espera ni cierra la página. |

## Selectores

| Campo | Selector | Notas |
|---|---|---|
| Contenedor | `div.product-grid div.product-tile` | Fallback: `.search-container`, luego carrusel |
| Nombre | atributo `data-name` del tile | Completo, sin truncar (`a.link` como fallback) |
| Precio | `.priceblock.standardPrice span.sales` | Precio público. `del .strike-through` = PVP tachado |
| Imagen | `img.tile-image[data-src]` | Lazyload: el bueno es `data-src` |
| URL | `a.link[href]` | Relativa → absoluta |

## Precios: las tres variantes

1. Solo `standardPrice` + `<del>`: libros. `del` = PVP, `sales` = PVP −5 % → **sales**.
2. `memberPrice` + `standardPrice`: `memberPrice` es el precio de socio (naranja,
   16 px); `standardPrice` es el precio grande (31 px) que paga todo el mundo → **standardPrice**.
3. Solo `standardPrice`: precio único.

## Paginación

`?pageNo=N`, 24 productos por página. Total en `ul.pagination[data-count-pages]`.
Fuera de rango devuelve 200 con 0 productos. Verificado: página 1 y 2 no solapan.

## Particularidades

- `/sitemap.xml` no existe; el índice está en `/sitemap_index.xml`, y las categorías
  en `/sitemap_21-category.xml` (6870 URLs, `/ca/` y `/es/`).
- Las URLs de categoría son multinivel (`/ca/llibres/novelles/generes-literaris/...`),
  no `/ca/<categoria>`.
- `robots.txt` prohíbe `/ca/cerca` y `/es/busqueda`: no usar `?cgid=` como listado.
- No hay anti-bot: httpx con UA de navegador basta.
