#!/bin/bash
# Starter hele demoen med én kommando: nettsiden i bakgrunnen + transkribering her.
cd "$(dirname "${BASH_SOURCE[0]}")" || exit 1

ENHET="${ENHET:-Jetson Orin Nano}" python3 visning.py > visning.log 2>&1 &
VIS_PID=$!
trap 'kill "$VIS_PID" 2>/dev/null' EXIT
sleep 1
if ! kill -0 "$VIS_PID" 2>/dev/null; then
    echo "Nettsiden startet ikke. Se: cat visning.log"
    exit 1
fi

( xdg-open http://localhost:8080 >/dev/null 2>&1 & )
echo "Nettsiden kjører på http://localhost:8080  (trykk F i nettleseren for fullskjerm)"
echo

./sanntid_transkribering.sh
