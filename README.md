<p align="center"><img src="docs/cover.png" alt="KingStar Discover" width="100%"></p>

# KingStar Discover

App de escritorio y API REST para recorrer tiendas online con un navegador real y convertir sus categorías en listados de URLs y productos verificados (nombre, precio, imagen, EAN), pensada para quien tiene que dar de alta y mantener cientos de proveedores en un comparador de precios.

![Licencia MIT](https://img.shields.io/badge/licencia-MIT-38bdf8)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776ab)
![PyQt6](https://img.shields.io/badge/UI-PyQt6-41cd52)
![Estado](https://img.shields.io/badge/estado-funcional-0f172a)

## Qué hace

- **Flujo por fases para cada tienda**: Plan (selectores CSS y categorías semilla) -> Descubrimiento (recorre la paginación de cada categoría) -> Script (extractor de productos por tienda) -> Verificación (ejecuta el script sobre cada listado y marca qué URLs dan productos de verdad).
- **Navegador real con parches anti-detección**: lanza el Chrome del sistema como proceso normal, se conecta por CDP con Playwright e inyecta parches antes que el JavaScript de la página; espera a que se resuelvan los retos de Cloudflare. Si no hay Chrome, usa el Chromium de Playwright.
- **Detección automática de paginación**: a partir de las URLs visitadas deduce el patrón (`?page=N`, `?offset=24`, rutas `/p2`...) y genera el resto de páginas sin tener que pulsar "Siguiente".
- **Biblioteca de más de 500 scrapers por dominio** (`scripts/tier1..tier4`), clasificados por dificultad: HTML plano con httpx, Playwright, APIs internas de la tienda y Chrome real con pantalla para antibots duros. Incluye plantillas genéricas para Shopify, WooCommerce, PrestaShop, Magento y Shopware.
- **Editor de scripts con prueba en vivo** y reglas de normalización en JSON (limpiar nombres, extraer precios, EAN), exportación a Excel con imágenes y CSV.
- **API REST (FastAPI)** que expone todo el flujo para que otra herramienta o un agente de IA pueda dar de alta tiendas, lanzar workers y leer resultados sin abrir la interfaz.

## Capturas

Todas son capturas reales de la app en modo demo (datos inventados y una tienda local de ejemplo).

| Panel de proveedores | Proveedores finalizados con su log |
|---|---|
| ![Panel de proveedores](docs/screenshots/panel-proveedores.png) | ![Finalizados](docs/screenshots/panel-finalizados.png) |

| Editor de script con prueba real | URLs verificadas |
|---|---|
| ![Editor de script](docs/screenshots/editor-script.png) | ![URLs verificadas](docs/screenshots/urls-verificadas.png) |

| Tienda Demo local | API REST (Swagger) |
|---|---|
| ![Tienda Demo](docs/screenshots/tienda-demo.png) | ![Swagger](docs/screenshots/api-swagger.png) |

<p align="center"><img src="docs/screenshots/exportar.png" alt="Exportar" width="420"></p>

## Arquitectura

```mermaid
flowchart LR
    subgraph Clientes
        GUI["App de escritorio<br/>PyQt6 (main.py)"]
        API["API REST<br/>FastAPI (api_server.py)"]
    end
    RUN["api_runner.py<br/>workers sin ventana"]
    subgraph Workers
        PW["PlanWorker<br/>selectores y semillas"]
        DW["DiscoverWorker<br/>paginación"]
        VW["VerifyWorker<br/>script por tienda"]
    end
    BR["browser/anti_detect.py<br/>Chrome real + CDP + parches"]
    LIB["scripts/tier1..4<br/>500+ scrapers"]
    DB[("SQLite WAL<br/>state.db")]
    WEB["Tiendas online<br/>(o Tienda Demo local)"]
    OUT["Excel / CSV<br/>backend opcional"]

    GUI --> PW & DW & VW
    API --> RUN --> DW & VW
    PW & DW & VW --> BR --> WEB
    VW --> LIB
    PW & DW & VW --> DB
    GUI --> DB
    API --> DB
    VW --> OUT
```

- **Interfaz** (`ui/`): ventana principal con una tarjeta por proveedor, filtros por región y fase, log en vivo y diálogos para selectores, URLs, scripts y exportación.
- **Workers** (`workers/`): `QThread` con un bucle asyncio de Playwright dentro. La GUI los lanza en hilos; la API los lanza como procesos aparte con `api_runner.py` (una `QCoreApplication` sin ventana), así se pueden parar con un simple `kill`.
- **Navegador** (`browser/`): arranque de Chrome, parches anti-detección, espera de retos de Cloudflare y aceptación de cookies.
- **Datos** (`models/`): SQLite en modo WAL con proveedores, URLs descubiertas, semillas, estado del rastreo (para reanudar) y logs de los workers. Incluye reparación automática si la base de datos se corrompe.
- **Modo demo** (`demo/`): una tienda HTTP local con catálogo inventado y una base de datos aparte en `demo_data/`.

## Tecnologías

- Python 3.11, asyncio
- PyQt6 (interfaz de escritorio)
- Playwright (Chromium y Chrome real por CDP)
- FastAPI + Uvicorn (API REST con Swagger)
- SQLite en modo WAL
- httpx, BeautifulSoup + lxml (scrapers HTTP)
- openpyxl (exportación a Excel con imágenes)
- pytest
- PyInstaller (ejecutable para Windows, opcional)

## Puesta en marcha

### Requisitos

- Python 3.11 o superior.
- En Linux, las librerías de sistema de Qt (en Debian/Ubuntu: `sudo apt install libxcb-cursor0 libegl1`) si vas a abrir la ventana.
- Google Chrome es opcional: si está instalado se usa para tiendas con antibot; si no, se usa el Chromium de Playwright.

### Instalación

```bash
git clone https://github.com/pau-olive/kingstar-discover.git
cd kingstar-discover
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
python -m playwright install chromium
```

### Configuración

No hace falta configurar nada para el modo demo. Para uso real, copia `.env.example` a `.env`, ajusta lo que necesites y cárgalo antes de arrancar (la app lee variables de entorno, no el fichero):

```bash
cp .env.example .env
set -a; source .env; set +a
```

Variables principales: `KINGSTAR_DB_PATH` (base de datos), `KINGSTAR_PROFILE_DIR` (perfiles de Chrome), `KINGSTAR_BROWSER` (`chromium` para no usar el Chrome del sistema) y, solo si quieres publicar las URLs en un backend propio, `KS_DISCOVER_SERVER_URL`, `OPEN_PROFIT_USER` y `OPEN_PROFIT_PASSWORD`.

### Tests

```bash
pytest -q
```

### Modo demo (sin claves ni webs reales)

Con `KINGSTAR_DEMO=1` la app usa `demo_data/demo.db`, el Chromium de Playwright sin perfiles persistentes y no publica nada. Los datos son inventados: cinco proveedores ficticios en dominios `.example` y una **Tienda Demo** que se sirve en `http://127.0.0.1:8777` (puerto configurable con `KINGSTAR_DEMO_PORT`).

```bash
# 1. Crea la BD de demo y ejecuta los workers REALES (descubrimiento + verificación)
#    contra la Tienda Demo, en headless. Tarda entre 1 y 4 minutos según la máquina.
python -m demo.preparar --ejecutar

# 2. Abre la app de escritorio con esos datos
KINGSTAR_DEMO=1 python main.py

# 3. (Opcional) La API REST con los mismos datos: http://127.0.0.1:7420/docs
#    Para relanzar workers desde la API, deja la Tienda Demo en marcha en otra terminal.
python -m demo.tienda_demo
KINGSTAR_DEMO=1 python api_server.py --port 7420
```

Si abres la app sin haber hecho el paso 1, se siembra la BD de demo automáticamente (sin ejecutar los workers). Para ver la Tienda Demo en el navegador: `python -m demo.tienda_demo`. En Windows, define la variable con `set KINGSTAR_DEMO=1` antes de `python main.py`.

### Uso real

```bash
./INICIAR_KingStarDiscover.sh        # Linux: crea .venv, instala y abre la app
INICIAR_KingStarDiscover.bat         # Windows
./INICIAR_API.sh --port 7420         # solo la API REST
```

## Uso

**Desde la app**: "+ Añadir uno" (o "Importar lista") con la URL de la tienda, "Selectores" para marcar contenedor, nombre, precio e imagen sobre la propia web, "Continuar" para pasar de fase y "Excel" para exportar los productos verificados.

**Desde la API** (con los datos del modo demo; la Tienda Demo es el proveedor 6):

```bash
API=http://127.0.0.1:7420/api/v1

# Listar proveedores y contar URLs de la Tienda Demo
curl -s $API/providers
curl -s $API/providers/6/urls/count

# Relanzar el descubrimiento (Playwright) y seguir el progreso.
# El worker solo arranca en fase "discover": se vuelve a ella con PATCH.
curl -s -X PATCH $API/providers/6 -H 'content-type: application/json' \
  -d '{"phase": "discover", "crawl_state_json": "{}"}'
curl -s -X POST $API/providers/6/workers/discover/start
curl -s $API/providers/6/workers/status

# Validar un script de extracción antes de guardarlo
curl -s -X POST $API/script/validate -H 'content-type: application/json' \
  -d '{"code": "async def extract_products(page):\n    return []\n"}'

# Resultados finales con los productos extraídos
curl -s "$API/providers/6/urls?valid_only=true&limit=2"

# Alta de una tienda nueva (empieza en fase Plan; los selectores y semillas
# se guardan con POST /providers/{id}/plan/save)
curl -s -X POST $API/providers -H 'content-type: application/json' \
  -d '{"name": "Mi tienda", "url": "https://www.example.com"}'
```

El catálogo completo de endpoints está en `/api/v1/info` y en Swagger (`/docs`).

**Formato de un scraper** (`scripts/tierN/<dominio>.py`): una cabecera con requisitos y tier, y una función `async def extract_products(page)` que devuelve una lista de diccionarios con `nombre`, `precio`, `imagen`, `url` y opcionalmente `ean`. Hay un ejemplo completo y comentado en `demo/script_tienda_demo.py`.

## Estructura del repositorio

```
main.py                 App de escritorio (PyQt6)
api_server.py           API REST (FastAPI)
api_runner.py           Lanza workers sin ventana para la API
browser/                Chrome real + CDP, parches anti-detección, overlay de selección
workers/                Plan, descubrimiento, verificación, patrón de paginación, subida
models/                 SQLite (WAL, reparación) y modelo de proveedor
ui/                     Ventana principal, tarjetas y diálogos, tema oscuro
utils/                  Normalización, ejecución de scripts, exportación a Excel, rutas
scripts/                Biblioteca de scrapers por dominio (tier1..tier4) y _registry.json
scrapers/               Tres scrapers autónomos documentados (casos difíciles)
demo/                   Tienda Demo local, script de ejemplo y siembra de datos
tests/                  pytest (BD, normalización, paginación, scripts, Tienda Demo)
tools/                  Generador de capturas
docs/                   Portada y capturas
build_exe.bat, *.spec   Empaquetado para Windows con PyInstaller
```

## Decisiones técnicas

- **Chrome como proceso normal y Playwright por CDP**, en vez de `launch_persistent_context`. Un Chrome lanzado por Playwright lleva `--enable-automation` y otras señales que los WAF detectan al instante. Arrancarlo "como un usuario" y conectarse después por CDP, más un script que limpia `navigator.webdriver` y los globals que deja `Runtime.addBinding` antes de que cargue la página, fue lo que permitió pasar Cloudflare Turnstile sin servicios de pago.
- **Un perfil de Chrome por worker y proveedor** (`browser_profile_discover_<id>`, `verify_<id>`): las cookies y los retos resueltos se reutilizan entre ejecuciones y los workers en paralelo nunca se bloquean por el lock del perfil.
- **Paginación por patrón de URL**: después de recorrer dos o tres páginas pulsando "Siguiente", el worker deduce el parámetro y el paso (`page`, `offset`, `p`) y genera las demás directamente. Es varias veces más rápido y no depende de que el botón exista en todas las páginas.
- **Scrapers como ficheros sueltos con cabecera declarativa y tiers**: cada tienda es un `.py` independiente que se valida con `ast` antes de ejecutarlo, con una cabecera (`# requirements`, `# tier`) que decide cómo se lanza. Así una IA o una persona puede escribir y probar un scraper nuevo sin tocar la app, y los casos comunes se resuelven con plantillas genéricas por plataforma.
- **SQLite en WAL con reparación automática y estado de rastreo reanudable**: los workers escriben mucho y en paralelo; WAL evita los bloqueos y, si un corte deja la base de datos corrupta, se recupera al arrancar. El rastreo guarda en qué categoría y página iba para continuar donde se quedó.

## Estado y siguientes pasos

Funcional. Se usó en el día a día para dar de alta y verificar cientos de tiendas europeas; el modo demo reproduce el flujo completo contra una tienda local.

- La interfaz y los workers están pensados sobre todo para Windows con pantalla; en Linux sin pantalla el Chrome real se lanza en headless, lo que algunas tiendas con antibot detectan.
- La biblioteca de scrapers refleja el estado de las tiendas en octubre de 2026: las webs cambian y algunos scripts quedarán desfasados con el tiempo.
- La publicación de URLs está acoplada al backend propio del comparador (opcional y desactivada por defecto); falta abstraerla en un plugin de salida genérico.
- `ui/main_window.py` y `api_server.py` son grandes y merecen dividirse en módulos más pequeños.
- Faltan tests de los workers con navegador en CI (ahora se prueban a mano con `python -m demo.preparar --ejecutar`).

## Licencia

MIT. Consulta [LICENSE](LICENSE).

## Autor

Pau Olivé - https://pau-olive.github.io - https://github.com/pau-olive
