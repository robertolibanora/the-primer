#!/bin/sh
# Avvia (o riavvia) il backend di The Primer.
cd "$(dirname "$0")" || exit 1
PORT="${PRIMER_PORT:-8000}"

# 1. Ferma il backend già in esecuzione, se c'è.
OLD=$(pgrep -f "server/main.py")
if [ -n "$OLD" ]; then
  echo "Fermo il backend in esecuzione (PID $(echo $OLD | tr '\n' ' '))…"
  kill $OLD 2>/dev/null
  for _ in 1 2 3 4 5 6 7 8 9 10; do
    pgrep -f "server/main.py" >/dev/null || break
    sleep 0.5
  done
  pgrep -f "server/main.py" >/dev/null && kill -9 $(pgrep -f "server/main.py") 2>/dev/null
fi

# 2. Se la porta è ancora occupata da un altro programma, dillo e non toccarlo.
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "La porta $PORT è occupata da un altro programma:"
  lsof -nP -iTCP:"$PORT" -sTCP:LISTEN
  echo "Chiudilo oppure usa un'altra porta: PRIMER_PORT=8001 ./start.sh"
  exit 1
fi

# 3. Avvia.
if [ ! -x .venv/bin/python ]; then
  echo "Manca l'ambiente Python: python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
  exit 1
fi
IP=$(ipconfig getifaddr en0 2>/dev/null)
echo "The Primer → http://127.0.0.1:$PORT${IP:+   (dal telefono: http://$IP:$PORT)}"
echo "Ctrl+C per fermarlo, oppure rilancia ./start.sh per riavviarlo."
PRIMER_PORT="$PORT" exec .venv/bin/python server/main.py
