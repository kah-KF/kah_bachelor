"""
Meldingslogg for operatøren.

Viser innkommende meldinger etter hvert som de transkriberes:
tidspunkt, hvem som sender, hvem det er til, og selve innholdet.

Kjøres med:  streamlit run logg.py
"""

import json
import re
from pathlib import Path

import pandas as pd
import streamlit as st

LOGGFIL = Path(__file__).parent / "live.jsonl"
OPPDATER_HVERT_SEK = 5      # hvor ofte siden leser loggen på nytt


def les_logg(sti):
    rader = []
    if not sti.exists():
        return rader
    with open(sti, encoding="utf-8") as f:
        for linje in f:
            linje = linje.strip()
            if not linje:
                continue
            try:
                rader.append(json.loads(linje))
            except json.JSONDecodeError:
                continue
    return rader

# Varianter modellen kan produsere for «dette er». Alle betyr det samme.
_KALLORD = r"(?:dette|denne|det|her)\s+er"


def hent_fra_til(tekst):
    """Trekker ut avsender og mottaker fra radioprosedyre.

    Godtar flere varianter av «dette er», og rydder mottakeren ved å dele
    på komma og fjerne gjentakelser uavhengig av store og små bokstaver.
    """
    if not tekst:
        return "ukjent", "ukjent"

    m = re.search(rf"^(.*?)\b{_KALLORD}\s+(.+?)(?:[\.,]|$)",
                  tekst, flags=re.IGNORECASE | re.DOTALL)
    if not m:
        return "ukjent", "ukjent"

    # Mottaker: alt før kallordet, delt på komma, uten duplikater.
    biter = [b.strip() for b in m.group(1).split(",")]
    sett, til_liste = set(), []
    for b in biter:
        if b and b.lower() not in sett:
            sett.add(b.lower())
            til_liste.append(b)
    til = til_liste[0] if til_liste else "ukjent"

    fra = m.group(2).strip()
    return fra, til


def hent_melding(tekst):
    """Alt etter avsenderen er selve meldingen."""
    if not tekst:
        return ""
    m = re.search(rf"{_KALLORD}\s+.+?[\.,]\s*(.*)", tekst,
                  flags=re.IGNORECASE | re.DOTALL)
    return m.group(1).strip() if m else tekst.strip()


@st.cache_data(ttl=OPPDATER_HVERT_SEK)
def bygg_logg(sti):
    rader = les_logg(sti)
    ut = []
    for d in rader:
        if d.get("oppvarming"):
            continue
        tekst = (d.get("tekst") or "").strip()
        fra, til = hent_fra_til(tekst)
        ut.append({
            "tidspunkt": d.get("t_audio_end"),
            "fra": fra,
            "til": til,
            "melding": hent_melding(tekst),
        })

    df = pd.DataFrame(ut)
    if df.empty:
        return df
    df["tidspunkt"] = pd.to_datetime(df["tidspunkt"], errors="coerce")
    return df.sort_values("tidspunkt", ascending=False)


st.set_page_config(page_title="Meldingslogg", layout="wide")
st.title("Meldingslogg")

df = bygg_logg(LOGGFIL)

if df.empty:
    st.info("Ingen meldinger ennå.")
    st.stop()

søk = st.text_input("Søk i meldinger", placeholder="fartøy, posisjon, kurs ...")
if søk:
    maske = df.apply(lambda r: søk.lower() in " ".join(
        str(v) for v in r.values).lower(), axis=1)
    df = df[maske]

st.caption(f"{len(df)} meldinger. Oppdateres hvert {OPPDATER_HVERT_SEK}. sekund.")

visning = df.copy()
visning["tidspunkt"] = visning["tidspunkt"].dt.strftime("%d.%m.%Y %H:%M:%S")
visning.columns = ["Tidspunkt", "Fra", "Til", "Melding"]

st.dataframe(visning, use_container_width=True, hide_index=True)
