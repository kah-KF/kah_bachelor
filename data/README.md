# Data

Loggfilene fra sanntidsforsøkene (spor 2). Hver mappe inneholder loggene fra én enhet:

- `sanntid_biter.jsonl`: én linje per bit på 5 s.
- `sanntid_maalinger.jsonl`: målinger på enheten omtrent én gang i sekundet.
- `sanntid_resultater.jsonl`: én linje per økt.

## resultater_jetson/

Jetson, med prompt.

- large: `jetson_20261117180012` (bare økt 6 er brukt)
- medium: `jetson_20261117192112`
- medium q4_0: `jetson_20261116103628`
- small: `jetson_20261116150708`

`server_<run_id>.log` er loggen fra whisper-server for hver kjøring.

## resultater_pi/

Pi 5 + AS, uten prompt.

- large: `raspberrypi_20261119124540`
- medium: `raspberrypi_20261119125830`
- medium q4_0: `raspberrypi_20261119131136`
- small: `raspberrypi_20261119132846`
- medium, akustisk uttak: `raspberrypi_20261129185803` (bare bitene med `melding_id` `uttak_akustisk_test` er brukt)

## Merknader

Large og medium er kjørt med levende tale. Small og medium q4_0 er kjørt med avspilt opptak.

Loggfilene inneholder også testkjøringer som ikke er brukt i oppgaven. Bare øktene over er brukt.
