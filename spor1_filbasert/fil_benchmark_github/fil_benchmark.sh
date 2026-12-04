#!/bin/bash
#
# fil_benchmark.sh (v2 - JSONL output)
#
# Tar opp tale, transkriberer med valgt Whisper-modell, og logger ETT
# JSON-objekt per opptak til en .jsonl-fil - én linje = ett komplett
# opptak, med tid + tekst + identitet samlet i samme rad.
#
# Felter som lagres per opptak:
#   tekst, maskinvare, modell, kvantisering, hash, melding_id,
#   gjentakelse, t_audio_end, t_inferens_start, t_inferens_slutt, lydlengde_ms
#
# Krever: jq, ffmpeg (for ffprobe), bc, pulseaudio-utils
#   sudo apt install -y jq ffmpeg bc pulseaudio-utils

set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODEL_DIR="$SCRIPT_DIR/models"
CLI_BIN="$SCRIPT_DIR/build/bin/whisper-cli"
RESULTS_DIR="$SCRIPT_DIR/resultater"
MASKINVARE=$(hostname)
JSONL_FILE="$RESULTS_DIR/lyduttak_resultater.jsonl"
AUDIO_FILE="${1:-/tmp/live_opptak.wav}"
SPRAAK="${SPRAAK:-no}"
PROMPT="${PROMPT:-$(cat "$SCRIPT_DIR/prompter/liste.txt")}"
STROMMODUS=$(cat /var/lib/nvpmodel/status 2>/dev/null | cut -d: -f2)
SERVER="${SERVER:-}"
if [ -n "$SERVER" ]; then INFERENS="${INFERENS:-server}"; else INFERENS="lokal"; fi
mkdir -p "$RESULTS_DIR"
touch "$JSONL_FILE"

# --- Finn tilgjengelige modeller ---
mapfile -t MODELS < <(find "$MODEL_DIR" -maxdepth 1 -name "ggml-*.bin" -exec basename {} \; | sort)

if [ ${#MODELS[@]} -eq 0 ]; then
    echo "Ingen modeller funnet i $MODEL_DIR"
    echo "Last ned en modell først, f.eks.: ./models/download-ggml-model.sh base"
    exit 1
fi

echo "=== Live Whisper-benchmark (JSONL) ==="
echo "Maskin: $MASKINVARE"
echo ""
echo "Velg modell:"
for i in "${!MODELS[@]}"; do
    echo "  $((i+1))) ${MODELS[$i]}"
done
read -p "Nummer: " VALG
INDEX=$((VALG-1))
VALGT_MODELL_NAVN="${MODELS[$INDEX]}"
VALGT_MODELL="$MODEL_DIR/$VALGT_MODELL_NAVN"

if [ ! -f "$VALGT_MODELL" ]; then
    echo "Ugyldig valg."
    exit 1
fi

# --- Finn kvantiseringsnivå fra filnavnet ---
if [[ "$VALGT_MODELL_NAVN" =~ -q([0-9]+_[0-9a-z]+)\.bin$ ]]; then
    KVANT="q${BASH_REMATCH[1]}"
else
    KVANT="full"
fi

# --- Regn ut hash av modellfilen (identifiserer nøyaktig hvilke vekter som brukes) ---
echo "Beregner modell-hash (kan ta litt tid for store modeller)..."
MODELL_HASH=$(sha256sum "$VALGT_MODELL" | awk '{print $1}')

echo ""
echo "Valgt modell:    $VALGT_MODELL_NAVN"
echo "Kvantisering:    $KVANT"
echo "Modell-hash:     ${MODELL_HASH:0:12}..."
echo ""
echo "Trykk 'k' for å starte opptak, 'k' igjen for å stoppe og transkribere."
echo "Trykk 'q' for å avslutte programmet."
echo ""

SISTE_MELDING_ID=""

while true; do
    read -n 1 -s -r -p "> " key
    echo ""

    if [ "$key" = "q" ]; then
        echo "Avslutter. Resultater i: $JSONL_FILE"
        break
    fi

    if [ "$key" = "k" ]; then

        # --- Spør om meldings-ID for dette opptaket ---
        if [ -z "$SISTE_MELDING_ID" ]; then
            read -p "Meldings-ID (f.eks. m1): " MELDING_ID
        else
            read -p "Meldings-ID (Enter for '$SISTE_MELDING_ID'): " INPUT_MELDING
            MELDING_ID="${INPUT_MELDING:-$SISTE_MELDING_ID}"
        fi
        SISTE_MELDING_ID="$MELDING_ID"

        echo "Tar opp... trykk 'k' igjen for å stoppe."
        if [ -z "$1" ]; then
            parecord --channels=1 --rate=16000 "$AUDIO_FILE" &
            REC_PID=$!
            read -n 1 -s -r
            kill -SIGINT $REC_PID 2>/dev/null
            wait $REC_PID 2>/dev/null
        fi

        T_AUDIO_END=$(date +%Y-%m-%dT%H:%M:%S.%3N)

        # --- Lydlengde i millisekunder ---
        LYDLENGDE_SEK=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$AUDIO_FILE")
        LYDLENGDE_MS=$(echo "$LYDLENGDE_SEK * 1000" | bc | awk '{printf "%d", $1}')

        # --- Regn ut gjentakelsesnummer for denne kombinasjonen ---
        EKSISTERENDE=$(jq -c --arg mid "$MELDING_ID" --arg mod "$VALGT_MODELL_NAVN" --arg mask "$MASKINVARE" \
            'select(.melding_id==$mid and .modell==$mod and .maskinvare==$mask)' "$JSONL_FILE" 2>/dev/null | wc -l)
        GJENTAKELSE=$((EKSISTERENDE + 1))

        echo "Transkriberer (dette er det som blir tidtatt)..."

        T_INFERENS_START=$(date +%Y-%m-%dT%H:%M:%S.%3N)
        if [ -n "$SERVER" ]; then
            TEKST=$(curl -sS "$SERVER/inference" -F file=@"$AUDIO_FILE" -F language="$SPRAAK" --form-string "prompt=$PROMPT" -F no_timestamps=true -F response_format=text)
        else
            TEKST=$("$CLI_BIN" -m "$VALGT_MODELL" -f "$AUDIO_FILE" -l "$SPRAAK" --prompt "$PROMPT" -nt 2>/dev/null)
        fi
        FEIL=$?
        T_INFERENS_SLUTT=$(date +%Y-%m-%dT%H:%M:%S.%3N)
        TEKST=$(echo "$TEKST" | sed 's/^[[:space:]]*//')
        T_TEKST_KLAR=$(date +%Y-%m-%dT%H:%M:%S.%3N)

        if command -v vcgencmd >/dev/null 2>&1; then
            TEMP=$(vcgencmd measure_temp | grep -o '[0-9.]*')
            KLOKKE=$(( $(vcgencmd measure_clock arm | cut -d= -f2) / 1000000 ))
            THROTTLED=$(vcgencmd get_throttled | cut -d= -f2)
        elif [ -f /sys/class/thermal/thermal_zone0/temp ]; then
            TEMP=$(( $(cat /sys/class/thermal/thermal_zone0/temp) / 1000 ))
            KLOKKE=$(( $(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq 2>/dev/null || echo 0) / 1000 ))
            THROTTLED=""
        else
            TEMP=""; KLOKKE=""; THROTTLED="";
        fi

        echo ""
        echo "Du sa: $TEKST"
        echo "Meldings-ID: $MELDING_ID | Gjentakelse: $GJENTAKELSE"
        echo ""

        # --- Skriv én komplett JSON-linje til resultatfilen ---
        jq -nc \
            --arg tekst "$TEKST" \
            --arg maskinvare "$MASKINVARE" \
            --arg modell "$VALGT_MODELL_NAVN" \
            --arg kvantisering "$KVANT" \
            --arg hash "$MODELL_HASH" \
            --arg melding_id "$MELDING_ID" \
            --argjson gjentakelse "$GJENTAKELSE" \
            --arg t_audio_end "$T_AUDIO_END" \
            --arg t_inferens_start "$T_INFERENS_START" \
            --arg t_inferens_slutt "$T_INFERENS_SLUTT" \
            --argjson lydlengde_ms "$LYDLENGDE_MS" \
            --arg prompt "$PROMPT" \
            --arg t_tekst_klar "$T_TEKST_KLAR" \
            --argjson feil "$FEIL" \
            --arg strommodus "$STROMMODUS" \
            --arg inferens "$INFERENS" \
            --arg temp "$TEMP" \
            --arg klokke "$KLOKKE" \
            --arg throttled "$THROTTLED" \
            '{
                tekst: $tekst,
                maskinvare: $maskinvare,
                modell: $modell,
                kvantisering: $kvantisering,
                hash: $hash,
                melding_id: $melding_id,
                gjentakelse: $gjentakelse,
                t_audio_end: $t_audio_end,
                t_inferens_start: $t_inferens_start,
                t_inferens_slutt: $t_inferens_slutt,
                t_tekst_klar: $t_tekst_klar,
                temp_c: $temp,
                klokke_mhz: $klokke,
                throttled: $throttled,
                strommodus: $strommodus,
                inferens: $inferens,
                feil: $feil,
                lydlengde_ms: $lydlengde_ms,
                prompt: $prompt
            }' >> "$JSONL_FILE"

        echo "Lagret til $JSONL_FILE"
        echo ""
        echo "Trykk 'k' for nytt opptak, 'q' for å avslutte."
    fi
done
