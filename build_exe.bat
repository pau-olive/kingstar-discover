@echo off
title Compilar KingStar Discover
cd /d "%~dp0"

rem Usa el entorno virtual del proyecto (.venv). Cambia la ruta si usas otro.
set VENV=%~dp0.venv\Scripts
set PYTHON="%VENV%\python.exe"
set PIP="%VENV%\pip.exe"

echo ============================================
echo   KingStar Discover - Compilador EXE
echo ============================================
echo.

echo [1/3] Instalando PyInstaller...
%PIP% install pyinstaller
echo.

echo [2/3] Compilando ejecutable...
%PYTHON% -m PyInstaller ^
    --name "KingStarDiscover" ^
    --onefile ^
    --windowed ^
    --noconfirm ^
    --clean ^
    --icon "assets\kingstar.ico" ^
    --add-data "browser;browser" ^
    --add-data "models;models" ^
    --add-data "ui;ui" ^
    --add-data "workers;workers" ^
    --add-data "utils;utils" ^
    --add-data "demo;demo" ^
    --add-data "assets;assets" ^
    --hidden-import "PyQt6.QtWidgets" ^
    --hidden-import "PyQt6.QtCore" ^
    --hidden-import "PyQt6.QtGui" ^
    --hidden-import "PyQt6.sip" ^
    --hidden-import "playwright" ^
    --hidden-import "playwright.sync_api" ^
    --hidden-import "playwright.async_api" ^
    --hidden-import "aiohttp" ^
    main.py

echo.

if exist "dist\KingStarDiscover.exe" (
    echo [3/3] Copiando ejecutable...
    copy /Y "dist\KingStarDiscover.exe" "KingStarDiscover.exe" >nul
    echo.
    echo ============================================
    echo   EXITO - KingStarDiscover.exe creado
    echo ============================================
    echo.
    echo Ejecutable: %~dp0KingStarDiscover.exe
    echo.
    echo Creando acceso directo en el escritorio...
    %PYTHON% crear_acceso_directo.py
    echo.
    echo Todo listo. Puedes cerrar esta ventana.
) else (
    echo.
    echo ============================================
    echo   ERROR: No se pudo generar el EXE
    echo ============================================
    echo Revisa los errores arriba.
)

echo.
pause
