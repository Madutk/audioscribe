"""Ist-Stand von Prompt und Antwortschema des Souffleurs ohne Forge-Modus (REQ-18, Kriterium 14).

Die Vergleichsdateien unter ``tests/data/souffleur/prompt-stand/`` stammen aus dem Stand
``316c26e`` - vor jeder Änderung für den Forge-Modus. Der Test vergleicht zeichengleich: Ohne
Forge-Modus dürfen System-Prompt, Nutzer-Prompt und Schema sich nicht ändern.
"""

import json
from pathlib import Path

import pytest

from audioscribe.souffleur import prompt as prompt_modul
from audioscribe.ui import state

STAND = Path(__file__).parent / "data" / "souffleur" / "prompt-stand"

KOMBINATIONEN = {
    "ohne": (False, False),
    "leitfaden": (True, False),
    "bilder": (False, True),
    "beides": (True, True),
}

# Feste, erfundene Eingaben.
FENSTER = [
    {"id": 7, "start": 61.0, "end": 66.5, "speaker": "Sprecher 1", "text": "Wer gibt die großen Rechnungen frei?"},
    {"id": 8, "start": 67.0, "end": 72.0, "speaker": None, "text": "Das macht ab 10.000 Euro die Teamleitung."},
]
KONTEXT = [{"id": 6, "start": 40.0, "end": 45.0, "speaker": "Ich", "text": "Kommen wir zu den Freigaben."}]
FUNDSTELLEN = [
    {
        "id": "F1",
        "datei": "wiki/freigaben.md",
        "ueberschrift": "Grenzen",
        "zeile": 3,
        "auszug": "Rechnungen ab 5.000 Euro gibt die Bereichsleitung frei.",
    },
    {"id": "F2", "datei": "wiki/index.md", "ueberschrift": "", "zeile": 1, "auszug": "# Einkauf"},
]
GLOSSAR = [("Fak Tura", "Faktura")]
LEITFADEN = "- [L1] (offen) Wer gibt Rechnungen frei?\n- [L2] (angesprochen) Aufbewahrung der Belege"
BILDER = [
    {"id": "B1", "t": 75.0, "kind": "zwischenablage", "text": "Freigabe: Bereichsleitung Einkauf"},
    {"id": "B2", "t": 12.0, "kind": "auto", "text": "Tagesordnung"},
]


def erzeuge(mit_leitfaden: bool, mit_bildern: bool) -> dict[str, str]:
    """System-Prompt, Nutzer-Prompt und Schema für eine Kombination, als Text."""
    schema = prompt_modul.schema(mit_leitfaden=mit_leitfaden, mit_bildern=mit_bildern)
    return {
        "system.txt": prompt_modul.system_prompt(mit_leitfaden=mit_leitfaden, mit_bildern=mit_bildern),
        "prompt.txt": prompt_modul.baue_prompt(
            FENSTER,
            kontext=KONTEXT,
            fundstellen=FUNDSTELLEN,
            glossar=GLOSSAR,
            wiki_verknuepft=True,
            leitfaden=LEITFADEN if mit_leitfaden else "",
            bilder=BILDER if mit_bildern else None,
        ),
        "schema.json": json.dumps(schema, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    }


@pytest.mark.parametrize("sprache", ["de", "en"])
@pytest.mark.parametrize("kombination", list(KOMBINATIONEN))
def test_prompt_und_schema_ohne_forge_modus_zeichengleich(sprache, kombination):
    state.save_state({"ui_sprache": sprache})
    try:
        ist = erzeuge(*KOMBINATIONEN[kombination])
    finally:
        state.save_state({"ui_sprache": "de"})
    for name, text in ist.items():
        datei = STAND / f"{sprache}-{kombination}-{name}"
        # Unabhängig von den Zeilenenden des Checkouts (etwa CRLF unter Windows).
        soll = datei.read_bytes().decode("utf-8").replace("\r\n", "\n")
        assert soll == text.replace("\r\n", "\n"), datei.name


def test_schema_ohne_schalter_ist_dasselbe_objekt():
    assert prompt_modul.schema() is prompt_modul.SCHEMA
