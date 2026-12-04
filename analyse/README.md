# Analyse

| Fil | Hva den gjør |
|---|---|
| `analyse.py` | Analyserer loggene fra spor 2: RTF, latens, ventetid før inferens, tomme biter, lydnivå, målinger fra enheten, treff på nøkkelord og WER. |
| `hallusinasjoner.txt` | Fraser som ble skrevet i pausene uten å være sagt. Telles for seg og holdes utenfor WER uten hallusinasjoner. |
| `roofline.py` | Lager rooflinefiguren i teorikapitlet. |

## WER

Teksten fra alle bitene i en økt slås sammen og sammenlignes med manuset lest tre ganger (`fasit/manus.txt`, 216 ord per runde). Før sammenligningen normaliseres begge tekstene: små bokstaver, tegnsetting fjernes, tallord gjøres om til siffer, og enkeltsifre slås sammen («to-sju-null» blir 270). Ordene justeres mot hverandre med Levenshtein-avstand, og feil telles som erstattede, manglende og ekstra ord.

```
python3 analyse.py ../data/<mappe>
```
