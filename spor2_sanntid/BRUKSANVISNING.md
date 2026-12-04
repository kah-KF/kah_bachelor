# Bruksanvisning: sanntidstranskribering (spor 2)

## Filer

|Fil|Hva den gjør|
|-|-|
|`sanntid\_transkribering.sh`|Tar opp lyd i biter på 5 s, filtrerer bort stille biter, sender hver bit til whisper-server og logger resultatet. Starter også måleren.|
|`sanntid\_transkribering\_ekstern.sh`|Samme som over, men sender bitene til en whisper-server på en annen maskin (brukt for Pi 5 + AS).|
|`maaler.py`|Måler effekt, temperatur, klokkefrekvens, CPU og RAM omtrent hvert sekund.|
|`visning.py`|Nettside på port 8080 med tre sider: Oversikt, Analyse og Økter.|
|`uttrekk\_regler.json`|Ord og fartøysnavn som brukes når meldinger kategoriseres.|
|`demo\_start.sh`|Starter visning, opptak og nettleser samtidig.|

Krav: `jq bc python3 pulseaudio-utils time curl`.

## Start og stopp

```
./demo\_start.sh
```

Stopp opptaket med `k`, og avslutt med `q`. Bruk ikke Ctrl+C, fordi loggene da ikke blir avsluttet riktig.

## Hvordan det virker

1. `parec` tar opp lyd, og en innebygd Python-deler lager WAV-biter på 5 s.
2. Lydnivået (RMS i dBFS) regnes ut for hver bit. Biter under `STILLE\_DB` (standard −45) sendes ikke til Whisper.
3. Hver bit sendes med HTTP POST til `/inference` på whisper-server, der modellen er lastet én gang.
4. Tekst, tider og målinger skrives til `resultater/`.

## Innstillinger (miljøvariabler)

|Variabel|Standard|Hva|
|-|-|-|
|`STILLE\_DB`|−45|Stillhetsgrense i dBFS|
|`CHUNK\_SEK`|5|Bitlengde i sekunder|
|`WHISPER\_PROMPT`|«Dette er en maritim kommunikasjonssamtale.»|Prompt til Whisper|
|`SERVER\_URL`|lokal|Adressen til whisper-server ved ekstern kjøring|
|`SERVER\_PORT`|8178|Port for whisper-server|
|`ENHET`, `STROMMODUS`, `KJOLING`|–|Merker loggene med oppsettet|
|`MELDING\_PAUSE\_SEK`|10|Pause som avslutter en melding på nettsiden|
|`MELDING\_MAKS\_SEK`|60|Lengste melding|
|WHISPER\_URL|-|Adressen til whisper-server på en annen maskin, f.eks. `http://ADRESSE:8178`. Brukt for Pi 5 + AS.|

## Loggfiler (`resultater/`)

|Fil|Innhold|
|-|-|
|`sanntid\_biter.jsonl`|Én rad per bit: tekst, lydnivå, om den var stille, tidsstempler og inferenstid|
|`sanntid\_maalinger.jsonl`|Én rad per sekund: effekt, temperatur, klokke, CPU og RAM|
|`sanntid\_resultater.jsonl`|Én rad per økt (sammendrag)|
|`arkiv.json`|Notater og kategorier fra nettsiden. Loggfilene endres aldri.|

## Målinger

* Inferenstid: fra biten sendes til teksten er mottatt.
* Latens: fra biten er ferdig tatt opp til teksten er mottatt.
* RTF: inferenstid delt på bitlengden.
* Effekt: Jetson leser `tegrastats` (VDD\_IN). Raspberry Pi 5 bruker sitt eget estimat (`vcgencmd pmic\_read\_adc`).

## Kjente begrensninger

* Effekten måles hvert sekund, så den er grov for korte inferenser.
* Stille biter er utelatt fra tidsmålingene.
* Kategoriseringen av meldinger er regelbasert og avhenger av hva Whisper skriver.

