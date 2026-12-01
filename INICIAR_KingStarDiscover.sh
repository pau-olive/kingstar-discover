#!/bin/bash
cd "$(dirname "$0")"

mkdir -p logs
LOG_FILE="logs/app_$(date '+%Y-%m-%d_%H-%M-%S').log"

exec > >(tee -a "$LOG_FILE") 2>&1

echo "============================================"
echo "        KingStar Discover (Linux)"
echo "============================================"
echo "LOG: $LOG_FILE"
echo "Fecha: $(date)"
echo ""

if [ ! -d ".venv" ]; then
    echo "[INFO] Creando entorno virtual..."
    python3 -m venv .venv
    if [ $? -ne 0 ]; then
        echo "[ERROR] No se pudo crear el entorno virtual. Asegurate de tener python3-venv instalado."
        exit 1
    fi
fi

echo "[INFO] Activando entorno..."
source .venv/bin/activate

echo "[INFO] Python: $(python3 --version)"
echo "[INFO] Ruta: $(which python3)"
echo ""

echo "[INFO] Comprobando dependencias..."
pip install -r requirements.txt -q

echo "[INFO] Iniciando KingStar Discover..."
export KINGSTAR_WAL=1
python3 -u main.py
EXIT_CODE=$?

echo ""
echo "============================================"
echo "App terminada con código: $EXIT_CODE"
echo "Log guardado en: $LOG_FILE"
echo "============================================"
