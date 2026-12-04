# Data

Loggfilene fra sanntidsforsøkene (spor 2). Hver mappe inneholder `sanntid_biter.jsonl`, `sanntid_maalinger.jsonl` og `sanntid_resultater.jsonl` fra én enhet.

| Mappe | Oppsett | Økter (run_id) |
|---|---|---|
| `jetson/` | Jetson, med prompt | large `jetson_20261117180012` (økt 6), medium `jetson_20261117192112`, medium q4_0 `jetson_20261116103628`, small `jetson_20261116150708` |
| `pi5_as/` | Pi 5 + AS, uten prompt | large `raspberrypi_20261119124540`, medium `raspberrypi_20261119125830`, medium q4_0 `raspberrypi_20261119131136`, small `raspberrypi_20261119132846` |
| `akustisk/` | Pi 5 + AS, medium, akustisk uttak | `raspberrypi_20261129185803`, melding_id `uttak_akustisk_test` |

Large og medium er kjørt med levende tale. Small og medium q4_0 er kjørt med avspilt opptak.
