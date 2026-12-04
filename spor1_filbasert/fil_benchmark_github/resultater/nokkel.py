"""
Nøkkelelementer: sjekker om kritisk informasjon (kallesignal, posisjon,
kurs, fart, tid) finnes i transkripsjonen.
 
WER teller alle ord likt. En feil i «anmoder» og en feil i «270» gir samme
utslag, men bare den siste har operativ betydning. Denne modulen måler
derfor nøkkelelementene for seg.
 
Bruk:
    from nokkel import les_nokkel, sjekk_nokkel
    nokkel = les_nokkel("nokkel")              # {melding_id: [element, ...]}
    res = sjekk_nokkel(nokkel["T1"], tekst_normalisert, normaliser)
    # res = {"andel": 0.83, "funnet": 5, "totalt": 6, "mangler": ["utsira"]}
 
Nøkkelfilene skrives slik elementene ble sagt («kurs to sju null»).
Både elementene og transkripsjonen normaliseres med samme funksjon som
WER bruker, så «270», «2-7-0» og «to sju null» regnes som samme element.
"""
 
from pathlib import Path
 
 
def les_nokkel(mappe):
    """Leser alle .txt-filer i mappen. Én linje = ett nøkkelelement.
    Tomme linjer og linjer som starter med # hoppes over."""
    ut = {}
    p = Path(mappe)
    if not p.exists():
        return ut
    for fil in p.glob("*.txt"):
        linjer = []
        for l in fil.read_text(encoding="utf-8").splitlines():
            l = l.strip()
            if l and not l.startswith("#"):
                linjer.append(l)
        ut[fil.stem] = linjer
    return ut
 
 
def sjekk_nokkel(elementer, tekst_norm, normaliser):
    """Sjekker hvert element mot en allerede normalisert transkripsjon.
 
    Elementet normaliseres med samme funksjon, og regnes som funnet hvis
    det forekommer som sammenhengende ordsekvens i transkripsjonen.
    Mellomrom legges på begge sider slik at «12» ikke matcher inne i «120».
    """
    if not elementer:
        return None
    tekst = " " + tekst_norm + " "
    mangler = []
    for e in elementer:
        e_norm = normaliser(e)
        if not e_norm:
            continue
        if (" " + e_norm + " ") not in tekst:
            mangler.append(e)
    totalt = len(elementer)
    funnet = totalt - len(mangler)
    return {
        "andel": funnet / totalt,
        "funnet": funnet,
        "totalt": totalt,
        "mangler": mangler,
    }
