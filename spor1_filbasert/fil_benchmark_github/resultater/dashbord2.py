"""
Dashbord for ASR-benchmark (versjon 2, ryddet grensesnitt).

Leser JSONL-råloggen fra fil_benchmark.sh, beregner WER og tidsmetrikker,
og viser resultatene i nettleseren.

Kjøres med:  streamlit run dashbord2.py

Skriptet er delt i fire lag, i den rekkefølgen data flyter:
  1. innlesing    - les JSONL, gjør tidsstempler om til tall
  2. metrikker    - regn ut RTF, inferenstid og lignende
  3. WER          - normaliser tekst og sammenlign med fasit
  4. grensesnitt  - sidepanel med filtre, nøkkeltall øverst, faner under

Faste valg som gjelder hele dashbordet (rekkefølge på modeller, farger
per plattform) står samlet rett under importene, så de kan endres ett sted.
"""

import json
import re
import unicodedata
from datetime import datetime
from pathlib import Path
from nokkel import les_nokkel, sjekk_nokkel

import pandas as pd
import plotly.express as px
import streamlit as st

LOGGFIL = "alle.jsonl"
FASITMAPPE = "fasit"
NOKKELMAPPE = "nokkel"        # én fil per melding, f.eks. nokkel/T1_vhf_liste.txt
LASTETIDMAPPE = "lastetid"    # én fil per maskin, f.eks. lastetid/jetson.txt
PROMPTFIL = "../prompter/liste.txt"   # ordlisteprompten, låst 20. oktober 2026

# Rekkefølge på modeller og kvantiseringer i tabeller og grafer.
# Alfabetisk ville gitt base, large, medium, small. Dette er fra liten til stor.
MODELLREKKEFOLGE = ["tiny", "base", "nb-small", "nb-medium", "nb-large"]
KVANTREKKEFOLGE = ["full", "q8_0", "q5_0", "q4_k", "q4_0"]

# Én fast farge per plattform, så samme oppsett har samme farge i alle grafer,
# uansett hva som er filtrert bort. Paletten er valgt for å være lesbar også
# for fargesvake, og rekkefølgen er en del av det. Ukjente plattformer blir grå.
PLATTFORMREKKEFOLGE = [
    "kah", "kah (cli)", "raspberrypi + kah",
    "jetson (25W)", "jetson (25W) (cli)", "jetson (MAXN_SUPER) (cli)",
    "raspberrypi", "raspberrypi (cli)",
]
_PALETT = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100",
           "#e87ba4", "#008300", "#4a3aa7", "#e34948"]
PLATTFORMFARGER = dict(zip(PLATTFORMREKKEFOLGE, _PALETT))
FARGE_UKJENT = "#8a8a86"
FEILTYPEFARGER = {"substitusjoner": "#2a78d6", "slettinger": "#eb6834", "innsettinger": "#1baf7a"}


# =============================================================================
# 1. INNLESING
# =============================================================================

def les_logg(sti):
    """Leser JSONL-filen linje for linje. Ugyldige linjer hoppes over."""
    rader = []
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


def til_sekunder(iso_streng):
    """ISO-tidsstreng til sekunder, eller None hvis den ikke lar seg tolke."""
    if not iso_streng:
        return None
    try:
        return datetime.fromisoformat(iso_streng).timestamp()
    except ValueError:
        return None


def til_tall(verdi):
    """Streng fra loggen ('61.2', '2400', '') til tall, eller None."""
    try:
        return float(verdi)
    except (TypeError, ValueError):
        return None


# =============================================================================
# 2. METRIKKER
# =============================================================================

def utled_metrikker(d):
    """Regner ut tidsmetrikker fra én loggrad."""
    start = til_sekunder(d.get("t_inferens_start"))
    slutt = til_sekunder(d.get("t_inferens_slutt"))
    lyd_slutt = til_sekunder(d.get("t_audio_end"))
    tekst_klar = til_sekunder(d.get("t_tekst_klar"))

    lydlengde_s = (d.get("lydlengde_ms") or 0) / 1000.0

    inferenstid = None
    if start is not None and slutt is not None:
        inferenstid = slutt - start
        if inferenstid < 0:
            inferenstid = None

    rtf = None
    if inferenstid is not None and lydlengde_s > 0:
        rtf = inferenstid / lydlengde_s

    bufferventing = None
    if start is not None and lyd_slutt is not None:
        bufferventing = start - lyd_slutt

    latens = None
    if tekst_klar is not None and lyd_slutt is not None:
        latens = tekst_klar - lyd_slutt

    return {
        "lydlengde_s": lydlengde_s if lydlengde_s > 0 else None,
        "inferenstid_s": inferenstid,
        "rtf": rtf,
        "bufferventing_s": bufferventing,
        "latens_s": latens,
    }


# =============================================================================
# 3. WER
# =============================================================================

NORSKE_TALL = {
    "null": "0", "en": "1", "ett": "1", "to": "2", "tre": "3", "fire": "4",
    "fem": "5", "seks": "6", "sju": "7", "syv": "7", "åtte": "8", "ni": "9",
    "ti": "10", "elleve": "11", "tolv": "12", "tretten": "13", "fjorten": "14",
    "femten": "15", "seksten": "16", "sytten": "17", "atten": "18",
    "nitten": "19", "tjue": "20", "tyve": "20", "tretti": "30", "førti": "40",
    "femti": "50", "seksti": "60", "sytti": "70", "åtti": "80", "nitti": "90",
    "hundre": "100", "tusen": "1000",
}


def slå_sammen_siffer(ord_liste):
    """Slår sammen påfølgende ensifrede tall til ett tall («2 7 0» → «270»)."""
    ut = []
    serie = []
    for o in ord_liste:
        if len(o) == 1 and o.isdigit():
            serie.append(o)
        else:
            if serie:
                ut.append("".join(serie))
                serie = []
            ut.append(o)
    if serie:
        ut.append("".join(serie))
    return ut


def normaliser(tekst, små=True, tegn=True, tall=True, siffer=True):
    """Gjør tekst klar for sammenligning. Rekkefølgen betyr noe."""
    tekst = unicodedata.normalize("NFC", tekst or "")
    if små:
        tekst = tekst.lower()
    tekst = re.sub(r"(?<=\d)[-.]?(?=\d)", " ", tekst)

    if tegn:
        tekst = re.sub(r"[^\w\søæåÆØÅ'-]", " ", tekst)

    ord_liste = tekst.split()
    if tall:
        ord_liste = [NORSKE_TALL.get(o, o) for o in ord_liste]
        if siffer:
            ord_liste = slå_sammen_siffer(ord_liste)

    return " ".join(ord_liste).strip()


def wer(fasit, hypotese):
    """Word Error Rate med Levenshtein-avstand på ordnivå, med feiltyper."""
    r, h = fasit.split(), hypotese.split()
    n, m = len(r), len(h)
    if n == 0:
        return None

    d = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        d[i][0] = i
    for j in range(m + 1):
        d[0][j] = j

    for i in range(1, n + 1):
        for j in range(1, m + 1):
            if r[i - 1] == h[j - 1]:
                d[i][j] = d[i - 1][j - 1]
            else:
                d[i][j] = 1 + min(d[i - 1][j], d[i][j - 1], d[i - 1][j - 1])

    i, j = n, m
    sub = sle = inn = 0
    while i > 0 or j > 0:
        if i > 0 and j > 0 and r[i - 1] == h[j - 1]:
            i, j = i - 1, j - 1
        elif i > 0 and j > 0 and d[i][j] == d[i - 1][j - 1] + 1:
            sub += 1
            i, j = i - 1, j - 1
        elif i > 0 and d[i][j] == d[i - 1][j] + 1:
            sle += 1
            i -= 1
        else:
            inn += 1
            j -= 1

    return {"wer": (sub + sle + inn) / n, "sub": sub, "sle": sle, "inn": inn}


def les_fasit(mappe):
    """Leser alle .txt-filer i mappen. Nøkkel er filnavn uten endelse."""
    fasit = {}
    p = Path(mappe)
    if p.exists():
        for fil in p.glob("*.txt"):
            fasit[fil.stem] = fil.read_text(encoding="utf-8").strip()
    return fasit


def les_laast_prompt(sti):
    """Den låste ordlisteprompten, eller None hvis filen ikke finnes."""
    p = Path(sti)
    return p.read_text(encoding="utf-8").strip() if p.exists() else None


def prompt_etikett(prompt, laast):
    """'liste' for den låste prompten, 'ingen' for tom, ellers 'annen'.
    Målinger med en annen prompt kan ikke sammenlignes på WER."""
    prompt = (prompt or "").strip()
    if not prompt:
        return "ingen"
    if laast is None:
        return "liste" if prompt.startswith("Maritim radiokommunikasjon") else "annen"
    return "liste" if prompt == laast else "annen"


def les_lastetid_alle(mappe):
    """Leser lastetid/<maskinvare>.txt slik whisper-cli skrev dem.
    Returnerer {(maskinvare, modellfil): [sekunder, ...]} i den rekkefølgen
    kjøringene sto i filen. Første er kaldstart, siste er varm."""
    ut = {}
    p = Path(mappe)
    if not p.exists():
        return ut
    for fil in p.glob("*.txt"):
        modell = None
        for linje in fil.read_text(encoding="utf-8").splitlines():
            linje = linje.strip()
            if linje.startswith("models/"):
                modell = linje.split("/")[-1]
            elif "load time" in linje and modell:
                m = re.search(r"=\s*([\d.]+)\s*ms", linje)
                if m:
                    ut.setdefault((fil.stem, modell), []).append(float(m.group(1)) / 1000)
    return ut


def les_lastetid(mappe):
    """{(maskinvare, modellfil): sekunder}. Siste forekomst gjelder,
    altså den varme lastingen, som tilsvarer forholdene i måleserien."""
    return {k: v[-1] for k, v in les_lastetid_alle(mappe).items()}


def trekk_fra_lasting(df, lastetid):
    """Trekker lastetiden fra cli-målingene. Andre målinger står urørt.
    Rader som blir negative får None, og telles opp av den som kaller."""
    df = df.copy()

    def ny_rtf(r):
        if r["inferens"] != "lokal":
            return r["rtf"]
        last = lastetid.get((r["maskinvare"], r["modell"]))
        if last is None or pd.isna(r["inferenstid_s"]) or pd.isna(r["lydlengde_s"]):
            return r["rtf"]
        ny = (r["inferenstid_s"] - last) / r["lydlengde_s"]
        return ny if ny > 0 else None

    df["rtf"] = df.apply(ny_rtf, axis=1)
    return df


def merk_forste_serverkjoring(df):
    """Merker den første kjøringen per plattform og modell i serverseriene.
    whisper-server bruker første forespørsel til å varme opp GPU koden, og den
    kjøringen ligger langt over de neste. fil_benchmark.sh har ikke eget felt for
    dette, så det må utledes fra tidsstemplet."""
    df = df.copy()
    df["oppvarming"] = False
    server = df["inferens"].isin(["server", "kah"]) & df["tidspunkt"].notna()
    if server.any():
        forste = (df[server].groupby(["plattform", "modell"])["tidspunkt"].idxmin())
        df.loc[forste.values, "oppvarming"] = True
    return df


def kort_modellnavn(filnavn):
    """'ggml-nb-large-q5_0.bin' → 'nb-large'. Tåler q4_0, q4_k, q5_0, q8_0.
    To steg, fordi kvantiseringen står foran '.bin' og ikke sist i navnet."""
    navn = re.sub(r"^ggml-|\.bin$", "", filnavn or "")
    return re.sub(r"-q\d+_[0-9a-z]+$", "", navn)


def kvantisering_fra_navn(filnavn):
    """'ggml-nb-large-q5_0.bin' → 'q5_0', ellers 'full'. Samme regel som i fil_benchmark.sh."""
    m = re.search(r"-q(\d+_[0-9a-z]+)\.bin$", filnavn or "")
    return f"q{m.group(1)}" if m else "full"


def _plass(liste, verdi):
    """Plass i en fast rekkefølge. Ukjente verdier havner bakerst, alfabetisk."""
    return (liste.index(verdi), "") if verdi in liste else (len(liste), str(verdi))


def modell_kv_nokkel(etikett):
    """Sorteringsnøkkel for 'nb-large / q4_0': liten modell før stor,
    full før kvantisert innenfor hver modell."""
    modell, _, kv = etikett.partition(" / ")
    return _plass(MODELLREKKEFOLGE, modell) + _plass(KVANTREKKEFOLGE, kv)


def sorter_modell_kv(etiketter):
    return sorted(set(etiketter), key=modell_kv_nokkel)


def sorter_plattform(plattformer):
    return sorted(set(plattformer), key=lambda p: _plass(PLATTFORMREKKEFOLGE, p))


def farger_for(plattformer):
    return {p: PLATTFORMFARGER.get(p, FARGE_UKJENT) for p in plattformer}


@st.cache_data(ttl=10)
def bygg_dataframe(loggsti, fasitmappe, norm_tall, norm_tegn):
    """Én rad per måling. Hopper over oppvarming, tomme id-er, nocaptions
    og målinger uten fasit."""
    rader = les_logg(loggsti)
    fasit = les_fasit(fasitmappe)
    nokkel = les_nokkel(NOKKELMAPPE)
    laast = les_laast_prompt(PROMPTFIL)

    ut = []
    for d in rader:
        if d.get("oppvarming"):
            continue
        if not (d.get("melding_id") or "").strip():
            continue
        if "nocaptions" in (d.get("tekst") or ""):
            continue

        rad = {
            "melding_id": d.get("melding_id"),
            "maskinvare": d.get("maskinvare"),
            "modell": d.get("modell"),
            "modell_kort": kort_modellnavn(d.get("modell")),
            "kvantisering": d.get("kvantisering") or kvantisering_fra_navn(d.get("modell")),
            "hash": (d.get("hash") or "")[:12],
            "gjentakelse": d.get("gjentakelse"),
            "run_id": d.get("run_id", "ukjent"),
            "prompt": d.get("prompt", ""),
            "prompt_etikett": prompt_etikett(d.get("prompt"), laast),
            "strommodus": {"0001": "25W", "0002": "MAXN_SUPER"}.get(d.get("strommodus"), d.get("strommodus")) or ("25W" if d.get("maskinvare") == "jetson" else ""),
            "inferens": d.get("inferens", "lokal"),
            "tekst": (d.get("tekst") or "").strip(),
            "feil": d.get("feil"),
            "tidspunkt": d.get("t_inferens_start"),
            "temp_c": til_tall(d.get("temp_c")),
            "klokke_mhz": til_tall(d.get("klokke_mhz")),
            "throttled": d.get("throttled") or "",
        }
        rad.update(utled_metrikker(d))

        ref = fasit.get(rad["melding_id"])
        if ref is None:
            continue
        if ref and not rad["feil"]:
            res = wer(
                normaliser(ref, tall=norm_tall, tegn=norm_tegn),
                normaliser(rad["tekst"], tall=norm_tall, tegn=norm_tegn),
            )
            if res:
                rad["wer"] = res["wer"] * 100
                rad["substitusjoner"] = res["sub"]
                rad["slettinger"] = res["sle"]
                rad["innsettinger"] = res["inn"]
                nk = sjekk_nokkel(nokkel.get(rad["melding_id"]),
                      normaliser(rad["tekst"], tall=norm_tall, tegn=norm_tegn),
                      lambda t: normaliser(t, tall=norm_tall, tegn=norm_tegn))
                if nk:
                    rad["nokkel_andel"] = nk["andel"] * 100
                    rad["nokkel_mangler"] = ", ".join(nk["mangler"])

        ut.append(rad)

    df = pd.DataFrame(ut)
    if not df.empty:
        # Én lesbar etikett for modell og kvantisering, brukt i grafer.
        df["modell_kv"] = df["modell_kort"] + " / " + df["kvantisering"].fillna("full")
        df["plattform"] = df["maskinvare"] + df["strommodus"].apply(lambda s: f" ({s})" if s else "")
        df["plattform"] = df["plattform"] + df["inferens"].apply(lambda s: " + kah" if s == "kah" else (" (cli)" if s == "lokal" else ""))
    return df


# =============================================================================
# 4. GRENSESNITT
# =============================================================================

def lag_sidepanel(df):
    """Alle innstillinger og filtre samlet i sidepanelet.
    Returnerer filtrert dataframe."""
    with st.sidebar:
        st.header("Filter")
        mv = st.multiselect("Plattform", sorter_plattform(df["plattform"].dropna()))
        mo = st.multiselect("Modell", [m for m in MODELLREKKEFOLGE if m in set(df["modell_kort"])]
                            + sorted(set(df["modell_kort"].dropna()) - set(MODELLREKKEFOLGE)))
        kv = st.multiselect("Kvantisering", [k for k in KVANTREKKEFOLGE if k in set(df["kvantisering"])]
                            + sorted(set(df["kvantisering"].dropna()) - set(KVANTREKKEFOLGE)))
        me = st.multiselect("Melding", sorted(df["melding_id"].dropna().unique()))
        st.caption("Tomt filter betyr alle.")
        bare_liste = st.checkbox("Bare låst ordlisteprompt", value=True, key="bare_liste",
                                 help="Tar ut målinger gjort med en annen eller ingen prompt. "
                                      "De har annen WER og hører til utprøvingen før 20. oktober.")

        st.header("Normalisering")
        st.caption("Påvirker WER direkte. Valget dokumenteres i 3.2.4.")
        st.checkbox("Tallord til siffer", value=True, key="norm_tall")
        st.checkbox("Fjern tegnsetting", value=True, key="norm_tegn")

        st.header("Tid")
        st.checkbox("Hopp over første serverkjøring", value=True, key="uten_oppvarming",
                    help="Første forespørsel til whisper-server varmer opp GPU koden og ligger "
                         "15 til 60 prosent over de neste på Jetson. På Pi er det ingen forskjell.")
        st.checkbox("Trekk fra lastetid (cli)", value=False, key="uten_lasting")

    f = df.copy()
    if mv:
        f = f[f["plattform"].isin(mv)]
    if mo:
        f = f[f["modell_kort"].isin(mo)]
    if kv:
        f = f[f["kvantisering"].isin(kv)]
    if me:
        f = f[f["melding_id"].isin(me)]
    if bare_liste:
        f = f[f["prompt_etikett"] == "liste"]
    return f


def vis_nøkkeltall(f):
    har_wer = "wer" in f.columns and f["wer"].notna().any()
    har_rtf = f["rtf"].notna().any()
    a, b, c, d_, e = st.columns(5)
    a.metric("Målinger", len(f))
    b.metric("Oppsett", f.groupby(["plattform", "modell_kv"]).ngroups,
             help="Antall kombinasjoner av plattform og modell i utvalget.")
    c.metric("Snitt WER", f"{f['wer'].mean():.1f} %" if har_wer else "–")
    d_.metric("Median RTF", f"{f['rtf'].median():.2f}" if har_rtf else "–",
              help="Median er mindre følsom for enkeltmålinger enn snitt. Blander du plattformer, sier tallet lite.")
    e.metric("Under sanntid",
             f"{(f['rtf'] < 1.0).sum()} / {f['rtf'].notna().sum()}" if har_rtf else "–",
             help="Målinger med RTF under 1,0.")


def last_ned_knapp(df, filnavn, etikett="Last ned som CSV"):
    st.download_button(etikett, df.to_csv(index=False).encode("utf-8"),
                       file_name=filnavn, mime="text/csv", key=f"dl_{filnavn}")


def vis_oversikt(f):
    """Aggregert tabell per melding, plattform og modell."""
    st.subheader("Per kombinasjon")
    st.caption("Én rad per melding, plattform og modell. Standardavviket på RTF viser om "
               "forskjellen mellom to oppsett er reell. WER er deterministisk og har ikke spredning.")
    har_wer = "wer" in f.columns and f["wer"].notna().any()
    har_nokkel = "nokkel_andel" in f.columns and f["nokkel_andel"].notna().any()

    agg_kolonner = {
        "n": ("rtf", "size"),
        "rtf_snitt": ("rtf", "mean"),
        "rtf_median": ("rtf", "median"),
        "rtf_std": ("rtf", "std"),
    }
    if har_wer:
        agg_kolonner["wer"] = ("wer", "mean")
    if har_nokkel:
        agg_kolonner["nokkel_andel"] = ("nokkel_andel", "mean")

    agg = (f.groupby(["melding_id", "plattform", "modell_kv"])
            .agg(**agg_kolonner)
            .reset_index())
    agg["_p"] = agg["plattform"].map(lambda p: _plass(PLATTFORMREKKEFOLGE, p))
    agg["_m"] = agg["modell_kv"].map(modell_kv_nokkel)
    agg = agg.sort_values(["melding_id", "_p", "_m"]).drop(columns=["_p", "_m"])
    for k in ("rtf_snitt", "rtf_median"):
        agg[k] = agg[k].round(3)
    agg["rtf_std"] = agg["rtf_std"].round(3)
    if har_wer:
        agg["wer"] = agg["wer"].round(1)
    if har_nokkel:
        agg["nokkel_andel"] = agg["nokkel_andel"].round(0)
    st.dataframe(agg, width="stretch", hide_index=True)
    last_ned_knapp(agg, "oversikt.csv")


def vis_plattform(f):
    """Stolpediagram: RTF per modell, gruppert på plattform. Svarer på FS1."""
    st.subheader("RTF per plattform og modell")
    har_rtf = f["rtf"].notna().any()
    if not har_rtf:
        st.info("Ingen gyldige tidsstempler i utvalget.")
        return

    meldinger = sorted(f["melding_id"].dropna().unique())
    valg = st.selectbox("Melding", ["Alle meldinger i utvalget"] + meldinger, key="plattform_melding")
    g = f if valg.startswith("Alle") else f[f["melding_id"] == valg]
    if valg.startswith("Alle") and len(meldinger) > 1:
        st.caption("Stolpene er snitt over flere meldinger. Korte meldinger gir høyere RTF, "
                   "fordi Whisper alltid regner på et vindu på 30 sekunder. "
                   "Velg én melding for å sammenligne oppsett rettferdig.")
    st.caption("Stolper under den stiplede linjen kjører raskere enn sanntid. Feilstolpen er ett standardavvik.")

    agg = (g.groupby(["plattform", "modell_kv"])
            .agg(rtf_snitt=("rtf", "mean"), rtf_std=("rtf", "std"), n=("rtf", "size"))
            .reset_index())
    plattformer = sorter_plattform(agg["plattform"])
    fig = px.bar(
        agg, x="modell_kv", y="rtf_snitt", color="plattform",
        error_y="rtf_std", barmode="group", log_y=True,
        category_orders={"modell_kv": sorter_modell_kv(agg["modell_kv"]), "plattform": plattformer},
        color_discrete_map=farger_for(plattformer),
        hover_data={"rtf_snitt": ":.3f", "rtf_std": ":.3f", "n": True},
        labels={"modell_kv": "modell / kvantisering", "rtf_snitt": "RTF (log)",
                "rtf_std": "std", "n": "målinger", "plattform": "plattform"},
    )
    fig.add_hline(y=1.0, line_dash="dash", line_color="gray", annotation_text="sanntid")
    fig.update_layout(legend=dict(orientation="h", yanchor="bottom", y=1.02, x=0, title=None),
                      bargap=0.25, margin=dict(t=60))
    fig.update_traces(marker_line_width=0)
    st.plotly_chart(fig, width="stretch")

    with st.expander("Tallene bak grafen"):
        tabell = agg.pivot_table(index="modell_kv", columns="plattform", values="rtf_snitt", aggfunc="first")
        tabell = tabell.reindex(index=sorter_modell_kv(tabell.index), columns=plattformer).round(3)
        st.dataframe(tabell, width="stretch")
        last_ned_knapp(agg.round(3), "rtf_per_plattform.csv")


def vis_wer_mot_rtf(f):
    """Scatter per melding. Brukeren velger hvilke meldinger som vises,
    så grafen ikke blir seks skjermhøyder lang."""
    st.subheader("WER mot RTF")
    st.caption("Nede til venstre er best: rask og riktig. Farge er modellfamilie, "
               "symbol er plattform. Hold musen over et punkt for kvantisering og tall.")
    har_wer = "wer" in f.columns and f["wer"].notna().any()
    har_rtf = f["rtf"].notna().any()
    if not (har_wer and har_rtf):
        st.info("Trenger både fasitfiler og gyldige tidsstempler for denne grafen.")
        return

    alle_meldinger = sorted(f["melding_id"].dropna().unique())
    standard = [m for m in alle_meldinger if m.endswith("_liste")] or alle_meldinger[:2]
    valgte = st.multiselect("Vis meldinger", alle_meldinger, default=standard, key="graf_meldinger")
    if not valgte:
        st.info("Velg minst én melding.")
        return
    g = (f[f["melding_id"].isin(valgte)]
         .groupby(["melding_id", "plattform", "modell_kort", "modell_kv", "kvantisering"])
         .agg(rtf=("rtf", "mean"), rtf_std=("rtf", "std"), wer=("wer", "mean"), n=("rtf", "size"))
         .reset_index())

    familier = [m for m in MODELLREKKEFOLGE if m in set(g["modell_kort"])] \
        + sorted(set(g["modell_kort"]) - set(MODELLREKKEFOLGE))
    fig = px.scatter(
        g, x="rtf", y="wer",
        color="modell_kort",
        symbol="plattform",
        facet_col="melding_id", facet_col_wrap=2,
        log_x=True,
        height=420 * ((len(valgte) + 1) // 2),
        category_orders={"modell_kort": familier, "plattform": sorter_plattform(g["plattform"])},
        color_discrete_sequence=_PALETT,
        hover_name="modell_kv",
        hover_data={"modell_kort": False, "rtf": ":.3f", "rtf_std": ":.3f", "wer": ":.1f", "n": True},
        labels={"rtf": "RTF (log)", "wer": "WER (%)", "modell_kort": "modell",
                "plattform": "plattform", "rtf_std": "std", "n": "målinger"},
    )
    fig.update_traces(marker=dict(size=12, line=dict(width=1, color="white")))
    fig.update_yaxes(range=[-3, g["wer"].max() * 1.15 + 2])
    fig.for_each_annotation(lambda a: a.update(text=a.text.split("=")[-1]))
    fig.update_layout(legend=dict(orientation="v", x=1.02, y=1, yanchor="top", title=None))
    fig.add_vline(x=1.0, line_dash="dash", line_color="gray", annotation_text="sanntid")
    st.plotly_chart(fig, width="stretch")


def vis_nokkel(f):
    st.subheader("Nøkkelelementer")
    st.caption("Andel av kallesignal, posisjon, kurs, fart og tid som er riktig gjengitt. "
               "100 betyr alt riktig. Et element regnes som riktig når det står som "
               "sammenhengende ordsekvens i den normaliserte transkripsjonen.")
    if "nokkel_andel" not in f.columns or f["nokkel_andel"].notna().sum() == 0:
        st.info("Ingen nøkkelfiler funnet for utvalget. Legg dem i nokkel/<melding_id>.txt.")
        return

    plattformer = sorter_plattform(f["plattform"].dropna())

    st.markdown("**Snitt over alle meldinger**")
    snitt = (f.pivot_table(index="modell_kv", columns="plattform",
                           values="nokkel_andel", aggfunc="mean")
              .round(0))
    snitt = snitt.reindex(index=sorter_modell_kv(snitt.index), columns=[p for p in plattformer if p in snitt.columns])
    st.dataframe(snitt, width="stretch")

    st.markdown("**Per melding**")
    valg = st.selectbox("Plattform", plattformer, key="nokkel_plattform")
    g = f[f["plattform"] == valg]
    piv = (g.pivot_table(index="modell_kv", columns="melding_id",
                         values="nokkel_andel", aggfunc="mean")
            .round(0))
    piv = piv.reindex(index=sorter_modell_kv(piv.index))
    st.dataframe(piv, width="stretch")

    st.markdown("**Elementer som mangler**")
    m = f[f["nokkel_mangler"].fillna("") != ""]
    if m.empty:
        st.write("Ingen.")
        return
    mangler = (m.groupby(["melding_id", "modell_kv", "plattform"])["nokkel_mangler"]
                .agg(lambda s: s.mode().iloc[0])
                .reset_index())
    st.dataframe(mangler, width="stretch", hide_index=True)


def vis_feiltyper(f):
    """Feiltyper per modell og kvantisering, for én melding om gangen."""
    st.subheader("Feiltyper")
    st.caption("Substitusjon er feil ord, sletting er ord som mangler, innsetting er ord som er lagt til. "
               "WER er summen av de tre delt på antall ord i fasiten.")
    har_wer = "wer" in f.columns and f["wer"].notna().any()
    if not har_wer:
        st.info("Ingen WER i utvalget.")
        return

    alle_meldinger = sorted(f["melding_id"].dropna().unique())
    valgt = st.selectbox("Melding", alle_meldinger, key="feil_melding")
    g = f[f["melding_id"] == valgt]

    feil = (g.groupby("modell_kv")[["substitusjoner", "slettinger", "innsettinger"]]
             .mean()
             .round(2)
             .reset_index())
    lang = feil.melt(id_vars="modell_kv", var_name="feiltype", value_name="antall")
    fig = px.bar(lang, x="modell_kv", y="antall", color="feiltype",
                 category_orders={"modell_kv": sorter_modell_kv(lang["modell_kv"]),
                                  "feiltype": list(FEILTYPEFARGER)},
                 color_discrete_map=FEILTYPEFARGER,
                 labels={"modell_kv": "modell / kvantisering", "antall": "feil per kjøring", "feiltype": "feiltype"})
    fig.update_layout(legend=dict(orientation="h", yanchor="bottom", y=1.02, x=0, title=None), bargap=0.3)
    fig.update_traces(marker_line_width=0)
    st.plotly_chart(fig, width="stretch")

    with st.expander("Transkripsjoner for denne meldingen"):
        tekster = (g.sort_values("wer")
                    .drop_duplicates(["plattform", "modell_kv"])
                    [["plattform", "modell_kv", "wer", "tekst"]]
                    .round(1))
        st.dataframe(tekster, width="stretch", hide_index=True)


def vis_lastetid(lastetid_alle):
    """Kald og varm lastetid per modell og maskin, fra lastetid/<maskin>.txt.
    Kald er første kjøring i filen, varm er siste. Uavhengig av filtrene."""
    st.subheader("Lastetid per modell og maskin")
    st.caption("Målt med whisper-cli uten prompt. Kald er første kjøring etter at andre "
               "modeller har vært lastet, varm er samme modell rett etterpå. "
               "Hele lastetiden betales én gang i whisper-server og hver kjøring i whisper-cli.")
    if not lastetid_alle:
        st.info("Ingen lastetidfiler funnet. Legg dem i lastetid/<maskinvare>.txt.")
        return

    rader = []
    for (maskin, modell), tider in lastetid_alle.items():
        rader.append({
            "maskinvare": maskin,
            "modell_kv": kort_modellnavn(modell) + " / " + kvantisering_fra_navn(modell),
            "kald_s": tider[0],
            "varm_s": tider[-1],
            "kjøringer": len(tider),
        })
    t = pd.DataFrame(rader)
    maskiner = sorted(t["maskinvare"].unique())
    rekkefolge = sorter_modell_kv(t["modell_kv"])

    lang = t.melt(id_vars=["maskinvare", "modell_kv"], value_vars=["kald_s", "varm_s"],
                  var_name="tilstand", value_name="sekunder")
    lang["tilstand"] = lang["tilstand"].map({"kald_s": "kald", "varm_s": "varm"})
    fig = px.bar(
        lang, x="modell_kv", y="sekunder", color="maskinvare", pattern_shape="tilstand",
        barmode="group", log_y=True,
        category_orders={"modell_kv": rekkefolge, "maskinvare": maskiner, "tilstand": ["kald", "varm"]},
        color_discrete_map={m: PLATTFORMFARGER.get(m, FARGE_UKJENT) for m in maskiner},
        pattern_shape_map={"kald": "/", "varm": ""},
        hover_data={"sekunder": ":.2f"},
        labels={"modell_kv": "modell / kvantisering", "sekunder": "lastetid, s (log)",
                "maskinvare": "maskin", "tilstand": "tilstand"},
    )
    fig.update_layout(legend=dict(orientation="h", yanchor="bottom", y=1.02, x=0, title=None), bargap=0.25)
    fig.update_traces(marker_line_width=0)
    st.plotly_chart(fig, width="stretch")

    for navn, kolonne in (("Varm lastetid (s)", "varm_s"), ("Kald lastetid (s)", "kald_s")):
        st.markdown(f"**{navn}**")
        piv = (t.pivot_table(index="modell_kv", columns="maskinvare",
                             values=kolonne, aggfunc="first")
                .reindex(index=rekkefolge)
                .round(2))
        st.dataframe(piv, width="stretch")

    with st.expander("Alle verdier"):
        st.dataframe(t.sort_values(["maskinvare", "modell_kv"]).round(2),
                     width="stretch", hide_index=True)
        last_ned_knapp(t.round(3), "lastetid.csv")


def vis_rådata(f):
    st.subheader("Rådata")
    st.caption("Én rad per måling, slik den ble logget, med utregnede kolonner lagt til.")
    kolonner = ["tidspunkt", "melding_id", "plattform", "maskinvare", "inferens", "strommodus",
                "modell_kv", "gjentakelse", "oppvarming", "lydlengde_s", "inferenstid_s", "rtf", "wer",
                "substitusjoner", "slettinger", "innsettinger", "nokkel_andel", "nokkel_mangler",
                "temp_c", "klokke_mhz", "throttled", "tekst", "hash", "prompt_etikett", "prompt"]
    kolonner = [k for k in kolonner if k in f.columns]
    st.dataframe(f[kolonner], width="stretch", hide_index=True)
    last_ned_knapp(f[kolonner], "raadata.csv")


def vis_topptekst(df):
    """Én linje under tittelen som sier hva som er lest inn."""
    try:
        endret = datetime.fromtimestamp(Path(LOGGFIL).stat().st_mtime).strftime("%d.%m.%Y %H:%M")
    except OSError:
        endret = "ukjent"
    st.caption(f"Kilde: {LOGGFIL}, sist endret {endret}. "
               f"{len(df)} målinger med fasit, {df['plattform'].nunique()} plattformer, "
               f"{df['modell_kv'].nunique()} modellvarianter, {df['melding_id'].nunique()} meldinger.")


def main():
    st.set_page_config(page_title="ASR-benchmark", layout="wide")
    st.title("ASR-benchmark")

    # Normaliseringsvalgene leses fra session_state, satt i sidepanelet.
    # Første kjøring: bruk standardverdier før sidepanelet er tegnet.
    norm_tall = st.session_state.get("norm_tall", True)
    norm_tegn = st.session_state.get("norm_tegn", True)

    df = bygg_dataframe(LOGGFIL, FASITMAPPE, norm_tall, norm_tegn)
    if df.empty:
        st.warning("Ingen data i loggfilen.")
        st.stop()
    vis_topptekst(df)

    lastetid_alle = les_lastetid_alle(LASTETIDMAPPE)
    fjernet = 0
    if st.session_state.get("uten_lasting", False):
        for_fratrekk = df["rtf"].notna().sum()
        df = trekk_fra_lasting(df, {k: v[-1] for k, v in lastetid_alle.items()})
        fjernet = int(for_fratrekk - df["rtf"].notna().sum())

    df = merk_forste_serverkjoring(df)
    if st.session_state.get("uten_oppvarming", True):
        df = df[~df["oppvarming"]]

    f = lag_sidepanel(df)
    if st.session_state.get("uten_oppvarming", True):
        st.sidebar.caption("Første kjøring per modell i serverseriene er tatt ut som oppvarming.")
    if st.session_state.get("uten_lasting", False):
        st.sidebar.caption(
            f"Varm lastetid trukket fra cli målingene. {fjernet} rader ble negative "
            "og er tatt ut av RTF. Serverserien er hovedtallet, dette er en kontroll."
        )
    if f.empty:
        st.info("Ingen målinger passer filtrene. Fjern et filter i sidepanelet.")
        st.stop()

    vis_nøkkeltall(f)

    fane_oversikt, fane_plattform, fane_graf, fane_nokkel, fane_feil, fane_lastetid, fane_raa = st.tabs(
        ["Oversikt", "Plattform", "WER mot RTF", "Nøkkel", "Feiltyper", "Lastetid", "Rådata"]
    )
    with fane_oversikt:
        vis_oversikt(f)
    with fane_plattform:
        vis_plattform(f)
    with fane_graf:
        vis_wer_mot_rtf(f)
    with fane_nokkel:
        vis_nokkel(f)
    with fane_feil:
        vis_feiltyper(f)
    with fane_lastetid:
        vis_lastetid(lastetid_alle)
    with fane_raa:
        vis_rådata(f)


main()
