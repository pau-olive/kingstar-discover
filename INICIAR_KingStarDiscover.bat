@echo off
setlocal ENABLEEXTENSIONS
cd /d "%~dp0"

echo ============================================
echo         KingStar Discover
echo ============================================
echo.
if not exist ".venv" (
    echo [INFO] Creando entorno virtual...
    python -m venv .venv
    if errorlevel 1 (
        echo [ERROR] No se pudo crear el entorno virtual. Asegurate de tener Python instalado y en el PATH.
        pause
        exit /b 1
    )
)

echo [INFO] Activando entorno...
call .venv\Scripts\activate.bat

echo [INFO] Comprobando dependencias...
pip install -r requirements.txt -q

echo [INFO] Cerrando instancias anteriores...
taskkill /F /IM KingStarDiscover.exe >nul 2>nul
wmic process where "name='python.exe' and commandline like '%%main.py%%'" delete >nul 2>nul
wmic process where "name='pythonw.exe' and commandline like '%%main.py%%'" delete >nul 2>nul
timeout /t 2 /nobreak >nul

echo [INFO] Limpiando cache de bytecode...
for /r "%~dp0" %%f in (*.pyc) do del /f /q "%%f" >nul 2>nul
for /d /r "%~dp0" %%d in (__pycache__) do rd /s /q "%%d" >nul 2>nul

echo [INFO] Iniciando KingStar Discover...
python main.py

if errorlevel 1 (
    echo.
    echo [ERROR] Ocurrio un error durante la ejecucion.
    pause
)
exit /b 0