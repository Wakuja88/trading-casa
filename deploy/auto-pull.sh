#!/bin/bash
# Baja los cambios de GitHub. Si cambió el servidor, lo prueba antes de instalarlo y regresa a la versión anterior si no arranca.
set -euo pipefail
APP=${APP:-/opt/trading}; UNIT=${UNIT:-/etc/systemd/system/trading.service}; MAL=${MAL:-.git/rechazado}
VIVO=${VIVO:-http://127.0.0.1}; U=${U:-trading}; PRUEBA=${PRUEBA:-18099}
cd "$APP"
git fetch --quiet origin main
LOCAL=$(git rev-parse HEAD)
REMOTE=$(git rev-parse origin/main)
[ "$LOCAL" = "$REMOTE" ] && exit 0
[ "$(cat "$MAL" 2>/dev/null || true)" = "$REMOTE" ] && exit 0

CHANGED=$(git diff --name-only "$LOCAL" "$REMOTE")
RESUMEN="${LOCAL:0:7} -> ${REMOTE:0:7}: $(echo $CHANGED)"

# Responde bien la página y los escenarios (hasta 15 s)
sano() {
  python3 - "$1" <<'P'
import json, sys, time, urllib.request
abre = urllib.request.build_opener(urllib.request.ProxyHandler({})).open
for _ in range(15):
    time.sleep(1)
    try:
        abre(sys.argv[1] + "/", timeout=5).read()
        if isinstance(json.load(abre(sys.argv[1] + "/api/escenarios", timeout=5)), list):
            sys.exit(0)
    except Exception as e:
        error = e
print("No responde bien:", error)
sys.exit(1)
P
}
instala() {
  install -m 644 deploy/trading.service "$UNIT"
  systemctl daemon-reload
  systemctl restart trading
}

# Sin tubería: con pipefail, "echo | grep -q" a veces falla aunque sí haya coincidencia
if ! grep -qE '^(server\.py|deploy/trading\.service)$' <<< "$CHANGED"; then
  git reset --hard --quiet origin/main
  echo "Actualizado $RESUMEN"
  exit 0
fi

# 1. Prueba la versión nueva en otro puerto, con una carpeta de datos vacía
T=$(mktemp -d); PID=
trap '[ -z "$PID" ] || kill "$PID" 2>/dev/null || true; rm -rf "$T"' EXIT
git archive "$REMOTE" | tar x -C "$T"
mkdir "$T/datos"; chmod 755 "$T"; chown -R "$U" "$T"
setpriv --reuid="$U" --regid="$(id -g "$U")" --clear-groups env PORT="$PRUEBA" SITE_DIR="$T/site" DATA_DIR="$T/datos" python3 "$T/server.py" &
PID=$!
if ! sano "http://127.0.0.1:$PRUEBA" || ! kill -0 "$PID" 2>/dev/null; then
  echo "$REMOTE" > "$MAL"
  echo "El cambio ${REMOTE:0:7} no pasó la prueba. Sigue la versión anterior."
  exit 1
fi
kill "$PID"; PID=

# 2. Lo instala; si no arranca de verdad, regresa
git reset --hard --quiet "$REMOTE"
if instala && sano "$VIVO"; then
  rm -f "$MAL"
  echo "Actualizado $RESUMEN"
  echo "Servidor reiniciado"
else
  git reset --hard --quiet "$LOCAL"
  echo "$REMOTE" > "$MAL"
  instala || true
  echo "El cambio ${REMOTE:0:7} no arrancó. Regresé a la versión anterior."
  exit 1
fi
