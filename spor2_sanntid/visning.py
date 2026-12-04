#!/usr/bin/env python3
"""
visning.py (v4) - lokal nettside for Whisper-sanntid: demo, analyse og arkiv

Leser filene som sanntid_transkribering.sh og maaler.py skriver:
  resultater/sanntid_biter.jsonl       én rad per bit
  resultater/sanntid_resultater.jsonl  én rad per økt
  resultater/sanntid_maalinger.jsonl   effekt, temperatur, klokke (hvert sekund)

og viser dem live på tre sider:
  Oversikt  - lyd inn  ->  Whisper  ->  tekst ut  (til publikum)
  Analyse   - filtre, sammenligning og grafer: forsinkelse, inferens, RTF,
              effekt, energi, temperatur, klokke
  Økter     - mapper og arkiv; trykk på en økt for alt om den

Meldinger og strukturert uttrekk: bitene grupperes til meldinger med ett tidsstempel
(pause 10 s, maks 60 s, eller «over»). Regelbasert uttrekk markerer nød, haster,
sikkerhet, kurs/fart og posisjon, og henter ut fartøy, posisjon, kurs, fart, personer
og kanal. Markerte meldinger vises nederst på Oversikt. Egne ord og fartøysnavn legges i
uttrekk_regler.json ved siden av visning.py. Valg: MELDING_PAUSE_SEK, MELDING_MAKS_SEK.

Arkivet (mapper, arkivering, notater) lagres i resultater/arkiv.json. Selve
måledataene endres aldri; arkivering skjuler bare økter på skjermen.

Lydlyset (lyd inn) kjører et eget parec i bakgrunnen:
  - bruker PULSE_SERVER hvis den er satt
  - ellers lydtunnelen på localhost:4714 hvis den finnes
  - ellers maskinens egen standardmikrofon (f.eks. på Jetson)

Bare standardbiblioteket i Python 3 trengs (pluss parec for lydlyset).

Start:   python3 visning.py
Åpne:    http://localhost:8080
Endre port:        PORT=9000 python3 visning.py
Vis enhetsnavn:    ENHET="Jetson Orin Nano" python3 visning.py
Slå av lydlys:     LYDMALER=0 python3 visning.py

På siden: 1 = Oversikt, 2 = Analyse, 3 = Økter, L = lys/mørk, F = fullskjerm.
"""
import array
import atexit
import bisect
import collections
import json
import math
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

BASE = os.path.dirname(os.path.abspath(__file__))
RES = os.environ.get("RESULTATER", os.path.join(BASE, "resultater"))
BITER = os.path.join(RES, "sanntid_biter.jsonl")
OKTER = os.path.join(RES, "sanntid_resultater.jsonl")
MAAL = os.path.join(RES, "sanntid_maalinger.jsonl")
ARKIV = os.path.join(RES, "arkiv.json")
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8080"))
ENHET = os.environ.get("ENHET", "")  # f.eks. "Jetson Orin Nano"
LYDMALER = os.environ.get("LYDMALER", "1") != "0"


# ---------------------------------------------------------------------------
# Lydmåler: egen parec som regner ut nivå 5 ganger i sekundet
# ---------------------------------------------------------------------------
NIVA = collections.deque(maxlen=200)      # (rms_db, topp_db)
NIVA_INFO = {"kilde": "", "feil": "", "sist": 0.0}
NIVA_LAAS = threading.Lock()
PAREC = {"proc": None}


def til_db(x):
    return -90.0 if x < 1 else max(-90.0, 20 * math.log10(x / 32768.0))


def velg_server():
    s = os.environ.get("PULSE_SERVER")
    if s:
        return s, "PULSE_SERVER"
    try:
        socket.create_connection(("127.0.0.1", 4714), timeout=0.3).close()
        return "tcp:localhost:4714", "tunnel"
    except OSError:
        return None, "lokal"


def niva_traad():
    while True:
        if not shutil.which("parec"):
            NIVA_INFO["feil"] = "parec mangler (sudo apt install pulseaudio-utils)"
            time.sleep(5)
            continue
        server, kilde = velg_server()
        env = dict(os.environ)
        if server:
            env["PULSE_SERVER"] = server
        try:
            p = subprocess.Popen(
                ["parec", "--format=s16le", "--rate=16000", "--channels=1"],
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
        except OSError:
            time.sleep(3)
            continue
        PAREC["proc"] = p
        NIVA_INFO["kilde"] = kilde
        fikk_data = False
        sist_sjekk = time.time()
        while True:
            data = p.stdout.read(6400)  # 0,2 s lyd
            if not data or len(data) < 2:
                break
            fikk_data = True
            a = array.array("h")
            a.frombytes(data[: len(data) // 2 * 2])
            n = len(a)
            rms = math.sqrt(sum(x * x for x in a) / n)
            topp = max(max(a), -min(a))
            with NIVA_LAAS:
                NIVA.append((round(til_db(rms), 1), round(til_db(topp), 1)))
            NIVA_INFO["sist"] = time.time()
            NIVA_INFO["feil"] = ""
            # Hvis vi kjører lokalt og tunnelen dukker opp senere: bytt kilde
            if kilde == "lokal" and time.time() - sist_sjekk > 3:
                sist_sjekk = time.time()
                if velg_server()[1] != "lokal":
                    break
        try:
            p.kill()
        except OSError:
            pass
        if not fikk_data:
            NIVA_INFO["feil"] = "ingen kontakt med lyd"
        time.sleep(2)


def stopp_parec():
    p = PAREC.get("proc")
    if p and p.poll() is None:
        try:
            p.kill()
        except OSError:
            pass


def niva_json():
    with NIVA_LAAS:
        verdier = list(NIVA)[-100:]
    ok = (time.time() - NIVA_INFO["sist"]) < 2.0
    return {
        "ok": ok,
        "kilde": NIVA_INFO["kilde"],
        "feil": "" if ok else (NIVA_INFO["feil"] or "venter på lyd"),
        "verdier": verdier,
    }


# ---------------------------------------------------------------------------
# Filer: leser bare det som er nytt siden sist
# ---------------------------------------------------------------------------
LAAS = threading.RLock()


class Jsonl:
    def __init__(self, sti):
        self.sti = sti
        self.nullstill()

    def nullstill(self):
        self.pos = 0
        self.rest = b""
        self.ino = None
        self.rader = []

    def ny_rad(self, r):
        self.rader.append(r)

    def oppdater(self):
        with LAAS:
            try:
                st = os.stat(self.sti)
            except OSError:
                if self.rader:
                    self.nullstill()
                return self.rader
            if st.st_size < self.pos or (self.ino is not None and st.st_ino != self.ino):
                self.nullstill()
            self.ino = st.st_ino
            if st.st_size > self.pos:
                try:
                    with open(self.sti, "rb") as f:
                        f.seek(self.pos)
                        data = f.read()
                except OSError:
                    return self.rader
                self.pos += len(data)
                deler = (self.rest + data).split(b"\n")
                self.rest = deler.pop()  # uferdig siste linje
                for d in deler:
                    d = d.strip()
                    if not d:
                        continue
                    try:
                        r = json.loads(d.decode("utf-8", "ignore"))
                    except ValueError:
                        continue
                    if isinstance(r, dict):
                        self.ny_rad(r)
            return self.rader


class MaalFil(Jsonl):
    def nullstill(self):
        super().nullstill()
        self.t = []

    def ny_rad(self, r):
        try:
            t = float(r["t"])
        except (KeyError, TypeError, ValueError):
            return
        if self.t and t < self.t[-1]:
            return  # hold listen sortert
        self.t.append(t)
        self.rader.append(r)

    def vindu(self, t0, t1):
        i = bisect.bisect_left(self.t, t0)
        j = bisect.bisect_right(self.t, t1)
        return self.rader[i:j]

    def naermest(self, t, maks=2.5):
        if not self.t:
            return None
        i = bisect.bisect_left(self.t, t)
        kand = [k for k in (i - 1, i) if 0 <= k < len(self.t)]
        k = min(kand, key=lambda k: abs(self.t[k] - t))
        return self.rader[k] if abs(self.t[k] - t) <= maks else None


F_BITER = Jsonl(BITER)
F_OKTER = Jsonl(OKTER)
F_MAAL = MaalFil(MAAL)


# ---------------------------------------------------------------------------
# Små hjelpere
# ---------------------------------------------------------------------------
def tall_eller_none(x):
    return x if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) else None


def snitt(liste):
    liste = [x for x in liste if x is not None]
    return sum(liste) / len(liste) if liste else None


def vektet(par):
    """par = [(verdi, vekt)]"""
    par = [(v, w) for v, w in par if v is not None and w]
    sw = sum(w for _, w in par)
    return sum(v * w for v, w in par) / sw if sw else None


def maks(liste):
    liste = [x for x in liste if x is not None]
    return max(liste) if liste else None


def minst(liste):
    liste = [x for x in liste if x is not None]
    return min(liste) if liste else None


def til_epoch(s):
    try:
        return datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return None


def iso_fra_epoch(t):
    return datetime.fromtimestamp(t).strftime("%Y-%m-%dT%H:%M:%S") if t else None


def ord_liste(t):
    return re.sub(r"[^\w\s]", " ", (t or "").lower()).split()


def nokkel(r):
    return "%s|%s|%s" % (r.get("run_id"), r.get("melding_id"), r.get("gjentakelse"))


def rund(x, d=1):
    return None if x is None else round(x, d)


# ---------------------------------------------------------------------------
# Arkiv (mapper, arkivering, notater) i resultater/arkiv.json
# ---------------------------------------------------------------------------
ARKIV_DATA = {"mapper": [], "okter": {}, "meldinger": {}}
ARKIV_MTIME = [None]


def les_arkiv():
    with LAAS:
        try:
            m = os.stat(ARKIV).st_mtime_ns
        except OSError:
            ARKIV_DATA["mapper"], ARKIV_DATA["okter"], ARKIV_DATA["meldinger"] = [], {}, {}
            ARKIV_MTIME[0] = None
            return ARKIV_DATA
        if m != ARKIV_MTIME[0]:
            try:
                with open(ARKIV, encoding="utf-8") as f:
                    d = json.load(f)
                mapper = [str(x) for x in d.get("mapper", []) if isinstance(x, str)]
                okter = {k: v for k, v in d.get("okter", {}).items() if isinstance(v, dict)}
                meld = {k: v for k, v in (d.get("meldinger") or {}).items() if isinstance(k, str) and isinstance(v, str)}
                ARKIV_DATA["mapper"], ARKIV_DATA["okter"], ARKIV_DATA["meldinger"] = mapper, okter, meld
            except (OSError, ValueError, AttributeError):
                pass
            ARKIV_MTIME[0] = m
        return ARKIV_DATA


def lagre_arkiv():
    tmp = ARKIV + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ARKIV_DATA, f, ensure_ascii=False, indent=1)
    os.replace(tmp, ARKIV)
    ARKIV_MTIME[0] = os.stat(ARKIV).st_mtime_ns


def rens_navn(x, maks_len=60):
    x = re.sub(r"\s+", " ", str(x or "")).strip()
    return x[:maks_len]


def arkiv_op(d):
    """Utfører én endring. Returnerer (ok, melding)."""
    with LAAS:
        les_arkiv()
        op = d.get("op")
        mapper, okter = ARKIV_DATA["mapper"], ARKIV_DATA["okter"]
        if op == "ny_mappe":
            navn = rens_navn(d.get("navn"))
            if not navn:
                return False, "Mappen må ha et navn"
            if navn.lower() in [m.lower() for m in mapper]:
                return False, "Finnes allerede"
            mapper.append(navn)
        elif op == "gi_nytt_navn":
            fra, til = rens_navn(d.get("fra")), rens_navn(d.get("til"))
            if fra not in mapper or not til:
                return False, "Ugyldig navn"
            if til.lower() in [m.lower() for m in mapper if m != fra]:
                return False, "Finnes allerede"
            mapper[mapper.index(fra)] = til
            for v in okter.values():
                if v.get("mappe") == fra:
                    v["mappe"] = til
        elif op == "slett_mappe":
            navn = rens_navn(d.get("navn"))
            if navn not in mapper:
                return False, "Finnes ikke"
            mapper.remove(navn)
            for v in okter.values():
                if v.get("mappe") == navn:
                    v["mappe"] = ""
        elif op == "sett":
            keys = [k for k in d.get("keys", []) if isinstance(k, str) and len(k) < 300][:500]
            if not keys:
                return False, "Ingen økter valgt"
            mappe = d.get("mappe")
            if mappe is not None:
                mappe = rens_navn(mappe)
                if mappe and mappe not in mapper:
                    return False, "Mappen finnes ikke"
            for k in keys:
                v = okter.setdefault(k, {})
                if mappe is not None:
                    v["mappe"] = mappe
                if "arkivert" in d:
                    v["arkivert"] = bool(d["arkivert"])
        elif op == "melding_kat":
            # Brukeren overstyrer kategorien til én melding (id = økt-nøkkel + første bit i meldingen)
            k, bit, kat = d.get("key"), d.get("bit"), d.get("kat")
            if not isinstance(k, str) or len(k) > 300 or not isinstance(bit, int):
                return False, "Ugyldig melding"
            if kat not in ("auto", "ingen") and kat not in ALVOR:
                return False, "Ugyldig kategori"
            mid = "%s#%d" % (k, bit)
            if kat == "auto":
                ARKIV_DATA["meldinger"].pop(mid, None)
            else:
                ARKIV_DATA["meldinger"][mid] = kat
        elif op == "notat":
            k = d.get("key")
            if not isinstance(k, str) or len(k) > 300:
                return False, "Ugyldig økt"
            okter.setdefault(k, {})["notat"] = str(d.get("tekst", ""))[:5000]
        else:
            return False, "Ukjent handling"
        # rydd bort tomme rader
        for k in [k for k, v in okter.items() if not (v.get("mappe") or v.get("arkivert") or v.get("notat"))]:
            del okter[k]
        lagre_arkiv()
        return True, "ok"


# ---------------------------------------------------------------------------
# Beregning per bit og per økt
# ---------------------------------------------------------------------------
def bit_beregn(b):
    lyd = tall_eller_none(b.get("lydlengde_ms")) or 0
    stille = bool(b.get("stille"))
    inf = None if stille else tall_eller_none(b.get("inferens_ms"))
    last = tall_eller_none(b.get("last_ms"))
    tot = tall_eller_none(b.get("cli_total_ms"))
    ren = tot - last if (tot is not None and last is not None and tot >= last) else None
    t0, t1 = til_epoch(b.get("t_inferens_start")), til_epoch(b.get("t_inferens_slutt"))
    a_slutt = til_epoch(b.get("t_audio_end"))
    if a_slutt is None and t1 is not None:
        a_slutt = t1 - (tall_eller_none(b.get("forsinkelse_ms")) or 0) / 1000.0
    a_start = (a_slutt - lyd / 1000.0) if (a_slutt is not None and lyd) else None
    ut = {
        "nr": b.get("bit_nr"),
        "tekst": b.get("tekst") or "",
        "tid": b.get("t_inferens_slutt") or "",
        "lyd_ms": lyd,
        "inferens_ms": inf,
        "latens_ms": None if stille else tall_eller_none(b.get("forsinkelse_ms")),
        "stille": stille,
        "start_epoch": a_start, "slutt_epoch": a_slutt,
        "niva_db": tall_eller_none(b.get("niva_db")),
        "last_ms": last,
        "encode_ms": tall_eller_none(b.get("encode_ms")),
        "decode_ms": tall_eller_none(b.get("decode_ms")),
        "annet_ms": tall_eller_none(b.get("annet_ms")),
        "ren_ms": ren,
        "rtf": round(inf / lyd, 3) if (inf is not None and lyd) else None,
        "rtf_ren": round(ren / lyd, 3) if (ren is not None and lyd) else None,
        "minne_topp_mb": tall_eller_none(b.get("minne_topp_mb")),
        "cpu_tid_ms": tall_eller_none(b.get("cpu_tid_ms")),
        "feil": bool(b.get("feil")),
        "effekt_w": None, "energi_j": None, "energi_per_lydsek_j": None,
        "temp_c": None, "klokke_mhz": None, "gpu_pst": None, "cpu_pst": None,
    }
    if t0 is not None and t1 is not None:
        sam = F_MAAL.vindu(t0, t1)
        if not sam:
            n = F_MAAL.naermest((t0 + t1) / 2)
            sam = [n] if n else []
        p = snitt([tall_eller_none(s.get("effekt_w")) for s in sam])
        ut["effekt_w"] = rund(p, 2)
        if p is not None and inf is not None:
            e = p * inf / 1000.0
            ut["energi_j"] = rund(e, 3)
            if lyd:
                ut["energi_per_lydsek_j"] = rund(e / (lyd / 1000.0), 3)
        ut["temp_c"] = maks([tall_eller_none(s.get("temp_c")) for s in sam])
        ut["klokke_mhz"] = rund(snitt([tall_eller_none(s.get("klokke_mhz")) for s in sam]), 0)
        ut["gpu_pst"] = rund(snitt([tall_eller_none(s.get("gpu_pst")) for s in sam]), 0)
        ut["cpu_pst"] = rund(snitt([tall_eller_none(s.get("cpu_pst")) for s in sam]), 0)
    return ut


def okt_vindu(bits, rad):
    """(start, slutt) i epoch-sekunder."""
    start = slutt = None
    if rad:
        start = til_epoch(rad.get("t_audio_start"))
        if start is None:
            slutt0 = til_epoch(rad.get("t_audio_end"))
            lyd = tall_eller_none(rad.get("lydlengde_ms"))
            if slutt0 is not None and lyd is not None:
                start = slutt0 - lyd / 1000.0
        slutt = til_epoch(rad.get("t_tekst_klar")) or til_epoch(rad.get("t_audio_end"))
    if bits:
        if start is None:
            e = til_epoch(bits[0].get("t_audio_end"))
            lyd = tall_eller_none(bits[0].get("lydlengde_ms")) or 0
            start = e - lyd / 1000.0 if e is not None else til_epoch(bits[0].get("t_inferens_start"))
        if slutt is None:
            slutt = til_epoch(bits[-1].get("t_inferens_slutt"))
    return start, slutt


# ---------------------------------------------------------------------------
# Meldinger og strukturert uttrekk (FS4)
#
# En melding = sammenhengende tale. Meldingen får ETT tidsstempel (når den startet,
# regnet fra lyden, ikke fra når transkriberingen ble ferdig). En melding avsluttes av
#   - pause (MELDING_PAUSE_SEK, standard 10 s uten tale),
#   - makslengde (MELDING_MAKS_SEK, standard 60 s),
#   - at siste ord er «over» / «over og ut» / «out».
# Stille biter (se STILLE_DB i scriptet) og biter uten tekst teller som pause.
#
# Uttrekket er regelbasert (nøkkelord og mønstre) og endrer aldri loggfilene.
# Egne ord og fartøysnavn legges i uttrekk_regler.json ved siden av visning.py:
#   {"ord": {"nod_sterk": ["mayday"], "haster": ["tomt for drivstoff"]},
#    "fartoy": ["Havørn", "Nordlys"]}
# ---------------------------------------------------------------------------
MELDING_PAUSE_SEK = float(os.environ.get("MELDING_PAUSE_SEK", "10"))
MELDING_MAKS_SEK = float(os.environ.get("MELDING_MAKS_SEK", "60"))
REGLER_FIL = os.environ.get("UTTREKK_REGLER", os.path.join(BASE, "uttrekk_regler.json"))

_TALL = {"null": 0, "en": 1, "ett": 1, "to": 2, "tre": 3, "fire": 4, "fem": 5, "seks": 6, "sju": 7, "syv": 7,
         "åtte": 8, "ni": 9, "ti": 10, "elleve": 11, "tolv": 12, "tretten": 13, "fjorten": 14, "femten": 15,
         "seksten": 16, "sytten": 17, "atten": 18, "nitten": 19, "tjue": 20, "tyve": 20, "tretti": 30,
         "førti": 40, "femti": 50, "seksti": 60, "sytti": 70, "åtti": 80, "nitti": 90, "hundre": 100}
TALLORD = "|".join(sorted(_TALL, key=len, reverse=True))
NUM = r"(?:\d{1,3}(?:[.,]\d+)?|(?:%s)(?:[- ]+(?:%s)){0,3})" % (TALLORD, TALLORD)
ORDTALL = _TALL
GRENSE_L = r"(?<![\wæøå])"
GRENSE_R = r"(?![\wæøå])"

STANDARD_REGLER = {
    # sterke nødord: mayday (inkl. hvordan Whisper kan skrive det) og «flash»
    "nod_sterk": [r"may\s?-?\s?day", r"mai\s?-?\s?dei", r"mei\s?-?\s?dei", r"m'?aider", r"\bflash\b",
                  r"nødmelding", r"nødsignal", r"nødanrop"],
    # svake nødord: alvorlig hendelse, men uten mayday
    "nod_svak": [r"mann over bord", r"man over bord", r"\bmob\b", r"\bsynker\b", r"synking",
                 r"forlater (?:skipet|fartøyet|båten)", r"forlate (?:skipet|fartøyet|båten)", r"\bbrann\b",
                 r"vanninntrenging", r"lekkasje", r"tar inn vann", r"kantring", r"kantrer"],
    # gjør «mayday» til nødtrafikk i stedet for ny nød (taushet, avlyst)
    "nodtrafikk": [r"s[eé]e?lonce", r"silence\s+may", r"taushet", r"avlys\w*", r"\bcancel\w*", r"falsk alarm"],
    "haster": [r"pan[\s-]*pan", r"pann[\s-]*pann", r"motorstopp", r"motorhavari", r"grunnstø\w+", r"kollisjon",
               r"kolliderte", r"tap av styring", r"mistet styringen", r"ingen styring", r"styringsvikt",
               r"ber om assistanse", r"trenger assistanse", r"trenger hjelp", r"ber om hjelp",
               r"\bslep\w*", r"syk om bord", r"\bskadd\w*", r"medisinsk", r"driver mot", r"\bdrivende\b"],
    "sikkerhet": [r"s[eé]curit[eé]", r"sekurit[eè]\w*", r"sikkerhetsmelding", r"\bkuling\w*", r"\bstorm\w*",
                  r"isfare", r"drivende gjenstand"],
    "kurs": [r"endrer kurs", r"kursendring", r"ny kurs", r"endring av kurs", GRENSE_L + r"kurs\s+(?:til\s+)?" + NUM,
             r"(?:svinger|dreier|vender)\s+(?:til\s+)?(?:babord|styrbord)", r"\bbabord\b", r"\bstyrbord\b",
             r"reduserer (?:farten|fart)", r"øker (?:farten|fart)", r"stopper maskin", NUM + r"\s*knop"],
}
ALVOR = {"nod": 6, "mulig_nod": 5, "haster": 4, "sikkerhet": 3, "nodtrafikk": 3, "kurs": 2, "posisjon": 1, "": 0}
_REGLER = {"sig": "?", "data": None}


def _regler():
    try:
        m = os.path.getmtime(REGLER_FIL)
    except OSError:
        m = None
    if _REGLER["data"] is not None and _REGLER["sig"] == m:
        return _REGLER["data"]
    ekstra = {}
    if m is not None:
        try:
            with open(REGLER_FIL, encoding="utf-8") as f:
                ekstra = json.load(f)
        except (OSError, ValueError):
            ekstra = {}
    pats = {k: list(v) for k, v in STANDARD_REGLER.items()}
    for k, v in (ekstra.get("ord") or {}).items() if isinstance(ekstra, dict) else []:
        if k in pats and isinstance(v, list):
            pats[k] += [GRENSE_L + re.escape(str(w)) + GRENSE_R for w in v if str(w).strip()]
    kjente = [str(x) for x in (ekstra.get("fartoy") or [])] if isinstance(ekstra, dict) else []
    comp = {k: re.compile("|".join("(?:%s)" % p for p in v), re.I) for k, v in pats.items() if v}
    _REGLER["data"] = {"comp": comp, "kjente": kjente}
    _REGLER["sig"] = m
    return _REGLER["data"]


def tall_fra_ord(s):
    s = (s or "").strip().lower().replace(",", ".")
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return s
    deler = [d for d in re.split(r"[-\s]+", s) if d]
    if deler and all(d in ORDTALL for d in deler):
        if len(deler) == 1:
            return str(ORDTALL[deler[0]])
        if all(ORDTALL[d] < 10 for d in deler):
            return "".join(str(ORDTALL[d]) for d in deler)
    return s


NAVN = r"[A-ZÆØÅ][\wæøå\-]+"
STASJON = r"(?:(?i:kystradio|kystvakten|redningssentralen|hovedredningssentralen)\s+)?"
TYPE = r"(?:(?i:fiskebåten|skipet|båten|fartøyet|lasteskipet|ferja|ferga|skøyta|redningsskøyta|m/s)\s+)?"
PROSEDYRE = {"mayday", "pan", "pan-pan", "securite", "sécurité", "sekuritè", "flash", "dette", "her",
             "over", "ut", "out", "seelonce", "silence", "mottatt"}
POS_RE = re.compile(GRENSE_L + r"(" + NUM + r")\s*(?:grader|°|º)\s*(?:(" + NUM + r")\s*(?:minutter|minutt|min|')\s*)?"
                    r"(nord|sør|øst|vest)" + GRENSE_R, re.I)
AVSTAND_RE = re.compile(GRENSE_L + r"(" + NUM + r")\s*nautiske\s*mil" + GRENSE_R, re.I)
STED_RE = re.compile(r"(?i:utenfor|ved|nær|nord for|sør for|øst for|vest for|på vei til|mot|i nærheten av)\s+("
                     + NAVN + r"(?:\s+" + NAVN + r")?)")
KURS_RE = re.compile(GRENSE_L + r"kurs\s+(?:til\s+)?(" + NUM + r")" + GRENSE_R, re.I)
FART_RE = re.compile(GRENSE_L + r"(" + NUM + r")\s*knop" + GRENSE_R, re.I)
POB_RE = re.compile(GRENSE_L + r"(?:(" + NUM + r")\s+personer\s+(?:om\s+bord|ombord)|pob\s*(" + NUM + r"))" + GRENSE_R, re.I)
KANAL_RE = re.compile(GRENSE_L + r"kanal\s+(" + NUM + r")" + GRENSE_R, re.I)
TYPEORD_RE = re.compile(r"(?i:fiskebåten|skipet|båten|fartøyet|lasteskipet|m/s|ferja|ferga|skøyta|redningsskøyta)\s+(" + NAVN + r")")


def _uten_gjentak(s):
    ord_ = s.split()
    ut = [w for i, w in enumerate(ord_) if i == 0 or w != ord_[i - 1]]
    return " ".join(ut)


def finn_fartoy(tekst, kjente):
    """Utleder (kaller, kalt, andre). Kalt/kaller kjennes av 'X, X, dette er Y' eller 'X X Y'."""
    kaller = kalt = None
    m = re.search(GRENSE_L + r"(" + NAVN + r")(?:[,.!]?\s+\1){1,2}[,.!]?\s+(?i:dette er|her er)\s+" + TYPE + r"(" + STASJON + NAVN + r")", tekst)
    if m:
        kalt, kaller = m.group(1), _uten_gjentak(m.group(2))
    else:
        m = re.search(r"(?i:dette er|her er)\s+" + TYPE + r"(" + STASJON + NAVN + r"(?:\s+" + NAVN + r")?)", tekst)
        if m:
            kaller = _uten_gjentak(m.group(1))
        else:
            m = re.search(GRENSE_L + r"(" + NAVN + r")(?:,?\s+\1){1,2},?\s+(" + NAVN + r")", tekst)
            if m and m.group(1).lower() not in PROSEDYRE and m.group(2).lower() not in PROSEDYRE:
                kalt, kaller = m.group(1), m.group(2)
    if kalt and kalt.lower() in PROSEDYRE:
        kalt = None
    andre = [x.group(1) for x in TYPEORD_RE.finditer(tekst)]
    for n in kjente:
        if n and re.search(GRENSE_L + re.escape(n) + GRENSE_R, tekst, re.I):
            andre.append(n)
    sett = {(kaller or "").lower(), (kalt or "").lower()}
    ut = []
    for n in andre:
        if n.lower() not in sett and n not in ut:
            ut.append(n)
    return kaller, kalt, ut


def uttrekk(tekst):
    """Regelbasert uttrekk fra én melding."""
    R = _regler()
    treff = []

    def finn(kat):
        c = R["comp"].get(kat)
        ut = [m.group(0) for m in c.finditer(tekst)] if c else []
        for o in ut:
            treff.append({"kat": kat, "ord": o})
        return ut

    sterk, svak, modifikator = finn("nod_sterk"), finn("nod_svak"), finn("nodtrafikk")
    haster, sikkerhet, kurs_treff = finn("haster"), finn("sikkerhet"), finn("kurs")

    felt = {}
    pos = [m.group(0).strip() for m in POS_RE.finditer(tekst)]
    if pos:
        felt["posisjon"] = ", ".join(pos)
    av = AVSTAND_RE.search(tekst)
    if av:
        felt["avstand"] = tall_fra_ord(av.group(1)) + " nautiske mil"
    st = STED_RE.search(tekst)
    if st:
        felt["sted"] = st.group(0).strip()
    k = KURS_RE.search(tekst)
    if k:
        t = tall_fra_ord(k.group(1))
        felt["kurs"] = t + "°" if t.isdigit() else t
    f = FART_RE.search(tekst)
    if f:
        felt["fart"] = tall_fra_ord(f.group(1)) + " knop"
    p = POB_RE.search(tekst)
    if p:
        felt["personer"] = tall_fra_ord(p.group(1) or p.group(2))
    kn = KANAL_RE.search(tekst)
    if kn:
        felt["kanal"] = tall_fra_ord(kn.group(1))
    kaller, kalt, andre = finn_fartoy(tekst, R["kjente"])
    if kaller:
        felt["fra"] = kaller
    if kalt:
        felt["til"] = kalt
    if andre:
        felt["fartoy"] = andre

    if sterk or svak:
        if sterk and modifikator:
            kat = "nodtrafikk"
        elif len(sterk) >= 2 or "posisjon" in felt or "fra" in felt:
            kat = "nod"
        else:
            kat = "mulig_nod"
    elif haster:
        kat = "haster"
    elif sikkerhet:
        kat = "sikkerhet"
    elif kurs_treff or "kurs" in felt or "fart" in felt:
        kat = "kurs"
    elif "posisjon" in felt:
        kat = "posisjon"
    else:
        kat = ""
    return {"kategori": kat, "alvor": ALVOR[kat], "markert": bool(kat), "treff": treff[:16], "felt": felt}


AVSLUTT_RE = re.compile(GRENSE_L + r"(?:over(?:\s+og\s+(?:ut|out))?|out)[\s.!?,]*$", re.I)


def lag_meldinger(bb, live, key=None):
    """Grupperer bitene (fra bit_beregn) til meldinger med ett tidsstempel hver."""
    ut = []
    cur = None
    siste_slutt = None
    for b in bb:
        s0, s1 = b.get("start_epoch"), b.get("slutt_epoch")
        if s1 is not None:
            siste_slutt = s1 if siste_slutt is None else max(siste_slutt, s1)
        tekst = (b.get("tekst") or "").strip()
        if b.get("stille") or not tekst:
            continue
        ny = cur is None
        if not ny:
            gap = (s0 - cur["_slutt"]) if (s0 is not None and cur["_slutt"] is not None) else 0
            if cur["_ferdig"]:
                ny = True
            elif gap >= MELDING_PAUSE_SEK:
                ny = True
            elif s0 is not None and cur["_start"] is not None and s0 - cur["_start"] >= MELDING_MAKS_SEK:
                cur["avslutning"] = "maks"
                ny = True
        if ny:
            cur = {"_start": s0, "_slutt": s1, "_ferdig": False, "tekster": [], "biter": [], "avslutning": "pause"}
            ut.append(cur)
        cur["tekster"].append(tekst)
        cur["biter"].append(b.get("nr"))
        if s1 is not None:
            cur["_slutt"] = s1
        if AVSLUTT_RE.search(tekst):
            cur["_ferdig"] = True
            cur["avslutning"] = "over"
    res = []
    overstyr = les_arkiv().get("meldinger", {})
    for i, m in enumerate(ut):
        tekst = " ".join(m["tekster"])
        start, slutt = m["_start"], m["_slutt"]
        siste = (i == len(ut) - 1)
        apen = bool(live and siste and not m["_ferdig"] and siste_slutt is not None and slutt is not None
                    and siste_slutt - slutt < MELDING_PAUSE_SEK)
        r = {"nr": i + 1, "start": iso_fra_epoch(start), "start_epoch": start, "slutt_epoch": slutt,
             "varighet_sek": round(slutt - start, 1) if (start is not None and slutt is not None) else None,
             "tekst": tekst, "ord": len(ord_liste(tekst)), "biter": m["biter"], "apen": apen,
             "avslutning": m["avslutning"]}
        r.update(uttrekk(tekst))
        r["kategori_auto"] = r["kategori"]
        r["overstyrt"] = False
        v = overstyr.get("%s#%s" % (key, m["biter"][0])) if key is not None else None
        if v is not None:
            kat = "" if v == "ingen" else v
            if kat in ALVOR:
                r["kategori"], r["alvor"], r["markert"], r["overstyrt"] = kat, ALVOR[kat], bool(kat), True
        res.append(r)
    return res


def okt_sammendrag(key, bits, rad, arkiv):
    first = bits[0] if bits else {}
    kilde = rad or first
    start, slutt = okt_vindu(bits, rad)
    bb = [bit_beregn(b) for b in bits]
    lyd_sek = sum(b["lyd_ms"] for b in bb) / 1000.0
    tekst = (rad.get("tekst") if rad else None) or " ".join(b["tekst"] for b in bb if b["tekst"])

    # energi: summert over bitene som har effektmåling
    med_e = [b for b in bb if b["energi_j"] is not None]
    energi_inf = sum(b["energi_j"] for b in med_e) if med_e else None
    lyd_e = sum(b["lyd_ms"] for b in med_e) / 1000.0
    effekt_inf = vektet([(b["effekt_w"], b["inferens_ms"]) for b in bb])

    # hele økta: alle målinger i vinduet (inkluderer opptak mellom inferensene)
    sam = F_MAAL.vindu(start, slutt) if (start is not None and slutt is not None) else []
    p_okt = snitt([tall_eller_none(s.get("effekt_w")) for s in sam])
    varighet = (slutt - start) if (start is not None and slutt is not None) else None
    thr = [s.get("throttled") for s in sam if isinstance(s.get("throttled"), int)]

    ark = arkiv["okter"].get(key, {})
    over1 = [b["rtf"] for b in bb if b["rtf"] is not None]
    live = rad is None
    mld = lag_meldinger(bb, live, key)

    def sn(felt):
        return snitt([b[felt] for b in bb])

    return {
        "key": key,
        "live": live,
        "start": iso_fra_epoch(start),
        "start_epoch": start,
        "slutt": iso_fra_epoch(slutt),
        "melding_id": kilde.get("melding_id"),
        "gjentakelse": kilde.get("gjentakelse"),
        "run_id": kilde.get("run_id"),
        "maskinvare": kilde.get("maskinvare"),
        "modell": kilde.get("modell"),
        "kvantisering": kilde.get("kvantisering"),
        "prompt": kilde.get("prompt") or "",
        "strommodus": kilde.get("strommodus") or "ukjent",
        "kjoling": kilde.get("kjoling") or "ukjent",
        "enhet_modell": (rad or {}).get("enhet_modell") or "",
        "feil": bool(rad.get("feil")) if rad else False,
        "ord": len(ord_liste(tekst)),
        "n_biter": len(bb),
        "n_stille": sum(1 for x in bb if x["stille"]),
        "n_meldinger": len(mld),
        "n_markerte": sum(1 for x in mld if x["markert"]),
        "n_nod": sum(1 for x in mld if x["kategori"] in ("nod", "mulig_nod")),
        "lyd_sek": rund(lyd_sek, 1),
        "varighet_sek": rund(varighet, 1),
        "inferens_ms": rund(sn("inferens_ms"), 0),
        "ren_ms": rund(sn("ren_ms"), 0),
        "last_ms": rund(sn("last_ms"), 0),
        "latens_ms": rund(sn("latens_ms"), 0),
        "latens_maks_ms": maks([b["latens_ms"] for b in bb]),
        "rtf": rund(vektet([(b["rtf"], b["lyd_ms"]) for b in bb]), 3),
        "rtf_maks": rund(maks(over1), 3),
        "rtf_ren": rund(vektet([(b["rtf_ren"], b["lyd_ms"]) for b in bb]), 3),
        "over1_pst": rund(100.0 * sum(1 for x in over1 if x > 1.0) / len(over1), 0) if over1 else None,
        "effekt_w": rund(effekt_inf, 2),
        "effekt_okt_w": rund(p_okt, 2),
        "energi_inf_j": rund(energi_inf, 2),
        "energi_per_lydsek_j": rund(energi_inf / lyd_e, 3) if (energi_inf is not None and lyd_e) else None,
        "energi_okt_j": rund(p_okt * varighet, 1) if (p_okt is not None and varighet) else None,
        "temp_maks_c": maks([tall_eller_none(s.get("temp_c")) for s in sam]),
        "temp_snitt_c": rund(snitt([tall_eller_none(s.get("temp_c")) for s in sam]), 1),
        "klokke_snitt_mhz": rund(snitt([tall_eller_none(s.get("klokke_mhz")) for s in sam]), 0),
        "klokke_min_mhz": minst([tall_eller_none(s.get("klokke_mhz")) for s in sam]),
        "gpu_pst": rund(snitt([tall_eller_none(s.get("gpu_pst")) for s in sam]), 0),
        "cpu_pst": rund(snitt([tall_eller_none(s.get("cpu_pst")) for s in sam]), 0),
        "ram_maks_mb": maks([tall_eller_none(s.get("ram_mb")) for s in sam]),
        "minne_topp_mb": maks([b["minne_topp_mb"] for b in bb]),
        "strupet": any((v & 0xE) for v in thr) if thr else None,
        "gpu_brukt": next((b.get("gpu_brukt") for b in bits if b.get("gpu_brukt") is not None), None),
        "traader": next((b.get("traader") for b in bits if b.get("traader") is not None), None),
        "mappe": ark.get("mappe", ""),
        "arkivert": bool(ark.get("arkivert")),
        "har_notat": bool(ark.get("notat")),
    }, bb, sam


def grupper_okter():
    """Returnerer (liste med (key, bits, rad) i tidsrekkefølge)."""
    biter = F_BITER.oppdater()
    okter = F_OKTER.oppdater()
    F_MAAL.oppdater()
    per = {}
    rekkefolge = []
    for b in biter:
        k = nokkel(b)
        if k not in per:
            per[k] = {"bits": [], "rad": None}
            rekkefolge.append(k)
        per[k]["bits"].append(b)
    for o in okter:
        k = nokkel(o)
        if k not in per:
            per[k] = {"bits": [], "rad": None}
            rekkefolge.append(k)
        per[k]["rad"] = o
    ut = [(k, per[k]["bits"], per[k]["rad"]) for k in rekkefolge]
    return ut


CACHE = {}


def alle_sammendrag():
    with LAAS:
        arkiv = les_arkiv()
        ut = []
        for k, bits, rad in grupper_okter():
            sig = (len(bits), rad is not None, arkiv["okter"].get(k, {}).get("mappe"),
                   arkiv["okter"].get(k, {}).get("arkivert"), bool(arkiv["okter"].get(k, {}).get("notat")))
            c = CACHE.get(k)
            if c and c[0] == sig:
                ut.append(c[1])
                continue
            s, _, _ = okt_sammendrag(k, bits, rad, arkiv)
            slutt = til_epoch(s["slutt"]) if s["slutt"] else None
            if rad is not None and slutt and time.time() - slutt > 5:
                CACHE[k] = (sig, s)
            ut.append(s)
        ut.sort(key=lambda s: s["start_epoch"] or 0, reverse=True)
        return ut


def okt_detalj(key):
    with LAAS:
        arkiv = les_arkiv()
        for k, bits, rad in grupper_okter():
            if k != key:
                continue
            s, bb, sam = okt_sammendrag(k, bits, rad, arkiv)
            start, slutt = okt_vindu(bits, rad)
            serie = []
            if start is not None and slutt is not None:
                v = F_MAAL.vindu(start - 3, slutt + 3)
                steg = max(1, len(v) // 900)
                for x in v[::steg]:
                    serie.append({
                        "t": round(x["t"] - start, 2),
                        "effekt_w": tall_eller_none(x.get("effekt_w")),
                        "temp_c": tall_eller_none(x.get("temp_c")),
                        "klokke_mhz": tall_eller_none(x.get("klokke_mhz")),
                        "gpu_mhz": tall_eller_none(x.get("gpu_mhz")),
                        "gpu_pst": tall_eller_none(x.get("gpu_pst")),
                        "cpu_pst": tall_eller_none(x.get("cpu_pst")),
                        "ram_mb": tall_eller_none(x.get("ram_mb")),
                    })
            s["notat"] = arkiv["okter"].get(k, {}).get("notat", "")
            s["prompt_tekst"] = s["prompt"]
            s["tekst"] = (rad.get("tekst") if rad else None) or " ".join(b["tekst"] for b in bb if b["tekst"])
            return {"okt": s, "biter": bb, "meldinger": lag_meldinger(bb, s["live"], k), "serie": serie, "effekt_kilde": next(
                (x.get("effekt_kilde") for x in reversed(F_MAAL.rader[-50:]) if x.get("effekt_kilde")), None)}
        return None


def naa_json():
    """Til Oversikt: gjeldende (siste) økt med litt live-info."""
    with LAAS:
        gr = grupper_okter()
        if not gr:
            return None, 0
        # nyeste økt som har biter (gamle økter som bare finnes i resultatfila ligger sist i lista, men er ikke "nå")
        med_biter = [g for g in gr if g[1]]
        k, bits, rad = (med_biter or gr)[-1]
        s, bb, sam = okt_sammendrag(k, bits, rad, les_arkiv())
        return {
            "key": k, "live": s["live"], "maskinvare": s["maskinvare"], "modell": s["modell"],
            "kvantisering": s["kvantisering"], "melding_id": s["melding_id"], "gjentakelse": s["gjentakelse"],
            "strommodus": s["strommodus"], "ord": s["ord"],
            "latens_ms": s["latens_ms"], "rtf": s["rtf"], "energi_per_lydsek_j": s["energi_per_lydsek_j"],
            "biter": [{"nr": b["nr"], "tekst": b["tekst"], "tid": b["tid"], "latens_ms": b["latens_ms"],
                       "lyd_ms": b["lyd_ms"]} for b in bb],
            "meldinger": lag_meldinger(bb, s["live"], k),
        }, len(gr)


def data_json():
    naa, antall = naa_json()
    sist = F_MAAL.rader[-1] if F_MAAL.rader else None
    levende = bool(sist) and (time.time() - float(sist.get("t", 0))) < 5
    arkiv = les_arkiv()
    return {
        "tid": time.time(),
        "enhet": ENHET,
        "naa": naa,
        "maaler": {"ok": levende, "effekt_w": sist.get("effekt_w"), "temp_c": sist.get("temp_c"),
                   "klokke_mhz": sist.get("klokke_mhz"), "kilde": sist.get("effekt_kilde")} if sist else None,
        # endres når nye biter/økter/arkivvalg kommer, slik at siden vet når den må hente listen på nytt
        "sig": "%d|%d|%s|%s" % (len(F_BITER.rader), len(F_OKTER.rader), ARKIV_MTIME[0], len(arkiv["mapper"])),
    }



SIDE = r"""<!doctype html>
<html lang="no">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Tale til tekst</title>
<style>
  :root {
    --bg: #0b0f14; --panel: #131922; --kant: #252d38; --tekst: #f2f5f8;
    --gammel: #8f9cab; --dempet: #7f8b98; --aksent: #6cb6ff; --ok: #4cc38a; --varsel: #f0883e; --feil: #f85149; --aktivtekst: #04121f;
  }
  :root[data-theme="light"] {
    --bg: #f4f6f9; --panel: #ffffff; --kant: #d5dce5; --tekst: #12161c;
    --gammel: #6b7684; --dempet: #566271; --aksent: #1f6fd1; --ok: #138a58; --varsel: #c2570f; --feil: #d1322b; --aktivtekst: #ffffff;
  }
  * { box-sizing: border-box; }
  html { background: var(--bg); }
  body {
    margin: 0; height: 100vh; display: flex; flex-direction: column; overflow: hidden;
    background: var(--bg); color: var(--tekst);
    font: 16px/1.5 system-ui, -apple-system, "Segoe UI", Roboto, sans-serif;
    font-variant-numeric: tabular-nums;
  }

  /* ---------- Topplinje ---------- */
  .topp {
    flex: none; display: grid; grid-template-columns: 1fr auto 1fr; align-items: center; gap: 12px;
    padding: 14px clamp(16px, 3vw, 40px);
  }
  .merke { font-size: 1.1rem; font-weight: 650; letter-spacing: .02em; }
  .faner { display: inline-flex; gap: 4px; padding: 4px; background: var(--panel); border: 1px solid var(--kant); border-radius: 12px; }
  .faner button {
    font: inherit; font-weight: 650; font-size: .95rem; padding: 8px 22px; border: 0; border-radius: 9px;
    background: transparent; color: var(--dempet); cursor: pointer;
  }
  .faner button:hover { color: var(--tekst); }
  .faner button.aktiv { background: var(--aksent); color: var(--aktivtekst); }
  .hoyre { justify-self: end; display: flex; align-items: center; gap: 10px; }
  .tema { font: inherit; font-size: 1.05rem; padding: 0 16px; height: 38px; border-radius: 999px; font-weight: 650; font-size: .95rem; border: 1px solid var(--kant); background: var(--panel); color: var(--tekst); cursor: pointer; }
  .kobler .prikk { background: var(--varsel); animation: puls 1s infinite; }
  .liten { margin-left: auto; font: inherit; font-size: .8rem; text-transform: none; letter-spacing: 0; padding: 3px 12px; border-radius: 8px; border: 1px solid var(--kant); background: transparent; color: var(--dempet); cursor: pointer; }
  .liten:hover { color: var(--tekst); }
  #tekst .tom.stille { color: var(--varsel); }
  #tekst .lytter { margin-top: .2em; }
  .rutelinje { stroke: var(--kant); }
  .status {
    justify-self: end; display: inline-flex; align-items: center; gap: 10px; padding: 6px 16px; border-radius: 999px;
    border: 1px solid var(--kant); background: var(--panel); font-weight: 650; font-size: .95rem;
  }
  .prikk { width: .7em; height: .7em; border-radius: 50%; background: var(--dempet); }
  .live .prikk { background: var(--feil); animation: puls 1.2s infinite; }
  .ferdig .prikk { background: var(--ok); }
  @keyframes puls { 50% { opacity: .25; } }

  /* ---------- Sider ---------- */
  .side { flex: 1; min-height: 0; display: none; }
  body.v-oversikt #oversikt { display: grid; }

  /* ---------- Oversikt ---------- */
  #oversikt {
    grid-template-columns: minmax(0, .6fr) auto minmax(0, .8fr) auto minmax(0, 1.7fr);
    grid-template-rows: minmax(0, min(35vh, 350px)) minmax(0, min(44vh, 440px)); align-content: center;
    gap: 10px; align-items: stretch;
    padding: 4px clamp(16px, 3vw, 40px) clamp(16px, 3vh, 32px);
  }
  .kort {
    background: var(--panel); border: 1px solid var(--kant); border-radius: 16px; padding: 18px 20px;
    display: flex; flex-direction: column; min-height: 0; min-width: 0;
  }
  .kort h2 { display: flex; align-items: center; gap: 10px; margin: 0 0 4px; font-size: .8rem; font-weight: 650; color: var(--dempet); text-transform: uppercase; letter-spacing: .08em; }
  .kort h2 .nr { display: inline-grid; place-items: center; width: 1.7em; height: 1.7em; border-radius: 50%; background: var(--kant); color: var(--tekst); font-size: .95em; }
  .undertittel { color: var(--dempet); font-size: .9rem; margin-bottom: 14px; min-height: 1.4em; }
  .pil { align-self: center; color: var(--dempet); font-size: 1.8rem; line-height: 1; }

  /* Lyd inn */
  #bolge { flex: 1; min-height: 120px; width: 100%; display: block; }
  .nivarad { display: flex; align-items: center; justify-content: space-between; gap: 12px; margin-top: 12px; }
  .merkelapp { padding: 3px 12px; border-radius: 999px; font-weight: 650; font-size: .9rem; background: var(--kant); }
  .merkelapp.bra { background: rgba(76,195,138,.16); }
  .merkelapp.middels { background: rgba(240,136,62,.18); }
  .merkelapp.darlig { background: rgba(248,81,73,.18); }
  #nivadb { color: var(--dempet); font-size: .95rem; }

  .lampeboks { flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 12px; }
  .lampe { width: clamp(34px, 3vw, 48px); aspect-ratio: 1; border-radius: 50%; background: var(--feil); box-shadow: 0 0 16px rgba(248,81,73,.45); transition: background .3s, box-shadow .3s; }
  .lampe.paa { background: var(--ok); box-shadow: 0 0 18px rgba(76,195,138,.55); }
  .lampetekst { font-size: 1rem; font-weight: 650; text-align: center; }

  /* Whisper */
  .modell { font-size: clamp(1.6rem, 2.4vw, 2.6rem); font-weight: 700; line-height: 1.1; letter-spacing: -.01em; word-break: break-word; }
  .enhetnavn { color: var(--dempet); margin-top: 4px; }
  .whisperstatus { margin-top: 18px; font-weight: 650; display: flex; align-items: center; gap: 10px; }
  .aktiv-prikk { width: .7em; height: .7em; border-radius: 50%; background: var(--dempet); flex: none; }
  .aktiv-prikk.paa { background: var(--aksent); animation: puls 1s infinite; }
  .bitrad { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 14px; }
  .bitrute { width: 16px; height: 16px; border-radius: 4px; border: 1px solid var(--kant); }
  .bitrute.tekst { background: var(--aksent); border-color: var(--aksent); }
  .bitrute.ny { animation: puls 1s infinite; }
  .bitforklaring { color: var(--dempet); font-size: .85rem; margin-top: 8px; }
  .forsinkelse { margin-top: auto; padding-top: 16px; color: var(--dempet); }
  .forsinkelse b { color: var(--tekst); font-size: 1.8rem; font-weight: 650; margin-left: 4px; }

  /* Tekst ut */
  .boks { flex: 1; min-height: 0; overflow: hidden; display: flex; flex-direction: column; justify-content: flex-start; }
  .boks.fullt {
    justify-content: flex-end;
    -webkit-mask-image: linear-gradient(to bottom, transparent 0, #000 14%);
            mask-image: linear-gradient(to bottom, transparent 0, #000 14%);
  }
  .boks.fullt #tekst { padding-top: 1em; }
  #tekst { font-size: clamp(1.15rem, 1.9vw, 2.1rem); line-height: 1.4; font-weight: 500; overflow-wrap: anywhere; }
  #tekst .linje { display: flex; gap: .8em; align-items: baseline; margin-bottom: .45em; }
  #tekst .tid { flex: none; color: var(--dempet); font-size: .55em; font-weight: 600; letter-spacing: .02em; }
  #tekst .linje.gammel .bit { color: var(--gammel); }
  #tekst .bit { color: var(--tekst); transition: color .6s; }
  #tekst .bit.gammel { color: var(--gammel); }
  #tekst .bit.ny { animation: inn .9s ease-out; }
  @keyframes inn { from { opacity: 0; transform: translateY(.25em); } to { opacity: 1; transform: none; } }
  #tekst .tom { color: var(--dempet); font-size: .85em; }
  .prikker::after { content: ""; animation: prikker 1.6s steps(4, end) infinite; }
  @keyframes prikker { 0% { content: ""; } 25% { content: "."; } 50% { content: ".."; } 75% { content: "..."; } }


  /* ---------- Markerte meldinger (strukturert uttrekk) ---------- */
  .kat-nod { --kc: #f85149; --kt: #ffffff; } .kat-mulig_nod { --kc: #ff6a3d; --kt: #ffffff; }
  .kat-haster { --kc: #f0883e; --kt: #1a0e00; } .kat-sikkerhet { --kc: #e3b341; --kt: #1a1400; }
  .kat-kurs { --kc: #4a9eff; --kt: #04121f; } .kat-posisjon { --kc: #3ec3d6; --kt: #04121f; }
  .kat-nodtrafikk { --kc: #b48ef7; --kt: #12061f; }
  .kort.markerte { grid-column: 1 / -1; }
  .kort.markerte h2 .antall { margin-left: auto; text-transform: none; letter-spacing: 0; font-weight: 600; }
  .kort.markerte.alarm { border-color: var(--feil); animation: alarmkant 1.2s infinite; }
  .kort.markerte.alarm .undertittel { color: var(--feil); font-weight: 700; }
  @keyframes alarmkant { 50% { box-shadow: 0 0 0 3px rgba(248,81,73,.4); } }
  .mliste { flex: 1; min-height: 0; display: flex; gap: 12px; overflow-x: auto; overflow-y: hidden; padding-bottom: 6px; }
  .mkort { flex: 0 0 clamp(270px, 28vw, 440px); min-height: 0; display: flex; flex-direction: column; gap: 4px; overflow-y: auto;
           border: 1px solid var(--kant); border-left: 6px solid var(--kc); border-radius: 12px; padding: 10px 14px; background: var(--bg); }
  .mkort.alarm { border-color: var(--kc); animation: alarmkant 1.2s infinite; }
  .mtopp { display: flex; align-items: center; gap: 10px; }
  .merke { display: inline-block; background: var(--kc); color: var(--kt); padding: 1px 10px; border-radius: 999px; font-weight: 700; font-size: .78rem; text-transform: uppercase; letter-spacing: .04em; }
  .mtid { margin-left: auto; color: var(--dempet); font-size: .85rem; font-variant-numeric: tabular-nums; }
  .mtekst { font-size: 1rem; line-height: 1.4; overflow-wrap: anywhere; }
  mark.treff { background: rgba(240,180,0,.3); color: inherit; border-radius: 3px; padding: 0 2px; }
  .felt { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip { font-size: .8rem; padding: 1px 8px; border-radius: 8px; border: 1px solid var(--kant); background: var(--panel); }
  .chip b { color: var(--dempet); font-weight: 600; margin-right: 4px; }
  .kvitter { font: inherit; font-size: .8rem; padding: 2px 10px; border-radius: 8px; border: 1px solid var(--kant); background: transparent; color: var(--tekst); cursor: pointer; }
  .kvitter:hover { border-color: var(--kc); }
  .mbunn { margin-top: auto; display: flex; align-items: center; gap: 8px; padding-top: 4px; }
  .mbunn-tekst { font-size: .75rem; color: var(--dempet); }
  .kvelger { font: inherit; font-size: .78rem; background: var(--panel); color: var(--tekst); border: 1px solid var(--kant); border-radius: 8px; padding: 2px 6px; cursor: pointer; }
  #tekst .merke { font-size: .5em; margin-right: .6em; vertical-align: .15em; }
  .transkript .merke { font-size: .68rem; margin-right: .5em; }
  .transkript .felt { margin-top: 4px; }

  @media (max-width: 1000px) {
    body { overflow: auto; height: auto; min-height: 100vh; }
    #oversikt { grid-template-columns: minmax(0, 1fr); grid-template-rows: none; align-content: start; overflow: visible; }
    .pil { display: none; }
    .kort { min-height: 240px; }
    .kort.markerte { min-height: 280px; }
    .topp { grid-template-columns: 1fr; justify-items: start; }
    .status { justify-self: start; }
  }

  /* ---------- Detaljer ---------- */
  #detaljer { padding: 4px clamp(16px, 3vw, 40px) 48px; }
  #detaljer h2 { font-size: .8rem; margin: 0 0 12px; font-weight: 600; color: var(--dempet); text-transform: uppercase; letter-spacing: .08em; }
  .panel { background: var(--panel); border: 1px solid var(--kant); border-radius: 14px; padding: 20px 22px; }
  .rutenett { display: grid; gap: 16px; grid-template-columns: repeat(12, 1fr); }
  .stor { grid-column: span 12; }
  .halv { grid-column: span 6; }
  @media (max-width: 900px) { .halv { grid-column: span 12; } }
  .meta { color: var(--dempet); font-size: .95rem; display: flex; flex-wrap: wrap; gap: 4px 18px; }
  .meta b { color: var(--tekst); font-weight: 600; }
  .fliser { display: grid; gap: 16px; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); }
  .flis .tall { font-size: clamp(1.8rem, 3vw, 2.8rem); font-weight: 650; line-height: 1.1; }
  .flis .enhet { font-size: 1rem; color: var(--dempet); font-weight: 400; margin-left: 4px; }
  .flis .notat { color: var(--dempet); font-size: .85rem; margin-top: 6px; min-height: 1.3em; }
  .bra { color: var(--ok); } .middels { color: var(--varsel); } .darlig { color: var(--feil); }
  svg { width: 100%; height: 190px; display: block; }
  svg text { fill: var(--dempet); font-size: 11px; font-family: inherit; }
  .forklaring { color: var(--dempet); font-size: .85rem; margin-top: 8px; }
  table { width: 100%; border-collapse: collapse; font-size: .95rem; }
  th { text-align: left; color: var(--dempet); font-weight: 600; font-size: .8rem; padding: 6px 10px; border-bottom: 1px solid var(--kant); }
  td { padding: 8px 10px; border-bottom: 1px solid var(--kant); vertical-align: top; }
  td.tall, th.tall { text-align: right; white-space: nowrap; }
  td.klipp { max-width: 38ch; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--dempet); }
  tr:last-child td { border-bottom: 0; }
  .tom-rad { color: var(--dempet); padding: 14px 10px; }

  /* ---------- Nye sider: felles ---------- */
  body.v-analyse #analyse { display: block; overflow-y: auto; }
  body.v-okter #okter { display: block; overflow-y: auto; }
  .side-innhold { padding: 4px clamp(16px, 3vw, 40px) 48px; max-width: 1700px; margin: 0 auto; }
  .side-innhold h2 { font-size: .8rem; margin: 0 0 12px; font-weight: 650; color: var(--dempet); text-transform: uppercase; letter-spacing: .08em; }
  .panel.stram { padding: 16px 18px; }
  .stabel { display: flex; flex-direction: column; gap: 16px; }
  .liten-tekst { color: var(--dempet); font-size: .85rem; }
  .tom-melding { color: var(--dempet); padding: 24px 8px; text-align: center; }
  button.knapp { font: inherit; font-size: .9rem; font-weight: 600; padding: 6px 14px; border-radius: 9px; border: 1px solid var(--kant); background: var(--panel); color: var(--tekst); cursor: pointer; }
  button.knapp:hover { border-color: var(--dempet); }
  button.knapp.primaer { background: var(--aksent); border-color: var(--aksent); color: var(--aktivtekst); }
  button.knapp:disabled { opacity: .45; cursor: default; }
  select, input[type="text"], textarea {
    font: inherit; font-size: .9rem; color: var(--tekst); background: var(--bg); border: 1px solid var(--kant);
    border-radius: 9px; padding: 6px 10px; max-width: 100%;
  }
  textarea { width: 100%; min-height: 70px; resize: vertical; }
  .rad { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
  .chip { font: inherit; font-size: .85rem; font-weight: 600; padding: 4px 12px; border-radius: 999px; border: 1px solid var(--kant); background: transparent; color: var(--dempet); cursor: pointer; }
  .chip:hover { color: var(--tekst); border-color: var(--dempet); }
  .chip.paa { background: var(--aksent); border-color: var(--aksent); color: var(--aktivtekst); }
  .filtergruppe { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 8px; padding: 6px 0; border-top: 1px solid var(--kant); }
  .filtergruppe:first-child { border-top: 0; }
  .filtergruppe .gruppenavn { width: 110px; flex: none; color: var(--dempet); font-size: .8rem; font-weight: 650; text-transform: uppercase; letter-spacing: .06em; }
  .seg { display: inline-flex; gap: 2px; padding: 3px; border: 1px solid var(--kant); border-radius: 10px; background: var(--bg); }
  .seg button { font: inherit; font-size: .85rem; font-weight: 650; padding: 4px 14px; border: 0; border-radius: 8px; background: transparent; color: var(--dempet); cursor: pointer; }
  .seg button.aktiv { background: var(--aksent); color: var(--aktivtekst); }

  /* sammendragsfliser */
  .flis-rad { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); }
  .flis2 { background: var(--panel); border: 1px solid var(--kant); border-radius: 12px; padding: 12px 14px; }
  .flis2 .navn { color: var(--dempet); font-size: .75rem; font-weight: 650; text-transform: uppercase; letter-spacing: .06em; }
  .flis2 .verdi { font-size: 1.7rem; font-weight: 650; line-height: 1.2; margin-top: 2px; }
  .flis2 .verdi small { font-size: .9rem; color: var(--dempet); font-weight: 500; margin-left: 4px; }
  .flis2 .notat { color: var(--dempet); font-size: .78rem; min-height: 1.1em; }

  /* sammenligning: vannrette søyler */
  .graf-rutenett { display: grid; gap: 16px; grid-template-columns: repeat(auto-fit, minmax(380px, 1fr)); }
  .graf-kort { background: var(--panel); border: 1px solid var(--kant); border-radius: 14px; padding: 14px 16px 12px; min-width: 0; }
  .graf-kort h3 { margin: 0 0 8px; font-size: .95rem; font-weight: 650; }
  .graf-kort .forklaring { margin-top: 6px; }
  .graf-kort svg { width: 100%; height: auto; display: block; }
  .tegnforklaring { display: flex; flex-wrap: wrap; gap: 4px 14px; margin-top: 6px; color: var(--dempet); font-size: .8rem; }
  .tegnforklaring i { display: inline-block; width: .8em; height: .8em; border-radius: 3px; margin-right: 5px; vertical-align: -1px; }
  .sbar { display: grid; grid-template-columns: minmax(110px, 38%) 1fr; gap: 10px; align-items: center; padding: 5px 0; }
  .sbar .navn { font-size: .85rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .sbar .spor { position: relative; display: flex; flex-direction: column; gap: 3px; }
  .sbar .linje-rad { position: relative; height: 16px; background: var(--bg); border-radius: 4px; }
  .sbar .fyll { position: absolute; inset: 0 auto 0 0; border-radius: 4px; min-width: 2px; }
  .sbar .verdi { position: absolute; top: 0; line-height: 16px; font-size: .75rem; font-weight: 650; color: var(--tekst); white-space: nowrap; }
  .sbar .ref { position: absolute; top: -2px; bottom: -2px; width: 0; border-left: 2px dashed var(--varsel); }
  .ingen-data { color: var(--dempet); font-size: .9rem; padding: 18px 4px; }
  #tips { position: fixed; z-index: 20; pointer-events: none; display: none; background: var(--panel); color: var(--tekst); border: 1px solid var(--kant); border-radius: 8px; padding: 6px 10px; font-size: .8rem; box-shadow: 0 4px 14px rgba(0,0,0,.35); white-space: pre; }

  /* økttabell */
  .tabell-rull { overflow-x: auto; }
  tr.klikk { cursor: pointer; }
  tr.klikk:hover td { background: var(--bg); }
  tr.valgt td { background: rgba(108,182,255,.12); }
  td.mono, .mono { font-variant-numeric: tabular-nums; }
  .merke-live { display: inline-block; padding: 0 8px; border-radius: 999px; font-size: .7rem; font-weight: 700; background: rgba(248,81,73,.18); color: var(--feil); margin-left: 6px; }
  .merke-lite { display: inline-block; padding: 0 8px; border-radius: 999px; font-size: .72rem; font-weight: 600; background: var(--kant); color: var(--dempet); margin-left: 6px; }

  /* Økter: mapper, liste, detalj */
  .okter-rutenett { display: grid; gap: 16px; grid-template-columns: 230px minmax(300px, 1fr) minmax(0, 1.7fr); align-items: start; }
  @media (max-width: 1250px) { .okter-rutenett { grid-template-columns: 210px minmax(0, 1fr); } .okter-rutenett .detalj { grid-column: 1 / -1; } }
  @media (max-width: 760px) { .okter-rutenett { grid-template-columns: minmax(0, 1fr); } }
  .mapper { background: var(--panel); border: 1px solid var(--kant); border-radius: 14px; padding: 10px; position: sticky; top: 0; }
  .mappe-valg { display: flex; align-items: center; gap: 6px; padding: 7px 10px; border-radius: 9px; cursor: pointer; font-size: .92rem; }
  .mappe-valg:hover { background: var(--bg); }
  .mappe-valg.aktiv { background: var(--aksent); color: var(--aktivtekst); }
  .mappe-valg .navn { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .mappe-valg .antall { font-size: .8rem; opacity: .75; }
  .mappe-valg .mini { visibility: hidden; font: inherit; font-size: .8rem; border: 0; background: transparent; color: inherit; cursor: pointer; padding: 0 3px; opacity: .8; }
  .mappe-valg:hover .mini, .mappe-valg.aktiv .mini { visibility: visible; }
  .mapper hr { border: 0; border-top: 1px solid var(--kant); margin: 8px 0; }
  .okt-liste { background: var(--panel); border: 1px solid var(--kant); border-radius: 14px; padding: 10px; min-width: 0; }
  .okt-verktoy { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 8px; }
  .okt-verktoy input[type="text"] { flex: 1; min-width: 120px; }
  .okt-kort { display: grid; grid-template-columns: auto 1fr; gap: 4px 10px; padding: 9px 10px; border-radius: 10px; cursor: pointer; border: 1px solid transparent; }
  .okt-kort:hover { background: var(--bg); }
  .okt-kort.valgt { border-color: var(--aksent); background: rgba(108,182,255,.08); }
  .okt-kort .topp1 { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 8px; }
  .okt-kort .tittel { font-weight: 650; }
  .okt-kort .under { color: var(--dempet); font-size: .8rem; display: flex; flex-wrap: wrap; gap: 2px 12px; }
  .detalj { background: var(--panel); border: 1px solid var(--kant); border-radius: 14px; padding: 16px 18px; min-width: 0; }
  .detalj h1 { margin: 0; font-size: 1.35rem; }
  .detalj .hode { display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px; justify-content: space-between; margin-bottom: 10px; }
  .metarad { display: flex; flex-wrap: wrap; gap: 4px 16px; color: var(--dempet); font-size: .88rem; margin: 6px 0 12px; }
  .metarad b { color: var(--tekst); font-weight: 600; }
  .delseksjon { margin-top: 18px; }
  .delseksjon > h2 { margin-bottom: 8px; }
  .transkript { background: var(--bg); border: 1px solid var(--kant); border-radius: 10px; padding: 10px 12px; max-height: 280px; overflow-y: auto; font-size: 1rem; }
  .transkript .linje { display: flex; gap: .8em; margin-bottom: .35em; }
  .transkript .tid { flex: none; color: var(--dempet); font-size: .78rem; padding-top: .2em; font-variant-numeric: tabular-nums; }
  .bit-tabell td, .bit-tabell th { padding: 5px 8px; font-size: .85rem; }
  .bit-tabell td.tekst-celle { max-width: 36ch; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: var(--dempet); }
  .mappeinput { display: flex; gap: 6px; margin-top: 6px; }
  .mappeinput input { flex: 1; min-width: 0; }
  .varsel-boks { border: 1px solid var(--varsel); background: rgba(240,136,62,.1); border-radius: 10px; padding: 8px 12px; font-size: .88rem; margin: 10px 0; }

  /* Oversikt: levende tall */
  .livetall { margin-top: 16px; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 10px; }
  .livetall div { background: var(--bg); border: 1px solid var(--kant); border-radius: 10px; padding: 8px 10px; }
  .livetall .navn { color: var(--dempet); font-size: .72rem; font-weight: 650; text-transform: uppercase; letter-spacing: .05em; }
  .livetall .verdi { font-size: 1.15rem; font-weight: 650; }
</style>
</head>
<body class="v-oversikt">

<header class="topp">
  <div class="merke">Tale til tekst</div>
  <nav class="faner">
    <button id="knapp-oversikt" class="aktiv" type="button">Oversikt</button>
    <button id="knapp-analyse" type="button">Analyse</button>
    <button id="knapp-okter" type="button">Økter</button>
  </nav>
  <div class="hoyre">
    <div id="status" class="status"><span class="prikk"></span><span id="statustekst">Klar</span></div>
    <button id="knapp-tema" class="tema" type="button" title="Lys / mørk (L)">Lys</button>
  </div>
</header>

<main id="oversikt" class="side">
  <section class="kort">
    <h2><span class="nr">1</span>Lyd inn</h2>
    <div class="undertittel" id="lydkilde">Mikrofon</div>
    <div class="lampeboks">
      <div class="lampe" id="lampe"></div>
      <div class="lampetekst" id="lampetekst">–</div>
    </div>
  </section>

  <div class="pil">&rarr;</div>

  <section class="kort">
    <h2><span class="nr">2</span>Whisper</h2>
    <div class="undertittel">Tale til tekst, lokalt</div>
    <div class="modell" id="modell">–</div>
    <div class="enhetnavn" id="enhetnavn"></div>
    <div class="whisperstatus"><span class="aktiv-prikk" id="aktivprikk"></span><span id="whisperstatus">Venter på første økt</span></div>
    <div class="livetall" id="livetall"></div>
    <div class="forsinkelse" id="forsinkelse"></div>
  </section>

  <div class="pil">&rarr;</div>

  <section class="kort">
    <h2><span class="nr">3</span>Tekst ut<button id="knapp-tom" class="liten" type="button" title="Skjul gammel tekst på skjermen">Tøm</button></h2>
    <div class="undertittel" id="tekstundertittel">Det som blir sagt</div>
    <div class="boks"><div id="tekst"></div></div>
  </section>

  <section class="kort markerte" id="markerte-kort">
    <h2><span class="nr">4</span>Markerte meldinger<span class="antall" id="markerte-antall"></span></h2>
    <div class="undertittel" id="markerte-under">Nød, haster, sikkerhet, kurs og posisjon</div>
    <div class="mliste" id="mliste"></div>
  </section>
</main>

<section id="analyse" class="side">
  <div class="side-innhold stabel">

    <section class="panel stram">
      <div class="rad" style="justify-content: space-between; margin-bottom: 8px;">
        <h2 style="margin:0">Filter</h2>
        <div class="rad">
          <div class="seg" id="vis-valg">
            <button type="button" data-v="aktive" class="aktiv">Aktive</button>
            <button type="button" data-v="arkiv">Arkiv</button>
            <button type="button" data-v="alle">Alle</button>
          </div>
          <button type="button" class="knapp" id="nullstill-filter">Nullstill</button>
        </div>
      </div>
      <div id="filtre"></div>
    </section>

    <section>
      <h2 id="flis-tittel">Sammendrag</h2>
      <div class="flis-rad" id="flis-rad"></div>
    </section>

    <section class="panel stram">
      <h2>Vis målinger</h2>
      <div class="rad" id="metrikk-valg-a"></div>
      <div class="liten-tekst" style="margin-top:8px">Brytere styrer både sammenligningen og tidsseriene under.</div>
    </section>

    <section>
      <h2>Sammenligning <span class="liten-tekst" id="sammenlign-info" style="text-transform:none;letter-spacing:0;font-weight:400"></span></h2>
      <div class="graf-rutenett" id="sammenlign"></div>
    </section>

    <section>
      <div class="rad" style="justify-content: space-between; margin-bottom: 10px;">
        <h2 style="margin:0">Tidsserie for en økt</h2>
        <div class="rad">
          <select id="tid-valg"></select>
          <button type="button" class="knapp" id="apne-okt">Åpne i Økter &rsaquo;</button>
        </div>
      </div>
      <div id="tid-info" class="liten-tekst" style="margin-bottom:8px"></div>
      <div class="graf-rutenett" id="tidsserier"></div>
    </section>

    <section class="panel">
      <h2>Økter som passer filteret</h2>
      <div class="tabell-rull"><table id="okt-tabell"></table></div>
    </section>

  </div>
</section>

<section id="okter" class="side">
  <div class="side-innhold">
    <div class="okter-rutenett">
      <aside class="mapper" id="mapper"></aside>
      <div class="okt-liste">
        <div class="okt-verktoy">
          <input type="text" id="okt-sok" placeholder="Søk (melding, modell, maskin)">
        </div>
        <div class="okt-verktoy" id="okt-handlinger"></div>
        <div id="okt-liste"></div>
      </div>
      <div class="detalj" id="detalj"></div>
    </div>
  </div>
</section>
<div id="tips"></div>

<script>
const $ = id => document.getElementById(id);
const NS = "http://www.w3.org/2000/svg";

function ms(v) {
  if (v == null) return "–";
  return v >= 1000 ? (v / 1000).toFixed(1).replace(".", ",") + " s" : Math.round(v) + " ms";
}
function pst(v) { return v == null ? "–" : (v * 100).toFixed(1).replace(".", ",") + " %"; }
function tall(v, d) { return v == null ? "–" : v.toFixed(d == null ? 2 : d).replace(".", ","); }
function rtfKlasse(v) { return v == null ? "" : v < 0.7 ? "bra" : v < 1 ? "middels" : "darlig"; }
function werKlasse(v) { return v == null ? "" : v < 0.15 ? "bra" : v < 0.35 ? "middels" : "darlig"; }
function pent(modell, kvant) {
  let m = (modell || "").replace(/^ggml-/, "").replace(/\.bin$/, "");
  if (kvant && kvant !== "full" && !m.includes(kvant)) m += " (" + kvant + ")";
  return m || "–";
}
function el(tag, tekst, klasse) {
  const e = document.createElement(tag);
  if (tekst != null) e.textContent = tekst;
  if (klasse) e.className = klasse;
  return e;
}

/* ---------- Oversikt: lyd inn ---------- */
let nivaData = { ok: false, verdier: [], kilde: "", feil: "" };

function tegnBolge() {}

function oppdaterNivaTekst() {
  const v = nivaData.verdier.slice(-5);
  const rms = v.length ? v.reduce((a, p) => a + p[0], 0) / v.length : -90;
  const paa = nivaData.ok && rms > -60;
  $("lampe").className = "lampe" + (paa ? " paa" : "");
  $("lampetekst").textContent = paa ? "Tar inn lyd" : (nivaData.ok ? "Ingen lyd" : "Ingen kontakt med mikrofon");
  $("lydkilde").textContent = "Mikrofon";
}

async function hentNiva() {
  try {
    const r = await fetch("/api/niva", { cache: "no-store" });
    nivaData = await r.json();
  } catch (e) {
    nivaData = { ok: false, verdier: nivaData.verdier, kilde: "", feil: "Mistet kontakt" };
  }
  tegnBolge();
  oppdaterNivaTekst();
}

function sjekkFyll() {
  const b = document.querySelector(".boks");
  b.classList.toggle("fullt", $("tekst").offsetHeight > b.clientHeight);
}


/* ---------- Strukturert uttrekk: markerte meldinger ---------- */
const KAT = { nod: "Nødmelding", mulig_nod: "Mulig nød", haster: "Haster", sikkerhet: "Sikkerhet", kurs: "Kurs/fart", posisjon: "Posisjon", nodtrafikk: "Nødtrafikk" };
const FELT = [["fra", "Fra"], ["til", "Til"], ["fartoy", "Fartøy"], ["posisjon", "Posisjon"], ["avstand", "Avstand"], ["sted", "Sted"],
              ["kurs", "Kurs"], ["fart", "Fart"], ["personer", "Personer"], ["kanal", "Kanal"]];
let KVITTERT = hentLagret("kvittert", {});
let sigMark = "";

function uthev(tekst, treff) {
  const f = document.createDocumentFragment();
  const ord = Array.from(new Set((treff || []).map(t => (t.ord || "").toLowerCase()).filter(Boolean))).sort((a, b) => b.length - a.length);
  if (!ord.length) { f.appendChild(document.createTextNode(tekst)); return f; }
  const re = new RegExp(ord.map(o => o.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|"), "gi");
  let sist = 0, m;
  while ((m = re.exec(tekst)) !== null) {
    if (m[0] === "") { re.lastIndex++; continue; }
    if (m.index > sist) f.appendChild(document.createTextNode(tekst.slice(sist, m.index)));
    f.appendChild(el("mark", m[0], "treff"));
    sist = m.index + m[0].length;
  }
  if (sist < tekst.length) f.appendChild(document.createTextNode(tekst.slice(sist)));
  return f;
}
function merke(kat) { return el("span", KAT[kat] || kat, "merke kat-" + kat); }
function feltChips(felt) {
  const rad = el("div", null, "felt");
  FELT.forEach(([k, navn]) => {
    let v = felt ? felt[k] : null;
    if (Array.isArray(v)) v = v.join(", ");
    if (!v) return;
    const c = el("span", null, "chip");
    c.appendChild(el("b", navn)); c.appendChild(document.createTextNode(v));
    rad.appendChild(c);
  });
  return rad.childNodes.length ? rad : null;
}
function kategoriVelger(m, sesjon) {
  const sel = el("select", null, "kvelger");
  sel.title = "Endre kategori for denne meldingen";
  const auto = "Automatisk (" + (KAT[m.kategori_auto] || "vanlig") + ")";
  [["auto", auto], ["ingen", "Vanlig melding"]].concat(Object.keys(KAT).map(k => [k, KAT[k]])).forEach(([v, t]) => {
    const o = el("option", t); o.value = v; sel.appendChild(o);
  });
  sel.value = m.overstyrt ? (m.kategori || "ingen") : "auto";
  sel.addEventListener("change", async () => {
    const r = await apiPost({ op: "melding_kat", key: sesjon, bit: m.biter[0], kat: sel.value });
    if (!r.ok) { sel.value = m.overstyrt ? (m.kategori || "ingen") : "auto"; return; }
    sigMark = ""; sigTekst = ""; detaljCache = {}; sisteDetaljJson = ""; sisteListeJson = "";
    hent(); if (side === "okter") hentOkter(true);
  });
  return sel;
}
function erNod(m) { return m.kategori === "nod" || m.kategori === "mulig_nod"; }

function tegnMarkerte(naa) {
  const tom = naa && naa.key === tomt.key ? tomt.fra : 0;
  const mk = naa ? (naa.meldinger || []).filter(m => m.markert && m.biter[0] > tom) : [];
  const nokkel = m => naa.key + "#" + m.nr;
  const sig = JSON.stringify(mk.map(m => [m.nr, m.kategori, m.overstyrt, m.tekst, m.apen, !!KVITTERT[nokkel(m)], m.felt])) + (naa ? naa.key : "");
  if (sig === sigMark) return;
  sigMark = sig;
  const liste = $("mliste");
  liste.textContent = "";
  const alarm = mk.some(m => erNod(m) && !KVITTERT[nokkel(m)]);
  $("markerte-kort").classList.toggle("alarm", alarm);
  $("markerte-under").textContent = alarm ? "NØDMELDING MOTTATT. Trykk Kvitter når den er håndtert." : "Nød, haster, sikkerhet, kurs og posisjon";
  $("markerte-antall").textContent = mk.length ? mk.length + (mk.length === 1 ? " melding" : " meldinger") : "";
  if (!mk.length) {
    liste.appendChild(el("span", naa ? "Ingen markerte meldinger i denne økten." : "Ingen markerte meldinger ennå.", "tom"));
    liste.lastChild.style.color = "var(--dempet)";
    return;
  }
  // ukvitterte nødmeldinger øverst, ellers nyeste først
  const ordnet = mk.slice().sort((a, b) => {
    const aa = erNod(a) && !KVITTERT[nokkel(a)] ? 1 : 0, bb = erNod(b) && !KVITTERT[nokkel(b)] ? 1 : 0;
    return bb - aa || b.nr - a.nr;
  });
  ordnet.forEach(m => {
    const uk = erNod(m) && !KVITTERT[nokkel(m)];
    const k = el("div", null, "mkort kat-" + m.kategori + (uk ? " alarm" : ""));
    const t = el("div", null, "mtopp");
    t.appendChild(merke(m.kategori));
    t.appendChild(el("span", (m.start || "").slice(11, 19) + (m.apen ? " · pågår" : (m.varighet_sek ? " · " + fmtSek(m.varighet_sek) : "")), "mtid"));
    if (uk) {
      const kn = el("button", "Kvitter", "kvitter"); kn.type = "button";
      kn.addEventListener("click", () => { KVITTERT[nokkel(m)] = 1; lagre("kvittert", KVITTERT); sigMark = ""; tegnMarkerte(naa); });
      t.appendChild(kn);
    }
    k.appendChild(t);
    const tx = el("div", null, "mtekst"); tx.appendChild(uthev(m.tekst, m.treff)); k.appendChild(tx);
    const fc = feltChips(m.felt); if (fc) k.appendChild(fc);
    const bunn = el("div", null, "mbunn");
    bunn.appendChild(el("span", m.overstyrt ? "Endret av deg" : "Kategori", "mbunn-tekst"));
    bunn.appendChild(kategoriVelger(m, naa.key));
    k.appendChild(bunn);
    liste.appendChild(k);
  });
}

/* ---------- Oversikt: Whisper og tekst ---------- */
let tomt = { key: "", fra: 0 };
let sigTekst = "", forrigeAntall = 0, forrigeNokkel = "", sigMid = "", sigStatus = "";

function lagLinjer(biter) {
  const ut = [];
  let aapen = null;
  biter.forEach(b => {
    const t = (b.tekst || "").trim();
    if (!t) { aapen = null; return; }          // stillhet avslutter linjen
    if (!aapen) {
      aapen = { tid: (b.tid || "").slice(11, 19), tekst: "" };
      ut.push(aapen);
    }
    aapen.tekst += (aapen.tekst ? " " : "") + t;
    if (/[.!?…]["»”)]*$/.test(t)) aapen = null; // ferdig setning
  });
  return ut;
}

function tegnOversikt(d) {
  const naa = d.naa;
  const enhet = d.enhet || (naa && naa.maskinvare) || "";
  const stSig = naa ? (naa.live ? "live" : "ferdig") : "klar";
  if (stSig !== sigStatus) {
    sigStatus = stSig;
    $("status").className = "status" + (naa ? (naa.live ? " live" : " ferdig") : "");
    $("statustekst").textContent = !naa ? "Klar" : naa.live ? "Lytter live" : "Ferdig";
  }

  /* Midtkortet: Whisper */
  const midSig = JSON.stringify([enhet, naa && naa.modell, naa && naa.kvantisering, naa && naa.strommodus, naa && naa.live, naa && naa.biter.length, naa && naa.latens_ms]);
  if (midSig !== sigMid) {
    sigMid = midSig;
    $("modell").textContent = naa ? pent(naa.modell, naa.kvantisering) : "–";
    const sm = naa && naa.strommodus && naa.strommodus !== "ukjent" ? naa.strommodus : "";
    $("enhetnavn").textContent = (enhet ? "på " + enhet : "") + (sm ? (enhet ? " · " : "") + sm : "");
    $("aktivprikk").className = "aktiv-prikk" + (naa && naa.live ? " paa" : "");
    $("whisperstatus").textContent = !naa ? "Venter på første økt"
      : naa.live ? "Transkriberer bit " + naa.biter.length : "Økt ferdig";
    const fb = $("forsinkelse");
    fb.textContent = "";
    if (naa && naa.latens_ms != null) { fb.appendChild(document.createTextNode("Forsinkelse ca.")); fb.appendChild(el("b", ms(naa.latens_ms))); }
  }

  /* Høyre kort: tekst, én linje per setning, med klokkeslett */
  const synlige = naa ? (naa.key === tomt.key ? naa.biter.slice(tomt.fra) : naa.biter) : [];
  const tomFra = naa && naa.key === tomt.key ? tomt.fra : 0;
  const linjer = naa ? (naa.meldinger || []).filter(m => m.biter[0] > tomFra)
    .map(m => ({ tid: (m.start || "").slice(11, 19), tekst: m.tekst, kat: m.markert ? m.kategori : "", treff: m.treff })) : [];
  const sig = (naa ? naa.key : "") + "|" + (naa ? naa.live : "") + "|" + synlige.length + "|" + linjer.map(l => l.tid + ":" + l.kat + ":" + l.tekst).join("|");
  if (sig !== sigTekst) {
    const boks = $("tekst");
    boks.textContent = "";
    const antall = naa ? naa.biter.length : 0;
    const nyBit = naa && naa.key === forrigeNokkel && antall > forrigeAntall;
    if (!naa) {
      boks.appendChild(el("span", "Si noe, så dukker teksten opp her.", "tom"));
    } else if (!linjer.length) {
      const stille = naa.live && synlige.length >= 3 && synlige.every(b => !(b.tekst || "").trim());
      if (stille) {
        boks.appendChild(el("span", "Hører ikke tale. Sjekk mikrofon og volum.", "tom stille"));
      } else {
        const s = el("span", naa.live ? "Lytter" : "Ingen tekst i denne økten", "tom");
        if (naa.live) s.classList.add("prikker");
        boks.appendChild(s);
      }
    } else {
      linjer.forEach((l, i) => {
        const siste = i === linjer.length - 1;
        const rad = el("div", null, "linje" + (naa.live && !siste ? " gammel" : ""));
        rad.appendChild(el("span", l.tid, "tid"));
        const tx = el("span", null, "bit" + (naa.live && siste && nyBit ? " ny" : ""));
        if (l.kat) tx.appendChild(merke(l.kat));
        tx.appendChild(l.kat ? uthev(l.tekst, l.treff) : document.createTextNode(l.tekst));
        rad.appendChild(tx);
        boks.appendChild(rad);
      });
      if (naa.live) {
        const rad = el("div", null, "linje");
        rad.appendChild(el("span", "", "tid"));
        const l = el("span", "Lytter", "tom prikker lytter");
        l.style.color = "var(--dempet)"; l.style.fontSize = ".6em";
        rad.appendChild(l);
        boks.appendChild(rad);
      }
    }
    sigTekst = sig; forrigeAntall = antall; forrigeNokkel = naa ? naa.key : "";
    $("tekstundertittel").textContent = naa ? "Melding " + naa.melding_id + " · " + naa.ord + " ord" : "Det som blir sagt";
  }
  tegnMarkerte(naa);
  sjekkFyll();
}

/* ---------- Felles hjelpere ---------- */
const FARGE = { blaa: "#4a9eff", gronn: "#4cc38a", oransje: "#f0883e", lilla: "#b48ef7", rosa: "#f25f8c", gra: "#7f8b98", turkis: "#3ec3d6" };
const AGG = { temp_maks_c: "maks", klokke_min_mhz: "min", minne_topp_mb: "maks", ram_maks_mb: "maks", latens_maks_ms: "maks", rtf_maks: "maks" };

function fmtTid(iso) {
  const m = (iso || "").match(/^\d{4}-(\d\d)-(\d\d)T(\d\d):(\d\d)(?::(\d\d))?/);
  return m ? m[2] + "." + m[1] + " " + m[3] + ":" + m[4] : "–";
}
function fmtSek(v) {
  if (v == null) return "–";
  const m = Math.floor(v / 60), s = Math.round(v % 60);
  return m ? m + ":" + String(s).padStart(2, "0") + " min" : Math.round(v) + " s";
}
function sepNavn(a) { return a == null || a === "" ? "–" : String(a); }
function lagre(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch (e) {} }
function hentLagret(k, std) { try { const v = JSON.parse(localStorage.getItem(k)); return v == null ? std : v; } catch (e) { return std; } }
function apiPost(handling) {
  return fetch("/api/arkiv", { method: "POST", headers: { "Content-Type": "application/json", "X-Visning": "1" }, body: JSON.stringify(handling) })
    .then(r => r.json()).catch(() => ({ ok: false, melding: "Ingen kontakt med siden" }));
}
function visTips(e, tekst) {
  const t = $("tips");
  t.textContent = tekst; t.style.display = "block";
  const x = Math.min(window.innerWidth - t.offsetWidth - 8, e.clientX + 14);
  t.style.left = Math.max(4, x) + "px"; t.style.top = Math.max(4, e.clientY + 14) + "px";
}
function skjulTips() { $("tips").style.display = "none"; }
function nyKnapp(tekst, klasse, fn) {
  const b = el("button", tekst, "knapp" + (klasse ? " " + klasse : ""));
  b.type = "button"; if (fn) b.addEventListener("click", fn); return b;
}

/* Målinger: id, navn, hva som sammenlignes, og hvordan det vises */
const M = {
  latens:    { navn: "Latens", tekst: "Tid fra bitens lyd var ferdig til teksten var klar. Lavere er bedre.",
               grp: [{ felt: "latens_ms", navn: "Snitt per bit", f: ms }] },
  inferens:  { navn: "Inferenstid", tekst: "Tid per bit i whisper-cli. «Uten lasting» er kjøretid uten at modellen lastes inn på nytt.",
               grp: [{ felt: "inferens_ms", navn: "Hele kallet", f: ms }, { felt: "ren_ms", navn: "Uten modell-lasting", f: ms }] },
  rtf:       { navn: "RTF (sanntidsfaktor)", tekst: "Inferenstid delt på lydlengde. Under 1,0 holder modellen følge med lyden.", linje: 1,
               grp: [{ felt: "rtf", navn: "Hele kallet", f: v => tall(v, 2) }, { felt: "rtf_ren", navn: "Uten modell-lasting", f: v => tall(v, 2) }] },
  effekt:    { navn: "Effekt", tekst: "Gjennomsnittlig effekt (W) målt mens Whisper kjørte, og over hele økta.",
               grp: [{ felt: "effekt_w", navn: "Under inferens", f: v => tall(v, 1) + " W" }, { felt: "effekt_okt_w", navn: "Hele økta", f: v => tall(v, 1) + " W" }] },
  energi:    { navn: "Energi per sekund lyd", tekst: "Effekt × inferenstid, delt på lydlengde (J per sekund lyd). Best for å sammenligne enheter.",
               grp: [{ felt: "energi_per_lydsek_j", navn: "Snitt", f: v => tall(v, 2) + " J/s" }] },
  temp:      { navn: "Temperatur", tekst: "Høyeste og gjennomsnittlig temperatur under økta.",
               grp: [{ felt: "temp_maks_c", navn: "Maks", f: v => tall(v, 1) + " °C" }, { felt: "temp_snitt_c", navn: "Snitt", f: v => tall(v, 1) + " °C" }] },
  klokke:    { navn: "CPU-klokke", tekst: "Fall i klokkefrekvens under økta kan bety struping (throttling).",
               grp: [{ felt: "klokke_snitt_mhz", navn: "Snitt", f: v => Math.round(v) + " MHz" }, { felt: "klokke_min_mhz", navn: "Minimum", f: v => Math.round(v) + " MHz" }] },
  belastning:{ navn: "Belastning", tekst: "Gjennomsnittlig CPU- og GPU-belastning.",
               grp: [{ felt: "cpu_pst", navn: "CPU", f: v => Math.round(v) + " %" }, { felt: "gpu_pst", navn: "GPU", f: v => Math.round(v) + " %" }] },
  minne:     { navn: "Minne", tekst: "Toppbruk for whisper-cli (per kall) og for hele systemet.",
               grp: [{ felt: "minne_topp_mb", navn: "whisper-cli topp", f: v => Math.round(v) + " MB" }, { felt: "ram_maks_mb", navn: "System maks", f: v => Math.round(v) + " MB" }] },
};
const M_REKKE = ["latens", "inferens", "rtf", "effekt", "energi", "temp", "klokke", "belastning", "minne"];
let aktiveM = hentLagret("metrikker", ["latens", "rtf", "effekt", "energi", "temp"]).filter(x => M[x]);

function agg(okter, felt) {
  const v = okter.filter(o => o[felt] != null);
  if (!v.length) return null;
  const a = AGG[felt];
  if (a === "maks") return Math.max(...v.map(o => o[felt]));
  if (a === "min") return Math.min(...v.map(o => o[felt]));
  const vekt = o => Math.max(1, (o.n_biter || 1) - (o.n_stille || 0));
  const w = v.reduce((s, o) => s + vekt(o), 0);
  return v.reduce((s, o) => s + o[felt] * vekt(o), 0) / w;
}

/* ---------- Diagrammer (SVG, ingen biblioteker) ---------- */
function svgNy(tag, attr, tekst) {
  const e = document.createElementNS(NS, tag);
  for (const k in attr) e.setAttribute(k, attr[k]);
  if (tekst != null) e.textContent = tekst;
  return e;
}
function pene(min, max, n) {
  n = n || 4;
  if (!(max > min)) { max = min + 1; }
  const steg0 = (max - min) / n, mag = Math.pow(10, Math.floor(Math.log10(steg0))), r = steg0 / mag;
  const steg = (r < 1.5 ? 1 : r < 3 ? 2 : r < 7 ? 5 : 10) * mag;
  const lo = Math.floor(min / steg) * steg, hi = Math.ceil(max / steg) * steg, t = [];
  for (let v = lo; v <= hi + steg / 2; v += steg) t.push(Math.round(v / steg) * steg);
  return t;
}
function aksetall(v) { return Math.abs(v) >= 1000 ? Math.round(v) : (Math.round(v * 100) / 100).toString().replace(".", ","); }

function tegnforklaring(liste) {
  const d = el("div", null, "tegnforklaring");
  liste.forEach(l => { const s = el("span"); const i = el("i"); i.style.background = l.c; s.appendChild(i); s.appendChild(document.createTextNode(l.navn)); d.appendChild(s); });
  return d;
}

/* Søyler per bit (stablet hvis flere segmenter) */
function soyleGraf(items, o) {
  const W = 640, H = 220, L = 54, R = 10, T = 14, B = 26;
  const svg = svgNy("svg", { viewBox: "0 0 " + W + " " + H });
  const tot = items.map(it => it.segs.reduce((s, x) => s + (x.v || 0), 0));
  let maksV = Math.max(o.minMaks || 0, ...tot, o.linje || 0) * 1.05;
  if (!(maksV > 0)) maksV = 1;
  const tick = pene(0, maksV, 4);
  const top = tick[tick.length - 1];
  const y = v => T + (H - T - B) * (1 - v / top);
  tick.forEach(v => {
    svg.appendChild(svgNy("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), class: "rutelinje" }));
    svg.appendChild(svgNy("text", { x: L - 6, y: y(v) + 4, "text-anchor": "end" }, o.akse(v)));
  });
  if (o.linje != null) svg.appendChild(svgNy("line", { x1: L, x2: W - R, y1: y(o.linje), y2: y(o.linje), stroke: "#f0883e", "stroke-dasharray": "5 4", "stroke-width": 1.5 }));
  const n = Math.max(items.length, 6), bw = (W - L - R) / n, steg = Math.ceil(items.length / 24);
  items.forEach((it, i) => {
    let y0 = y(0);
    const tekst = it.lbl + "\n" + it.tips;
    it.segs.forEach(s => {
      if (!s.v) return;
      const hh = (H - T - B) * (s.v / top);
      const r = svgNy("rect", { x: L + i * bw + bw * 0.15, y: y0 - hh, width: bw * 0.7, height: Math.max(1.5, hh), rx: 2, fill: s.c });
      r.addEventListener("mousemove", e => visTips(e, tekst)); r.addEventListener("mouseleave", skjulTips);
      svg.appendChild(r);
      y0 -= hh;
    });
    if (i % steg === 0) svg.appendChild(svgNy("text", { x: L + i * bw + bw / 2, y: H - 8, "text-anchor": "middle" }, it.lbl));
  });
  return svg;
}

/* Linjer over tid. serier: [{navn, c, p:[[x,y],...]}]; bander: [[x0,x1]] */
function linjeGraf(serier, o) {
  const W = 640, H = 220, L = 54, R = 10, T = 14, B = 26;
  const svg = svgNy("svg", { viewBox: "0 0 " + W + " " + H });
  const alle = serier.flatMap(s => s.p.filter(p => p[1] != null));
  if (!alle.length) return null;
  let xmin = Math.min(...alle.map(p => p[0])), xmax = Math.max(...alle.map(p => p[0]));
  if (xmax <= xmin) xmax = xmin + 1;
  let ymin = Math.min(...alle.map(p => p[1])), ymax = Math.max(...alle.map(p => p[1]));
  if (o.y0) ymin = Math.min(0, ymin);
  if (o.ymaks != null) ymax = Math.max(ymax, o.ymaks);
  const pad = (ymax - ymin) * 0.08 || 1;
  const tick = pene(o.y0 ? ymin : ymin - pad, ymax + pad, 4);
  const lo = tick[0], hi = tick[tick.length - 1];
  const x = v => L + (W - L - R) * (v - xmin) / (xmax - xmin);
  const y = v => T + (H - T - B) * (1 - (v - lo) / (hi - lo));
  (o.bander || []).forEach(b => {
    const x0 = Math.max(L, x(b[0])), x1 = Math.min(W - R, x(b[1]));
    if (x1 > x0) svg.appendChild(svgNy("rect", { x: x0, y: T, width: x1 - x0, height: H - T - B, fill: "rgba(74,158,255,.13)" }));
  });
  tick.forEach(v => {
    svg.appendChild(svgNy("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), class: "rutelinje" }));
    svg.appendChild(svgNy("text", { x: L - 6, y: y(v) + 4, "text-anchor": "end" }, aksetall(v)));
  });
  const xt = pene(xmin, xmax, 5).filter(v => v >= xmin - 1e-9 && v <= xmax + 1e-9);
  xt.forEach(v => svg.appendChild(svgNy("text", { x: x(v), y: H - 8, "text-anchor": "middle" }, fmtSek(v).replace(" s", " s"))));
  serier.forEach(s => {
    let d = "", pen = false;
    s.p.forEach(p => { if (p[1] == null) { pen = false; return; } d += (pen ? "L" : "M") + x(p[0]).toFixed(1) + " " + y(p[1]).toFixed(1); pen = true; });
    if (d) svg.appendChild(svgNy("path", { d, fill: "none", stroke: s.c, "stroke-width": 1.8, "stroke-linejoin": "round" }));
  });
  const hoverLinje = svgNy("line", { y1: T, y2: H - B, stroke: "#7f8b98", "stroke-width": 1, visibility: "hidden" });
  svg.appendChild(hoverLinje);
  const dekk = svgNy("rect", { x: L, y: T, width: W - L - R, height: H - T - B, fill: "transparent" });
  dekk.addEventListener("mousemove", e => {
    const r = svg.getBoundingClientRect();
    const px = (e.clientX - r.left) / r.width * W;
    const xv = xmin + (px - L) / (W - L - R) * (xmax - xmin);
    let best = null;
    serier.forEach(s => s.p.forEach(p => { if (p[1] != null && (best == null || Math.abs(p[0] - xv) < Math.abs(best - xv))) best = p[0]; }));
    if (best == null) return;
    hoverLinje.setAttribute("x1", x(best)); hoverLinje.setAttribute("x2", x(best)); hoverLinje.setAttribute("visibility", "visible");
    const linjer = [fmtSek(best)];
    serier.forEach(s => { const p = s.p.find(q => q[0] === best); if (p && p[1] != null) linjer.push(s.navn + ": " + o.f(p[1])); });
    visTips(e, linjer.join("\n"));
  });
  dekk.addEventListener("mouseleave", () => { skjulTips(); hoverLinje.setAttribute("visibility", "hidden"); });
  svg.appendChild(dekk);
  return svg;
}

/* Vannrette søyler for sammenligning av grupper */
function gruppeGraf(grupper, m) {
  const boks = el("div");
  const verdier = [];
  grupper.forEach(g => m.grp.forEach(s => { const v = agg(g.okter, s.felt); g["v_" + s.felt] = v; if (v != null) verdier.push(v); }));
  if (!verdier.length) { boks.appendChild(el("div", "Ingen data for dette i valgte økter (måleren var ikke med, eller enheten gir ikke denne målingen).", "ingen-data")); return boks; }
  const maksV = Math.max(...verdier, m.linje || 0) * (m.grp.length > 1 ? 2.1 : 1.4);
  grupper.forEach(g => {
    const rad = el("div", null, "sbar");
    const navn = el("div", g.label, "navn"); navn.title = g.label + "\n" + g.okter.length + " økt(er)";
    rad.appendChild(navn);
    const spor = el("div", null, "spor");
    m.grp.forEach((s, i) => {
      const v = g["v_" + s.felt];
      const lr = el("div", null, "linje-rad");
      if (v != null) {
        const f = el("div", null, "fyll");
        f.style.width = Math.max(1, v / maksV * 100) + "%"; f.style.background = [FARGE.blaa, FARGE.gronn, FARGE.lilla][i % 3];
        lr.appendChild(f);
        const et = el("span", (m.grp.length > 1 ? s.navn + ": " : "") + s.f(v), "verdi");
        et.style.left = "calc(" + Math.max(1, v / maksV * 100) + "% + 6px)";
        lr.appendChild(et);
      } else {
        const t = el("span", (m.grp.length > 1 ? s.navn + ": " : "") + "–", "verdi"); t.style.color = "var(--dempet)"; t.style.left = "6px"; lr.appendChild(t);
      }
      if (m.linje != null && i === 0) { const ref = el("div", null, "ref"); ref.style.left = (m.linje / maksV * 100) + "%"; lr.appendChild(ref); }
      spor.appendChild(lr);
    });
    rad.appendChild(spor);
    boks.appendChild(rad);
  });
  if (m.grp.length > 1) boks.appendChild(tegnforklaring(m.grp.map((s, i) => ({ navn: s.navn, c: [FARGE.blaa, FARGE.gronn, FARGE.lilla][i % 3] }))));
  return boks;
}

function grafKort(tittel, innhold, forklaring) {
  const k = el("div", null, "graf-kort");
  k.appendChild(el("h3", tittel));
  k.appendChild(innhold);
  if (forklaring) k.appendChild(el("div", forklaring, "liten-tekst forklaring"));
  return k;
}

/* Tidsserier for én økt (d = svar fra /api/okt) */
function tidsserieKort(id, d) {
  const o = d.okt, bb = d.biter, serie = d.serie, start = o.start_epoch;
  const m = M[id];
  const perBit = (felt) => bb.map(b => ({ lbl: String(b.nr), tips: "", segs: [{ v: b[felt], c: FARGE.blaa }] }));
  const ingen = (t) => grafKort(m.navn, el("div", t || "Ingen data i denne økta.", "ingen-data"), m.tekst);
  const har = (f) => serie.some(s => s[f] != null);
  const bander = bb.map(b => {
    const e = b.tid ? Date.parse(b.tid) / 1000 : null;
    return e && b.inferens_ms != null ? [e - b.inferens_ms / 1000 - start, e - start] : null;
  }).filter(Boolean);
  const pts = f => serie.map(s => [s.t, s[f]]);

  if (id === "latens") {
    const it = bb.map(b => ({ lbl: String(b.nr), tips: "Latens " + ms(b.latens_ms) + "\nLyd " + ms(b.lyd_ms), segs: [{ v: b.latens_ms, c: FARGE.blaa }] }));
    return grafKort("Latens per bit", soyleGraf(it, { akse: ms }), m.tekst);
  }
  if (id === "inferens") {
    const delt = bb.some(b => b.last_ms != null && b.encode_ms != null);
    const it = bb.map(b => {
      const segs = delt ? [{ v: b.last_ms, c: FARGE.gra }, { v: b.encode_ms, c: FARGE.blaa }, { v: b.decode_ms, c: FARGE.gronn }, { v: b.annet_ms, c: FARGE.lilla }]
                        : [{ v: b.inferens_ms, c: FARGE.blaa }];
      return { lbl: String(b.nr), tips: "Inferens " + ms(b.inferens_ms) + (delt ? "\nLasting " + ms(b.last_ms) + "\nEncode " + ms(b.encode_ms) + "\nDecode " + ms(b.decode_ms) : ""), segs };
    });
    const k = grafKort("Inferenstid per bit", soyleGraf(it, { akse: ms }), m.tekst);
    if (delt) k.insertBefore(tegnforklaring([{ navn: "Modell-lasting", c: FARGE.gra }, { navn: "Encode", c: FARGE.blaa }, { navn: "Decode", c: FARGE.gronn }, { navn: "Annet", c: FARGE.lilla }]), k.querySelector(".forklaring"));
    return k;
  }
  if (id === "rtf") {
    const it = bb.map(b => ({ lbl: String(b.nr), tips: "RTF " + tall(b.rtf, 2) + (b.rtf_ren != null ? "\nUten lasting " + tall(b.rtf_ren, 2) : ""), segs: [{ v: b.rtf, c: (b.rtf != null && b.rtf > 1) ? "#f85149" : FARGE.gronn }] }));
    return grafKort("RTF per bit", soyleGraf(it, { akse: v => aksetall(v), linje: 1, minMaks: 1.2 }), m.tekst);
  }
  if (id === "energi") {
    if (!bb.some(b => b.energi_per_lydsek_j != null)) return ingen("Ingen effektmåling i denne økta.");
    const it = bb.map(b => ({ lbl: String(b.nr), tips: "Energi " + tall(b.energi_j, 2) + " J\nEffekt " + tall(b.effekt_w, 1) + " W\n" + tall(b.energi_per_lydsek_j, 2) + " J per sek. lyd", segs: [{ v: b.energi_per_lydsek_j, c: FARGE.oransje }] }));
    return grafKort("Energi per sekund lyd, per bit", soyleGraf(it, { akse: v => aksetall(v) + " J/s" }), m.tekst);
  }
  const bygg = (tittel, serier, opt) => {
    const g = linjeGraf(serier, opt);
    if (!g) return ingen();
    const k = grafKort(tittel, g, m.tekst);
    if (serier.length > 1) k.insertBefore(tegnforklaring(serier.map(s => ({ navn: s.navn, c: s.c }))), k.querySelector(".forklaring"));
    return k;
  };
  if (id === "effekt") {
    if (!har("effekt_w")) return ingen("Ingen effektmåling i denne økta (Pi og Jetson støttes av måleren).");
    return bygg("Effekt over tid", [{ navn: "Effekt", c: FARGE.oransje, p: pts("effekt_w") }], { f: v => tall(v, 1) + " W", y0: true, bander });
  }
  if (id === "temp") return bygg("Temperatur over tid", [{ navn: "Temperatur", c: FARGE.rosa, p: pts("temp_c") }], { f: v => tall(v, 1) + " °C" });
  if (id === "klokke") {
    const s = [{ navn: "CPU", c: FARGE.blaa, p: pts("klokke_mhz") }];
    if (har("gpu_mhz")) s.push({ navn: "GPU", c: FARGE.gronn, p: pts("gpu_mhz") });
    return bygg("Klokkefrekvens over tid", s, { f: v => Math.round(v) + " MHz", y0: true });
  }
  if (id === "belastning") {
    const s = [{ navn: "CPU", c: FARGE.blaa, p: pts("cpu_pst") }];
    if (har("gpu_pst")) s.push({ navn: "GPU", c: FARGE.gronn, p: pts("gpu_pst") });
    return bygg("Belastning over tid", s, { f: v => Math.round(v) + " %", y0: true, ymaks: 100, bander });
  }
  if (id === "minne") return bygg("Minnebruk over tid (system)", [{ navn: "Brukt", c: FARGE.lilla, p: pts("ram_mb") }], { f: v => Math.round(v) + " MB", y0: true });
  return ingen();
}

function metrikkBrytere(beholder, ved_endring) {
  beholder.textContent = "";
  M_REKKE.forEach(id => {
    const b = el("button", M[id].navn, "chip" + (aktiveM.includes(id) ? " paa" : ""));
    b.type = "button";
    b.addEventListener("click", () => {
      aktiveM = aktiveM.includes(id) ? aktiveM.filter(x => x !== id) : M_REKKE.filter(x => x === id || aktiveM.includes(x));
      lagre("metrikker", aktiveM);
      ved_endring();
    });
    beholder.appendChild(b);
  });
}

function fliserFor(okter, enkelt) {
  const f = [];
  const biter = okter.reduce((s, o) => s + (o.n_biter || 0), 0);
  const lydSek = okter.reduce((s, o) => s + (o.lyd_sek || 0), 0);
  const fl = (navn, verdi, enhet, notat, klasse) => ({ navn, verdi, enhet, notat, klasse });
  const rtf = agg(okter, "rtf"), rtfRen = agg(okter, "rtf_ren"), over = agg(okter, "over1_pst");
  if (enkelt) f.push(fl("Biter", String(biter), "", "à " + (okter[0].n_biter ? Math.round(lydSek / okter[0].n_biter) : "?") + " s, " + fmtSek(lydSek) + " lyd" + (okter[0].n_stille ? ", " + okter[0].n_stille + " stille" : "")));
  else f.push(fl("Økter", String(okter.length), "", biter + " biter, " + fmtSek(lydSek) + " lyd"));
  f.push(fl("Latens", ms(agg(okter, "latens_ms")), "", "snitt per bit"));
  f.push(fl("Inferenstid", ms(agg(okter, "inferens_ms")), "", agg(okter, "ren_ms") != null ? "uten lasting: " + ms(agg(okter, "ren_ms")) : "snitt per bit"));
  f.push(fl("RTF", tall(rtf, 2), "", rtfRen != null ? "uten lasting: " + tall(rtfRen, 2) : "inferens / lyd", rtfKlasse(rtf)));
  f.push(fl("Over RTF 1,0", over == null ? "–" : Math.round(over), over == null ? "" : "%", "andel biter som henger etter", over != null && over > 0 ? "darlig" : ""));
  f.push(fl("Effekt", tall(agg(okter, "effekt_w"), 1), "W", "under inferens"));
  f.push(fl("Energi per sek. lyd", tall(agg(okter, "energi_per_lydsek_j"), 2), "J/s", "effekt × tid / lydlengde"));
  f.push(fl("Maks temperatur", tall(agg(okter, "temp_maks_c"), 1), "°C", okter.some(o => o.strupet) ? "STRUPET i minst én økt" : "", okter.some(o => o.strupet) ? "darlig" : ""));
  f.push(fl("Laveste CPU-klokke", agg(okter, "klokke_min_mhz") == null ? "–" : String(Math.round(agg(okter, "klokke_min_mhz"))), "MHz", ""));
  f.push(fl("Minne (topp)", agg(okter, "minne_topp_mb") == null ? "–" : String(Math.round(agg(okter, "minne_topp_mb"))), "MB", "whisper-cli"));
  return f;
}
function tegnFliser(beholder, okter, enkelt) {
  beholder.textContent = "";
  fliserFor(okter, enkelt).forEach(x => {
    const d = el("div", null, "flis2");
    d.appendChild(el("div", x.navn, "navn"));
    const v = el("div", null, "verdi " + (x.klasse || ""));
    v.appendChild(document.createTextNode(x.verdi));
    if (x.enhet && x.verdi !== "–") v.appendChild(el("small", x.enhet));
    d.appendChild(v);
    d.appendChild(el("div", x.notat || "", "notat"));
    beholder.appendChild(d);
  });
}

/* ---------- Data og tilstand ---------- */
let ALLE = [], MAPPER = [], sisteSig = "", sisteListeHent = 0, sisteListeJson = "", sisteDetaljJson = "", sisteDetaljKey = "";
let side = "oversikt";
let valgtAnalyse = null;        // økt-nøkkel for tidsserier
let valgtOkt = null;            // økt-nøkkel i Økter
let mappeVisning = { type: "aktive", navn: "" };  // aktive | uten | mappe | arkiv
let utvalg = new Set();         // avkryssede økter
let sok = "";
let FILTER = hentLagret("filter", { vis: "aktive", maskin: [], modell: [], kvant: [], strom: [], mappe: [] });
let detaljCache = {};           // key -> svar fra /api/okt

function okterIVis(vis) {
  return ALLE.filter(o => vis === "alle" ? true : vis === "arkiv" ? o.arkivert : !o.arkivert);
}
const FILTERGRUPPER = [
  { id: "maskin", navn: "Maskin", felt: o => o.maskinvare },
  { id: "modell", navn: "Modell", felt: o => pent(o.modell, null) },
  { id: "kvant", navn: "Kvantisering", felt: o => o.kvantisering },
  { id: "strom", navn: "Strømmodus", felt: o => o.strommodus },
  { id: "mappe", navn: "Mappe", felt: o => o.mappe || "(ingen)" },
];
function filtrert() {
  let v = okterIVis(FILTER.vis);
  FILTERGRUPPER.forEach(g => {
    const valgt = FILTER[g.id] || [];
    if (valgt.length) v = v.filter(o => valgt.includes(String(g.felt(o))));
  });
  return v;
}
function gruppeNokkel(o) { return [o.maskinvare, o.modell, o.kvantisering, o.strommodus].join("|"); }
function gruppeNavn(o) {
  return [sepNavn(o.maskinvare), pent(o.modell, o.kvantisering), o.strommodus && o.strommodus !== "ukjent" ? o.strommodus : null].filter(Boolean).join(" · ");
}
function gruppert(okter) {
  const m = new Map();
  okter.forEach(o => {
    const k = gruppeNokkel(o);
    if (!m.has(k)) m.set(k, { label: gruppeNavn(o), okter: [] });
    m.get(k).okter.push(o);
  });
  return [...m.values()];
}

async function hentOkter(tving) {
  try {
    const r = await fetch("/api/okter", { cache: "no-store" });
    const d = await r.json();
    sisteListeHent = Date.now();
    const j = JSON.stringify(d);
    if (j === sisteListeJson && !tving) return;
    sisteListeJson = j;
    ALLE = d.okter || []; MAPPER = d.mapper || [];
  } catch (e) { return; }
  tegnSide(true);
}
async function hentDetalj(key) {
  if (!key) return null;
  try {
    const r = await fetch("/api/okt?key=" + encodeURIComponent(key), { cache: "no-store" });
    if (!r.ok) return null;
    const d = await r.json();
    detaljCache[key] = d;
    return d;
  } catch (e) { return detaljCache[key] || null; }
}

/* ---------- Analyse ---------- */
function tegnFiltre() {
  const boks = $("filtre");
  boks.textContent = "";
  const grunn = okterIVis(FILTER.vis);
  document.querySelectorAll("#vis-valg button").forEach(b => b.classList.toggle("aktiv", b.dataset.v === FILTER.vis));
  FILTERGRUPPER.forEach(g => {
    const verdier = [...new Set(grunn.map(o => String(g.felt(o))))].sort();
    if (g.id === "mappe") MAPPER.forEach(m => { if (!verdier.includes(m)) verdier.push(m); });
    if (verdier.length < 2 && !(FILTER[g.id] || []).length) return;
    const rad = el("div", null, "filtergruppe");
    rad.appendChild(el("span", g.navn, "gruppenavn"));
    verdier.forEach(v => {
      const paa = (FILTER[g.id] || []).includes(v);
      const c = el("button", v, "chip" + (paa ? " paa" : ""));
      c.type = "button";
      c.addEventListener("click", () => {
        const l = FILTER[g.id] || [];
        FILTER[g.id] = l.includes(v) ? l.filter(x => x !== v) : l.concat([v]);
        lagre("filter", FILTER); tegnAnalyse();
      });
      rad.appendChild(c);
    });
    boks.appendChild(rad);
  });
  if (!boks.children.length) boks.appendChild(el("div", "Ingen økter å filtrere ennå.", "liten-tekst"));
}

let analyseDetaljSeq = 0, sisteAnalyseJson = "";
async function tegnTidsserier(tving) {
  const fors = tving;
  const beholder = $("tidsserier");
  const sel = $("tid-valg");
  const liste = filtrert();
  if (fors || sel.options.length !== liste.length || [...sel.options].some((o, i) => o.value !== liste[i].key)) {
    sel.textContent = "";
    liste.forEach(o => {
      const opt = el("option", fmtTid(o.start) + " · " + o.melding_id + " #" + o.gjentakelse + " · " + gruppeNavn(o) + (o.live ? " (live)" : ""));
      opt.value = o.key; sel.appendChild(opt);
    });
  }
  if (!liste.length) { valgtAnalyse = null; beholder.textContent = ""; $("tid-info").textContent = "Ingen økter passer filteret."; return; }
  if (!liste.some(o => o.key === valgtAnalyse)) valgtAnalyse = liste[0].key;
  sel.value = valgtAnalyse;
  const seq = ++analyseDetaljSeq;
  const d = await hentDetalj(valgtAnalyse);
  if (seq !== analyseDetaljSeq || side !== "analyse") return;
  const dj = valgtAnalyse + "|" + JSON.stringify(d) + "|" + aktiveM.join(",");
  if (!tving && dj === sisteAnalyseJson) return;
  sisteAnalyseJson = dj;
  beholder.textContent = "";
  if (!d) { $("tid-info").textContent = "Kunne ikke hente økta."; return; }
  const o = d.okt;
  $("tid-info").textContent = "Melding " + o.melding_id + " #" + o.gjentakelse + " · " + o.n_biter + " biter · " + fmtSek(o.varighet_sek) + (d.effekt_kilde ? " · effekt: " + d.effekt_kilde : "");
  M_REKKE.filter(id => aktiveM.includes(id)).forEach(id => beholder.appendChild(tidsserieKort(id, d)));
  if (!aktiveM.length) beholder.appendChild(el("div", "Slå på minst én måling over.", "tom-melding"));
}

function okterTabell(tabell, liste, valgt, klikk, apne) {
  tabell.textContent = "";
  const hode = el("tr");
  ["Start", "Melding", "Maskin", "Modell", "Strøm", "Biter", "Latens", "Inferens", "RTF", "Effekt", "J/s lyd", "Maks °C", ""].forEach((n, i) => hode.appendChild(el("th", n, i >= 5 && i <= 11 ? "tall" : "")));
  tabell.appendChild(hode);
  if (!liste.length) { const tr = el("tr"), td = el("td", "Ingen økter passer filteret.", "tom-rad"); td.colSpan = 13; tr.appendChild(td); tabell.appendChild(tr); return; }
  liste.forEach(o => {
    const tr = el("tr", null, "klikk" + (o.key === valgt ? " valgt" : ""));
    tr.addEventListener("click", () => klikk(o.key));
    const c = (t, k) => tr.appendChild(el("td", t, k || ""));
    c(fmtTid(o.start), "mono");
    const m = el("td"); m.appendChild(document.createTextNode(o.melding_id + " #" + o.gjentakelse));
    if (o.live) m.appendChild(el("span", "LIVE", "merke-live"));
    if (o.arkivert) m.appendChild(el("span", "arkiv", "merke-lite"));
    tr.appendChild(m);
    c(sepNavn(o.maskinvare)); c(pent(o.modell, o.kvantisering)); c(sepNavn(o.strommodus));
    c(String(o.n_biter), "tall"); c(ms(o.latens_ms), "tall"); c(ms(o.inferens_ms), "tall");
    c(tall(o.rtf, 2), "tall " + rtfKlasse(o.rtf));
    c(o.effekt_w == null ? "–" : tall(o.effekt_w, 1) + " W", "tall");
    c(o.energi_per_lydsek_j == null ? "–" : tall(o.energi_per_lydsek_j, 2), "tall");
    c(o.temp_maks_c == null ? "–" : tall(o.temp_maks_c, 1), "tall");
    const k = el("td"); const b = el("button", "Åpne ›", "chip"); b.type = "button";
    b.addEventListener("click", e => { e.stopPropagation(); apne(o.key); }); k.appendChild(b); tr.appendChild(k);
    tabell.appendChild(tr);
  });
}

function tegnAnalyse(tving) {
  if (side !== "analyse") return;
  if (tving === undefined) tving = true;
  tegnFiltre();
  const liste = filtrert();
  $("flis-tittel").textContent = "Sammendrag (" + liste.length + " økt" + (liste.length === 1 ? "" : "er") + ")";
  tegnFliser($("flis-rad"), liste);
  metrikkBrytere($("metrikk-valg-a"), tegnAnalyse);

  const grupper = gruppert(liste);
  $("sammenlign-info").textContent = grupper.length ? "· " + grupper.length + " oppsett (maskin · modell · strøm)" : "";
  const sam = $("sammenlign");
  sam.textContent = "";
  if (!liste.length) sam.appendChild(el("div", "Ingen økter å vise. Kjør en økt, eller endre filteret.", "tom-melding"));
  else M_REKKE.filter(id => aktiveM.includes(id)).forEach(id => sam.appendChild(grafKort(M[id].navn, gruppeGraf(grupper, M[id]), M[id].tekst)));

  okterTabell($("okt-tabell"), liste, valgtAnalyse, key => { valgtAnalyse = key; tegnAnalyse(); }, key => { valgtOkt = key; velgSide("okter"); });
  tegnTidsserier(tving);
}

/* ---------- Økter: mapper, liste og detalj ---------- */
function tegnMapper() {
  const boks = $("mapper");
  boks.textContent = "";
  const aktive = ALLE.filter(o => !o.arkivert);
  const valg = (type, navn, tekst, antall, ekstra) => {
    const paa = mappeVisning.type === type && (type !== "mappe" || mappeVisning.navn === navn);
    const r = el("div", null, "mappe-valg" + (paa ? " aktiv" : ""));
    r.appendChild(el("span", tekst, "navn"));
    if (ekstra) ekstra.forEach(x => r.appendChild(x));
    r.appendChild(el("span", String(antall), "antall"));
    r.addEventListener("click", () => { mappeVisning = { type, navn }; utvalg.clear(); tegnOkter(); });
    boks.appendChild(r); return r;
  };
  valg("aktive", "", "Alle aktive", aktive.length);
  valg("uten", "", "Uten mappe", aktive.filter(o => !o.mappe).length);
  if (MAPPER.length) boks.appendChild(el("hr"));
  MAPPER.forEach(m => {
    const antall = aktive.filter(o => o.mappe === m).length;
    const gi = el("button", "✎", "mini"); gi.type = "button"; gi.title = "Gi nytt navn";
    const slett = el("button", "✕", "mini"); slett.type = "button"; slett.title = "Slett mappen (øktene beholdes)";
    gi.addEventListener("click", e => { e.stopPropagation(); mappeRedigering = { type: "navn", navn: m }; tegnMapper(); });
    let sikker = false;
    slett.addEventListener("click", async e => {
      e.stopPropagation();
      if (!sikker) { sikker = true; slett.textContent = "Sikker?"; setTimeout(() => { sikker = false; slett.textContent = "✕"; }, 3000); return; }
      const r = await apiPost({ op: "slett_mappe", navn: m });
      if (r.ok) { if (mappeVisning.navn === m) mappeVisning = { type: "aktive", navn: "" }; hentOkter(true); }
    });
    if (mappeRedigering && mappeRedigering.type === "navn" && mappeRedigering.navn === m) {
      const f = el("div", null, "mappeinput");
      const inn = el("input"); inn.type = "text"; inn.value = m; inn.maxLength = 60;
      const ok = nyKnapp("OK", "primaer", async () => { const r = await apiPost({ op: "gi_nytt_navn", fra: m, til: inn.value }); mappeRedigering = null; if (r.ok && mappeVisning.navn === m) mappeVisning.navn = inn.value.trim(); hentOkter(true); });
      inn.addEventListener("keydown", e => { if (e.key === "Enter") ok.click(); if (e.key === "Escape") { mappeRedigering = null; tegnMapper(); } e.stopPropagation(); });
      f.appendChild(inn); f.appendChild(ok); boks.appendChild(f);
      setTimeout(() => inn.focus(), 0);
      return;
    }
    valg("mappe", m, "📁 " + m, antall, [gi, slett]);
  });
  boks.appendChild(el("hr"));
  if (mappeRedigering && mappeRedigering.type === "ny") {
    const f = el("div", null, "mappeinput");
    const inn = el("input"); inn.type = "text"; inn.placeholder = "Mappenavn"; inn.maxLength = 60;
    const ok = nyKnapp("Lag", "primaer", async () => { const r = await apiPost({ op: "ny_mappe", navn: inn.value }); mappeRedigering = null; if (r.ok) mappeVisning = { type: "mappe", navn: inn.value.trim() }; hentOkter(true); });
    inn.addEventListener("keydown", e => { if (e.key === "Enter") ok.click(); if (e.key === "Escape") { mappeRedigering = null; tegnMapper(); } e.stopPropagation(); });
    f.appendChild(inn); f.appendChild(ok); boks.appendChild(f);
    setTimeout(() => inn.focus(), 0);
  } else {
    const b = nyKnapp("+ Ny mappe", "", () => { mappeRedigering = { type: "ny" }; tegnMapper(); });
    b.style.width = "100%"; boks.appendChild(b);
  }
  boks.appendChild(el("hr"));
  valg("arkiv", "", "🗄 Arkiv", ALLE.filter(o => o.arkivert).length);
}
let mappeRedigering = null;

function oktIVisning() {
  let v = ALLE;
  const t = mappeVisning.type;
  if (t === "aktive") v = v.filter(o => !o.arkivert);
  else if (t === "uten") v = v.filter(o => !o.arkivert && !o.mappe);
  else if (t === "mappe") v = v.filter(o => !o.arkivert && o.mappe === mappeVisning.navn);
  else if (t === "arkiv") v = v.filter(o => o.arkivert);
  if (sok.trim()) {
    const q = sok.trim().toLowerCase();
    v = v.filter(o => [o.melding_id, o.modell, o.maskinvare, o.strommodus, o.mappe, o.kvantisering].join(" ").toLowerCase().includes(q));
  }
  return v;
}

function tegnOkter(tving) {
  if (side !== "okter") return;
  if (tving === undefined) tving = true;
  tegnMapper();
  const liste = oktIVisning();
  const arkivVisning = mappeVisning.type === "arkiv";
  const v = $("okt-handlinger");
  v.textContent = "";
  const alleValgt = liste.length > 0 && liste.every(o => utvalg.has(o.key));
  const sa = el("input"); sa.type = "checkbox"; sa.checked = alleValgt; sa.title = "Velg alle";
  sa.addEventListener("change", () => { if (sa.checked) liste.forEach(o => utvalg.add(o.key)); else liste.forEach(o => utvalg.delete(o.key)); tegnOkter(); });
  v.appendChild(sa);
  const n = [...utvalg].filter(k => liste.some(o => o.key === k)).length;
  v.appendChild(el("span", n ? n + " valgt" : liste.length + " økter", "liten-tekst"));
  if (n) {
    const keys = [...utvalg].filter(k => liste.some(o => o.key === k));
    if (!arkivVisning) {
      const sel = el("select");
      sel.appendChild(el("option", "Flytt til mappe…"));
      const u = el("option", "(ingen mappe)"); u.value = "__ingen"; sel.appendChild(u);
      MAPPER.forEach(m => { const o = el("option", m); o.value = m; sel.appendChild(o); });
      sel.addEventListener("change", async () => { if (!sel.value || sel.value === "Flytt til mappe…") return; await apiPost({ op: "sett", keys, mappe: sel.value === "__ingen" ? "" : sel.value }); utvalg.clear(); hentOkter(true); });
      sel.options[0].value = "";
      v.appendChild(sel);
      v.appendChild(nyKnapp("Arkiver", "", async () => { await apiPost({ op: "sett", keys, arkivert: true }); utvalg.clear(); hentOkter(true); }));
    } else {
      v.appendChild(nyKnapp("Gjenopprett", "primaer", async () => { await apiPost({ op: "sett", keys, arkivert: false }); utvalg.clear(); hentOkter(true); }));
    }
  }

  const ut = $("okt-liste");
  ut.textContent = "";
  if (!liste.length) ut.appendChild(el("div", arkivVisning ? "Arkivet er tomt." : "Ingen økter her.", "tom-melding"));
  liste.forEach(o => {
    const kort = el("div", null, "okt-kort" + (o.key === valgtOkt ? " valgt" : ""));
    const cb = el("input"); cb.type = "checkbox"; cb.checked = utvalg.has(o.key);
    cb.addEventListener("click", e => e.stopPropagation());
    cb.addEventListener("change", () => { if (cb.checked) utvalg.add(o.key); else utvalg.delete(o.key); tegnOkter(); });
    kort.appendChild(cb);
    const hoved = el("div");
    const t1 = el("div", null, "topp1");
    t1.appendChild(el("span", o.melding_id + " #" + o.gjentakelse, "tittel"));
    if (o.live) t1.appendChild(el("span", "LIVE", "merke-live"));
    if (o.har_notat) t1.appendChild(el("span", "notat", "merke-lite"));
    if (o.mappe && (arkivVisning || mappeVisning.type === "aktive")) t1.appendChild(el("span", "📁 " + o.mappe, "merke-lite"));
    t1.appendChild(el("span", fmtTid(o.start), "liten-tekst"));
    hoved.appendChild(t1);
    const u = el("div", null, "under");
    [gruppeNavn(o), "RTF " + tall(o.rtf, 2), "latens " + ms(o.latens_ms), o.energi_per_lydsek_j != null ? tall(o.energi_per_lydsek_j, 2) + " J/s" : null].filter(Boolean).forEach(x => u.appendChild(el("span", x)));
    hoved.appendChild(u);
    kort.appendChild(hoved);
    kort.addEventListener("click", () => { valgtOkt = o.key; tegnOkter(); });
    ut.appendChild(kort);
  });
  tegnDetalj(tving);
}

let detaljSeq = 0;
async function tegnDetalj(tving) {
  const boks = $("detalj");
  if (!valgtOkt || !ALLE.some(o => o.key === valgtOkt)) {
    boks.textContent = "";
    boks.appendChild(el("div", "Velg en økt i listen for å se alt om den: transkripsjon, målinger, grafer og notater.", "tom-melding"));
    return;
  }
  const seq = ++detaljSeq;
  const d = await hentDetalj(valgtOkt);
  if (seq !== detaljSeq || side !== "okter") return;
  const dj = JSON.stringify(d) + "|" + aktiveM.join(",");
  if (!tving && dj === sisteDetaljJson && valgtOkt === sisteDetaljKey) return;
  if (!tving && boks.contains(document.activeElement) && valgtOkt === sisteDetaljKey) return;   // ikke ødelegg det du skriver
  sisteDetaljJson = dj; sisteDetaljKey = valgtOkt;
  boks.textContent = "";
  if (!d) { boks.appendChild(el("div", "Kunne ikke hente økta.", "tom-melding")); return; }
  const o = d.okt;

  const hode = el("div", null, "hode");
  const tittel = el("h1", o.melding_id + " #" + o.gjentakelse);
  if (o.live) tittel.appendChild(el("span", "LIVE", "merke-live"));
  hode.appendChild(tittel);
  const knapper = el("div", null, "rad");
  knapper.appendChild(nyKnapp("Last ned CSV", "", () => lastNedCsv(d)));
  knapper.appendChild(o.arkivert
    ? nyKnapp("Gjenopprett", "primaer", async () => { await apiPost({ op: "sett", keys: [o.key], arkivert: false }); hentOkter(true); })
    : nyKnapp("Arkiver", "", async () => { await apiPost({ op: "sett", keys: [o.key], arkivert: true }); hentOkter(true); }));
  hode.appendChild(knapper);
  boks.appendChild(hode);

  const meta = el("div", null, "metarad");
  [["Start", fmtTid(o.start)], ["Varighet", fmtSek(o.varighet_sek)], ["Maskin", sepNavn(o.maskinvare)], ["Enhet", sepNavn(o.enhet_modell)],
   ["Modell", pent(o.modell, o.kvantisering)], ["Strømmodus", sepNavn(o.strommodus)], ["Kjøling", sepNavn(o.kjoling)],
   ["Tråder", sepNavn(o.traader)], ["GPU brukt", o.gpu_brukt == null ? "–" : (o.gpu_brukt ? "ja" : "nei")],
   ["Prompt", o.prompt || "ingen"]].forEach(([k, v]) => { const s = el("span"); s.appendChild(document.createTextNode(k + ": ")); s.appendChild(el("b", v)); meta.appendChild(s); });
  boks.appendChild(meta);

  if (o.strupet) boks.appendChild(el("div", "Struping registrert i denne økta (Raspberry Pi rapporterte throttling). Resultatene kan være tregere enn normalt.", "varsel-boks"));
  if (o.gpu_brukt === false) boks.appendChild(el("div", "whisper-cli rapporterte at GPU ikke ble brukt i denne økta.", "varsel-boks"));

  // mappe og notat
  const adm = el("div", null, "rad");
  adm.appendChild(el("span", "Mappe:", "liten-tekst"));
  const sel = el("select");
  const u = el("option", "(ingen)"); u.value = ""; sel.appendChild(u);
  MAPPER.forEach(m => { const op = el("option", m); op.value = m; sel.appendChild(op); });
  sel.value = o.mappe || "";
  sel.addEventListener("change", async () => { await apiPost({ op: "sett", keys: [o.key], mappe: sel.value }); hentOkter(true); });
  adm.appendChild(sel);
  boks.appendChild(adm);
  const nd = el("div", null, "delseksjon");
  nd.appendChild(el("h2", "Notat"));
  const ta = el("textarea"); ta.value = o.notat || ""; ta.placeholder = "F.eks. oppsett, kjøling, hva som var spesielt…";
  ta.addEventListener("keydown", e => e.stopPropagation());
  const lagreN = nyKnapp("Lagre notat", "", async () => { const r = await apiPost({ op: "notat", key: o.key, tekst: ta.value }); lagreN.textContent = r.ok ? "Lagret ✓" : "Feilet"; setTimeout(() => lagreN.textContent = "Lagre notat", 1500); hentOkter(true); });
  nd.appendChild(ta); nd.appendChild(el("div", null)).appendChild(lagreN);
  boks.appendChild(nd);

  const fl = el("div", null, "delseksjon");
  fl.appendChild(el("h2", "Nøkkeltall"));
  const fr = el("div", null, "flis-rad"); fl.appendChild(fr); boks.appendChild(fl);
  tegnFliser(fr, [o], true);
  if (o.energi_okt_j != null) {
    const l = el("div", null, "flis2");
    l.appendChild(el("div", "Energi hele økta", "navn"));
    const v = el("div", null, "verdi"); v.appendChild(document.createTextNode(tall(o.energi_okt_j, 0))); v.appendChild(el("small", "J"));
    l.appendChild(v);
    l.appendChild(el("div", tall(o.effekt_okt_w, 1) + " W i snitt, inkl. opptak", "notat"));
    fr.appendChild(l);
  }

  const tr = el("div", null, "delseksjon");
  tr.appendChild(el("h2", "Transkripsjon"));
  const tb = el("div", null, "transkript");
  const mld = d.meldinger || [];
  if (!mld.length) tb.appendChild(el("span", "Ingen tekst i denne økta.", "liten-tekst"));
  mld.forEach(m => {
    const r = el("div", null, "linje");
    r.appendChild(el("span", (m.start || "").slice(11, 19) + (m.varighet_sek ? " · " + fmtSek(m.varighet_sek) : ""), "tid"));
    const c = el("div");
    const tx = el("div");
    if (m.markert) tx.appendChild(merke(m.kategori));
    tx.appendChild(m.markert ? uthev(m.tekst, m.treff) : document.createTextNode(m.tekst));
    c.appendChild(tx);
    const fc = feltChips(m.felt); if (fc) c.appendChild(fc);
    const vr = el("div", null, "felt"); vr.appendChild(kategoriVelger(m, d.okt.key)); c.appendChild(vr);
    r.appendChild(c);
    tb.appendChild(r);
  });
  tr.appendChild(tb); boks.appendChild(tr);

  const gr = el("div", null, "delseksjon");
  gr.appendChild(el("h2", "Grafer"));
  const brytere = el("div", null, "rad"); brytere.style.marginBottom = "10px";
  metrikkBrytere(brytere, () => tegnDetalj());
  gr.appendChild(brytere);
  const rut = el("div", null, "graf-rutenett"); gr.appendChild(rut);
  M_REKKE.filter(id => aktiveM.includes(id)).forEach(id => rut.appendChild(tidsserieKort(id, d)));
  boks.appendChild(gr);

  const bt = el("div", null, "delseksjon");
  bt.appendChild(el("h2", "Alle biter"));
  const tw = el("div", null, "tabell-rull"); const tab = el("table", null, "bit-tabell");
  const h = el("tr");
  ["#", "Tekst", "Lyd", "Inferens", "Lasting", "Encode", "Decode", "Latens", "RTF", "Effekt", "J/s lyd", "°C", "Minne"].forEach((n, i) => h.appendChild(el("th", n, i >= 2 ? "tall" : "")));
  tab.appendChild(h);
  d.biter.forEach(b => {
    const r = el("tr");
    r.appendChild(el("td", String(b.nr), "mono"));
    r.appendChild(el("td", b.tekst || "(ingen tekst)", "tekst-celle"));
    [[ms(b.lyd_ms), ""], [ms(b.inferens_ms), ""], [ms(b.last_ms), ""], [ms(b.encode_ms), ""], [ms(b.decode_ms), ""], [ms(b.latens_ms), ""],
     [tall(b.rtf, 2), rtfKlasse(b.rtf)], [b.effekt_w == null ? "–" : tall(b.effekt_w, 1), ""], [b.energi_per_lydsek_j == null ? "–" : tall(b.energi_per_lydsek_j, 2), ""],
     [b.temp_c == null ? "–" : tall(b.temp_c, 1), ""], [b.minne_topp_mb == null ? "–" : Math.round(b.minne_topp_mb) + " MB", ""]]
      .forEach(([t, k]) => r.appendChild(el("td", t, "tall mono " + k)));
    tab.appendChild(r);
  });
  tw.appendChild(tab); bt.appendChild(tw); boks.appendChild(bt);
}

function lastNedCsv(d) {
  const kol = ["nr", "tekst", "lyd_ms", "inferens_ms", "last_ms", "encode_ms", "decode_ms", "annet_ms", "ren_ms", "latens_ms", "rtf", "rtf_ren", "effekt_w", "energi_j", "energi_per_lydsek_j", "temp_c", "klokke_mhz", "gpu_pst", "cpu_pst", "minne_topp_mb"];
  const celle = v => { if (v == null) return ""; const s = String(v); return /[",;\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s; };
  const rader = [kol.join(";")].concat(d.biter.map(b => kol.map(k => celle(b[k])).join(";")));
  const blob = new Blob(["﻿" + rader.join("\n")], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = (d.okt.melding_id + "_" + d.okt.gjentakelse + "_biter.csv").replace(/[^\w.-]+/g, "_");
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 2000);
}

/* ---------- Sider, taster og hovedløkke ---------- */
let sisteData = null;
function tegnSide(tving) {
  if (side === "analyse") tegnAnalyse(tving);
  else if (side === "okter") tegnOkter(tving);
}

function oppdaterLive(d) {
  const b = $("livetall");
  const m = d.maaler, naa = d.naa;
  b.textContent = "";
  if (!m || !m.ok) return;
  const celler = [];
  if (m.effekt_w != null) celler.push(["Effekt", tall(m.effekt_w, 1) + " W"]);
  if (m.temp_c != null) celler.push(["Temperatur", tall(m.temp_c, 0) + " °C"]);
  if (naa && naa.energi_per_lydsek_j != null) celler.push(["Energi / sek. lyd", tall(naa.energi_per_lydsek_j, 1) + " J"]);
  celler.forEach(([n, v]) => { const c = el("div"); c.appendChild(el("div", n, "navn")); c.appendChild(el("div", v, "verdi")); b.appendChild(c); });
}

function tegn(d) {
  sisteData = d;
  tegnOversikt(d);
  oppdaterLive(d);
  const nyttSig = d.sig !== sisteSig;
  sisteSig = d.sig;
  if (side !== "oversikt" && (nyttSig || Date.now() - sisteListeHent > 4000)) hentOkter(false);
}

function velgSide(navn) {
  side = navn;
  ["oversikt", "analyse", "okter"].forEach(s => {
    document.body.classList.toggle("v-" + s, s === navn);
    $("knapp-" + s).classList.toggle("aktiv", s === navn);
  });
  try { history.replaceState(null, "", navn === "oversikt" ? location.pathname : "#" + navn); } catch (e) {}
  if (navn === "oversikt") tegnBolge();
  else { detaljCache = {}; sisteListeJson = ""; sisteAnalyseJson = ""; sisteDetaljJson = ""; hentOkter(true); }
}

async function hent() {
  try {
    const r = await fetch("/api/data", { cache: "no-store" });
    tegn(await r.json());
  } catch (e) {
    $("status").className = "status kobler";
    $("statustekst").textContent = "Kobler til…";
    sigStatus = "";
  }
}

function settTema(t) {
  document.documentElement.setAttribute("data-theme", t);
  $("knapp-tema").textContent = t === "light" ? "Mørk" : "Lys";
  try { localStorage.setItem("tema", t); } catch (e) {}
}
function byttTema() { settTema(document.documentElement.getAttribute("data-theme") === "light" ? "dark" : "light"); }
try { const t = localStorage.getItem("tema"); if (t === "light" || t === "dark") settTema(t); } catch (e) {}
$("knapp-tema").addEventListener("click", byttTema);

$("knapp-oversikt").addEventListener("click", () => velgSide("oversikt"));
$("knapp-analyse").addEventListener("click", () => velgSide("analyse"));
$("knapp-okter").addEventListener("click", () => velgSide("okter"));
$("knapp-tom").addEventListener("click", () => {
  if (sisteData && sisteData.naa) { tomt = { key: sisteData.naa.key, fra: sisteData.naa.biter.length }; sigTekst = ""; sigMark = ""; tegn(sisteData); }
});
document.querySelectorAll("#vis-valg button").forEach(b => b.addEventListener("click", () => { FILTER.vis = b.dataset.v; lagre("filter", FILTER); tegnAnalyse(); }));
$("nullstill-filter").addEventListener("click", () => { FILTER = { vis: FILTER.vis, maskin: [], modell: [], kvant: [], strom: [], mappe: [] }; lagre("filter", FILTER); tegnAnalyse(); });
$("tid-valg").addEventListener("change", e => { valgtAnalyse = e.target.value; tegnAnalyse(); });
$("apne-okt").addEventListener("click", () => { if (valgtAnalyse) { valgtOkt = valgtAnalyse; velgSide("okter"); } });
$("okt-sok").addEventListener("input", e => { sok = e.target.value; tegnOkter(); });
window.addEventListener("resize", () => { tegnBolge(); sjekkFyll(); });
document.addEventListener("keydown", e => {
  if (e.ctrlKey || e.metaKey || e.altKey) return;
  const tag = (e.target && e.target.tagName) || "";
  if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
  const k = e.key.toLowerCase();
  if (k === "1") velgSide("oversikt");
  if (k === "2") velgSide("analyse");
  if (k === "3") velgSide("okter");
  if (k === "l") byttTema();
  if (k === "f") {
    if (document.fullscreenElement) document.exitFullscreen();
    else document.documentElement.requestFullscreen().catch(() => {});
  }
});

{
  const h = (location.hash || "").replace("#", "");
  if (h === "analyse" || h === "okter") velgSide(h);
}
hent(); hentNiva();
setInterval(hent, 1000);
setInterval(hentNiva, 250);
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def _send(self, kode, innhold, type_):
        data = innhold.encode("utf-8") if isinstance(innhold, str) else innhold
        self.send_response(kode)
        self.send_header("Content-Type", type_)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, obj, kode=200):
        self._send(kode, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def _host_ok(self):
        # Vern mot at andre nettsider får nettleseren din til å snakke med siden (DNS-rebinding)
        if HOST not in ("127.0.0.1", "localhost"):
            return True
        h = (self.headers.get("Host") or "").split(":")[0].lower()
        return h in ("localhost", "127.0.0.1", "[::1]")

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, "Forbudt", "text/plain; charset=utf-8")
        u = urlsplit(self.path)
        sti = u.path
        try:
            if sti == "/":
                self._send(200, SIDE, "text/html; charset=utf-8")
            elif sti == "/favicon.ico":
                self._send(204, "", "image/x-icon")
            elif sti == "/api/data":
                self._json(data_json())
            elif sti == "/api/niva":
                self._json(niva_json())
            elif sti == "/api/okter":
                self._json({"okter": alle_sammendrag(), "mapper": les_arkiv()["mapper"]})
            elif sti == "/api/okt":
                key = (parse_qs(u.query).get("key") or [""])[0]
                d = okt_detalj(key)
                if d is None:
                    self._json({"feil": "Fant ikke økten"}, 404)
                else:
                    self._json(d)
            else:
                self._send(404, "Ikke funnet", "text/plain; charset=utf-8")
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        if not self._host_ok() or self.headers.get("X-Visning") != "1":
            return self._send(403, "Forbudt", "text/plain; charset=utf-8")
        if urlsplit(self.path).path != "/api/arkiv":
            return self._send(404, "Ikke funnet", "text/plain; charset=utf-8")
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0 or n > 200000:
                return self._json({"ok": False, "melding": "Ugyldig forespørsel"}, 400)
            d = json.loads(self.rfile.read(n).decode("utf-8"))
            if not isinstance(d, dict):
                raise ValueError
        except (ValueError, UnicodeDecodeError):
            return self._json({"ok": False, "melding": "Ugyldig forespørsel"}, 400)
        try:
            ok, melding = arkiv_op(d)
        except OSError as e:
            return self._json({"ok": False, "melding": "Kunne ikke lagre: %s" % e}, 500)
        self._json({"ok": ok, "melding": melding, "mapper": les_arkiv()["mapper"]}, 200 if ok else 400)

    def log_message(self, *args):
        pass


if __name__ == "__main__":
    os.makedirs(RES, exist_ok=True)
    atexit.register(stopp_parec)
    if LYDMALER:
        threading.Thread(target=niva_traad, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print("Whisper-visning kjører på http://localhost:%d" % PORT)
    print("Leser fra: %s" % RES)
    print("Lydlys: %s" % ("på" if LYDMALER else "av"))
    print("Trykk Ctrl+C for å stoppe.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStoppet.")
