#!/usr/bin/env bash
# Kingstar Discover — API Server
# Arranca el servidor REST en el puerto 7420.
# Uso: ./INICIAR_API.sh [--port 7420] [--reload]

cd "$(dirname "$0")"
export KINGSTAR_WAL=1
exec python3 api_server.py "$@"
