Data

Loggfilene fra sanntidsforsøkene (spor 2). Hver mappe inneholder loggene fra én enhet:

sanntid_biter.jsonl: én linje per bit på 5 s.
sanntid_maalinger.jsonl: målinger på enheten omtrent én gang i sekundet.
sanntid_resultater.jsonl: én linje per økt.
Mappe	Oppsett	Økter (run_id)
resultater_jetson/	Jetson, med prompt	large jetson_20261117180012 (økt 6), medium jetson_20261117192112, medium q4_0 jetson_20261116103628, small jetson_20261116150708
resultater_pi/	Pi 5 + AS, uten prompt	large raspberrypi_20261119124540, medium raspberrypi_20261119125830, medium q4_0 raspberrypi_20261119131136, small raspberrypi_20261119132846, akustisk uttak (medium) raspberrypi_20261129185803

Large og medium er kjørt med levende tale. Small og medium q4_0 er kjørt med avspilt opptak.

Loggfilene inneholder også testkjøringer som ikke er brukt i oppgaven. På Jetson består jetson_20261117180012 av seks økter, og bare økt 6 (gjentakelse 6) er brukt. I den akustiske kjøringen er bare bitene med melding_id uttak_akustisk_test brukt.

server_<run_id>.log er loggen fra whisper-server for hver kjøring på Jetson.
