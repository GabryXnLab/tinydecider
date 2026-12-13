#!/usr/bin/env bash
# Prova end-to-end del gateway LLM contro provider finti (pronoia P6). Avvia i finti e un gateway di prova su porte libere,
# con stato e configurazione in un mktemp -d, lancia la sonda e ferma tutto per PID.
# Uso: e2e.sh [--passi a,b,c] [--dal-vivo]     (E2E_TENERE=1 non cancella la cartella temporanea)
# --dal-vivo: contro il servizio vivo (llm-ctl url), chiamate vere con chiamanti prova-* e la domanda fissa; scrive VIVO_JSON
# (predefinito ~/repos/pronoia/docs/p6/misure/vivo.json). Il passo carico gira prima, contro i finti.
# Esce con lo stato della sonda: 0 solo senza righe KO. 3 = manca il gateway; 2 = argomento sbagliato.
AQUI=$(cd "$(dirname "$0")" && pwd)
GW=$(cd "$AQUI/.." && pwd)
PASSI=""; VIVO=0
while [ $# -gt 0 ]; do
  case "$1" in
    --passi) PASSI="${2:-}"; shift 2 ;;
    --passi=*) PASSI="${1#--passi=}"; shift ;;
    --dal-vivo) VIVO=1; shift ;;
    -h|--help) sed -n '2,5p' "$0"; exit 0 ;;
    *) echo "e2e.sh: argomento sconosciuto: $1" >&2; exit 2 ;;
  esac
done
if [ "$VIVO" = 1 ]; then
  CTL="$GW/bin/llm-ctl"
  "$CTL" stato >/dev/null || { echo "e2e.sh --dal-vivo: il servizio non risponde (llm-ctl su)" >&2; exit 1; }
  CARICO=$("$0" --passi carico) || { echo "$CARICO"; echo "e2e.sh --dal-vivo: il passo carico è KO" >&2; exit 1; }
  echo "$CARICO"
  exec python3 "$AQUI/vivo.py" --llm-ctl "$CTL" --carico "$CARICO" \
    --out "${VIVO_JSON:-$HOME/repos/pronoia/docs/p6/misure/vivo.json}" --tetti "${TETTI:-$HOME/repos/pronoia/docs/p6/tetti.conf}"
fi
manca=()
[ -f "$GW/gateway.py" ] || manca+=("gateway.py")
[ -x "$GW/bin/llm-ctl" ] || manca+=("bin/llm-ctl")
if [ ${#manca[@]} -gt 0 ]; then
  echo "e2e.sh: in $GW manca: ${manca[*]} (voci p6-04…p6-07): niente da provare" >&2
  exit 3
fi

T=$(mktemp -d); PIDS=()
pulisci() {
  for p in "${PIDS[@]}"; do kill "$p" 2>/dev/null; done
  for p in "${PIDS[@]}"; do wait "$p" 2>/dev/null; done
  if [ -n "${E2E_TENERE:-}" ]; then echo "e2e.sh: tenuto $T" >&2; else rm -rf "$T"; fi
}
trap pulisci EXIT
trap 'exit 130' INT TERM

SONDA="python3 $AQUI/sonda.py"
FP=$($SONDA porta-libera); GP=$($SONDA porta-libera)
[ "$FP" != "$GP" ] || GP=$($SONDA porta-libera)
mkdir -p "$T/home" "$T/conf"

python3 "$AQUI/finti.py" --porta "$FP" >"$T/finti.log" 2>&1 & PIDS+=("$!")
$SONDA attendi "http://127.0.0.1:$FP/_finto/richieste" --secondi 10 || { echo "e2e.sh: i finti non partono (porta $FP)" >&2; exit 1; }

$SONDA config-prova --finti "http://127.0.0.1:$FP" --dir "$T/conf" --porta "$GP" || exit 1
export LLM_GATEWAY_HOME="$T/home" LLM_GATEWAY_URL="http://127.0.0.1:$GP" PYTHONUNBUFFERED=1
python3 "$GW/gateway.py" --config "$T/conf/gateway.yaml" --host 127.0.0.1 --porta "$GP" >"$T/gateway.log" 2>&1 & PIDS+=("$!")
$SONDA attendi "http://127.0.0.1:$GP/health" --secondi 15 || {
  echo "e2e.sh: il gateway non risponde su /health (porta $GP); ultime righe della sua uscita:" >&2; tail -n 20 "$T/gateway.log" >&2; exit 1; }

$SONDA esegui --base "http://127.0.0.1:$GP" --finti "http://127.0.0.1:$FP" --home "$T/home" \
  --llm-ctl "$GW/bin/llm-ctl" --log-gateway "$T/gateway.log" ${PASSI:+--passi "$PASSI"}
exit $?
