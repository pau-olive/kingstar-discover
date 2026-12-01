"""
PASO 1: Abre Chrome visible para iniciar sesión en pccomponentes.com.
Las cookies se guardan con encriptación básica para que el scraper headless pueda leerlas.

Uso:
    python3 scripts/pccomp_login.py

Navega la web, inicia sesión, y cierra el navegador cuando termines.
"""
import subprocess, os

PROFILE_DIR = "/tmp/pccomp_profile"
os.makedirs(PROFILE_DIR, exist_ok=True)

print("Abriendo Chrome...")
print(f"Perfil: {PROFILE_DIR}")
print()
print("→ Inicia sesión en pccomponentes.com")
print("→ Navega unas páginas de productos")
print("→ Cierra el navegador cuando termines")
print()

subprocess.run([
    "/usr/bin/google-chrome",
    f"--user-data-dir={PROFILE_DIR}",
    "--password-store=basic",      # ← clave: encriptación simple para headless
    "--window-size=1400,900",
    "--no-first-run",
    "--no-default-browser-check",
    "https://www.pccomponentes.com/login",
])

print(f"\nListo. Perfil guardado en {PROFILE_DIR}")
