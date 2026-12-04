# Sanntids talegjenkjenning på begrenset maskinvare

Dette prosjektet undersøker hvilken maskinvare som kreves for å kjøre en lokal talegjenkjenningsmodell på maritim radiokommunikasjon, og om det kan gjøres i sanntid. Det er en bacheloroppgave ved Sjøkrigsskolen (2026), skrevet av Jakobsen, Furunes og Sand-Haugerud.

All transkripsjon gjøres med norsktilpassede Whisper-modeller (NB-Whisper) og Whisper base gjennom [whisper.cpp](https://github.com/ggml-org/whisper.cpp). Prosjektet består av to forsøksspor som utfyller hverandre: spor 1 sammenligner maskinvare og modeller under like forhold, og spor 2 tester hvordan løsningen fungerer i kontinuerlig drift.

## Maskinvare

| Navn i oppgaven | Oppsett |
|---|---|
| Pi 5 | Raspberry Pi 5 alene. Transkripsjonen kjøres på CPU. |
| Jetson | Jetson Orin Nano. Transkripsjonen kjøres på GPU (25 W). |
| Arbeidsstasjonen (AS) | Maskin med RTX 6000 Ada. |
| Pi 5 + AS | Raspberry Pi 5 tar opp lyden og sender den over nettet til arbeidsstasjonen, som kjører modellen. |

## Spor 1: filbaserte målinger

Spor 1 kjører de samme lydfilene på all maskinvare, slik at plattformer, modeller og innstillinger kan sammenlignes direkte. Hver fil er en innspilt radiomelding (T1–T5), og resultatet regnes ut etterpå.

Spor 1 undersøker:
- **Plattform:** behandlingstid (RTF) på Pi 5, Jetson og arbeidsstasjonen.
- **Modellstørrelse og kvantisering:** base, small, medium og large, med full presisjon og kvantisert (q8_0, q5_0 og q4_0).
- **Prompt:** transkripsjon uten prompt, med en generell prompt og med en ordliste med egennavn.
- **Lydkilde:** ren tale lest rett i mikrofon mot samme tekst sendt over radio.
- **Nettverk:** hvor mye tid det tar å sende lyden fra Pi 5 til arbeidsstasjonen.

Skriptene ligger i [spor1_filbasert/](spor1_filbasert/).

## Spor 2: sanntidsdrift

Spor 2 tester løsningen slik den ville blitt brukt: lyd fra en VHF-radio tas opp via lydkort, deles i biter på 5 sekunder og transkriberes mens det snakkes. Modellen lastes én gang i en whisper-server, og hver bit sendes til serveren. Teksten vises på en nettside, der nødmeldinger markeres, og alle målinger logges.

Et manus med tre nødmeldinger ble lest over radio tre ganger per økt. Spor 2 undersøker:
- **Sanntid:** RTF, latens, ende-til-ende-tid og om det bygger seg opp kø, på Jetson og Pi 5 + AS.
- **Ressursbruk:** minne, lastetid, effekt og temperatur.
- **Tekstkvalitet:** WER, tomme biter, hallusinasjoner og treff på nøkkelord som «mayday».
- **Uttak:** lyd tatt ut elektrisk med kabel mot akustisk med mikrofon foran høyttaleren.

Programmene ligger i [spor2_sanntid/](spor2_sanntid/), og analysen i [analyse/](analyse/).

## Innhold

```
spor1_filbasert/   Skript for de filbaserte målingene (spor 1)
spor2_sanntid/     Programmer for sanntidstranskribering, måling og visning (spor 2)
analyse/           Analyseskript for spor 2 og skript for figurer
fasit/             Manuset som WER i spor 2 er regnet mot
data/              Loggfiler fra forsøkene (rådata)
```

Hver mappe har en egen README som forklarer filene.

## Kom i gang

1. Bygg whisper.cpp med `whisper-cli` (spor 1) og `whisper-server` (spor 2). Se whisper.cpp sin dokumentasjon.
2. Last ned NB-Whisper-modeller i ggml-format fra [Nasjonalbiblioteket på Hugging Face](https://huggingface.co/NbAiLab) og legg dem i `models/`. Modellfilene er ikke lagt ved, fordi de er for store for GitHub.
3. Spor 1: se [spor1_filbasert/README.md](spor1_filbasert/README.md).
4. Spor 2: installer `jq bc python3 pulseaudio-utils time curl`, og start med `./spor2_sanntid/demo_start.sh`. Nettsiden åpnes på `http://localhost:8080`. For Pi 5 + AS settes adressen til arbeidsstasjonen med `WHISPER_URL=http://ADRESSE:8178`. Se [spor2_sanntid/BRUKSANVISNING.md](spor2_sanntid/BRUKSANVISNING.md).

## Bruk av KI

Programmene og analyseskriptene er utviklet med Claude (Anthropic) som kodeassistent. Krav, måletall og metode er bestemt av gruppen, og koden er testet og kontrollert av gruppen. Se kapittel 3.9 i oppgaven.
