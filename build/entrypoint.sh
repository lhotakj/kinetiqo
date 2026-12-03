#!/bin/bash
set -e
# entrypoint.sh

VERSION=$(cat /app/version.txt)
LOG_LEVEL="${LOG_LEVEL:-INFO}"
GUNICORN_LOG_LEVEL=$(printf '%s' "$LOG_LEVEL" | tr '[:upper:]' '[:lower:]')


# Logging functions
info() {
    printf "\033[0;32m[INFO]\033[0m %s\n"  "$1"
}

debug() {
    printf "\033[0;90m[DEBUG]\033[0m %s\n" "$1"
}

error() {
    printf "\033[0;31m[ERROR]\033[0m %s\n" "$1"
}

warn() {
    printf "\033[0;33m[WARN]\033[0m %s\n"  "$1"
}

echo "   _     _                   _"
echo "  | |   (_)              _  (_)"
echo "  | |  _ _ ____  _____ _| |_ _  ____  ___"
echo "  | |_/ ) |  _ \| ___ (_   _) |/ _  |/ _ \ "
echo "  |  _ (| | | | | ____| | |_| | |_| | |_| |"
echo "  |_| \_)_|_| |_|_____)  \__)_|\__  |\___/ "
echo "                                  |_|      "
echo ""
info " Starting Kinetiqo v.${VERSION} ..."
info " Gunicorn log level: ${GUNICORN_LOG_LEVEL}"

PYTHON_PATH="/usr/local/bin/python"

info "Check Python version"
$PYTHON_PATH --version

info "Check version"
$PYTHON_PATH /app/kinetiqo.py version

info "Flight check"
$PYTHON_PATH /app/kinetiqo.py flightcheck

info "Running pre-migration backup verification and database migrations..."
$PYTHON_PATH /app/kinetiqo.py migrate

# ---------------------------------------------------------------------------
# Background in-app DB-locked sync scheduler (replaces OS cron)
# ---------------------------------------------------------------------------
if [[ "${ENABLE_SCHEDULER:-1}" =~ ^(1|true|yes)$ ]]; then
  info "Starting Kinetiqo in-app sync scheduler in background..."
  $PYTHON_PATH /app/kinetiqo.py scheduler &
  info "In-app sync scheduler started (PID $!)"
else
  debug "In-app sync scheduler disabled (ENABLE_SCHEDULER is 0)"
fi

# ---------------------------------------------------------------------------
# Background Model Context Protocol (MCP) server
# ---------------------------------------------------------------------------
if [[ "${ENABLE_MCP:-0}" =~ ^(1|true|yes)$ ]]; then
  MCP_PORT="${MCP_PORT:-8000}"
  MCP_HOST="${MCP_HOST:-0.0.0.0}"
  MCP_TRANSPORT="${MCP_TRANSPORT:-sse}"
  info "Starting Kinetiqo MCP server in background (${MCP_TRANSPORT} on ${MCP_HOST}:${MCP_PORT}/sse)..."
  $PYTHON_PATH /app/kinetiqo.py mcp --transport "${MCP_TRANSPORT}" --host "${MCP_HOST}" --port "${MCP_PORT}" &
  info "Kinetiqo MCP server started (PID $!)"
else
  debug "MCP server disabled (ENABLE_MCP is 0 or unset)"
fi

export GARMINTOKENS="${GARMINTOKENS:-/tmp/kinetiqo-garmintokens}"
mkdir -p "$GARMINTOKENS"
chmod 700 "$GARMINTOKENS"

if [[ -z "${GARMIN_MCP_HTTP_TOKEN:-}" ]]; then
  GARMIN_MCP_HTTP_TOKEN=$($PYTHON_PATH -c "import secrets; print(secrets.token_urlsafe(32))")
  export GARMIN_MCP_HTTP_TOKEN
fi

if [[ "${1:-}" == "gunicorn" ]]; then
    export GUNICORN_CMD_ARGS="${GUNICORN_CMD_ARGS:+$GUNICORN_CMD_ARGS }--log-level ${GUNICORN_LOG_LEVEL}"
fi

# Execute the command passed to docker run
exec "$@"