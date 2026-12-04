#!/usr/bin/env python3
"""
maaler.py - logger effekt, temperatur, klokkefrekvens, CPU og minne hvert sekund.

Brukes av sanntid_transkribering.sh (startes og stoppes automatisk), men kan
også kjøres alene for å teste:

    python3 maaler.py TEST maalinger.jsonl        (Ctrl+C for å stoppe)

Én JSON-linje per sekund:
  t           tidspunkt (epoch-sekunder)
  run_id      kjøringen målingen hører til
  effekt_w    total effekt i watt (se effekt_kilde), eller null
  effekt_kilde  hvor effekten kommer fra
  temp_c      høyeste temperatur (°C)
  klokke_mhz  gjennomsnittlig CPU-klokke
  gpu_mhz / gpu_pst   GPU-klokke og belastning (Jetson)
  cpu_pst     CPU-belastning totalt (%)
  ram_mb      brukt minne (MB)
  throttled   Raspberry Pi: verdi fra vcgencmd get_throttled (heltall), ellers null

Kilder for effekt:
  Jetson        tegrastats (VDD_IN), ev. 'sudo -n tegrastats', ev. INA3221 i /sys
  Raspberry Pi  vcgencmd pmic_read_adc (summerte skinner, ESTIMAT, ikke veggmåling)
  ellers        ingen effektmåling (null)
Bare standardbiblioteket i Python 3 trengs.
"""
import glob
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time

INTERVALL = float(os.environ.get("MAALER_INTERVALL", "1.0"))
STOPP = threading.Event()


def kjor(cmd, timeout=3):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def les_tekst(sti):
    try:
        with open(sti) as f:
            return f.read().strip()
    except OSError:
        return ""


# ---------------------------------------------------------------------------
# Generiske kilder (Linux)
# ---------------------------------------------------------------------------
class Generisk:
    def __init__(self):
        self.forrige = self._cpu_tider()

    @staticmethod
    def _cpu_tider():
        try:
            with open("/proc/stat") as f:
                v = [int(x) for x in f.readline().split()[1:]]
            return sum(v), v[3] + (v[4] if len(v) > 4 else 0)
        except (OSError, ValueError, IndexError):
            return None

    def cpu_pst(self):
        naa = self._cpu_tider()
        if not naa or not self.forrige:
            return None
        dt, di = naa[0] - self.forrige[0], naa[1] - self.forrige[1]
        self.forrige = naa
        return round(100.0 * (dt - di) / dt, 1) if dt > 0 else None

    @staticmethod
    def ram_mb():
        try:
            m = {}
            with open("/proc/meminfo") as f:
                for linje in f:
                    k, v = linje.split(":", 1)
                    m[k] = int(v.split()[0])
            return round((m["MemTotal"] - m["MemAvailable"]) / 1024.0)
        except (OSError, KeyError, ValueError):
            return None

    @staticmethod
    def temp_c():
        best = None
        for p in glob.glob("/sys/class/thermal/thermal_zone*/temp"):
            try:
                v = int(les_tekst(p)) / 1000.0
            except ValueError:
                continue
            if -20 < v < 150 and (best is None or v > best):
                best = v
        return best

    @staticmethod
    def klokke_mhz():
        v = []
        for p in glob.glob("/sys/devices/system/cpu/cpu[0-9]*/cpufreq/scaling_cur_freq"):
            try:
                v.append(int(les_tekst(p)) / 1000.0)
            except ValueError:
                pass
        return round(sum(v) / len(v)) if v else None


# ---------------------------------------------------------------------------
# Jetson
# ---------------------------------------------------------------------------
RE_RAM = re.compile(r"RAM (\d+)/(\d+)MB")
RE_CPU = re.compile(r"CPU \[([^\]]*)\]")
RE_GPU = re.compile(r"GR3D_FREQ (\d+)%(?:@\[?(\d+))?")
RE_VDD = re.compile(r"VDD_IN (\d+)mW")
RE_TEMP = re.compile(r"(\w+)@(-?[\d.]+)C")


def tolk_tegrastats(linje):
    d = {}
    m = RE_VDD.search(linje)
    if m:
        d["effekt_w"] = int(m.group(1)) / 1000.0
    m = RE_RAM.search(linje)
    if m:
        d["ram_mb"] = int(m.group(1))
    m = RE_GPU.search(linje)
    if m:
        d["gpu_pst"] = int(m.group(1))
        if m.group(2):
            d["gpu_mhz"] = int(m.group(2))
    m = RE_CPU.search(linje)
    if m:
        pst, mhz = [], []
        for kjerne in m.group(1).split(","):
            mm = re.match(r"\s*(\d+)%@(\d+)", kjerne)
            if mm:
                pst.append(int(mm.group(1)))
                mhz.append(int(mm.group(2)))
        if pst:
            d["cpu_pst"] = round(sum(pst) / len(pst), 1)
            d["klokke_mhz"] = round(sum(mhz) / len(mhz))
    temps = [float(t) for navn, t in RE_TEMP.findall(linje)]
    if temps:
        d["temp_c"] = max(temps)
    return d


def start_tegrastats():
    """Prøver tegrastats uten sudo, så med 'sudo -n'. Returnerer (proc, kilde) eller (None, feil)."""
    if not shutil.which("tegrastats"):
        return None, "tegrastats finnes ikke"
    ms = str(int(INTERVALL * 1000))
    for cmd in (["tegrastats", "--interval", ms], ["sudo", "-n", "tegrastats", "--interval", ms]):
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, bufsize=1)
        except OSError:
            continue
        time.sleep(1.5)  # krever root => avslutter med en gang
        if p.poll() is None:
            return p, "tegrastats VDD_IN" + (" (sudo)" if cmd[0] == "sudo" else "")
        p.kill()
    return None, "tegrastats krever root (se LES_MEG: sudoers)"


def ina3221_effekt_w():
    """Leser total effekt fra INA3221 i sysfs (Jetson devkit), uten root. None hvis ikke funnet."""
    for hw in glob.glob("/sys/bus/i2c/drivers/ina3221/*/hwmon/hwmon*"):
        total = None
        for lab in glob.glob(os.path.join(hw, "in[0-9]_label")):
            if "VDD_IN" not in les_tekst(lab):
                continue
            n = re.search(r"in(\d)_label", lab).group(1)
            try:
                mv = int(les_tekst(os.path.join(hw, "in%s_input" % n)))
                ma = int(les_tekst(os.path.join(hw, "curr%s_input" % n)))
                total = mv * ma / 1e6
            except ValueError:
                pass
        if total is not None:
            return total
    return None


# ---------------------------------------------------------------------------
# Raspberry Pi
# ---------------------------------------------------------------------------
RE_ADC = re.compile(r"^\s*(\w+?)_([AV])\s+(?:current|volt)\(\d+\)=([\d.]+)[AV]", re.M)


def pi_effekt_w():
    ut = kjor(["vcgencmd", "pmic_read_adc"])
    if not ut:
        return None
    strom, spenn = {}, {}
    for navn, type_, val in RE_ADC.findall(ut):
        (strom if type_ == "A" else spenn)[navn] = float(val)
    tot = 0.0
    n = 0
    for navn, a in strom.items():
        if navn in spenn:
            tot += a * spenn[navn]
            n += 1
    return tot if n else None


def pi_temp_klokke_throttle():
    d = {}
    m = re.search(r"temp=([\d.]+)", kjor(["vcgencmd", "measure_temp"]))
    if m:
        d["temp_c"] = float(m.group(1))
    m = re.search(r"=(\d+)", kjor(["vcgencmd", "measure_clock", "arm"]))
    if m:
        d["klokke_mhz"] = round(int(m.group(1)) / 1e6)
    m = re.search(r"throttled=(0x[0-9a-fA-F]+)", kjor(["vcgencmd", "get_throttled"]))
    if m:
        d["throttled"] = int(m.group(1), 16)
    return d


PLATTFORM = os.environ.get("MAALER_PLATTFORM", "")  # pi | jetson | generisk (for testing)


def er_pi():
    if PLATTFORM:
        return PLATTFORM == "pi"
    return bool(shutil.which("vcgencmd")) and "raspberry pi" in les_tekst("/proc/device-tree/model").lower()


def er_jetson():
    if PLATTFORM:
        return PLATTFORM == "jetson"
    return os.path.exists("/etc/nv_tegra_release") or shutil.which("tegrastats") is not None


# ---------------------------------------------------------------------------
# Hovedløkke
# ---------------------------------------------------------------------------
def skriv(f, run_id, kilde, d):
    rad = {"t": round(time.time(), 3), "run_id": run_id, "effekt_w": None, "effekt_kilde": kilde,
           "temp_c": None, "klokke_mhz": None, "gpu_mhz": None, "gpu_pst": None,
           "cpu_pst": None, "ram_mb": None, "throttled": None}
    for k, v in d.items():
        if v is not None:
            rad[k] = round(v, 3) if isinstance(v, float) else v
    f.write(json.dumps(rad) + "\n")
    f.flush()


def main():
    if len(sys.argv) < 3:
        print("Bruk: maaler.py RUN_ID UTFIL.jsonl")
        sys.exit(2)
    run_id, utfil = sys.argv[1], sys.argv[2]
    signal.signal(signal.SIGTERM, lambda *a: STOPP.set())
    signal.signal(signal.SIGINT, lambda *a: STOPP.set())
    os.makedirs(os.path.dirname(os.path.abspath(utfil)), exist_ok=True)
    gen = Generisk()
    f = open(utfil, "a", buffering=1)

    tegra, kilde = (None, None)
    if er_jetson():
        tegra, kilde = start_tegrastats()
        if tegra is None:
            sys.stderr.write("maaler: %s. Prøver INA3221.\n" % kilde)
            kilde = "INA3221 VDD_IN" if ina3221_effekt_w() is not None else None
            if kilde is None:
                sys.stderr.write("maaler: ingen effektmåling tilgjengelig på Jetson\n")
    elif er_pi():
        kilde = "pmic_read_adc (estimat)"

    if tegra is not None:
        # tegrastats driver takten
        for linje in tegra.stdout:
            if STOPP.is_set():
                break
            d = tolk_tegrastats(linje)
            d.setdefault("cpu_pst", gen.cpu_pst())
            skriv(f, run_id, kilde, d)
        try:
            tegra.kill()
        except OSError:
            pass
        return

    while not STOPP.is_set():
        t0 = time.time()
        d = {"cpu_pst": gen.cpu_pst(), "ram_mb": gen.ram_mb(),
             "temp_c": gen.temp_c(), "klokke_mhz": gen.klokke_mhz()}
        if er_pi():
            d["effekt_w"] = pi_effekt_w()
            d.update({k: v for k, v in pi_temp_klokke_throttle().items()})
        elif kilde == "INA3221 VDD_IN":
            d["effekt_w"] = ina3221_effekt_w()
        skriv(f, run_id, kilde if d.get("effekt_w") is not None else None, d)
        STOPP.wait(max(0.05, INTERVALL - (time.time() - t0)))


if __name__ == "__main__":
    main()
