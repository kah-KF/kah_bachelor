#!/bin/bash
#
# sanntid_transkribering.sh (v6 - bygget på live_benchmark.sh v3)
#
# Samme oppsett som live_benchmark.sh (modellmeny, meldings-ID, samme
# whisper-cli, samme JSONL-felter). Forskjellen: i stedet for å ta opp
# hele klippet og transkribere etterpå, tas lyden opp HELE TIDEN i biter
# på CHUNK_SEK sekunder, og hver bit transkriberes mens opptaket pågår.
#
#   k = start opptak (kjører til du trykker k igjen)
#   k = stopp (siste bit transkriberes, så lagres resultatet)
#   q = avslutt programmet
#
# Resultater:
#   resultater/sanntid_resultater.jsonl  én rad per økt (samme format som
#                                        live_benchmark; t_audio_end = når du
#                                        stoppet, t_tekst_klar = når siste
#                                        tekst var ferdig)
#   resultater/sanntid_biter.jsonl       én rad per bit (inferenstid, RTF,
#                                        forsinkelse, whisper-tider, minne)
#   resultater/sanntid_maalinger.jsonl   effekt, temperatur, klokke, CPU og
#                                        minne hvert sekund (fra maaler.py)
#
# Bitlengde kan endres: CHUNK_SEK=8 ./sanntid_transkribering.sh
#
# Valgfritt (for å dokumentere oppsettet i målingene):
#   STROMMODUS="25W"       Jetson: strømmodus (ellers leses nvpmodel hvis mulig)
#   KJOLING="vifte"        kjøling (fritekst, f.eks. "passiv", "vifte")
#   TRAADER=4              antall tråder til whisper-cli / whisper-server (ellers standard)
#   MODELL_MODUS=auto      auto (standard): bruk whisper-server hvis den finnes, ellers whisper-cli
#                          server = krev whisper-server (modellen lastes ÉN gang, som i en ferdig løsning)
#                          cli    = whisper-cli (modellen lastes på nytt for hver bit)
#   SERVER_BIN, SERVER_PORT  sti og port for whisper-server (standard build/bin/whisper-server, 8178)
#
# Transkribering på en annen maskin (f.eks. kah), alt annet her på Pi-en:
#   WHISPER_URL="http://<IP-til-kah>:8178"   whisper-server som kjører på kah
#   WHISPER_MODELL="nb-whisper-large"        navnet som logges (modellen velges på kah)
#   Når WHISPER_URL er satt, hoppes modellmenyen over og ingen lokal server startes.
#   Opptak, stillhetsfilter, logging og nettside kjører fortsatt på Pi-en.
#
# Krever: jq, bc, python3, pulseaudio-utils (parec), gjerne time, og curl for server-modus
#   sudo apt install -y jq bc python3 pulseaudio-utils time curl
# (ffmpeg trengs ikke: lyden deles i biter av en liten python-hjelper)

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MODEL_DIR="${MODEL_DIR:-$SCRIPT_DIR/models}"
CLI_BIN="${CLI_BIN:-$SCRIPT_DIR/build/bin/whisper-cli}"
SERVER_BIN="${SERVER_BIN:-$SCRIPT_DIR/build/bin/whisper-server}"
SERVER_PORT="${SERVER_PORT:-8178}"
MODELL_MODUS="${MODELL_MODUS:-auto}"
WHISPER_URL="${WHISPER_URL%/}"
WHISPER_MODELL="${WHISPER_MODELL:-nb-whisper-large}"
INF_URL="http://127.0.0.1:$SERVER_PORT/inference"
RESULTS_DIR="$SCRIPT_DIR/resultater"
JSONL_FILE="$RESULTS_DIR/sanntid_resultater.jsonl"
BITER_FILE="$RESULTS_DIR/sanntid_biter.jsonl"
MAALINGER_FILE="$RESULTS_DIR/sanntid_maalinger.jsonl"
CHUNK_SEK="${CHUNK_SEK:-5}"
# Biter stillere enn dette (RMS i dBFS) sendes ikke til Whisper. -999 slår av filteret.
STILLE_DB="${STILLE_DB:--45}"
MASKINVARE=$(hostname)
PROMPT="${WHISPER_PROMPT-Dette er en maritim kommunikasjonssamtale.}"
RUN_ID="${MASKINVARE}_$(date +%Y%m%d%H%M%S)"
WORK_DIR=$(mktemp -d /tmp/sanntid.XXXXXX)

PAREC_PID=""
SPLIT_PID=""
MAALER_PID=""
SERVER_PID=""

rydd() {
    [ -n "$MAALER_PID" ] && kill -TERM "$MAALER_PID" 2>/dev/null
    [ -n "$PAREC_PID" ] && kill -TERM "$PAREC_PID" 2>/dev/null
    [ -n "$SPLIT_PID" ] && kill -TERM "$SPLIT_PID" 2>/dev/null
    [ -n "$SERVER_PID" ] && kill -TERM "$SERVER_PID" 2>/dev/null
    rm -rf "$WORK_DIR"
}
trap rydd EXIT
trap 'echo ""; echo "Avbrutt."; exit 130' INT TERM

mkdir -p "$RESULTS_DIR"
touch "$JSONL_FILE" "$BITER_FILE" "$MAALINGER_FILE"

for VERKTOY in jq bc python3 parec; do
    if ! command -v "$VERKTOY" > /dev/null 2>&1; then
        echo "Mangler '$VERKTOY'. Installer: sudo apt install -y jq bc python3 pulseaudio-utils"
        exit 1
    fi
done

# --- Liten python-hjelper som deler rått lydstrøm (s16le, 16 kHz, mono) i WAV-biter ---
# Bit N skrives ferdig (atomisk) først når hele biten er tatt opp. Siste, delvise bit skrives ved stopp.
cat > "$WORK_DIR/deler.py" <<'PYEOF'
import math, os, sys, wave
from array import array
fifo, mappe, sek = sys.argv[1], sys.argv[2], float(sys.argv[3])
MAL = int(sek * 32000) // 2 * 2
def skriv(i, data):
    tmp = "%s/tmp_%04d.part" % (mappe, i)
    w = wave.open(tmp, "wb")
    w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
    w.writeframes(data); w.close()
    # lydnivå (RMS i dBFS) lagres ved siden av, så scriptet kan hoppe over stille biter
    a = array("h"); a.frombytes(data[: len(data) // 2 * 2])
    rms = math.sqrt(sum(x * x for x in a) / len(a)) if len(a) else 0.0
    db = 20 * math.log10(rms / 32768.0) if rms > 0 else -120.0
    with open("%s/bit_%04d.db" % (mappe, i), "w") as f:
        f.write("%.1f" % db)
    os.rename(tmp, "%s/bit_%04d.wav" % (mappe, i))
buf = bytearray(); i = 0
with open(fifo, "rb", buffering=0) as f:
    while True:
        d = f.read(8192)
        if not d:
            break
        buf += d
        while len(buf) >= MAL:
            skriv(i, bytes(buf[:MAL])); del buf[:MAL]; i += 1
if buf:
    skriv(i, bytes(buf))
PYEOF

iso() { date -d "@$1" +%Y-%m-%dT%H:%M:%S.%3N; }
# Henter en tid (ms) fra whisper-cli sine timings i stderr, f.eks. "encode"
tid_felt() { grep -E "whisper_print_timings: +$1 time" "$WORK_DIR/err.txt" 2>/dev/null | head -1 | sed -E 's/.*= *([0-9.]+) ms.*/\1/'; }
cpu_ticks() { awk '{print $14+$15}' "/proc/$1/stat" 2>/dev/null; }
bit_fil() { printf "%s/bit_%04d.wav" "$WORK_DIR" "$1"; }

echo "=== Sanntids-Whisper (kontinuerlig opptak, JSONL) ==="
echo "Maskin: $MASKINVARE"
echo "Run-ID: $RUN_ID"
echo "Bitlengde: ${CHUNK_SEK}s  |  PULSE_SERVER: ${PULSE_SERVER:-(ikke satt)}"
echo ""

if [ -n "$WHISPER_URL" ]; then
    # --- Ekstern whisper-server (kah): modellen ligger der, ikke her ---
    VALGT_MODELL_NAVN="$WHISPER_MODELL"
    VALGT_MODELL=""
    MODELL_HASH=""
    echo "Transkribering skjer på: $WHISPER_URL ($VALGT_MODELL_NAVN)"
else
    # --- Finn tilgjengelige modeller ---
    mapfile -t MODELS < <(find "$MODEL_DIR" -maxdepth 1 -name "ggml-*.bin" -exec basename {} \; | sort)

    if [ ${#MODELS[@]} -eq 0 ]; then
        echo "Ingen modeller funnet i $MODEL_DIR"
        echo "Last ned en modell først, f.eks.: ./models/download-ggml-model.sh base"
        echo "(Eller bruk kah: WHISPER_URL=http://<IP-til-kah>:8178 $0)"
        exit 1
    fi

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

    echo "Beregner modell-hash (kan ta litt tid for store modeller)..."
    MODELL_HASH=$(sha256sum "$VALGT_MODELL" | awk '{print $1}')
fi

# --- Kvantisering fra filnavnet ---
if [[ "$VALGT_MODELL_NAVN" =~ -q([0-9]+_[0-9]+)(\.bin)?$ ]]; then
    KVANT="q${BASH_REMATCH[1]}"
else
    KVANT="full"
fi

# --- Oppsettet som dokumenteres i målingene ---
STROMMODUS="${STROMMODUS:-}"
if [ -z "$STROMMODUS" ] && command -v nvpmodel > /dev/null 2>&1; then
    STROMMODUS=$( (nvpmodel -q 2>/dev/null || sudo -n nvpmodel -q 2>/dev/null) | grep -i "power mode" | head -1 | sed -E 's/.*: *//')
fi
STROMMODUS="${STROMMODUS:-ukjent}"
KJOLING="${KJOLING:-ukjent}"
ENHET_MODELL=""
[ -r /proc/device-tree/model ] && ENHET_MODELL=$(tr -d '\0' < /proc/device-tree/model)
[ -z "$ENHET_MODELL" ] && ENHET_MODELL=$(lscpu 2>/dev/null | sed -n 's/^Model name: *//p' | head -1)
ENHET_MODELL="${ENHET_MODELL:-ukjent}"

TIME_PREFIX=()
if [ -x /usr/bin/time ]; then
    TIME_PREFIX=(/usr/bin/time -f "%M %U %S" -o "$WORK_DIR/tid.txt")
else
    echo "Merk: /usr/bin/time mangler, minnebruk per bit logges ikke (sudo apt install time)."
fi

# --- Måler: effekt, temperatur, klokke (kjører i bakgrunnen mens scriptet går) ---
if [ -f "$SCRIPT_DIR/maaler.py" ] && command -v python3 > /dev/null 2>&1; then
    python3 "$SCRIPT_DIR/maaler.py" "$RUN_ID" "$MAALINGER_FILE" 2> "$RESULTS_DIR/maaler.log" &
    MAALER_PID=$!
else
    echo "Merk: maaler.py ikke funnet, effekt og temperatur logges ikke."
fi

# --- whisper-server: modellen lastes ÉN gang (som i en ferdig løsning) ---
MODUS="cli"
MODELL_LAST_MS=""
SERVER_TRAADER=""; SERVER_GPU=""
lag_varm_wav() {
    python3 -c 'import sys,wave; w=wave.open(sys.argv[1],"wb"); w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000); w.writeframes(b"\0"*32000); w.close()' "$WORK_DIR/varm.wav"
}
if [ -n "$WHISPER_URL" ]; then
    if ! command -v curl > /dev/null 2>&1; then
        echo "WHISPER_URL er satt, men curl mangler: sudo apt install -y curl"
        exit 1
    fi
    MODUS="ekstern"
    INF_URL="$WHISPER_URL/inference"
    echo "Sjekker kontakt med whisper-server på $WHISPER_URL ..."
    if ! curl -s -o /dev/null --max-time 5 "$WHISPER_URL/"; then
        echo "Får ikke kontakt med $WHISPER_URL."
        echo "  - Kjører whisper-server på kah med --host 0.0.0.0 --port ${WHISPER_URL##*:}?"
        echo "  - Test fra Pi-en: curl $WHISPER_URL/"
        exit 1
    fi
    # Oppvarming (1 s stillhet, logges ikke): første forespørsel er ellers tregere enn de neste
    lag_varm_wav
    curl -s --max-time 300 -F "file=@$WORK_DIR/varm.wav" -F "response_format=json" "$INF_URL" > /dev/null 2>&1
elif [ "$MODELL_MODUS" != "cli" ]; then
    if [ -x "$SERVER_BIN" ] && command -v curl > /dev/null 2>&1; then
        MODUS="server"
    elif [ "$MODELL_MODUS" = "server" ]; then
        echo "MODELL_MODUS=server, men whisper-server eller curl mangler ($SERVER_BIN)."
        exit 1
    else
        echo "Merk: whisper-server finnes ikke ($SERVER_BIN) eller curl mangler. Bruker whisper-cli (modellen lastes på nytt for hver bit, så tidene blir pessimistiske)."
    fi
fi
if [ "$MODUS" = "server" ]; then
    echo "Starter whisper-server og laster modellen (kun én gang)..."
    LAST_T0=$(date +%s.%N)
    "$SERVER_BIN" -m "$VALGT_MODELL" --host 127.0.0.1 --port "$SERVER_PORT" -l no -nt \
        ${TRAADER:+-t "$TRAADER"} ${PROMPT:+--prompt "$PROMPT"} > "$WORK_DIR/server.log" 2>&1 &
    SERVER_PID=$!
    SERVER_KLAR=0
    for _ in $(seq 1 900); do          # opptil ca. 3 minutter
        kill -0 "$SERVER_PID" 2>/dev/null || break
        if curl -s -o /dev/null --max-time 2 "http://127.0.0.1:$SERVER_PORT/"; then SERVER_KLAR=1; break; fi
        sleep 0.2
    done
    if [ "$SERVER_KLAR" = 1 ]; then
        MODELL_LAST_MS=$(echo "($(date +%s.%N) - $LAST_T0) * 1000" | bc | awk '{printf "%d", $1}')
        SERVER_TRAADER=$(grep -oE "n_threads = [0-9]+" "$WORK_DIR/server.log" 2>/dev/null | head -1 | grep -oE "[0-9]+")
        SERVER_GPU=$(grep -oE "use gpu += *[0-9]" "$WORK_DIR/server.log" 2>/dev/null | head -1 | grep -oE "[0-9]$")
        # Oppvarming (1 s stillhet, logges ikke): første forespørsel er ellers tregere enn de neste
        lag_varm_wav
        curl -s --max-time 300 -F "file=@$WORK_DIR/varm.wav" -F "response_format=json" "$INF_URL" > /dev/null 2>&1
    else
        echo "Merk: whisper-server startet ikke (se under). Bruker whisper-cli i stedet."
        tail -n 5 "$WORK_DIR/server.log" 2>/dev/null
        echo "(Ligger en gammel server igjen? Prøv: pkill whisper-server)"
        kill -TERM "$SERVER_PID" 2>/dev/null; SERVER_PID=""
        if [ "$MODELL_MODUS" = "server" ]; then exit 1; fi
        MODUS="cli"
    fi
fi

echo ""
echo "Valgt modell:    $VALGT_MODELL_NAVN"
echo "Kvantisering:    $KVANT"
if [ "$MODUS" = "ekstern" ]; then echo "Modus:           ekstern whisper-server ($WHISPER_URL)"
elif [ "$MODUS" = "server" ]; then echo "Modus:           whisper-server (modellen lastet på ${MODELL_LAST_MS} ms, én gang)"; else echo "Modus:           whisper-cli (modellen lastes på nytt for hver bit)"; fi
[ -n "$MODELL_HASH" ] && echo "Modell-hash:     ${MODELL_HASH:0:12}..."
echo "Strømmodus:      $STROMMODUS  |  Kjøling: $KJOLING"
if [ -n "$MAALER_PID" ]; then
    sleep 2
    EFFEKT_INFO=$(tail -1 "$MAALINGER_FILE" 2>/dev/null | jq -r '.effekt_kilde // "ingen effektmåling"' 2>/dev/null)
    echo "Måling:          ${EFFEKT_INFO:-starter ikke}  (logg: resultater/maaler.log)"
fi
echo ""
echo "Trykk 'k' for å starte opptak, 'k' igjen for å stoppe."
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

        # --- Meldings-ID ---
        if [ -z "$SISTE_MELDING_ID" ]; then
            read -p "Meldings-ID (f.eks. T1): " MELDING_ID
        else
            read -p "Meldings-ID (Enter for '$SISTE_MELDING_ID'): " INPUT_MELDING
            MELDING_ID="${INPUT_MELDING:-$SISTE_MELDING_ID}"
        fi
        SISTE_MELDING_ID="$MELDING_ID"

        EKSISTERENDE=$(jq -c --arg mid "$MELDING_ID" --arg mod "$VALGT_MODELL_NAVN" --arg mask "$MASKINVARE" \
            'select(.melding_id==$mid and .modell==$mod and .maskinvare==$mask)' "$JSONL_FILE" 2>/dev/null | wc -l)
        GJENTAKELSE=$((EKSISTERENDE + 1))

        # --- Start kontinuerlig opptak: parec -> fifo -> deler.py (deler i biter uten hull) ---
        rm -f "$WORK_DIR"/bit_*.wav "$WORK_DIR"/bit_*.db "$WORK_DIR"/tmp_*.part "$WORK_DIR/mic.fifo"
        mkfifo "$WORK_DIR/mic.fifo"
        python3 "$WORK_DIR/deler.py" "$WORK_DIR/mic.fifo" "$WORK_DIR" "$CHUNK_SEK" &
        SPLIT_PID=$!
        parec --format=s16le --rate=16000 --channels=1 > "$WORK_DIR/mic.fifo" &
        PAREC_PID=$!
        T_START_EPOCH=$(date +%s.%N)
        T_AUDIO_START=$(iso "$T_START_EPOCH")

        echo "Tar opp og transkriberer fortløpende (bit = ${CHUNK_SEK}s). Trykk 'k' for å stoppe."
        echo "----------------------------------------"

        NESTE=0            # neste bit som skal transkriberes
        STOPPET=0
        SISTE_IDX=-1       # høyeste bit-nummer etter stopp
        TEKST=""
        ANTALL_BITER=0
        ALLE_OK=true
        T_STOPP_EPOCH=""
        SISTE_INF_START=""
        SISTE_INF_SLUTT=""

        while true; do
            FIL=$(bit_fil "$NESTE")
            KLAR=0
            if [ "$STOPPET" = 0 ] && [ -f "$FIL" ]; then
                KLAR=1   # biten skrives først når den er ferdig
            elif [ "$STOPPET" = 1 ]; then
                if [ "$NESTE" -gt "$SISTE_IDX" ]; then
                    break
                fi
                KLAR=1
            fi

            if [ "$KLAR" = 1 ]; then
                # Hopp over helt tomme rester (under ~0.1 s lyd)
                if [ "$(stat -c %s "$FIL" 2>/dev/null || echo 0)" -lt 3300 ]; then
                    NESTE=$((NESTE+1))
                    continue
                fi

                # Når bitens lyd var ferdig: siste bit = når du stoppet, ellers teoretisk slutt
                if [ "$STOPPET" = 1 ] && [ "$NESTE" -eq "$SISTE_IDX" ]; then
                    BIT_SLUTT_EPOCH="$T_STOPP_EPOCH"
                else
                    BIT_SLUTT_EPOCH=$(echo "$T_START_EPOCH + ($NESTE + 1) * $CHUNK_SEK" | bc)
                fi

                BIT_SEK=$(echo "scale=3; ($(stat -c %s "$FIL" 2>/dev/null || echo 44) - 44) / 32000" | bc)
                BIT_MS=$(echo "${BIT_SEK:-0} * 1000" | bc | awk '{printf "%d", $1}')

                NIVA_DB=$(cat "${FIL%.wav}.db" 2>/dev/null)
                STILLE=false
                if [[ "$NIVA_DB" =~ ^-?[0-9.]+$ ]] && [ "$(echo "$NIVA_DB < $STILLE_DB" | bc -l)" = 1 ]; then
                    STILLE=true
                fi

                INF_START_EPOCH=$(date +%s.%N)
                rm -f "$WORK_DIR/tid.txt"
                if [ "$STILLE" = true ]; then
                    # for stille: ikke kjør Whisper (hindrer hallusinering, sparer tid og strøm)
                    : > "$WORK_DIR/ut.txt"; : > "$WORK_DIR/err.txt"
                    CLI_EXIT=0
                    INF_SLUTT_EPOCH="$INF_START_EPOCH"
                elif [ "$MODUS" != "cli" ]; then
                    CPU0=$(cpu_ticks "$SERVER_PID")
                    curl -s --max-time 300 -F "file=@$FIL" -F "response_format=json" \
                        -F "language=no" ${PROMPT:+--form-string "prompt=$PROMPT"} \
                        "$INF_URL" > "$WORK_DIR/ut.json" 2> "$WORK_DIR/err.txt"
                    CLI_EXIT=$?
                    INF_SLUTT_EPOCH=$(date +%s.%N)
                    CPU1=$(cpu_ticks "$SERVER_PID")
                    if [ $CLI_EXIT -eq 0 ] && jq -e 'type == "object" and (has("error") | not)' "$WORK_DIR/ut.json" > /dev/null 2>&1; then
                        jq -r '.text // ""' "$WORK_DIR/ut.json" > "$WORK_DIR/ut.txt"
                    else
                        CLI_EXIT=1
                        : > "$WORK_DIR/ut.txt"
                    fi
                else
                    "${TIME_PREFIX[@]}" "$CLI_BIN" -m "$VALGT_MODELL" -f "$FIL" -l no -nt ${TRAADER:+-t "$TRAADER"} ${PROMPT:+--prompt "$PROMPT"} > "$WORK_DIR/ut.txt" 2> "$WORK_DIR/err.txt"
                    CLI_EXIT=$?
                    INF_SLUTT_EPOCH=$(date +%s.%N)
                fi

                # --- Detaljer fra whisper-cli og /usr/bin/time, eller fra whisper-server (tom streng hvis ikke tilgjengelig) ---
                MINNE_TOPP_MB=""; CPU_TID_MS=""
                if [ "$MODUS" != "cli" ] && [ "$STILLE" != true ]; then
                    LAST_MS=0; ENC_MS=""; DEC_MS=""; OVR_MS=""
                    CLI_TOT_MS=$(echo "($INF_SLUTT_EPOCH - $INF_START_EPOCH) * 1000" | bc | awk '{printf "%d", $1}')
                    TRAADER_BRUKT="$SERVER_TRAADER"; GPU_BRUKT="$SERVER_GPU"
                    MINNE_TOPP_MB=$(awk '/VmHWM/ {printf "%.1f", $2/1024}' "/proc/$SERVER_PID/status" 2>/dev/null)
                    if [[ "$CPU0" =~ ^[0-9]+$ && "$CPU1" =~ ^[0-9]+$ ]]; then
                        CPU_TID_MS=$(echo "($CPU1 - $CPU0) * 1000 / $(getconf CLK_TCK 2>/dev/null || echo 100)" | bc | awk '{printf "%d", $1}')
                    fi
                else
                LAST_MS=$(tid_felt load)
                ENC_MS=$(tid_felt encode)
                DEC_MS=$(for k in decode batchd prompt; do tid_felt "$k"; done | awk '{s+=$1} END{if (NR>0) printf "%.1f", s}')
                OVR_MS=$(for k in mel sample; do tid_felt "$k"; done | awk '{s+=$1} END{if (NR>0) printf "%.1f", s}')
                CLI_TOT_MS=$(tid_felt total)
                TRAADER_BRUKT=$(grep -oE "n_threads = [0-9]+" "$WORK_DIR/err.txt" 2>/dev/null | head -1 | grep -oE "[0-9]+")
                GPU_BRUKT=$(grep -oE "use gpu += *[0-9]" "$WORK_DIR/err.txt" 2>/dev/null | head -1 | grep -oE "[0-9]$")
                fi
                if [ "$MODUS" = "cli" ] && [ -f "$WORK_DIR/tid.txt" ]; then
                    read -r PEAK_KB USER_S SYS_S < <(tail -1 "$WORK_DIR/tid.txt")
                    if [[ "$PEAK_KB" =~ ^[0-9]+$ ]]; then
                        MINNE_TOPP_MB=$(echo "scale=1; $PEAK_KB / 1024" | bc)
                        CPU_TID_MS=$(echo "(${USER_S:-0} + ${SYS_S:-0}) * 1000" | bc | awk '{printf "%d", $1}')
                    fi
                fi

                BIT_TEKST=$(tr '\n' ' ' < "$WORK_DIR/ut.txt" | sed -E 's/<\|[^|]*\|>//g; s/\[[^]]*\]//g; s/\([^)]*\)//g; s/[[:space:]]+/ /g; s/^ //; s/ $//')

                if [ $CLI_EXIT -ne 0 ]; then
                    ALLE_OK=false
                    BIT_FEIL=true
                else
                    BIT_FEIL=false
                fi

                INF_MS=$(echo "($INF_SLUTT_EPOCH - $INF_START_EPOCH) * 1000" | bc | awk '{printf "%d", $1}')
                if [ "$BIT_MS" -gt 0 ]; then
                    RTF=$(echo "scale=2; $INF_MS / $BIT_MS" | bc)
                else
                    RTF="0"
                fi
                FORSINKELSE_MS=$(echo "($INF_SLUTT_EPOCH - $BIT_SLUTT_EPOCH) * 1000" | bc | awk '{printf "%d", $1}')

                INF_JSON="$INF_MS"; FORS_JSON="$FORSINKELSE_MS"
                if [ "$STILLE" = true ]; then
                    INF_JSON=null; FORS_JSON=null
                    echo "[bit $((NESTE+1))] (stille, ${NIVA_DB} dB: hoppet over)"
                else
                    echo "[bit $((NESTE+1))] ${BIT_TEKST:-(ingen tekst)}   (inferens ${INF_MS}ms, RTF ${RTF}, forsinkelse ${FORSINKELSE_MS}ms, ${NIVA_DB:-?} dB${LAST_MS:+, modell-lasting ${LAST_MS}ms})"
                fi

                if [ -n "$BIT_TEKST" ]; then
                    TEKST="${TEKST:+$TEKST }$BIT_TEKST"
                fi

                SISTE_INF_START="$INF_START_EPOCH"
                SISTE_INF_SLUTT="$INF_SLUTT_EPOCH"
                ANTALL_BITER=$((ANTALL_BITER+1))

                jq -nc \
                    --arg tekst "$BIT_TEKST" \
                    --arg maskinvare "$MASKINVARE" \
                    --arg modell "$VALGT_MODELL_NAVN" \
                    --arg kvantisering "$KVANT" \
                    --arg hash "$MODELL_HASH" \
                    --arg melding_id "$MELDING_ID" \
                    --argjson gjentakelse "$GJENTAKELSE" \
                    --arg run_id "$RUN_ID" \
                    --arg prompt "$PROMPT" \
                    --argjson bit_nr "$((NESTE+1))" \
                    --argjson feil "$BIT_FEIL" \
                    --arg t_audio_end "$(iso "$BIT_SLUTT_EPOCH")" \
                    --arg t_inferens_start "$(iso "$INF_START_EPOCH")" \
                    --arg t_inferens_slutt "$(iso "$INF_SLUTT_EPOCH")" \
                    --argjson lydlengde_ms "$BIT_MS" \
                    --argjson inferens_ms "$INF_JSON" \
                    --argjson forsinkelse_ms "$FORS_JSON" \
                    --arg niva_db "$NIVA_DB" --argjson stille "$STILLE" --arg stille_grense "$STILLE_DB" \
                    --arg strommodus "$STROMMODUS" \
                    --arg kjoling "$KJOLING" \
                    --arg last_ms "$LAST_MS" --arg enc_ms "$ENC_MS" --arg dec_ms "$DEC_MS" \
                    --arg ovr_ms "$OVR_MS" --arg cli_tot_ms "$CLI_TOT_MS" \
                    --arg minne_topp_mb "$MINNE_TOPP_MB" --arg cpu_tid_ms "$CPU_TID_MS" \
                    --arg traader "$TRAADER_BRUKT" --arg gpu_brukt "$GPU_BRUKT" \
                    --arg modus "$MODUS" --arg modell_last_ms "$MODELL_LAST_MS" \
                    'def n: try tonumber catch null;
                    {
                        tekst: $tekst, maskinvare: $maskinvare, modell: $modell,
                        kvantisering: $kvantisering, hash: $hash,
                        melding_id: $melding_id, gjentakelse: $gjentakelse,
                        run_id: $run_id, prompt: $prompt, bit_nr: $bit_nr, feil: $feil,
                        t_audio_end: $t_audio_end,
                        t_inferens_start: $t_inferens_start,
                        t_inferens_slutt: $t_inferens_slutt,
                        lydlengde_ms: $lydlengde_ms,
                        inferens_ms: $inferens_ms,
                        forsinkelse_ms: $forsinkelse_ms,
                        strommodus: $strommodus, kjoling: $kjoling,
                        niva_db: ($niva_db|n), stille: $stille, stille_grense_db: ($stille_grense|n),
                        last_ms: ($last_ms|n), encode_ms: ($enc_ms|n), decode_ms: ($dec_ms|n),
                        annet_ms: ($ovr_ms|n), cli_total_ms: ($cli_tot_ms|n),
                        minne_topp_mb: ($minne_topp_mb|n), cpu_tid_ms: ($cpu_tid_ms|n),
                        traader: ($traader|n), modus: $modus, modell_last_ms: ($modell_last_ms|n),
                        gpu_brukt: (if $gpu_brukt == "1" then true elif $gpu_brukt == "0" then false else null end)
                    }' >> "$BITER_FILE"

                NESTE=$((NESTE+1))
                continue
            fi

            # Ingen bit klar: sjekk om du har trykket k for å stoppe
            if [ "$STOPPET" = 0 ] && read -t 0.2 -n 1 -s -r stopptast; then
                if [ "$stopptast" = "k" ]; then
                    T_STOPP_EPOCH=$(date +%s.%N)
                    kill -TERM "$PAREC_PID" 2>/dev/null
                    wait "$PAREC_PID" 2>/dev/null
                    wait "$SPLIT_PID" 2>/dev/null
                    PAREC_PID=""
                    SPLIT_PID=""
                    STOPPET=1
                    SISTE_IDX=-1
                    for f in "$WORK_DIR"/bit_*.wav; do
                        [ -f "$f" ] || continue
                        n=$(basename "$f" .wav); n=$((10#${n#bit_}))
                        [ "$n" -gt "$SISTE_IDX" ] && SISTE_IDX=$n
                    done
                    echo "(stoppet - transkriberer det som er igjen)"
                fi
            fi
        done

        echo "----------------------------------------"

        T_AUDIO_END=$(iso "${T_STOPP_EPOCH:-$(date +%s.%N)}")
        LYDLENGDE_MS=$(echo "(${T_STOPP_EPOCH:-$T_START_EPOCH} - $T_START_EPOCH) * 1000" | bc | awk '{printf "%d", $1}')

        if [ -z "$SISTE_INF_START" ]; then
            SISTE_INF_START=$(date +%s.%N)
            SISTE_INF_SLUTT="$SISTE_INF_START"
        fi
        T_INFERENS_START=$(iso "$SISTE_INF_START")
        T_INFERENS_SLUTT=$(iso "$SISTE_INF_SLUTT")
        T_TEKST_KLAR="$T_INFERENS_SLUTT"

        if [ -z "$TEKST" ] || [ "$ALLE_OK" != true ]; then
            FEIL=true
            echo "⚠️  Tom tekst eller feil i en bit (markert som feil i loggen)."
        else
            FEIL=false
        fi

        echo "Du sa (samlet): $TEKST"
        echo "Meldings-ID: $MELDING_ID | Gjentakelse: $GJENTAKELSE | Biter: $ANTALL_BITER"
        echo ""

        # --- Én rad per økt, samme felter som live_benchmark.sh ---
        jq -nc \
            --arg tekst "$TEKST" \
            --arg maskinvare "$MASKINVARE" \
            --arg modell "$VALGT_MODELL_NAVN" \
            --arg kvantisering "$KVANT" \
            --arg hash "$MODELL_HASH" \
            --arg melding_id "$MELDING_ID" \
            --argjson gjentakelse "$GJENTAKELSE" \
            --arg run_id "$RUN_ID" \
            --arg prompt "$PROMPT" \
            --argjson feil "$FEIL" \
            --arg t_audio_end "$T_AUDIO_END" \
            --arg t_inferens_start "$T_INFERENS_START" \
            --arg t_inferens_slutt "$T_INFERENS_SLUTT" \
            --arg t_tekst_klar "$T_TEKST_KLAR" \
            --argjson lydlengde_ms "$LYDLENGDE_MS" \
            --arg t_audio_start "$T_AUDIO_START" \
            --arg strommodus "$STROMMODUS" --arg kjoling "$KJOLING" \
            --arg enhet_modell "$ENHET_MODELL" --argjson chunk_sek "$CHUNK_SEK" \
            --arg modus "$MODUS" --arg modell_last_ms "$MODELL_LAST_MS" \
            'def n: try tonumber catch null;
            {
                tekst: $tekst,
                maskinvare: $maskinvare,
                modell: $modell,
                kvantisering: $kvantisering,
                hash: $hash,
                melding_id: $melding_id,
                gjentakelse: $gjentakelse,
                run_id: $run_id, prompt: $prompt,
                feil: $feil,
                t_audio_end: $t_audio_end,
                t_inferens_start: $t_inferens_start,
                t_inferens_slutt: $t_inferens_slutt,
                t_tekst_klar: $t_tekst_klar,
                lydlengde_ms: $lydlengde_ms,
                t_audio_start: $t_audio_start,
                strommodus: $strommodus, kjoling: $kjoling,
                enhet_modell: $enhet_modell, chunk_sek: $chunk_sek,
                modus: $modus, modell_last_ms: ($modell_last_ms|n)
            }' >> "$JSONL_FILE"

        echo "Lagret til $JSONL_FILE (biter i $BITER_FILE)"
        echo ""
        echo "Trykk 'k' for ny økt, 'q' for å avslutte."
    fi
done
