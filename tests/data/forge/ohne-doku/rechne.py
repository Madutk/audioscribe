"""Zählt zwei Zahlen zusammen: ``python3 rechne.py 2 3`` -> ``5``."""

import sys

if __name__ == "__main__":
    print(sum(int(a) for a in sys.argv[1:3]))
