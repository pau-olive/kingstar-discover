"""Anti-detection — subprocess Chrome + CDP + stealth patches.

Strategy (v6):
1. Launch real Chrome as a normal subprocess (no --enable-automation).
2. Connect Playwright via ``connect_over_cdp``.
3. **Inject comprehensive stealth patches** via ``context.add_init_script``
   and per-page CDP ``Page.addScriptToEvaluateOnNewDocument``.  These
   patches run BEFORE any page JavaScript (including Cloudflare) and clean
   up the detectable artifacts that Playwright's CDP connection creates
   (Runtime.addBinding globals, navigator.webdriver, etc.).
4. Provide ``navigate_with_cf_wait`` so workers can wait for Cloudflare
   challenges to resolve before continuing.
"""
from __future__ import annotations

import asyncio
import os
import re
import shutil
import socket
import subprocess
import sys

try:
  import psutil
except Exception:  # pragma: no cover - fallback only if dependency missing
  psutil = None


# ═══════════════════════════════════════════════════════════════════════════
#  STEALTH INIT SCRIPT
#  Runs in every new execution context BEFORE any page content (including
#  Cloudflare).  It patches the known detection vectors that Playwright's
#  CDP connection introduces.
# ═══════════════════════════════════════════════════════════════════════════
STEALTH_JS = r"""(() => {
  // ── navigator.webdriver → undefined ──────────────────────────────
  try {
    Object.defineProperty(navigator, 'webdriver', {
      get: () => undefined, configurable: true,
    });
  } catch (_) {}

  // ── Clean automation-related window globals ──────────────────────
  // Playwright's Runtime.addBinding creates window properties like
  // __playwright_binding__, __pw_*, cdc_*, etc.  We delete them so
  // Cloudflare's client-side JS cannot find them.
  const _autoPatterns = [
    '__playwright', '__pw', 'cdc_', '__webdriver', '__driver',
    '__selenium', '__fxdriver', '_phantom', 'callPhantom',
    '__phantomas', 'domAutomation', 'domAutomationController',
    '_Recaptcha',
  ];
  function _clean() {
    try {
      for (const key of Object.getOwnPropertyNames(window)) {
        const lk = key.toLowerCase();
        if (_autoPatterns.some(p => lk.includes(p.toLowerCase()))) {
          try { delete window[key]; } catch (_) {
            try { window[key] = undefined; } catch (__) {}
          }
        }
      }
    } catch (_) {}
  }
  _clean();
  // Re-clean after microtask + short delays (catches late injections)
  Promise.resolve().then(_clean);
  setTimeout(_clean, 0);
  setTimeout(_clean, 50);
  setTimeout(_clean, 150);

  // NOTE: we intentionally do NOT proxy Object.getOwnPropertyNames.
  // Overriding it can break page JavaScript (Carrefour, etc.) and some
  // WAFs detect the proxy itself.  The delete + timeout cleanup above
  // is sufficient.

  // ── Permissions.query: notification permission ───────────────────
  try {
    const _origQuery = navigator.permissions.query.bind(navigator.permissions);
    navigator.permissions.query = (params) =>
      params.name === 'notifications'
        ? Promise.resolve({ state: Notification.permission })
        : _origQuery(params);
    navigator.permissions.query.toString = () =>
      'function query() { [native code] }';
  } catch (_) {}

  // ── navigator.languages ──────────────────────────────────────────
  try {
    Object.defineProperty(navigator, 'languages', {
      get: () => ['es-ES', 'es', 'en-US', 'en'],
      configurable: true,
    });
  } catch (_) {}

  // ── chrome.app / chrome.csi / chrome.loadTimes ───────────────────
  // Real Chrome always exposes these; ensure they exist.
  try {
    if (window.chrome) {
      if (!window.chrome.app) {
        window.chrome.app = {
          isInstalled: false,
          InstallState: {
            DISABLED: 'disabled',
            INSTALLED: 'installed',
            NOT_INSTALLED: 'not_installed',
          },
          RunningState: {
            CANNOT_RUN: 'cannot_run',
            READY_TO_RUN: 'ready_to_run',
            RUNNING: 'running',
          },
        };
      }
      window.chrome.csi = window.chrome.csi || (() => ({}));
      window.chrome.loadTimes = window.chrome.loadTimes || (() => ({}));
    }
  } catch (_) {}

  // ── iframe contentWindow: propagate webdriver patch ──────────────
  try {
    const _iframeDesc = Object.getOwnPropertyDescriptor(
      HTMLIFrameElement.prototype, 'contentWindow'
    );
    if (_iframeDesc && _iframeDesc.get) {
      const _origIframeGet = _iframeDesc.get;
      Object.defineProperty(HTMLIFrameElement.prototype, 'contentWindow', {
        get: function () {
          const w = _origIframeGet.call(this);
          try {
            Object.defineProperty(w.navigator, 'webdriver', {
              get: () => undefined, configurable: true,
            });
          } catch (_) {}
          return w;
        },
        configurable: true,
      });
    }
  } catch (_) {}

  // ── Plugin / mimeType length (Chromium headless has 0) ──────────
  // Real Chrome always reports ≥ 1 plugin.  With real Chrome subprocess
  // this is already correct, but we guard against edge cases.
  try {
    if (navigator.plugins.length === 0) {
      Object.defineProperty(navigator, 'plugins', {
        get: () => [1, 2, 3, 4, 5],
        configurable: true,
      });
    }
  } catch (_) {}

  // ── WebGL vendor/renderer — leave real Chrome values alone ──────
  // (only needed for headless Chromium, which reports "Google SwiftShader")

  // ── navigator.hardwareConcurrency ────────────────────────────────
  // WAFs flag values of 2 (Chromium default in sandboxed envs) as bots.
  try {
    const hc = navigator.hardwareConcurrency;
    if (!hc || hc < 4) {
      Object.defineProperty(navigator, 'hardwareConcurrency', {
        get: () => 8, configurable: true,
      });
    }
  } catch (_) {}

  // ── navigator.deviceMemory ───────────────────────────────────────
  // Headless reports undefined or 0.5; real desktop machines report ≥ 4.
  try {
    if (!navigator.deviceMemory || navigator.deviceMemory < 2) {
      Object.defineProperty(navigator, 'deviceMemory', {
        get: () => 8, configurable: true,
      });
    }
  } catch (_) {}

  // ── navigator.connection (NetworkInformation) ────────────────────
  // Absent in headless — its absence is a strong bot signal.
  try {
    if (!navigator.connection) {
      const conn = {
        downlink: 10,
        effectiveType: '4g',
        rtt: 50,
        saveData: false,
        onchange: null,
        addEventListener: () => {},
        removeEventListener: () => {},
        dispatchEvent: () => true,
      };
      Object.defineProperty(navigator, 'connection', {
        get: () => conn, configurable: true,
      });
    }
  } catch (_) {}

  // ── screen.colorDepth / screen.pixelDepth ───────────────────────
  // Headless often exposes 24 already, but some CDPs report lower values.
  try {
    if (screen.colorDepth < 24) {
      Object.defineProperty(screen, 'colorDepth', { get: () => 24, configurable: true });
    }
    if (screen.pixelDepth < 24) {
      Object.defineProperty(screen, 'pixelDepth', { get: () => 24, configurable: true });
    }
  } catch (_) {}

  // ── window.chrome — runtime presence check ───────────────────────
  // Perimeterx and similar WAFs test window.chrome.runtime.id and
  // window.chrome.runtime.connect.  Ensure they are callable.
  try {
    if (window.chrome && !window.chrome.runtime) {
      window.chrome.runtime = {
        id: undefined,
        connect: () => ({}),
        sendMessage: () => {},
        onMessage: { addListener: () => {}, removeListener: () => {} },
      };
    }
  } catch (_) {}

  // ── Error stack source detection ─────────────────────────────────
  // Some WAFs create an Error and inspect its .stack for "puppeteer",
  // "playwright", "selenium" strings.  Patch the prototype getter instead of
  // replacing the constructor — replacing with an ES6 class breaks sites that
  // call Error(...) without 'new' (valid for native Error, illegal for classes).
  try {
    const _badWords = ['puppeteer', 'playwright', 'selenium', 'webdriver', 'cdp'];
    const _origStackDesc = Object.getOwnPropertyDescriptor(Error.prototype, 'stack');
    if (_origStackDesc && _origStackDesc.get) {
      Object.defineProperty(Error.prototype, 'stack', {
        get: function () {
          const s = _origStackDesc.get.call(this) || '';
          return _badWords.reduce(
            (acc, w) => acc.replace(new RegExp(w, 'gi'), 'Chrome'),
            s
          );
        },
        configurable: true,
      });
    }
  } catch (_) {}

  // ── outerHeight / outerWidth — must be ≥ innerHeight / innerWidth ─
  // Headless Chrome sets outer == inner; real Chrome adds window chrome (tabs, etc.)
  try {
    if (window.outerHeight === window.innerHeight) {
      const _addH = 74;  // tabs + address bar
      Object.defineProperty(window, 'outerHeight', {
        get: () => window.innerHeight + _addH, configurable: true,
      });
    }
    if (window.outerWidth === window.innerWidth) {
      Object.defineProperty(window, 'outerWidth', {
        get: () => window.innerWidth + 0, configurable: true,
      });
    }
  } catch (_) {}

  // ── navigator.maxTouchPoints ─────────────────────────────────────
  // Desktop Chrome reports 0; headless sometimes differs.  Keep consistent.
  try {
    if (navigator.maxTouchPoints === undefined || navigator.maxTouchPoints === null) {
      Object.defineProperty(navigator, 'maxTouchPoints', {
        get: () => 0, configurable: true,
      });
    }
  } catch (_) {}

  // ── document.hasFocus ────────────────────────────────────────────
  // Akamai Bot Manager checks hasFocus() — CDP sessions may not have
  // OS-level focus even when the window is visible.
  try {
    Object.defineProperty(document, 'hasFocus', {
      value: () => true,
      configurable: true, writable: true,
    });
  } catch (_) {}

  // ── navigator.getBattery ─────────────────────────────────────────
  // Absent in some automated contexts; WAFs use its absence as a signal.
  try {
    if (!navigator.getBattery) {
      navigator.getBattery = () => Promise.resolve({
        charging: true, chargingTime: 0, dischargingTime: Infinity,
        level: 1.0,
        addEventListener: () => {}, removeEventListener: () => {},
        dispatchEvent: () => true,
      });
    }
  } catch (_) {}

  // ── Keyboard / mouse event isTrusted spoofing ────────────────────
  // Akamai inspects isTrusted on events dispatched by automation.
  // We cannot retroactively change isTrusted (read-only, non-configurable
  // on real events) but we can ensure the property descriptor is intact.
  try {
    const _origIsTrustedDesc = Object.getOwnPropertyDescriptor(Event.prototype, 'isTrusted');
    if (_origIsTrustedDesc && !_origIsTrustedDesc.configurable) {
      // Already native — no action needed, guards against page overrides.
    }
  } catch (_) {}

  // ── CDP / ChromeDriver document artifacts ────────────────────────
  // Some WAFs (Akamai, PerimeterX) enumerate document properties looking
  // for $cdc_* or __driver_* keys injected by ChromeDriver / old Playwright.
  try {
    const _docBadPrefixes = ['$cdc_', '$chrome_asyncScriptInfo', '__driver_', '__webdriver_', '__fxdriver_'];
    for (const key of Object.getOwnPropertyNames(document)) {
      if (_docBadPrefixes.some(p => key.startsWith(p))) {
        try { delete document[key]; } catch (_) {}
      }
    }
  } catch (_) {}

  // ── navigator.mimeTypes / plugins — full-length objects ──────────
  // Ensure the objects are iterable and have a sensible length.
  try {
    if (typeof navigator.mimeTypes !== 'undefined' && navigator.mimeTypes.length === 0) {
      const fakeMimes = [
        { type: 'application/pdf', suffixes: 'pdf', description: 'Portable Document Format', enabledPlugin: null },
        { type: 'text/pdf', suffixes: 'pdf', description: 'Portable Document Format', enabledPlugin: null },
      ];
      Object.defineProperty(navigator, 'mimeTypes', {
        get: () => Object.assign(fakeMimes, { length: fakeMimes.length, item: (i) => fakeMimes[i], namedItem: () => null }),
        configurable: true,
      });
    }
  } catch (_) {}
})();
"""


# ═══════════════════════════════════════════════════════════════════════════
#  Locate system Chrome
# ═══════════════════════════════════════════════════════════════════════════
_CHROME_PATHS = [
    # Windows
    os.path.join(os.environ.get("PROGRAMFILES", ""), "Google", "Chrome", "Application", "chrome.exe"),
    os.path.join(os.environ.get("PROGRAMFILES(X86)", ""), "Google", "Chrome", "Application", "chrome.exe"),
    os.path.join(os.environ.get("LOCALAPPDATA", ""), "Google", "Chrome", "Application", "chrome.exe"),
    # Linux
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/snap/bin/chromium",
    "/usr/local/bin/google-chrome",
    # macOS
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
]


def _find_chrome_exe() -> str | None:
    for p in _CHROME_PATHS:
        if p and os.path.isfile(p):
            return p
    # Last resort: PATH lookup
    for name in ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return None


def _has_system_chrome() -> bool:
    return _find_chrome_exe() is not None


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ═══════════════════════════════════════════════════════════════════════════
#  Profile directory
# ═══════════════════════════════════════════════════════════════════════════
def _profile_dir(suffix: str = "default") -> str:
    """Return (and create) a per-worker profile directory.

    Using a distinct *suffix* per worker type ensures that two workers
    that try to open a browser concurrently (e.g. plan picker + discover)
    never share the same Chrome profile directory and therefore never block
    each other with a filesystem lock.
    """
    root = os.environ.get("KINGSTAR_PROFILE_DIR") or os.path.join(
        os.environ.get("LOCALAPPDATA", os.path.expanduser("~")), "KingStarDiscover"
    )
    base = os.path.join(root, f"browser_profile_{suffix}")
    os.makedirs(base, exist_ok=True)
    return base


def _cleanup_profile_locks(profile_dir: str) -> None:
    """Best-effort cleanup for stale Chromium lock files in a profile."""
    try:
      for name in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
        path = os.path.join(profile_dir, name)
        try:
          if os.path.exists(path):
            os.remove(path)
        except Exception:
          pass
    except Exception:
      pass


def _terminate_process_tree(pid: int | None, timeout: float = 5.0) -> None:
  if not pid:
    return

  if sys.platform.startswith("win"):
    try:
      subprocess.run(
        ["taskkill", "/PID", str(pid), "/T", "/F"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
      )
    except Exception:
      pass

  if psutil is None:
    return

  try:
    root = psutil.Process(pid)
  except psutil.Error:
    return

  targets = root.children(recursive=True)
  targets.append(root)

  for proc in reversed(targets):
    try:
      proc.terminate()
    except psutil.Error:
      pass

  _gone, alive = psutil.wait_procs(targets, timeout=timeout)
  for proc in alive:
    try:
      proc.kill()
    except psutil.Error:
      pass
  if alive:
    psutil.wait_procs(alive, timeout=timeout)


def _bring_proc_to_front(pid: int | None) -> None:
  """Windows-only: find the main window of *pid* and raise it above all
  other OS windows.  Safe no-op on non-Windows or if anything fails.

  ``page.bring_to_front()`` only activates the tab *within* Chrome via CDP;
  it does NOT raise Chrome's OS window above the PyQt app window.
  This function does the OS-level raise using ctypes.
  """
  if not pid or sys.platform != "win32":
    return
  try:
    import ctypes
    import ctypes.wintypes as wt

    u32 = ctypes.windll.user32  # type: ignore[attr-defined]
    found: list = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wt.HWND, wt.LPARAM)  # type: ignore[misc]
    def _enum_cb(hwnd, _lparam):
      pid_buf = wt.DWORD(0)
      u32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_buf))
      if pid_buf.value == pid and u32.IsWindowVisible(hwnd):
        found.append(hwnd)
        return False   # stop enumeration after first match
      return True

    u32.EnumWindows(_enum_cb, 0)
    if found:
      hwnd = found[0]
      u32.ShowWindow(hwnd, 9)       # SW_RESTORE (un-minimizes if needed)
      u32.SetForegroundWindow(hwnd)
  except Exception:
    pass


# ═══════════════════════════════════════════════════════════════════════════
#  Cookie-accept helper
# ═══════════════════════════════════════════════════════════════════════════
ACCEPT_COOKIES_JS = """
(function() {
    var sels = [
        'button#onetrust-accept-btn-handler',
        'button[id*="accept"]',
        'button[id*="cookie"]',
        'button[class*="accept"]',
        'button[class*="consent"]',
        'a[id*="accept"]',
        '[data-testid*="accept"]',
        '[aria-label*="aceptar" i]',
        '[aria-label*="accept" i]',
    ];
    for (var i = 0; i < sels.length; i++) {
        try {
            var btn = document.querySelector(sels[i]);
            if (btn && btn.offsetParent !== null) { btn.click(); return true; }
        } catch(e) {}
    }
    return false;
})();
"""


# ═══════════════════════════════════════════════════════════════════════════
#  Cloudflare detection + wait
# ═══════════════════════════════════════════════════════════════════════════
_CF_SIGNATURES = [
    "challenges.cloudflare.com",
    "managed_challenge",
    "Error 1015",
    "Error 1020",
]

# Signatures for non-Cloudflare anti-bot/challenge pages. We only match
# when multiple strong tokens are present to avoid false positives.
_ANTIBOT_GROUPS: dict[str, list[str]] = {
    "pccomponentes": [
        "verificacion de seguridad en curso",
        "servicio de seguridad",
        "protegerse contra bots maliciosos",
        "verifica que usted no es un bot",
    ],
    "indealo": [
        "sorry! something has gone wrong",
        "browser is updated to the latest version",
        "please reach out to our customer care",
        "reference id",
    ],
    "generic_waf": [
        "verify you are human",
        "security check",
        "checking if the site connection is secure",
        "ddos protection",
        "datadome",
        "perimeterx",
        "incapsula",
    ],
}

_INDEALO_REFERENCE_ID_RE = re.compile(
    r"reference\s+id\s+[0-9a-f]+\.[0-9]+\.[0-9a-f]+",
    re.IGNORECASE,
)


def _normalize_page_text(html: str) -> str:
    # Lower + collapse spaces to make phrase matching resilient.
    return re.sub(r"\s+", " ", html).strip().lower()


def _contains_group(text: str, group_name: str, min_hits: int = 2) -> bool:
    tokens = _ANTIBOT_GROUPS.get(group_name, [])
    hits = 0
    for token in tokens:
        if token in text:
            hits += 1
            if hits >= min_hits:
                return True
    return False


async def detect_antibot_challenge(page) -> tuple[bool, str]:
    """Return (is_blocked, reason) for anti-bot/challenge pages.

    Uses robust signature groups instead of generic single keywords (like
    "captcha") to keep false positives low on real product pages.
    """
    try:
        html = await page.content()
    except Exception:
        return False, ""

    text = _normalize_page_text(html)

    if _contains_group(text, "pccomponentes", min_hits=2):
        return True, "security_verification"

    if _contains_group(text, "indealo", min_hits=2) or _INDEALO_REFERENCE_ID_RE.search(text):
        return True, "reference_id_block"

    if any(sig.lower() in text for sig in _CF_SIGNATURES):
        # Many sites embed Cloudflare Turnstile widgets (loading scripts from
        # challenges.cloudflare.com) on perfectly normal pages — Decathlon does this.
        # Only declare a real CF block if the page title also matches a known
        # CF challenge title.  This eliminates the false positive that caused the
        # worker to freeze for 45 s on every category navigation.
        try:
            title = (await page.title()).lower()
        except Exception:
            title = ""
        _cf_challenge_titles = [
            "just a moment", "checking your browser",
            "comprobando su navegador", "attention required",
            "error 1015", "error 1020",
        ]
        if any(t in title for t in _cf_challenge_titles):
            return True, "cloudflare"
        # Signature found but page title looks normal → Turnstile embed, not a
        # challenge page.  Fall through to the generic WAF check.

    # Keep generic WAF signatures strict: require at least 2 strong tokens.
    if _contains_group(text, "generic_waf", min_hits=2):
        return True, "waf_challenge"

    return False, ""


async def _is_cloudflare_challenge(page) -> bool:
    """Return True if the page is currently showing a Cloudflare challenge."""
    try:
        # Check title first — CF challenge pages have very specific titles
        title = (await page.title()).lower()
        cf_titles = ["just a moment", "checking your browser", "comprobando su navegador"]
        if any(t in title for t in cf_titles):
            return True
        # Check URL — CF challenges redirect to cloudflare.com
        url = (page.url or "").lower()
        if "cloudflare.com" in url:
            return True
    except Exception:
        pass
    blocked, reason = await detect_antibot_challenge(page)
    return blocked and reason == "cloudflare"


async def navigate_with_cf_wait(page, url: str, *,
                                 nav_timeout: int = 30_000,
                                 cf_timeout: int = 45) -> None:
    """Navigate to *url* and, if Cloudflare appears, wait up to *cf_timeout*
    seconds for the challenge to resolve.

    Workers should call this instead of ``page.goto()`` for the first
    navigation to a domain.  If Cloudflare never resolves the page is
    left as-is (caller can check ``_is_cloudflare_challenge``).
    """
    last_error: Exception | None = None
    navigated = False
    for _ in range(2):
      try:
        await page.goto(url, wait_until="domcontentloaded", timeout=nav_timeout)
        navigated = True
        break
      except Exception as exc:
        last_error = exc
        await asyncio.sleep(0.5)

    if not navigated:
      current = str(getattr(page, "url", "") or "").strip().lower()
      if not current or current == "about:blank":
        if last_error is not None:
          raise last_error
        raise RuntimeError("No se pudo navegar a la URL inicial")

    # Quick check — most pages won't have CF
    if not await _is_cloudflare_challenge(page):
        return

    # Wait for the challenge to auto-resolve
    for _i in range(cf_timeout):
        await asyncio.sleep(1)
        if not await _is_cloudflare_challenge(page):
            return
    # If we reach here, CF is still blocking.  Leave the page — caller
    # will see it in the content and can decide what to do.


# ═══════════════════════════════════════════════════════════════════════════
#  BrowserSession wrapper
# ═══════════════════════════════════════════════════════════════════════════
class BrowserSession:
    """Thin wrapper returned by ``launch_browser_session``.

    Attributes
    ----------
    context : BrowserContext  — the default browser context.
    process : subprocess.Popen | None — Chrome subprocess (None for fallback).
    """

    def __init__(self, browser, context, process):
        self._browser = browser
        self.context = context
        self.process = process

    @property
    def pages(self):
        return self.context.pages

    async def new_page(self):
        return await self.context.new_page()

    async def close(self):
      """Gracefully shut down browser + subprocess."""
      try:
        await self._browser.close()
      except Exception:
        pass
      if self.process:
        _terminate_process_tree(getattr(self.process, "pid", None))


# ═══════════════════════════════════════════════════════════════════════════
#  Main launch function
# ═══════════════════════════════════════════════════════════════════════════
async def launch_browser_session(pw, *, profile_suffix: str = "default") -> BrowserSession:
    """Launch real system Chrome via subprocess, connect over CDP, and
    apply stealth patches so Cloudflare Turnstile cannot detect automation.

    Falls back to Playwright's bundled Chromium when Google Chrome is absent.

    Args:
        profile_suffix: Appended to the profile directory name so that
            different workers (plan / discover / verify) never share
            the same Chrome profile and never block each other.
    """
    # KINGSTAR_BROWSER=chromium fuerza el Chromium de Playwright (sin perfil
    # persistente ni Chrome del sistema). El modo demo lo activa por defecto.
    if os.environ.get("KINGSTAR_BROWSER", "").strip().lower() == "chromium":
        chrome_exe = None
    else:
        chrome_exe = _find_chrome_exe()

    if chrome_exe:
        port = _find_free_port()
        profile = _profile_dir(profile_suffix)
        _cleanup_profile_locks(profile)

        # Launch Chrome exactly like a user would, plus remote-debugging.
        # IMPORTANT: do NOT add flags that strip normal Chrome features
        # (e.g. --disable-background-networking) — WAFs detect the
        # abnormal fingerprint and 403-block API calls.
        # Only run headless when there is no display (Linux server without X11/Wayland).
        # On Windows and on Linux with a display, Chrome must be visible so the user
        # can interact with the overlay (PlanWorker) and see what is happening.
        _no_display = (
            sys.platform != "win32"
            and not os.environ.get("DISPLAY")
            and not os.environ.get("WAYLAND_DISPLAY")
        )
        _chrome_args = [
            chrome_exe,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            "--lang=es-ES",
            "--window-size=1280,900",
            "--window-position=40,40",
        ]
        if _no_display:
            _chrome_args.append("--headless=new")
            _chrome_args.append("--no-sandbox")
            _chrome_args.append("--disable-dev-shm-usage")

        proc = subprocess.Popen(
            _chrome_args,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # Wait for the CDP endpoint to become available
        browser = None
        for _ in range(40):          # up to 20 s
            try:
                browser = await pw.chromium.connect_over_cdp(
                    f"http://127.0.0.1:{port}"
                )
                break
            except Exception:
                await asyncio.sleep(0.5)

        if not browser:
          # Do not hard-fail here; if local Chrome is busy/locked we continue
          # with the bundled Chromium fallback so the workflow can proceed.
          _terminate_process_tree(getattr(proc, "pid", None))
        else:
          contexts = browser.contexts
          context = contexts[0] if contexts else await browser.new_context()

          # ── Inject stealth patches ────────────────────────────────────
          # 1. Context-level init script (covers all future pages/frames)
          await context.add_init_script(STEALTH_JS)

          # 2. Per-page CDP injection for pages that already exist
          #    (the about:blank tab Chrome opened at start-up)
          for pg in context.pages:
              try:
                  cdp = await context.new_cdp_session(pg)
                  await cdp.send(
                      "Page.addScriptToEvaluateOnNewDocument",
                      {"source": STEALTH_JS},
                  )
                  # Also evaluate immediately on the current about:blank page
                  await cdp.send(
                      "Runtime.evaluate",
                      {"expression": STEALTH_JS, "returnByValue": True},
                  )
                  await cdp.detach()
              except Exception:
                  pass

          # Raise Chrome's OS window above all other windows (Windows-only).
          # page.bring_to_front() only activates the tab *within* Chrome;
          # _bring_proc_to_front() additionally moves the Chrome window
          # above the PyQt app via SetForegroundWindow.
          _bring_proc_to_front(proc.pid)
          return BrowserSession(browser, context, proc)

    # ── Fallback: Playwright bundled Chromium ─────────────────────────
    launch_args = [
        "--window-size=1280,900",
        "--window-position=40,40",
        # Language must match Accept-Language headers.
        "--lang=es-ES",
        "--no-first-run",
        "--no-default-browser-check",
        # Disable automation-specific Chrome features that WAFs fingerprint.
        "--disable-infobars",
        "--disable-notifications",
        # Prevent low-entropy fingerprint signals.
        "--force-device-scale-factor=1",
    ]

    # Fallback robusto sin perfiles persistentes (evita errores de locks).
    last_launch_error: Exception | None = None
    for _ in range(2):
        try:
            browser = await pw.chromium.launch(
                headless=True,
                args=launch_args,
            )
            context = await browser.new_context(
                viewport={"width": 1280, "height": 900},
                locale="es-ES",
                timezone_id="Europe/Madrid",
                color_scheme="light",
                # Real Chrome UA — removes "HeadlessChrome" which WAFs detect instantly
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0.0.0 Safari/537.36"
                ),
                # Realistic desktop HTTP headers.
                # NOTE: Upgrade-Insecure-Requests is intentionally omitted here.
                # Playwright applies extra_http_headers to ALL requests (including
                # cross-origin image subresources), which causes CDNs like MediaMarkt's
                # to reject the requests with a CORS error. Chrome only sends this
                # header on navigation requests natively, not on subresources.
                extra_http_headers={
                    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
                    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
                    "Accept-Encoding": "gzip, deflate, br",
                },
                # Realistic device metrics — desktop screen, 1:1 pixel ratio.
                device_scale_factor=1,
                is_mobile=False,
                has_touch=False,
            )
            await context.add_init_script(STEALTH_JS)
            return BrowserSession(browser=browser, context=context, process=None)
        except Exception as exc:
            last_launch_error = exc
            await asyncio.sleep(0.5)

    if last_launch_error is not None:
        raise last_launch_error
    raise RuntimeError("No se pudo iniciar Chromium en fallback")


# Backward-compat alias
launch_persistent_context = launch_browser_session


async def clear_browser_cache(page) -> None:
    """Clear browser disk/memory cache via CDP — frees RAM without restarting.
    Silent: never raises, safe to call between categories."""
    try:
        cdp = await page.context.new_cdp_session(page)
        await cdp.send("Network.clearBrowserCache")
        await cdp.detach()
    except Exception:
        pass


# ═══════════════════════════════════════════════════════════════════════════
#  Helpers
# ═══════════════════════════════════════════════════════════════════════════
async def get_or_create_page(session_or_context) -> "Page":
    """Return the first open page, or create one.

    Works with both BrowserSession and plain BrowserContext.
    """
    if isinstance(session_or_context, BrowserSession):
        ctx = session_or_context.context
    else:
        ctx = session_or_context
    pages = ctx.pages
    page = pages[0] if pages else await ctx.new_page()
    return page


async def accept_cookies(page):
    """Best-effort click on cookie-consent buttons."""
    try:
        await page.evaluate(ACCEPT_COOKIES_JS)
    except Exception:
        pass
