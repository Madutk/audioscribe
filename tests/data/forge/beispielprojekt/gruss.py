"""Gibt einen Gruß aus: ``python3 gruss.py Welt`` -> ``Hallo, Welt!``."""

import sys


def gruss(name: str) -> str:
    return f"Hallo, {name}!"


if __name__ == "__main__":
    print(gruss(sys.argv[1] if len(sys.argv) > 1 else "Welt"))
