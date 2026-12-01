# pccomponentes.com — Scraper

## Tipo de sitio
Tienda de electrónica y componentes PC española. Protegida con **Cloudflare Enterprise** (modo Bot Fight + Turnstile interactivo). La IP del servidor de scraping está clasificada como datacenter y recibe challenge permanente.

## Problema con la plantilla inicial
La plantilla genérica (Playwright headless / requests) fallaba al 100%:
- CF detecta IPs de datacenter y lanza Turnstile interactivo que no se auto-resuelve
- Playwright headless tiene fingerprint conocido por CF
- `undetected-chromedriver` solo resuelve la huella JS, no el bloqueo de IP
- `curl_cffi` (spoofing TLS/JA3) tampoco sirve porque el bloqueo es a nivel de red, no de fingerprint

## Solución
**Chrome real + Tor como proxy SOCKS5** (`socks5://127.0.0.1:9050`):
- Tor proporciona una IP de salida que CF no tiene clasificada como datacenter
- UC (undetected-chromedriver) elimina las señales de automatización del navegador
- Xvfb (`:98`) simula pantalla real — CF detecta si Chrome está en modo headless
- **Sesión Chrome persistente**: una sola instancia para todas las URLs del worker. Esto es crítico porque:
  - El primer `driver.get()` puede tardar ~10s (Tor resolve + CF managed challenge)
  - Las URLs siguientes tardan ~7s porque el challenge ya está resuelto en la sesión
  - Relanzar Chrome por cada URL multiplica el tiempo x3 y aumenta las detecciones

Tor se arranca automáticamente si no está corriendo (`systemctl enable tor` ya configurado).

### Reset de Preferences
Chrome reescribe `Default/Preferences` a ~3GB al cerrar (por datos de extensiones/cuenta).
El script resetea este fichero a un JSON mínimo antes de cada arranque de Chrome para evitar crashes.

## Selectores CSS clave

| Campo     | Selector                        |
|-----------|---------------------------------|
| Contenedor producto | `div.container-iTDhwB` |
| Nombre    | `h3.product-card__title`        |
| Precio    | `span.priceBase-av5at_`         |
| Imagen    | `img.image-UbNt7e` → `img[src]` |
| URL       | `el.closest('a[href]')` via JS  |

## Dependencias del sistema
- `tor` — `sudo apt install tor && sudo systemctl enable tor`
- `xvfb` — `sudo apt install xvfb`
- `google-chrome` v147 en `/usr/bin/google-chrome`
- `undetected-chromedriver` 3.5.5

## Resultado validado
- **10/10 URLs** sin CF_BLOCK
- Media: **~7.5s/URL** (sesión persistente)
- Tested: 2026-05-01
