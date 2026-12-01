"""Läuft weiter, bis er beendet wird: erst die Adresse, dann jede halbe Sekunde eine Zeile."""

import itertools
import time

print("http://127.0.0.1:8799", flush=True)
for n in itertools.count(1):
    time.sleep(0.5)
    print(f"Zeile {n}", flush=True)
