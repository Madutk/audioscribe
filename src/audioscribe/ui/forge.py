"""Forge (REQ-17): ein Code-Projekt anheften, im Gespräch von einem Agenten ändern lassen,
Startbefehle selbst starten („Play“).

* **Ein angeheftetes Projekt zur Zeit.** Auf der Platte (``<config_dir>/forge/forge.json``,
  atomar) steht nur, was „Zurücknehmen“ und ein Neustart brauchen: Ordner, Zusammenfassung,
  Startbefehle, Zustand, Branch, Kennung der Claude-Sitzung und je Nachricht Kennung, Zustand,
  Commit, Stand davor, Zeit. **Forge selbst schreibt** den Wortlaut von Nachrichten und
  Antworten, den Verlauf der Werkzeugaufrufe und die Ausgabe von Startbefehlen **nie auf die
  Platte** - bei Forge leben sie im Speicher des Servers. Das gilt nur für Forge: Claude Code
  legt seine Sitzung selbst ab, außerhalb von Forge. **Ausnahme: Betreffzeilen im Aufgehobenen
  (REQ-18, Kriterium 9)** - der Betreff eines Forge-Commits enthält den Anfang der Nachricht.
* **Das Aufgehobene** (REQ-18, Kriterien 7 bis 9; REQ-21, Kriterien 8 bis 10) liegt **im Projekt**:
  ``<Projekt>/.forge/bestand.json`` - Projektordner, Zusammenfassung, Startbefehle, Bestandsbild,
  der Commit, für den es gilt, und die Zeilen „Seit dem Einlesen geändert“. ``.forge/`` steht in
  der lokalen Ausschlussliste des Repos (``info/exclude``), die Forge beim Anheften und Anlegen
  einmal ergänzt; so bleibt ``git status`` leer, kein Commit enthält den Ordner, und ``clean``
  lässt ihn stehen. Es übersteht „Lösen“; ``forge/`` im Konfigurationsordner wird dabei ganz
  entfernt. Altbestand unter ``<config_dir>/forge-bestand/<Kennung>/`` wird beim Anheften ins
  Projekt übernommen und dort gelöscht.
* **POC-Regeln** (REQ-21): ein fester Text, der mit jedem Lauf mitgeht, der bauen darf. Ein
  geänderter Text liegt in ``<config_dir>/forge-poc-regeln.md`` und gilt für alle Projekte.
* **Neues POC** (REQ-21): Der Server legt Ordner, Git-Repo, ``CLAUDE.md`` und ``.forge/`` selbst
  an - ohne Agent - und heftet das Projekt sofort ``bestaetigt`` an.
* **Klärung** (REQ-21): Aus der **Antwort** des Agenten - nie aus Dateien - liest Forge die Blöcke
  ``forge-fragen``, ``forge-ablehnung`` und ``forge-start``. Fragen, Grund und Vorschlag leben
  wie der Verlauf nur im Speicher.
* **Zurückgesetzt wird nur, was Forge gehört:** ``reset --hard`` und ``clean`` laufen nur, wenn
  ``HEAD`` auf dem Forge-Branch und genau auf dem Stand vor der Nachricht steht. Sonst fasst
  Forge das Projekt nicht an und sagt das im Grund.
* **Git führt der Server aus, nie der Agent**, und immer ohne Hooks (ADR-014: kein Code läuft,
  den der Agent geschrieben hat). Nie ``push``, ``fetch``, ``pull`` oder ``remote``.
* **Der Agent läuft je Lauf als eigener Kindprozess** (``audioscribe forge-agent``); den Auftrag
  bekommt er als JSON-Zeile auf stdin. Folgenachrichten setzen dieselbe Claude-Sitzung fort.
* **„Play“** startet eine Befehlszeile des Moderators über die Shell im Projektordner; die
  Ausgabe bleibt im Speicher (letzte 2.000 Zeilen) und geht an keinen KI-Dienst. Solange ein
  Startbefehl läuft, steht in ``<config_dir>/forge/play.json`` (atomar) seine Prozessnummer, die
  Startzeit des Prozesses und die Befehlszeile; der nächste Start des Servers beendet damit einen
  übrig gebliebenen Startbefehl - nur bei gleicher Nummer **und** gleicher Startzeit (REQ-21,
  Kriterium 12e). Hat ein Startbefehl eine Adresse und nimmt ihr Port schon Verbindungen an,
  startet er nicht (Kriterium 12f).
* **Die Aufnahme hat Vorrang:** kein gemeinsamer Zustand und keine gemeinsame Sperre mit dem
  ``LiveRunner``. Agentenläufe und alles, was nach dem Start einer Aktion geschieht (Commit,
  Zurücksetzen, Zurücknehmen), laufen in eigenen Threads; jeder Git-Aufruf hat eine Zeitgrenze.

Reine Standardbibliothek plus ``ui.jobs``/``ui.runner`` - das Agentenpaket wird nur im Kind
geladen (Variante cloud-compliant).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import uuid
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field, fields
from datetime import datetime
from pathlib import Path

from audioscribe.i18n import tr
from audioscribe.ui.jobs import child_env, cli_prefix
from audioscribe.verbrauch import QUELLE_FORGE, Verbrauch, Zaehler

# Zustände wörtlich aus contracts/state-machines.md, Abschnitt „Forge (REQ-17)“.
EINLESEN = "einlesen"
UNBESTAETIGT = "unbestaetigt"
BESTAETIGT = "bestaetigt"
ANHEFTEN: tuple[str, ...] = (EINLESEN, UNBESTAETIGT, BESTAETIGT)

LAEUFT = "laeuft"
ERLEDIGT = "erledigt"
OHNE_AENDERUNG = "ohne_aenderung"
GESCHEITERT = "gescheitert"
ABGEBROCHEN = "abgebrochen"
ZURUECKGENOMMEN = "zurueckgenommen"
# Zwei Endzustände aus „Forge für POCs (REQ-21)“: Der Agent fragt bzw. lehnt ab, statt zu bauen.
RUECKFRAGE = "rueckfrage"
ABGELEHNT = "abgelehnt"
NACHRICHT: tuple[str, ...] = (
    LAEUFT,
    ERLEDIGT,
    OHNE_AENDERUNG,
    GESCHEITERT,
    ABGEBROCHEN,
    ZURUECKGENOMMEN,
    RUECKFRAGE,
    ABGELEHNT,
)

# Was der Server gerade für Forge tut (höchstens eines zur Zeit).
ARBEIT_EINLESEN = "einlesen"
ARBEIT_NACHRICHT = "nachricht"
ARBEIT_ZURUECK = "zuruecknehmen"
ARBEIT_AUFRAEUMEN = "aufraeumen"
ARBEIT_ANLEGEN = "anlegen"  # „Neues POC“ (REQ-21)

DATEI = "forge.json"
PLAY_DATEI = "play.json"  # der laufende Startbefehl: Prozessnummer, Startzeit, Befehlszeile (REQ-21, Kriterium 12e)
PORT_GRENZE_S = 0.5  # Zeitgrenze des einen Verbindungsversuchs vor „Play“ und „Starten“ (Kriterium 12f)
PLAY_ENDE_GRENZE_S = 10.0  # so lange wartet das Aufräumen beim Start auf das Ende, wie „Stop“ (``runner._terminate``)
# Das Aufgehobene (REQ-18) liegt seit REQ-21 im Projekt: ``<Projekt>/.forge/bestand.json``.
FORGE_ORDNER = ".forge"
AUSSCHLUSS_ZEILE = ".forge/"  # die eine Zeile in ``info/exclude`` des Repos
BESTAND_DATEI = "bestand.json"
# Altbestand bis ``6ee59e5``: ``<config_dir>/forge-bestand/<Kennung>/bestand.json`` - wird beim
# Anheften ins Projekt übernommen und danach hier gelöscht (REQ-21, Kriterium 10).
BESTAND_ORDNER = "forge-bestand"
# POC-Regeln (REQ-21, Kriterium 1): der geänderte Text, eine Datei im Konfigurationsordner.
POC_REGELN_DATEI = "forge-poc-regeln.md"
POC_REGELN_MAX = 4000  # Zeichen (G8)
POC_BETREFF = "forge: new POC"
SCHEMA_DATEI = "CLAUDE.md"  # = agent.forge.SCHEMA_DATEI (hier ohne Agent-Import)
FRAGEN_MAX = 3  # Fragen je Fragerunde (G8)
FRAGE_MAX = 200  # Zeichen je Frage
GRUND_MAX = 300  # Zeichen des Grunds einer Ablehnung
POC_DATEIEN_MAX = 10_000  # so weit zählt die Rückfrage „POC einrichten?“ (Kriterium 6a)
OHNE_INHALT: frozenset[str] = frozenset({".DS_Store"})  # zählt nicht als Inhalt eines Ordners (G9)
QUELLE_AGENT = "agent"  # Kennzeichen eines Startbefehls: vom Agenten genannt, vom Moderator übernommen
ANTWORT_ZEILEN = 2000  # so viele Zeilen der Antwort hält ein Lauf für die Auswertung der Blöcke
BESTAND_FELDER: tuple[str, ...] = ("kann", "aufbau", "anforderungen")
BESTANDSBILD_MAX = 4000  # Zeichen, die drei Texte zusammen (Kriterium 6)
GEAENDERT_MAX = 20  # Zeilen „Seit dem Einlesen geändert“ (Kriterium 9)
GEAENDERT_DATEIEN = 10  # Dateinamen je Zeile; darüber nur die Zahl
MAX_BILDER = 5  # REQ-17, Kriterium 20
PLAY_ZEILEN = 2000
VORSCHLAG_MAX = 500  # Zeichen der Befehlszeile eines Vorschlags des Agenten (REQ-21, Kriterium 12b-1)
# Zeichen, die man nicht sieht oder die die Anzeige verändern: Steuerzeichen (Cc - auch Tab, NUL, ESC),
# Zeilen- und Absatztrenner (Zl, Zp), Formatzeichen (Cf - ohne Breite, Umkehr der Schreibrichtung).
UNSICHTBAR: frozenset[str] = frozenset({"Cc", "Zl", "Zp", "Cf"})
KARTE_ZEILEN = 5  # so viele Ausgabezeilen eines Startbefehls zeigt die Souffleur-Karte (REQ-21, Kriterium 12c)
KARTE_ZEILE_MAX = 200  # Zeichen je Zeile dort
_MAX_VERLAUF = 2000  # Zeilen je Lauf im Speicher
BETREFF_MAX = 60

# Jeder Git-Aufruf: ohne Hooks und ohne Dateisystem-Wächter (der wäre ein Programm, das Git startet).
GIT_OHNE_HOOKS: tuple[str, ...] = ("-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false")
LOKALE_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost"})
GIT_VERBOTEN: frozenset[str] = frozenset({"push", "fetch", "pull", "remote"})
GIT_GRENZE_S = 60.0
# Zeitgrenze eines Agentenlaufs: danach wird er beendet und die Nachricht ist gescheitert.
EINLESEN_GRENZE_S = 15 * 60.0
NACHRICHT_GRENZE_S = 45 * 60.0

ART_EINLESEN = "einlesen"  # = agent.forge.ART_EINLESEN (hier ohne Agent-Import)
ART_NACHRICHT = "nachricht"
_SITZUNG_PREFIX = "[Forge-Sitzung] "
_EINLESEN_PREFIX = "[Forge-Einlesen] "
_STATUS_PREFIX = "[Agent-Status] "
_FEHLER_PREFIX = "[Fehler] "
_ARTEN = (
    ("[Agent] ", "agent"),
    ("[Werkzeug] ", "werkzeug"),
    ("[Verweigert] ", "verweigert"),
    ("[Werkzeug-Fehler] ", "fehler"),
    (_FEHLER_PREFIX, "fehler"),
)
_ATTRAPPE_ENV = "AUDIOSCRIBE_FORGE_AGENT"

_ADRESSE_RE = re.compile(r"^http://127\.0\.0\.1:\d{1,5}(/\S*)?$")
_ADRESSE_PORT_RE = re.compile(r"^http://127\.0\.0\.1:(\d{1,5})(?:/|$)")
_POC_NAME_RE = re.compile(r"[A-Za-z0-9_-]{1,60}")  # G6
_PLAY_OHNE = frozenset({"UV_PROJECT_ENVIRONMENT", "VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH"})
_GIT_OHNE = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")


class ForgeFehler(Exception):  # noqa: N818 - deutsche Benennung: Fehler statt Error
    """Eine Aktion wird mit Grund abgelehnt; geändert wurde nichts."""


class PocEinrichten(ForgeFehler):
    """Der Ordner ist kein Git-Repo und liegt in keinem: Forge fragt einmal nach, ob es hier ein POC
    einrichten soll (REQ-21, Kriterium 6a). Geschrieben wurde nichts. ``auskunft``: ``pfad``,
    ``leer``, ``dateien`` (gezählt bis 10.000) und ``mehr`` (es sind mehr als 10.000)."""

    def __init__(self, text: str, auskunft: dict) -> None:
        super().__init__(text)
        self.auskunft = auskunft


class StartGeaendert(ForgeFehler):
    """„Starten“ aus der Souffleur-Karte mit einer Befehlszeile, die nicht (mehr) die angebotene
    ist: Gestartet wird nur, was gezeigt wurde (REQ-21, Kriterium 12b)."""


class GitFehler(Exception):  # noqa: N818 - deutsche Benennung: Fehler statt Error
    def __init__(self, argv: Sequence[str], ausgabe: str) -> None:
        super().__init__(ausgabe.strip() or " ".join(argv))
        self.argv = list(argv)


def _jetzt() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _atomar(pfad: Path, text: str | bytes) -> None:
    """Atomar schreiben über eine Zwischendatei im selben Ordner (Muster ``souffleur/auswertung._atomar``).
    Bytes gehen unverändert auf die Platte (Übernahme von Altbestand)."""
    fd, tmp = tempfile.mkstemp(dir=pfad.parent, prefix=f".{pfad.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(text if isinstance(text, bytes) else text.encode("utf-8"))
        os.replace(tmp, pfad)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def build_forge_argv(art: str, *, prefix: Sequence[str] | None = None) -> list[str]:  # noqa: ARG001 - die Art steht im Auftrag (stdin); Tests ersetzen das Kind je Art
    """Der Aufruf des Kindprozesses. Der Auftrag selbst geht als JSON-Zeile über stdin."""
    return [*(prefix if prefix is not None else cli_prefix()), "forge-agent"]


def git_env(base: Mapping[str, str] | None = None) -> dict[str, str]:
    """Umgebung der Git-Aufrufe: die des Servers, ohne Rückfragen am Terminal und ohne
    Variablen, die Git auf ein anderes Repo lenken würden."""
    env = {k: v for k, v in (base if base is not None else os.environ).items() if k not in _GIT_OHNE}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"  # 'git status' schreibt den Index nicht neu
    return env


def play_env(base: Mapping[str, str] | None = None, *, prefix: str | None = None) -> dict[str, str]:
    """Umgebung eines Startbefehls: die des Servers, aber ohne die Python-Umgebung von AudioScribe.

    ``start.sh`` exportiert ``UV_PROJECT_ENVIRONMENT``; ein ``uv run`` im fremden Projekt würde
    sonst die Umgebung von AudioScribe benutzen und verändern. Aus ``PATH`` fällt der Eintrag
    der Umgebung, in der der Server läuft - nur, wenn das eine eigene Umgebung (venv) ist.
    """
    quelle = base if base is not None else os.environ
    env = {k: v for k, v in quelle.items() if k not in _PLAY_OHNE and not k.startswith("AUDIOSCRIBE_")}
    wurzel = prefix if prefix is not None else (sys.prefix if sys.prefix != sys.base_prefix else None)
    if wurzel and "PATH" in env:
        eigen = Path(wurzel).resolve()

        def fremd(teil: str) -> bool:
            try:
                return not Path(teil).resolve().is_relative_to(eigen)
            except OSError:
                return True

        env["PATH"] = os.pathsep.join(t for t in env["PATH"].split(os.pathsep) if t and fremd(t))
    env["PYTHONUNBUFFERED"] = "1"
    return env


def pruefe_bestandsbild(roh: object) -> tuple[dict, bool] | None:
    """Bestandsbild prüfen: ein Objekt mit den drei Texten ``kann``, ``aufbau``, ``anforderungen``.
    Liefert (Bestandsbild, gekürzt?) - zusammen höchstens 4.000 Zeichen, ein längeres wird am Ende
    gekürzt. ``None``, wenn es nicht die verlangte Form hat."""
    if not isinstance(roh, dict):
        return None
    bild: dict = {}
    rest, gekuerzt = BESTANDSBILD_MAX, False
    for feld in BESTAND_FELDER:
        text = roh.get(feld)
        if not isinstance(text, str):
            return None
        text = text.strip()
        if len(text) > rest:
            text, gekuerzt = text[:rest], True
        bild[feld] = text
        rest -= len(text)
    return bild, gekuerzt


def projekt_kennung(projekt: str | Path) -> str:
    """Kennung eines Projektordners für das Aufgehobene: aus dem Pfad, ohne ihn im Namen zu zeigen."""
    return hashlib.sha256(str(projekt).encode("utf-8")).hexdigest()[:16]


def geaendert_zeile(z: dict) -> str:
    """Eine Zeile „Seit dem Einlesen geändert“ als Text: Zeitpunkt, Betreff, Dateien."""
    namen = ", ".join(str(d) for d in z.get("dateien") or [])
    anzahl = int(z.get("anzahl") or 0)
    if anzahl > GEAENDERT_DATEIEN:
        namen += " " + tr("… (insgesamt {n} Dateien)", n=anzahl)
    vermerk = tr("zurückgenommen") + ": " if z.get("zurueckgenommen") else ""
    return f"- {z.get('zeit') or ''} – {vermerk}{z.get('betreff') or ''} – {namen}"


def bestandsbild_text(bild: Mapping[str, object] | None, geaendert: Sequence[dict] = ()) -> str:
    """Das Bestandsbild als Text - so geht es an den Souffleur (je Fenster) und mit einem Build an
    den Agenten. Leer, solange es keines gibt."""
    if not bild or not any(str(bild.get(f) or "").strip() for f in BESTAND_FELDER):
        return ""
    zeilen = [
        tr("Was das Werkzeug kann: {text}", text=bild.get("kann") or ""),
        tr("Aufbau: {text}", text=bild.get("aufbau") or ""),
        tr("Anforderungen im Projekt: {text}", text=bild.get("anforderungen") or ""),
    ]
    if geaendert:
        zeilen += ["", tr("Seit dem Einlesen geändert:"), *(geaendert_zeile(z) for z in geaendert)]
    return "\n".join(zeilen)


def pruefe_einlesen(daten: object) -> tuple[str, list[dict], dict, bool] | None:
    """Ergebnis des Einlesens prüfen: (Zusammenfassung, Startbefehle, Bestandsbild, gekürzt?) -
    ``None``, wenn es nicht die verlangte Form hat. Ohne Bestandsbild aus drei Texten gilt das
    Einlesen als gescheitert (REQ-18, Kriterium 6)."""
    if not isinstance(daten, dict):
        return None
    bestand = pruefe_bestandsbild(daten.get("bestandsbild"))
    if bestand is None:
        return None
    zusammenfassung = daten.get("zusammenfassung")
    befehle = daten.get("startbefehle")
    if not isinstance(zusammenfassung, str) or not zusammenfassung.strip() or not isinstance(befehle, list):
        return None
    sauber: list[dict] = []
    for b in befehle:
        if not isinstance(b, dict):
            return None
        befehl, fundstelle = b.get("befehl"), b.get("fundstelle", "")
        if not isinstance(befehl, str) or not befehl.strip() or "\n" in befehl.strip():
            return None
        if not isinstance(fundstelle, str):
            return None
        sauber.append({"befehl": befehl.strip(), "fundstelle": fundstelle.strip(), "adresse": ""})
    return zusammenfassung.strip(), sauber, bestand[0], bestand[1]


def pruefe_startbefehle(befehle: object) -> list[dict]:
    """Vom Moderator bearbeitete Startbefehle; ``ForgeFehler`` mit Grund, wenn einer nicht passt."""
    if not isinstance(befehle, list):
        raise ForgeFehler(tr("Die Startbefehle sind keine Liste."))
    sauber: list[dict] = []
    for b in befehle:
        befehl = str((b or {}).get("befehl") or "").strip() if isinstance(b, dict) else ""
        if not befehl or "\n" in befehl:
            raise ForgeFehler(tr("Ein Startbefehl ist leer oder mehrzeilig."))
        if "\x00" in befehl:
            raise ForgeFehler(tr("Ein Startbefehl enthält ein NUL-Zeichen – das lässt sich nicht starten."))
        adresse = str(b.get("adresse") or "").strip()
        if adresse and not _ADRESSE_RE.match(adresse):
            raise ForgeFehler(
                tr("Adresse „{adresse}“ passt nicht – erwartet wird http://127.0.0.1:<Port>.", adresse=adresse)
            )
        eintrag = {"befehl": befehl, "fundstelle": str(b.get("fundstelle") or "").strip(), "adresse": adresse}
        if b.get("quelle") == QUELLE_AGENT:
            eintrag["quelle"] = QUELLE_AGENT  # „vom Agenten genannt“ bleibt am Befehl (REQ-21, Kriterium 12)
        sauber.append(eintrag)
    return sauber


# --- POC-Regeln und die Blöcke in der Antwort des Agenten (REQ-21) --------------------------------


def dateisystem_wurzel(pfad: Path) -> Path:
    """Die Wurzel des Dateisystems zu einem Pfad (``/`` bzw. das Laufwerk)."""
    return Path(pfad.anchor)


def _derselbe_ordner(a: Path, b: Path) -> bool:
    """Über das Dateisystem verglichen, nicht über den Text des Pfads (G10): Auf einem Dateisystem,
    das Groß- und Kleinschreibung nicht unterscheidet, ist ``…/HEIM`` derselbe Ordner wie ``…/heim``."""
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def poc_auskunft(pfad: Path) -> dict:
    """Was die Rückfrage „POC einrichten?“ nennt: Pfad, ob der Ordner leer ist (``.DS_Store`` zählt
    nicht als Inhalt) und die Zahl der Dateien, die im Ordner liegen (ohne ``.DS_Store``; G10) -
    gezählt bis 10.000, ohne Symlinks zu folgen (eine Verknüpfung zählt als eine Datei). Liest nur."""
    try:
        leer = not any(e.name not in OHNE_INHALT for e in os.scandir(pfad))
    except OSError:
        leer = False
    dateien, mehr = 0, False
    if not leer:
        for _ordner, unterordner, namen in os.walk(pfad, followlinks=False):
            dateien += sum(1 for n in namen if n not in OHNE_INHALT)  # ``.DS_Store`` zählt nicht mit (G10)
            dateien += sum(1 for u in unterordner if os.path.islink(os.path.join(_ordner, u)))
            if dateien > POC_DATEIEN_MAX:
                dateien, mehr = POC_DATEIEN_MAX, True
                break
    return {"pfad": str(pfad), "leer": leer, "dateien": dateien, "mehr": mehr}


def poc_regeln_standard() -> str:
    """Der Standardtext der POC-Regeln (REQ-21, G1) in der Sprache der Oberfläche."""
    return tr(
        "Dieses Projekt ist ein POC. Es dient dazu, eine Machbarkeit schnell einzuordnen oder Zahlen für "
        "einen Bericht herauszuholen. Es wird nicht weiterverwendet; es zählen die Erkenntnisse.\n\n"
        "- Nimm den kürzesten Weg zu einem lauffähigen Ergebnis. Kein Gerüst auf Vorrat.\n"
        "- Schreibe keine Unit-Tests und keine Oberflächentests, außer der Moderator verlangt in seiner "
        "Nachricht ausdrücklich einen.\n"
        "- Fachlichkeit und Technik müssen stimmen: Zahlen und Auswertungen sind richtig gerechnet. Lieber "
        "weniger Umfang als ein falsches Ergebnis.\n"
        "- Fehlt eine Angabe, triff eine vernünftige Annahme, baue und nenne jede Annahme in deiner Antwort "
        "in einer eigenen Zeile, die mit „Annahme:“ beginnt.\n"
        "- Nenne am Ende, wie das Gebaute gestartet wird."
    )


def einzeilig(text: object) -> str:
    """Jede Folge von Leerraum - auch ein Zeilenumbruch - wird ein Leerzeichen."""
    return " ".join(str(text).split())


def _gekuerzt(text: str, grenze: int) -> str:
    return text if len(text) <= grenze else text[: grenze - 1] + "…"


def _letzter_block(name: str, antwort: str) -> object:
    """Der letzte Block ``name`` einer Antwort als JSON-Wert; ``None``, wenn es keinen lesbaren gibt."""
    funde = re.findall(r"```" + re.escape(name) + r"[ \t]*\r?\n(.*?)```", antwort or "", re.S)
    if not funde:
        return None
    try:
        return json.loads(funde[-1])
    except ValueError:
        return None


def ohne_bloecke(antwort: str, namen: Sequence[str]) -> str:
    """Die Antwort für die **Anzeige**: ohne den jeweils letzten Block der genannten Namen - das sind
    die ausgewerteten; ihr Inhalt steht als Vorschlag, Fragenliste oder Grund daneben. Ein nicht
    ausgewerteter Block bleibt Text. Gespeichert und weitergegeben wird die Antwort unverändert."""
    text = antwort or ""
    for name in namen:
        funde = list(re.finditer(r"```" + re.escape(name) + r"[ \t]*\r?\n.*?```[ \t]*\n?", text, re.S))
        if funde:
            text = text[: funde[-1].start()] + text[funde[-1].end() :]
    return text.strip()


def fragen_block(antwort: str) -> list[str]:
    """Die Fragen aus dem letzten Block ``forge-fragen``: höchstens die ersten drei, je einzeilig
    und höchstens 200 Zeichen. Leer, wenn es keinen lesbaren Block mit einer Frage gibt."""
    roh = _letzter_block("forge-fragen", antwort)
    if not isinstance(roh, list):
        return []
    fragen = [einzeilig(f) for f in roh if isinstance(f, str)]
    return [_gekuerzt(f, FRAGE_MAX) for f in fragen if f][:FRAGEN_MAX]


def ablehnung_block(antwort: str) -> str | None:
    """Der Grund aus dem letzten Block ``forge-ablehnung``: einzeilig, höchstens 300 Zeichen.
    ``None``, wenn es keinen lesbaren Block mit einem Grund gibt."""
    roh = _letzter_block("forge-ablehnung", antwort)
    grund = roh.get("grund") if isinstance(roh, dict) else None
    if not isinstance(grund, str) or not einzeilig(grund):
        return None
    return _gekuerzt(einzeilig(grund), GRUND_MAX)


def start_block(antwort: str) -> dict | None:
    """Der Startbefehl aus dem letzten Block ``forge-start``, geprüft wie jeder Startbefehl
    (``pruefe_startbefehle``): ``{"befehl", "adresse"}``. ``None`` - ohne Fehler -, wenn es keinen
    lesbaren Block gibt oder der Befehl leer, mehrzeilig oder die Adresse ungültig ist.

    **Nur eine lesbare Zeile wird angeboten** (Kriterium 12b-1): Der Vorschlag wird ebenso verworfen,
    wenn die Befehlszeile länger als 500 Zeichen ist oder ein Zeichen enthält, das man nicht sieht
    oder das die Anzeige verändert (``UNSICHTBAR``), und wenn der Port der Adresse nicht zwischen 1
    und 65535 liegt. Für von Hand eingetragene Startbefehle gilt das nicht."""
    roh = _letzter_block("forge-start", antwort)
    if not isinstance(roh, dict):
        return None
    befehl, adresse = roh.get("befehl"), roh.get("adresse", "")
    if not isinstance(befehl, str) or not isinstance(adresse, str | None):
        return None
    befehl = befehl.strip(" ")
    if len(befehl) > VORSCHLAG_MAX or any(unicodedata.category(z) in UNSICHTBAR for z in befehl):
        return None
    try:
        (sauber,) = pruefe_startbefehle([{"befehl": befehl, "adresse": adresse or ""}])
    except ForgeFehler:
        return None
    if sauber["adresse"]:
        port = re.match(r"^http://127\.0\.0\.1:(\d{1,5})", sauber["adresse"])
        if port is None or not 1 <= int(port.group(1)) <= 65535:
            return None
    return {"befehl": sauber["befehl"], "adresse": sauber["adresse"]}


def werte_klaerung(antwort: str, *, fragen_erlaubt: bool, ablehnen_erlaubt: bool) -> tuple[str, list[str], str | None]:
    """Endzustand einer Nachricht, deren Lauf **keine Datei geändert** hat: (Zustand, Fragen, Grund).

    Enthält die Antwort beide Blöcke, gilt die Ablehnung. Ein Block, der in diesem Lauf nicht
    erlaubt war, wird nicht ausgewertet: Die Nachricht endet dann ``ohne_aenderung``."""
    grund = ablehnung_block(antwort)
    if grund is not None:
        return (ABGELEHNT, [], grund) if ablehnen_erlaubt else (OHNE_AENDERUNG, [], None)
    fragen = fragen_block(antwort)
    if fragen and fragen_erlaubt:
        return RUECKFRAGE, fragen, None
    return OHNE_AENDERUNG, [], None


# Lokale Git-Konfiguration, die Programme einträgt, die Git von sich aus startet (REQ-17,
# Kriterium 4). Schlüssel klein geschrieben, wie Git sie ausgibt; der mittlere Teil ist frei.
_GIT_PROGRAMME: tuple[re.Pattern[str], ...] = tuple(
    re.compile(muster, re.I | re.S)
    for muster in (
        r"filter\..+",
        r"core\.(hookspath|sshcommand|pager|editor)",
        r"merge\..+\.driver",
        r"diff\..+\.(textconv|command)",
        r"diff\.external",
        r"include\..+",
        r"includeif\..+",
        r"alias\..+",
        r"gpg\.program",
        r"gpg\.(ssh|x509|openpgp)\.program",
        r"credential\.(.+\.)?helper",
    )
)
_SITZUNG_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


def ausfuehrende_eintraege(liste: str) -> list[str]:
    """Aus ``git config --local --list -z``: die Schlüssel, die Programme eintragen."""
    funde: list[str] = []
    for eintrag in liste.split("\0"):
        if not eintrag.strip():
            continue
        schluessel, _, wert = eintrag.partition("\n")
        schluessel = schluessel.strip()
        if schluessel.lower() in ("core.fsmonitor", "extensions.worktreeconfig"):
            # worktreeConfig: Git läse dann eine zweite Datei (config.worktree), die hier nicht geprüft ist.
            gefunden = wert.strip().lower() not in ("", "false")
        else:
            gefunden = any(m.fullmatch(schluessel) for m in _GIT_PROGRAMME)
        if gefunden and schluessel not in funde:
            funde.append(schluessel)
    return funde


def loesche_claude_sitzungen(projekt: str, kennungen: Sequence[str]) -> list[str]:
    """Die Sitzungsdateien löschen, die Claude Code zu diesen Kennungen selbst abgelegt hat
    (``~/.claude/projects/<Ordner zum Projekt>/<Kennung>.jsonl``) - über ``delete_session`` des
    Agent SDK. Das entfernt genau die Datei der Kennung (und, falls vorhanden, deren eigenen
    Unterordner mit Unteragenten-Verläufen), nie den Ordner, nie ``memory``, nie eine andere
    Sitzung. Liefert die Kennungen, die sich **nicht** löschen ließen, je mit Grund; eine schon
    fehlende Datei ist kein Fehler."""
    echte = [k for k in dict.fromkeys(kennungen) if isinstance(k, str) and _SITZUNG_RE.match(k)]
    if not echte:
        return []
    try:
        from claude_agent_sdk import delete_session
    except ModuleNotFoundError:
        return [tr("{kennung}: das Claude Agent SDK fehlt", kennung=k) for k in echte]
    fehler: list[str] = []
    for kennung in echte:
        try:
            delete_session(kennung, directory=projekt)
        except FileNotFoundError:
            continue
        except (OSError, ValueError) as exc:
            fehler.append(f"{kennung}: {exc}")
    return fehler


def host_erlaubt(host: str | None, port: int | None) -> bool:
    """Darf eine Anfrage mit diesem ``Host``-Kopf an Forge? Nur ``127.0.0.1`` oder ``localhost``,
    mit dem Port des Servers oder ohne. Über „Play“ läuft eine Shell-Zeile - eine fremde Seite, die
    ihren Namen auf diesen Rechner zeigen lässt, darf die Routen nicht erreichen."""
    teile = (host or "").strip().lower().rsplit(":", 1)
    if teile[0] not in LOKALE_HOSTS:
        return False
    if len(teile) == 1:
        return True
    return teile[1].isdigit() and port is not None and int(teile[1]) == port


def betreff(text: str) -> str:
    """Betreff des Commits: ``forge: `` + erste Zeile der Nachricht, auf 60 Zeichen gekürzt."""
    erste = next((z.strip() for z in text.splitlines() if z.strip()), "")
    return "forge: " + erste[:BETREFF_MAX]


@dataclass
class Stand:
    """Was auf der Platte steht."""

    projekt: str
    wiki: str | None = None
    zusammenfassung: str = ""
    startbefehle: list[dict] = field(default_factory=list)
    zustand: str = EINLESEN
    branch: str | None = None
    sitzung: str | None = None  # Kennung der Claude-Sitzung des laufenden Gesprächs
    # Alle Kennungen, die Claude Code für dieses Anheften vergeben hat - damit Forge genau deren
    # Sitzungsdateien löschen kann („Neues Gespräch“: die des Gesprächs; „Lösen“: alle).
    sitzungen_einlesen: list[str] = field(default_factory=list)
    sitzungen_gespraech: list[str] = field(default_factory=list)
    sitzungen_alt: list[str] = field(default_factory=list)  # frühere Gespräche, Löschen gescheitert
    nachrichten: list[dict] = field(default_factory=list)  # id, zustand, commit, vorher, zeit, zurueck
    pid: int | None = None  # laufender Agent - damit der nächste Start ein übrig gebliebenes Kind findet
    # Die Änderungen der vorigen Antwort wurden verworfen; die nächste Nachricht derselben
    # Claude-Sitzung sagt es dem Agenten.
    verworfen: bool = False
    # REQ-18: was das Einlesen über das Projekt festhält (kann, aufbau, anforderungen). Eine ältere
    # Datei ohne diese Felder bleibt lesbar; die Zeilen „Seit dem Einlesen geändert“ stehen nur
    # im Aufgehobenen (sie tragen Betreffzeilen).
    bestandsbild: dict = field(default_factory=dict)
    bestandsbild_gekuerzt: bool = False

    @classmethod
    def aus_dict(cls, daten: object) -> Stand | None:
        if not isinstance(daten, dict) or not isinstance(daten.get("projekt"), str):
            return None
        bekannt = {f.name for f in fields(cls)}
        try:
            stand = cls(**{k: v for k, v in daten.items() if k in bekannt})
        except TypeError:
            return None
        if stand.zustand not in ANHEFTEN or not isinstance(stand.nachrichten, list):
            return None
        stand.nachrichten = [
            n
            for n in stand.nachrichten
            if isinstance(n, dict) and isinstance(n.get("id"), str) and n.get("zustand") in NACHRICHT
        ]
        stand.startbefehle = [b for b in stand.startbefehle if isinstance(b, dict) and b.get("befehl")]
        geprueft = pruefe_bestandsbild(stand.bestandsbild)
        stand.bestandsbild = geprueft[0] if geprueft is not None else {}
        stand.bestandsbild_gekuerzt = bool(stand.bestandsbild_gekuerzt) and geprueft is not None
        return stand


class Forge:
    """Zustand von Forge, Git-Schritte, Agentenläufe, Standbilder und „Play“."""

    def __init__(
        self,
        basis: Path,
        *,
        zaehler: Zaehler | None = None,
        argv_builder: Callable[[str], list[str]] = build_forge_argv,
        live_sitzung: Callable[[], Path | None] | None = None,
        starten: bool = True,
        on_bestand: Callable[[str], None] | None = None,
    ) -> None:
        """``live_sitzung`` nennt den Ordner der **laufenden** Live-Sitzung, sonst ``None``.
        ``starten=False``: nur den Stand laden, nichts aufräumen (Variante cloud-compliant).
        ``on_bestand`` bekommt das Bestandsbild als Text, sooft es sich ändert (leer ohne
        angeheftetes Projekt) - aufgerufen unter der Sperre von Forge, darf Forge also nicht rufen."""
        self.basis = Path(basis)
        self.bestand_basis = self.basis.parent / BESTAND_ORDNER
        self._on_bestand = on_bestand or (lambda text: None)  # noqa: ARG005 - Leer-Rueckruf, Argument absichtlich ungenutzt
        # Zum Bestandsbild, nur im Speicher und im Aufgehobenen (nie in forge.json):
        self._geaendert: list[dict] = []  # Zeilen „Seit dem Einlesen geändert“
        self._bestand_commit: str | None = None  # der Commit, für den das Bestandsbild gilt
        self._aus_aufgehobenem = False  # dieses Anheften kam ohne Agentenlauf zustande
        self._loesen_verlangt = False  # „Lösen“ während des Einlesens
        self._ablage_fuer: str | None = None  # für diesen Projektordner steht ``.forge/`` in der Ausschlussliste
        self._zaehler = zaehler
        self._argv = argv_builder
        self._live_sitzung = live_sitzung or (lambda: None)
        self._lock = threading.Lock()
        self._stand: Stand | None = None
        self._arbeit: str | None = None
        self._arbeit_seit: float | None = None  # Wanduhr: seit wann die laufende Arbeit läuft
        self._proc: subprocess.Popen[str] | None = None  # laufender Agent
        self._stop = False  # „Stop“ wurde verlangt
        self._ende = False  # der Server fährt herunter
        self._threads: list[threading.Thread] = []
        self._meldung: str | None = None  # letzter Grund ohne angeheftetes Projekt (Einlesen gescheitert)
        # Nur im Speicher (nie auf der Platte):
        self._einlesen: dict = {"zeilen": [], "verbrauch": None}
        self._info: dict[str, dict] = {}  # Nachricht -> Text, Verlauf, Antwort, Dateien, Bilder, Verbrauch
        self._bild_basis: dict[str, set[str]] = {}  # Sitzungsordner -> Standbilder, die nicht mehr neu sind
        self._bilder_gespraech: list[str] = []  # Pfade, die in diesem Gespräch mitgegangen sind
        self._gespraech_offen = False  # in diesem Gespräch wurde schon gesendet
        self.git_aufrufe: deque[list[str]] = deque(maxlen=1000)  # Mitschnitt für Tests
        # Play
        self._play_proc: subprocess.Popen[str] | None = None
        self._play: dict = {"befehl": "", "adresse": "", "exit_code": None, "gestartet": None, "seit": None}
        self._play_log: deque[str] = deque(maxlen=PLAY_ZEILEN)
        self._play_dropped = 0
        self._play_datei: dict | None = None  # Inhalt von ``play.json``, solange sie steht
        if starten:
            self._raeume_play_auf()
        self._laden(starten)

    # --- Persistenz -------------------------------------------------------------------------

    @property
    def datei(self) -> Path:
        return self.basis / DATEI

    @property
    def play_datei(self) -> Path:
        return self.basis / PLAY_DATEI

    def _raeume_play_auf(self) -> None:
        """Beim Start des Servers (REQ-21, Kriterium 12e): Nennt ``play.json`` einen Prozess, der mit
        derselben Nummer **und** derselben Startzeit noch lebt, wird seine Prozessgruppe beendet wie
        bei „Stop“. In jedem Fall verschwindet die Datei - auch eine unlesbare; dann wird nichts
        beendet."""
        pfad = self.play_datei
        try:
            daten = json.loads(pfad.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return
        except Exception:  # noqa: BLE001 - jeder Fehler beim Lesen (auch RecursionError bei tief verschachteltem Inhalt): nur löschen, der Serverstart bricht nie ab
            daten = None
        if isinstance(daten, dict):
            pid, startzeit = daten.get("pid"), daten.get("startzeit")
            if type(pid) is int and isinstance(startzeit, str) and startzeit:
                _beende_startbefehl(pid, startzeit)
        with contextlib.suppress(OSError):
            pfad.unlink()
        with contextlib.suppress(OSError):
            self.basis.rmdir()  # nur, wenn dort sonst nichts liegt (kein Anheften)

    def _schreibe_play_datei(self) -> None:
        """Aufrufer hält den Lock. Scheitert das Schreiben, läuft der Startbefehl trotzdem."""
        if self._play_datei is None:
            return
        with contextlib.suppress(OSError):
            self.basis.mkdir(parents=True, exist_ok=True)
            _atomar(self.play_datei, json.dumps(self._play_datei, ensure_ascii=False, indent=2) + "\n")

    def _loesche_play_datei(self, pid: int) -> None:
        """Aufrufer hält den Lock. Der Startbefehl mit dieser Prozessnummer ist zu Ende."""
        if self._play_datei is None or self._play_datei.get("pid") != pid:
            return
        self._play_datei = None
        with contextlib.suppress(OSError):
            self.play_datei.unlink()
        if self._stand is None:
            # Nach „Lösen“ bei laufendem Startbefehl stand der Ordner nur noch für diese Datei.
            with contextlib.suppress(OSError):
                self.basis.rmdir()

    def _speichern(self) -> None:
        """Aufrufer hält den Lock (oder ist der Konstruktor)."""
        if self._stand is None:
            return
        self.basis.mkdir(parents=True, exist_ok=True)
        _atomar(self.datei, json.dumps(asdict(self._stand), ensure_ascii=False, indent=2) + "\n")

    def _vergiss(self) -> str | None:
        """Anheften samt Gespräch entfernen, dazu die Sitzungsdateien von Claude Code zu allen
        Kennungen dieses Anheftens. Liefert eine Meldung, wenn sich davon etwas nicht löschen
        ließ. Aufrufer hält den Lock."""
        meldung = None
        if self._stand is not None:
            s = self._stand
            kennungen = [*s.sitzungen_einlesen, *s.sitzungen_gespraech, *s.sitzungen_alt, s.sitzung or ""]
            meldung = _loesch_meldung(loesche_claude_sitzungen(s.projekt, kennungen))
        self._vergiss_speicher()
        return meldung

    def _vergiss_speicher(self) -> None:
        self._stand = None
        self._geaendert = []
        self._bestand_commit = None
        self._aus_aufgehobenem = False
        self._ablage_fuer = None
        self._melde_bestand()
        self._info.clear()
        self._einlesen = {"zeilen": [], "verbrauch": None}
        self._bild_basis.clear()
        self._bilder_gespraech.clear()
        self._gespraech_offen = False
        shutil.rmtree(self.basis, ignore_errors=True)
        # Ein Startbefehl, der noch läuft (gleich gestoppt wird), bleibt bis zu seinem Ende vermerkt.
        self._schreibe_play_datei()

    def _laden(self, starten: bool) -> None:
        try:
            daten = json.loads(self.datei.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        stand = Stand.aus_dict(daten)
        if stand is None:
            return
        self._stand = stand
        if starten and stand.zustand != EINLESEN:
            # Ein Anheften von vor REQ-21: Ausschlusszeile und Altbestand nachziehen. Geht das gerade
            # nicht (Ordner fehlt), versucht es das nächste Schreiben des Aufgehobenen noch einmal.
            try:
                self._pruefe_ablage(stand.projekt)
            except ForgeFehler as exc:
                self._meldung = str(exc)  # nichts gelesen, nichts geschrieben - der Status nennt den Grund
            else:
                with contextlib.suppress(ForgeFehler):
                    self._richte_ablage_ein(Path(stand.projekt))
        aufgehoben = self._lies_bestand(stand.projekt)
        if aufgehoben is not None:
            self._geaendert, self._bestand_commit = aufgehoben["geaendert"], aufgehoben["commit"]
        self._melde_bestand()
        if not starten:
            return
        if stand.zustand == EINLESEN:
            # Der Server endete beim Einlesen: Der Agent durfte nur lesen, nichts ist zurückzusetzen.
            _beende_pid(stand.pid)
            rest = self._vergiss()
            self._meldung = " ".join(
                t
                for t in (tr("Das Einlesen wurde unterbrochen (AudioScribe beendet) – bitte neu anheften."), rest)
                if t
            )
            return
        if any(n["zustand"] == LAEUFT for n in stand.nachrichten):
            # Kriterium 26: erst zurücksetzen, dann ist ein neuer „Run“ möglich.
            self._arbeit = ARBEIT_AUFRAEUMEN
            self._starte(self._raeume_auf, "audioscribe-forge-aufraeumen")
        elif stand.pid is not None:
            _beende_pid(stand.pid)  # etwa ein „Neu einlesen“, bei dem der Server endete
            stand.pid = None
            self._speichern()

    # --- Bestandsbild und Aufgehobenes (REQ-18) -----------------------------------------------

    def _forge_ordner(self, projekt: str | Path) -> Path:
        """``<Projekt>/.forge`` - dort liegt, was Forge über das Projekt aufhebt (REQ-21, Kriterium 8)."""
        return Path(projekt) / FORGE_ORDNER

    def _pruefe_ablage(self, projekt: str | Path) -> None:
        """Forge liest und schreibt ``.forge/bestand.json`` nur im Projekt selbst (REQ-17, Kriterium
        18): ``<Projekt>/.forge`` muss ein echtes Verzeichnis sein (kein Symlink, keine Datei) oder
        fehlen, ``bestand.json`` darin eine gewöhnliche Datei (kein Symlink) oder fehlen. Sonst
        ``ForgeFehler`` mit Grund - ein Symlink führte aus dem Projekt hinaus."""
        ordner = self._forge_ordner(projekt)
        try:
            if os.path.lexists(ordner) and (ordner.is_symlink() or not ordner.is_dir()):
                raise ForgeFehler(
                    tr(
                        "„.forge“ im Projekt ist kein gewöhnlicher Ordner (Symlink oder Datei) – dort legt "
                        "Forge nichts ab: {pfad}",
                        pfad=ordner,
                    )
                )
            datei = ordner / BESTAND_DATEI
            if os.path.lexists(datei) and (datei.is_symlink() or not datei.is_file()):
                raise ForgeFehler(
                    tr(
                        "„.forge/bestand.json“ im Projekt ist keine gewöhnliche Datei (Symlink oder Ordner) – "
                        "Forge liest und schreibt sie nicht: {pfad}",
                        pfad=datei,
                    )
                )
        except OSError as exc:
            raise ForgeFehler(tr("„.forge“ im Projekt ließ sich nicht prüfen: {fehler}", fehler=exc)) from exc

    def _alt_ordner(self, projekt: str | Path) -> Path:
        """Altbestand bis ``6ee59e5``: der Ordner der Kennung im Konfigurationsordner."""
        return self.bestand_basis / projekt_kennung(projekt)

    def ausschluss_datei(self, projekt: Path) -> Path:
        """Die lokale Ausschlussliste des Repos. Git nennt den Ort selbst: Ist ``.git`` eine Datei
        (Worktree, Submodul), liegt ``info/exclude`` nicht unter ``<Projekt>/.git/``."""
        roh = self.git(projekt, "rev-parse", "--git-path", "info/exclude").strip()
        if not roh:
            raise GitFehler(["git", "rev-parse", "--git-path", "info/exclude"], "")
        pfad = Path(roh)
        return pfad if pfad.is_absolute() else Path(projekt) / pfad

    def _trage_ausschluss_ein(self, projekt: Path, *, eigenes_poc: bool = False) -> None:
        """``.forge/`` einmal in die lokale Ausschlussliste eintragen (REQ-21, Kriterium 9): Die
        Zeile wird nur angehängt, wenn sie fehlt; sonst ändert sich an der Datei nichts. Die
        ``.gitignore`` des Projekts bleibt unberührt. ``ForgeFehler`` mit Grund, wenn es nicht geht.

        ``eigenes_poc``: ein POC, das Forge selbst einrichtet (Kriterien 5 und 6a) - dort kommt
        zusätzlich ``.DS_Store`` in die Liste (G10), gleich ob die Datei schon da ist: Sie ist nie im
        ersten Commit, und der Finder macht den Stand später nicht unsauber. Beim gewöhnlichen
        Anheften eines vorhandenen Repos wird diese Zeile nicht gesetzt."""
        zeilen = [AUSSCHLUSS_ZEILE, *(sorted(OHNE_INHALT) if eigenes_poc else ())]
        try:
            datei = self.ausschluss_datei(projekt)
            inhalt = datei.read_bytes() if datei.is_file() else b""
            vorhanden = {z.strip() for z in inhalt.splitlines()}
            fehlend = [z.encode("utf-8") for z in zeilen if z.encode("utf-8") not in vorhanden]
            if not fehlend:
                return
            datei.parent.mkdir(parents=True, exist_ok=True)
            with datei.open("ab") as fh:
                fh.write((b"" if not inhalt or inhalt.endswith(b"\n") else b"\n") + b"\n".join(fehlend) + b"\n")
        except (GitFehler, OSError) as exc:
            raise ForgeFehler(
                tr("Die Ausschlussliste des Git-Repos ließ sich nicht um „.forge/“ ergänzen: {fehler}", fehler=exc)
            ) from exc

    def _richte_ablage_ein(self, projekt: Path) -> None:
        """Vor dem ersten Lesen oder Schreiben des Aufgehobenen: die Ausschlusszeile eintragen und
        Altbestand übernehmen (REQ-21, Kriterium 10). Liegt im Projekt noch kein
        ``.forge/bestand.json``, geht der Inhalt des Altbestands unverändert dorthin; danach - und
        ebenso, wenn beides vorliegt - wird der Ordner der Kennung im Konfigurationsordner gelöscht.
        Führt ``.forge`` über einen Symlink aus dem Projekt hinaus, wird nichts angefasst (``ForgeFehler``)."""
        self._pruefe_ablage(projekt)
        self._trage_ausschluss_ein(projekt)
        alt = self._alt_ordner(str(projekt))
        if alt.is_dir():
            ziel = self._forge_ordner(projekt) / BESTAND_DATEI
            quelle = alt / BESTAND_DATEI
            if quelle.is_file() and not ziel.exists():
                try:
                    ziel.parent.mkdir(exist_ok=True)
                    _atomar(ziel, quelle.read_bytes())
                except OSError as exc:
                    # Der Altbestand bleibt liegen, bis er übernommen ist.
                    raise ForgeFehler(
                        tr("Das Aufgehobene ließ sich nicht ins Projekt übernehmen: {fehler}", fehler=exc)
                    ) from exc
            shutil.rmtree(alt, ignore_errors=True)
            with contextlib.suppress(OSError):
                self.bestand_basis.rmdir()  # nur, wenn kein anderer Altbestand mehr darin liegt
        self._ablage_fuer = str(projekt)

    def _lies_bestand(self, projekt: str | Path) -> dict | None:
        """Das Aufgehobene zu einem Projektordner (``<Projekt>/.forge/bestand.json``) - ``None``,
        wenn es keines gibt oder es nicht lesbar ist. Eine leere Zusammenfassung ist lesbar: Ein
        neues POC hat keine (REQ-21, Kriterium 6). Über einen Symlink wird nie gelesen."""
        try:
            self._pruefe_ablage(projekt)
        except ForgeFehler:
            return None
        try:
            daten = json.loads((self._forge_ordner(projekt) / BESTAND_DATEI).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(daten, dict) or daten.get("projekt") != str(projekt):
            return None
        bestand = pruefe_bestandsbild(daten.get("bestandsbild"))
        zusammenfassung = daten.get("zusammenfassung")
        if bestand is None or not isinstance(zusammenfassung, str):
            return None
        bild, gekuerzt = bestand
        zusammenfassung = zusammenfassung.strip()
        try:
            befehle = pruefe_startbefehle(daten.get("startbefehle"))  # behält die eingetragenen Adressen
        except ForgeFehler:
            return None
        commit = daten.get("commit")
        zeilen = daten.get("geaendert")
        return {
            "zusammenfassung": zusammenfassung,
            "startbefehle": befehle,
            "bestandsbild": bild,
            "gekuerzt": gekuerzt or daten.get("gekuerzt") is True,
            "commit": commit if isinstance(commit, str) and commit else None,
            "geaendert": [z for z in zeilen if isinstance(z, dict)][-GEAENDERT_MAX:]
            if isinstance(zeilen, list)
            else [],
        }

    def _schreibe_bestand(self, *, streng: bool = False) -> None:
        """Das Aufgehobene zum angehefteten Projekt schreiben (atomar), nach ``<Projekt>/.forge/``.
        Aufrufer hält den Lock. Scheitert das Schreiben, bleibt Forge arbeitsfähig - das nächste
        Anheften liest dann neu ein; mit ``streng`` wirft es stattdessen (``OSError``, ``ForgeFehler``).
        Geschrieben wird nur, wenn ``.forge/`` in der Ausschlussliste steht: Sonst wäre der Stand
        des Projekts danach nicht mehr sauber."""
        stand = self._stand
        if stand is None or stand.zustand == EINLESEN or not stand.bestandsbild:
            return
        if self._ablage_fuer != stand.projekt:
            try:
                self._richte_ablage_ein(Path(stand.projekt))
            except ForgeFehler:
                if streng:
                    raise
                return
        daten = {
            "projekt": stand.projekt,
            "zusammenfassung": stand.zusammenfassung,
            "startbefehle": [dict(b) for b in stand.startbefehle],
            "bestandsbild": dict(stand.bestandsbild),
            "gekuerzt": stand.bestandsbild_gekuerzt,
            "commit": self._bestand_commit,
            "geaendert": list(self._geaendert),
        }
        try:
            ordner = self._forge_ordner(stand.projekt)
            # Unmittelbar vor jedem Schreiben - auch der Zwischendatei: nie über einen Symlink hinaus.
            self._pruefe_ablage(stand.projekt)
            ordner.mkdir(exist_ok=True)
            self._pruefe_ablage(stand.projekt)
            _atomar(ordner / BESTAND_DATEI, json.dumps(daten, ensure_ascii=False, indent=2) + "\n")
        except ForgeFehler as exc:
            if streng:
                raise
            self._meldung = str(exc)  # der Status nennt den Grund; geschrieben wurde nichts
        except OSError:
            if streng:
                raise

    def _bestand_text(self) -> str:
        """Aufrufer hält den Lock."""
        stand = self._stand
        if stand is None or stand.zustand == EINLESEN:
            return ""
        return bestandsbild_text(stand.bestandsbild, self._geaendert)

    def _melde_bestand(self) -> None:
        """Aufrufer hält den Lock (oder ist der Konstruktor)."""
        with contextlib.suppress(Exception):
            self._on_bestand(self._bestand_text())

    def _vermerke_commit(self, betreff_: str, dateien: Sequence[str], kopf: str, *, zurueck: bool = False) -> None:
        """Nach einem Forge-Commit, ohne KI-Aufruf: eine Zeile „Seit dem Einlesen geändert“, der
        aufgehobene Commit rückt auf den neuen ``HEAD``. Aufrufer hält den Lock."""
        self._geaendert.append(
            {
                "zeit": _jetzt(),
                "betreff": betreff_,
                "dateien": list(dateien)[:GEAENDERT_DATEIEN],
                "anzahl": len(dateien),
                "zurueckgenommen": zurueck,
            }
        )
        self._geaendert = self._geaendert[-GEAENDERT_MAX:]
        self._bestand_commit = kopf
        self._schreibe_bestand()
        self._melde_bestand()

    def bestandsbild(self) -> str:
        """Das Bestandsbild des angehefteten Projekts als Text (leer ohne)."""
        with self._lock:
            return self._bestand_text()

    def projekt(self) -> str | None:
        """Der angeheftete Projektordner, sonst ``None``."""
        with self._lock:
            return self._stand.projekt if self._stand is not None else None

    def arbeitet(self) -> bool:
        with self._lock:
            return self._arbeit is not None

    def kurzstand(self) -> dict:
        """Das Wenige, das die Zeile im Souffleur von Forge braucht - ohne Standbilder und Verlauf."""
        with self._lock:
            # REQ-21, Kriterium 18: die Werkzeugschritte des laufenden Einlesens - Zahl und letzter.
            return {
                "einlesen_schritte": int(self._einlesen.get("schritte") or 0),
                "einlesen_schritt": self._einlesen.get("schritt"),
                "angeheftet": self._stand is not None,
                "zustand": self._stand.zustand if self._stand is not None else None,
                "arbeit": self._arbeit,
                "arbeit_seit": self._arbeit_seit if self._arbeit is not None else None,
                "bestandsbild": bool(self._stand is not None and self._bestand_text()),
                "meldung": self._meldung,
            }

    def nachricht(self, nachricht_id: str) -> dict | None:
        """Eine Nachricht, wie der Status sie zeigt - ``None``, wenn es sie nicht (mehr) gibt."""
        with self._lock:
            stand = self._stand
            eintrag = next((n for n in stand.nachrichten if n["id"] == nachricht_id), None) if stand else None
            return self._nachricht_status(eintrag) if eintrag is not None else None

    def nachricht_nach(self, nachricht_id: str) -> str | None:
        """Die Kennung der ersten Nachricht, die nach der genannten gesendet wurde - ``None``, wenn
        es keine gibt (oder die genannte nicht mehr)."""
        with self._lock:
            kennungen = [n["id"] for n in self._stand.nachrichten] if self._stand is not None else []
        if nachricht_id not in kennungen:
            return None
        stelle = kennungen.index(nachricht_id)
        return kennungen[stelle + 1] if stelle + 1 < len(kennungen) else None

    def marken(self) -> list[dict]:
        """Standbilder der laufenden Live-Sitzung (``name``, ``t``), älteste zuerst."""
        return [{"name": b["name"], "t": b["t"]} for b in self._marken()[1]]

    def pruefe_ordner(self, roh: str) -> Path:
        """Wie beim Anheften prüfen, ohne anzuheften: ``ForgeFehler`` mit Grund, nichts wird geschrieben."""
        return self._pruefe_ordner(roh)

    def _raeume_auf(self) -> None:
        with self._lock:
            stand = self._stand
        if stand is None:
            self._frei()
            return
        _beende_pid(stand.pid)
        projekt = Path(stand.projekt)
        for n in stand.nachrichten:
            if n["zustand"] != LAEUFT:
                continue
            hindernis = self._setze_zurueck(projekt, stand.branch, str(n.get("vorher") or ""))
            grund = _mit_ruecksetzung(tr("AudioScribe wurde beendet, während der Agent arbeitete."), hindernis)
            with self._lock:
                n["zustand"] = ABGEBROCHEN
                stand.verworfen = stand.verworfen or hindernis is None
                self._info.setdefault(n["id"], _leere_info())["grund"] = grund
        with self._lock:
            stand.pid = None
            self._speichern()
            self._arbeit = None

    # --- Helfer -----------------------------------------------------------------------------

    def _starte(self, ziel: Callable[..., None], name: str, *args: object) -> None:
        thread = threading.Thread(target=ziel, name=name, args=args, daemon=True)
        self._threads = [t for t in self._threads if t.is_alive()] + [thread]
        thread.start()

    def _belege(self, arbeit: str) -> None:
        """Aufrufer hält den Lock."""
        if self._arbeit is not None:
            raise ForgeFehler(_arbeit_text(self._arbeit))
        self._arbeit = arbeit
        self._arbeit_seit = time.time()
        # Ab hier zählt ein „Stop“ - auch wenn das Kind noch nicht gestartet ist.
        self._stop = False

    def _frei(self) -> None:
        with self._lock:
            self._arbeit = None

    def warte(self, timeout: float = 20.0) -> bool:
        """Für Tests: bis Forge nichts mehr tut (Agent, Git)."""
        ende = time.monotonic() + timeout
        while time.monotonic() < ende:
            with self._lock:
                if self._arbeit is None:
                    return True
            time.sleep(0.02)
        return False

    def git(self, projekt: Path, *args: str, check: bool = True, timeout: float = GIT_GRENZE_S) -> str:
        """Ein Git-Aufruf im Projekt: ohne Hooks, mit Zeitgrenze, nie ins Netz."""
        if not args or args[0] in GIT_VERBOTEN:
            raise ForgeFehler(tr("Forge ruft diesen Git-Befehl nie auf: {befehl}", befehl=" ".join(args)))
        argv = ["git", *GIT_OHNE_HOOKS, *args]
        self.git_aufrufe.append(argv)
        try:
            lauf = subprocess.run(  # noqa: S603 - festes Kommando, Argumente aus dem Code
                argv,
                cwd=projekt,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                stdin=subprocess.DEVNULL,
                env=git_env(),
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitFehler(argv, tr("Git antwortet nicht (Zeitgrenze {s} s).", s=int(timeout))) from exc
        except OSError as exc:
            raise GitFehler(argv, tr("Git ließ sich nicht starten: {fehler}", fehler=exc)) from exc
        if check and lauf.returncode != 0:
            raise GitFehler(argv, (lauf.stderr or lauf.stdout or "").strip())
        return lauf.stdout

    def _pruefe_sauber(self, projekt: Path) -> None:
        try:
            ausgabe = self.git(projekt, "status", "--porcelain")
        except GitFehler as exc:
            raise ForgeFehler(tr("Git-Stand nicht lesbar: {fehler}", fehler=exc)) from exc
        if ausgabe.strip():
            raise ForgeFehler(
                tr(
                    "Im Projekt gibt es ungesicherte Änderungen (git status ist nicht leer) – erst sichern oder verwerfen."
                )
            )

    def _pruefe_git_konfiguration(self, projekt: Path) -> None:
        """Ablehnen, wenn die **lokale** Git-Konfiguration des Projekts Programme einträgt, die Git
        von sich aus startet. Gelesen wird nur (``git config --local --list``); die globale
        Konfiguration des Rechners wird weder geprüft noch geändert."""
        try:
            liste = self.git(projekt, "config", "--local", "--list", "-z")
        except GitFehler as exc:
            raise ForgeFehler(tr("Git-Konfiguration nicht lesbar: {fehler}", fehler=exc)) from exc
        funde = ausfuehrende_eintraege(liste)
        if funde:
            raise ForgeFehler(
                tr(
                    "Die lokale Git-Konfiguration des Projekts trägt Programme ein, die Git von sich aus "
                    "startet: {eintraege}. Mit solchen Einträgen arbeitet Forge nicht in dem Projekt.",
                    eintraege=", ".join(funde),
                )
            )

    def _pruefe_branch(self, projekt: Path, branch: str) -> None:
        kopf = self.git(projekt, "symbolic-ref", "--short", "-q", "HEAD", check=False).strip()
        if kopf != branch:
            raise ForgeFehler(
                tr(
                    "Das Projekt steht nicht auf dem Forge-Branch {branch} (sondern auf {kopf}) – erst dorthin wechseln.",
                    branch=branch,
                    kopf=kopf or "?",
                )
            )

    def _hindernis(self, projekt: Path, branch: str | None, vorher: str) -> str | None:
        """Warum Forge das Projekt gerade nicht anfassen darf - ``None``, wenn ``HEAD`` auf dem
        Forge-Branch und genau auf dem Stand vor der Nachricht steht. Alles andere ist Arbeit des
        Menschen (anderer Branch, eigene Commits), die weder zurückgesetzt noch überschrieben wird."""
        if not vorher or not branch:
            return tr("der Stand vor der Nachricht ist nicht bekannt")
        kopf_stand = self.git(projekt, "rev-parse", "HEAD").strip()
        kopf = self.git(projekt, "symbolic-ref", "--short", "-q", "HEAD", check=False).strip()
        if kopf != branch:
            return tr(
                "das Projekt steht auf dem Branch {kopf}, nicht auf dem Forge-Branch {branch}",
                kopf=kopf or "?",
                branch=branch,
            )
        if kopf_stand != vorher:
            return tr("auf dem Forge-Branch {branch} gibt es neue Commits seit dieser Nachricht", branch=branch)
        return None

    def _fremder_stand(self, projekt: Path, branch: str | None, vorher: str) -> bool:
        """Steht ``HEAD`` nachweislich nicht mehr dort, wo Forge ihn gelassen hat?"""
        try:
            return self._hindernis(projekt, branch, vorher) is not None
        except (GitFehler, ForgeFehler):
            return False  # Git läuft nicht: nichts nachgewiesen

    def _setze_zurueck(self, projekt: Path, branch: str | None, vorher: str) -> str | None:
        """Stand vor der Nachricht herstellen: verfolgte Dateien zurück, neue nicht ignorierte
        Dateien weg - nur, wenn nichts dagegen spricht (``_hindernis``). Liefert ``None``, wenn
        zurückgesetzt wurde; sonst den Grund, warum **nicht** (dann ist nichts angefasst oder der
        Git-Schritt ist gescheitert). Wirft nie."""
        try:
            hindernis = self._hindernis(projekt, branch, vorher)
            if hindernis is not None:
                return hindernis
            self.git(projekt, "reset", "--hard", vorher)
        except (GitFehler, ForgeFehler) as exc:
            return " ".join(str(exc).split())[:300] or type(exc).__name__
        try:
            self.git(projekt, "clean", "-fd")
        except (GitFehler, ForgeFehler) as exc:
            return _Teilweise(
                tr(
                    "Das Projekt ist nur zum Teil zurückgesetzt: Verfolgte Dateien sind auf dem Stand vor der "
                    "Nachricht, neu entstandene Dateien wurden NICHT entfernt ({grund}).",
                    grund=" ".join(str(exc).split())[:300],
                )
            )
        return None

    # --- Abfragen ---------------------------------------------------------------------------

    def _marken(self) -> tuple[Path | None, list[dict]]:
        """Standbilder der laufenden Live-Sitzung, älteste zuerst. Hält den Forge-Lock nicht."""
        sitzung = self._live_sitzung()
        if sitzung is None:
            return None, []
        from audioscribe.review.marks import load_marks

        try:
            marks = load_marks(sitzung)
            frames = (Path(sitzung) / "frames").resolve()
        except (OSError, ValueError, KeyError, TypeError):
            return Path(sitzung), []
        bilder: list[dict] = []
        gesehen: set[str] = set()
        for m in marks:
            pfad = (Path(sitzung) / m.png).resolve()
            if pfad.parent != frames or pfad.name in gesehen or not pfad.is_file():
                continue
            gesehen.add(pfad.name)
            bilder.append({"name": pfad.name, "t": m.t, "pfad": str(pfad)})
        return Path(sitzung), bilder

    def _neue_bilder(self) -> tuple[Path | None, list[dict], list[dict]]:
        """(Sitzung, alle Standbilder, die seit der letzten Nachricht neuen)."""
        sitzung, alle = self._marken()
        with self._lock:
            basis = set(self._bild_basis.get(str(sitzung), ())) if sitzung is not None else set()
        return sitzung, alle, [b for b in alle if b["name"] not in basis]

    def _setze_bild_basis(self) -> None:
        sitzung, alle = self._marken()
        with self._lock:
            self._bild_basis = {str(sitzung): {b["name"] for b in alle}} if sitzung is not None else {}

    def bilder(self) -> dict:
        """Vorschau: die neuen Standbilder; mit gehen die jüngsten fünf, die übrigen sind tauschbar."""
        sitzung, _alle, neu = self._neue_bilder()
        with self._lock:
            bereit = self._stand is not None and self._stand.zustand == BESTAETIGT
        if not bereit:
            neu = []
        namen = [b["name"] for b in neu]
        return {
            "sitzung": sitzung is not None,
            "neu": [{"name": b["name"], "t": b["t"]} for b in neu],
            "mitgehend": namen[-MAX_BILDER:],
            "uebrige": namen[:-MAX_BILDER] if len(namen) > MAX_BILDER else [],
            "max": MAX_BILDER,
        }

    def _waehle_bilder(self, namen: Sequence[str] | None) -> tuple[Path | None, list[dict], list[dict]]:
        sitzung, alle, neu = self._neue_bilder()
        if namen is None:
            return sitzung, alle, neu[-MAX_BILDER:]
        gewaehlt = list(dict.fromkeys(str(n) for n in namen))
        if len(gewaehlt) > MAX_BILDER:
            raise ForgeFehler(tr("Höchstens {n} Standbilder je Nachricht.", n=MAX_BILDER))
        je_name = {b["name"]: b for b in neu}
        fehlend = [n for n in gewaehlt if n not in je_name]
        if fehlend:
            raise ForgeFehler(tr("Standbild {name} ist kein neues Standbild der laufenden Sitzung.", name=fehlend[0]))
        return sitzung, alle, [b for b in neu if b["name"] in gewaehlt]

    def status(self, play_offset: int = 0) -> dict:
        bilder = self.bilder()
        with self._lock:
            stand = self._stand
            antwort: dict = {
                "angeheftet": stand is not None,
                "arbeit": self._arbeit,
                "meldung": self._meldung,
                "agent": os.environ.get(_ATTRAPPE_ENV, "").strip().lower() or "claude",
                "einlesen": {"zeilen": list(self._einlesen["zeilen"]), "verbrauch": self._einlesen["verbrauch"]},
                "bilder": bilder,
                "play": self._play_status(play_offset),
            }
            if stand is not None:
                antwort.update(
                    zustand=stand.zustand,
                    projekt=stand.projekt,
                    wiki=stand.wiki,
                    zusammenfassung=stand.zusammenfassung,
                    startbefehle=[dict(b) for b in stand.startbefehle],
                    branch=stand.branch,
                    nachrichten=[self._nachricht_status(n) for n in stand.nachrichten],
                    bestandsbild={
                        **{f: str(stand.bestandsbild.get(f) or "") for f in BESTAND_FELDER},
                        "gekuerzt": stand.bestandsbild_gekuerzt,
                        "geaendert": [{**z, "text": geaendert_zeile(z)} for z in self._geaendert],
                        "commit": self._bestand_commit,
                        "aus_aufgehobenem": self._aus_aufgehobenem,
                    },
                )
        return antwort

    def _nachricht_status(self, n: dict) -> dict:
        """Aufrufer hält den Lock."""
        info = self._info.get(n["id"])
        eintrag = {k: n.get(k) for k in ("id", "zustand", "commit", "zeit", "zurueck")}
        # Ohne Wortlaut: frühere Gespräche und alles vor einem Neustart des Servers.
        eintrag["im_gespraech"] = info is not None and info.get("im_gespraech", False)
        for k, leer in _leere_info().items():
            if k != "im_gespraech":
                wert = info.get(k, leer) if info is not None else leer
                eintrag[k] = list(wert) if isinstance(wert, list) else wert
        return eintrag

    def _play_status(self, offset: int) -> dict:
        """Aufrufer hält den Lock."""
        proc = self._play_proc
        laeuft = proc is not None and self._play["exit_code"] is None
        start = max(0, min(len(self._play_log), offset - self._play_dropped))
        return {
            "laeuft": laeuft,
            "befehl": self._play["befehl"],
            "adresse": self._play["adresse"] if laeuft else "",
            "exit_code": self._play["exit_code"],
            "gestartet": self._play["gestartet"],
            "lines": list(self._play_log)[start:],
            "offset": self._play_dropped + len(self._play_log),
        }

    # --- Anheften ---------------------------------------------------------------------------

    @staticmethod
    def _pruefe_wiki(wiki_raw: str | None) -> Path | None:
        if not wiki_raw or not wiki_raw.strip():
            return None
        wiki = Path(wiki_raw.strip()).expanduser()
        if not wiki.is_absolute() or not wiki.is_dir():
            raise ForgeFehler(tr("Der Wiki-Ordner ist kein Ordner: {pfad}", pfad=wiki))
        return wiki.resolve()

    def _pruefe_poc_ordner(self, pfad: Path) -> None:
        """Für einen Ordner, der kein Git-Repo ist: ablehnen ohne Rückfrage, mit Grund - der
        Benutzerordner selbst, die Wurzel des Dateisystems, ein Ordner innerhalb eines Git-Repos
        (auch dessen ``.git``), ein Ordner mit einem ``.git``, das kein Repo ist."""
        if _derselbe_ordner(pfad, dateisystem_wurzel(pfad)):
            raise ForgeFehler(tr("Die Wurzel des Dateisystems wird kein POC: {pfad}", pfad=pfad))
        try:
            heim = Path.home()
        except (RuntimeError, OSError):
            heim = None
        if heim is not None and _derselbe_ordner(pfad, heim):
            raise ForgeFehler(tr("Der Benutzerordner selbst wird kein POC: {pfad}", pfad=pfad))
        try:
            repo = self.git(pfad, "rev-parse", "--git-dir").strip()
        except GitFehler:
            repo = ""
        if repo:
            raise ForgeFehler(tr("Der Ordner liegt in einem Git-Repo, ist aber nicht dessen Wurzel: {pfad}", pfad=pfad))
        if os.path.lexists(pfad / ".git"):
            raise ForgeFehler(
                tr(
                    "Im Ordner liegt ein „.git“, das Git nicht als Repo erkennt – das fasst Forge nicht an: {pfad}",
                    pfad=pfad,
                )
            )

    def _richte_poc_ein(self, pfad: Path, auskunft: dict) -> bool:
        """Kriterium 6a, nach dem Ja des Moderators: im vorhandenen Ordner Git einrichten, ``.forge/``
        ausschließen, die ``CLAUDE.md`` mit den POC-Regeln schreiben (nur wenn keine da ist) und
        genau einen Commit ``forge: new POC`` anlegen - ohne Agent, ohne KI-Aufruf.

        Leerer Ordner: wie ein neues POC - der Commit enthält nur die ``CLAUDE.md``, das Projekt ist
        danach ``bestaetigt`` angeheftet (liefert ``True``). Ordner mit Inhalt: Der Commit nimmt alles
        Vorhandene auf; angeheftet wird danach auf dem gewöhnlichen Weg (liefert ``False``).

        Scheitert ein Schritt, verschwindet wieder, was dieser Aufruf angelegt hat - ``.git``,
        ``.forge/``, eine von ihm geschriebene ``CLAUDE.md`` - und sonst nichts. Aufrufer hält die Arbeit."""
        leer = bool(auskunft["leer"])
        schema = pfad / SCHEMA_DATEI
        forge_da = os.path.lexists(self._forge_ordner(pfad))
        schema_geschrieben = False
        regeln = self.poc_regeln()["text"]
        try:
            self._pruefe_ablage(pfad)  # Nachtrag 1, N1: nie über einen Symlink ``.forge`` hinaus
            self.git(pfad, "init")
            # Eine Vorlage des Rechners (init.templateDir) kann Konfiguration mitbringen.
            self._pruefe_git_konfiguration(pfad)
            self._trage_ausschluss_ein(pfad, eigenes_poc=True)  # vor jedem ``add``: auch ``.DS_Store`` (G10)
            if not os.path.lexists(schema):
                schema.write_text(regeln if regeln.endswith("\n") else regeln + "\n", encoding="utf-8")
                schema_geschrieben = True
            if leer:
                self.git(pfad, "add", "--", SCHEMA_DATEI)
            else:
                self.git(pfad, "add", "-A")
            self.git(pfad, "commit", "--no-verify", "-m", POC_BETREFF)
            if self.git(pfad, "status", "--porcelain").strip():
                raise ForgeFehler(tr("Nach dem Einrichten ist der Stand des Ordners nicht sauber."))
            if not leer:
                return False
            kopf = self.git(pfad, "rev-parse", "HEAD").strip()
            stand = Stand(
                projekt=str(pfad),
                zustand=BESTAETIGT,
                bestandsbild={"kann": tr("neu angelegt"), "aufbau": "", "anforderungen": ""},
            )
            with self._lock:
                self._stand = stand
                self._meldung = None
                self._einlesen = {"zeilen": [], "verbrauch": None}
                self._geaendert = []
                self._bestand_commit = kopf
                self._aus_aufgehobenem = False
                self._ablage_fuer = str(pfad)
                self._schreibe_bestand(streng=True)
                self._speichern()
                self._melde_bestand()
            return True
        except (GitFehler, OSError, ForgeFehler) as exc:
            with self._lock:
                if self._stand is not None and self._stand.projekt == str(pfad):
                    self._vergiss_speicher()
            # Nur was dieser Aufruf angelegt hat - nie den Ordner, nie vorhandene Dateien.
            shutil.rmtree(pfad / ".git", ignore_errors=True)
            if not forge_da and not self._forge_ordner(pfad).is_symlink():
                shutil.rmtree(self._forge_ordner(pfad), ignore_errors=True)
            if schema_geschrieben:
                with contextlib.suppress(OSError):
                    schema.unlink()
            if isinstance(exc, ForgeFehler):
                raise
            raise ForgeFehler(
                tr("Das POC ließ sich hier nicht einrichten: {fehler}", fehler=" ".join(str(exc).split())[:300])
            ) from exc

    def anheften(self, projekt_raw: str, wiki_raw: str | None = None, *, einrichten: bool = False) -> None:
        """Ordner prüfen (Git, sauber) und das Einlesen starten. Lehnt mit Grund ab, ohne etwas
        zu schreiben.

        Ist der Ordner kein Git-Repo und liegt in keinem, fragt Forge nach (``PocEinrichten`` mit
        der Auskunft) und schreibt nichts; mit ``einrichten=True`` - dem Ja des Moderators - richtet
        es dort ein POC ein (Kriterium 6a): leerer Ordner sofort ``bestaetigt``, Ordner mit Inhalt
        nach dem ersten Commit das gewöhnliche Anheften mit Einlesen."""
        with self._lock:
            if self._stand is not None:
                raise ForgeFehler(tr("Es ist schon ein Projekt angeheftet – erst lösen."))
            self._belege(ARBEIT_EINLESEN)
        try:
            try:
                projekt = self._pruefe_ordner(projekt_raw)
            except PocEinrichten as frage:
                if not einrichten:
                    raise
                projekt = Path(frage.auskunft["pfad"])
                self._pruefe_wiki(wiki_raw)  # vor dem Einrichten: ein abgelehnter Wiki-Ordner legt nichts an
                if self._richte_poc_ein(projekt, frage.auskunft):
                    self._frei()
                    self._setze_bild_basis()  # Beginn des Gesprächs, wie bei „Neues POC“
                    return
                projekt = self._pruefe_ordner(str(projekt))  # jetzt ein Git-Repo: das gewöhnliche Anheften
            wiki = self._pruefe_wiki(wiki_raw)
            stand = Stand(projekt=str(projekt), wiki=str(wiki) if wiki is not None else None)
            # REQ-21, Kriterien 9 und 10: vor dem Einlesen die Ausschlusszeile, dann der Altbestand.
            self._richte_ablage_ein(projekt)
            # Kriterium 8: Gibt es Aufgehobenes für genau diesen Commit, läuft kein Agent.
            aufgehoben = self._lies_bestand(str(projekt))
            if aufgehoben is not None and aufgehoben["commit"]:
                try:
                    kopf = self.git(projekt, "rev-parse", "HEAD").strip()
                except GitFehler:
                    kopf = ""
                if kopf != aufgehoben["commit"]:
                    aufgehoben = None
            else:
                aufgehoben = None
            with self._lock:
                self._stand = stand
                self._meldung = None
                self._einlesen = {"zeilen": [], "verbrauch": None}
                self._loesen_verlangt = False
                if aufgehoben is not None:
                    stand.zusammenfassung = aufgehoben["zusammenfassung"]
                    stand.startbefehle = aufgehoben["startbefehle"]
                    stand.bestandsbild = aufgehoben["bestandsbild"]
                    stand.bestandsbild_gekuerzt = aufgehoben["gekuerzt"]
                    stand.zustand = UNBESTAETIGT  # die Startbefehle bestätigt der Moderator nach jedem Anheften neu
                    self._geaendert = aufgehoben["geaendert"]
                    self._bestand_commit = aufgehoben["commit"]
                    self._aus_aufgehobenem = True
                    self._arbeit = None
                self._speichern()
                self._melde_bestand()
        except BaseException:
            self._frei()
            raise
        if aufgehoben is None:
            self._starte(self._lauf_einlesen, "audioscribe-forge-einlesen")

    # --- POC-Regeln und „Neues POC“ (REQ-21) ---------------------------------------------------

    @property
    def poc_regeln_datei(self) -> Path:
        return self.basis.parent / POC_REGELN_DATEI

    def poc_regeln(self) -> dict:
        """Der geltende Text der POC-Regeln: der geänderte aus dem Konfigurationsordner, sonst der
        Standardtext. Er gilt für alle Projekte."""
        standard = poc_regeln_standard()
        try:
            text = self.poc_regeln_datei.read_text(encoding="utf-8")[:POC_REGELN_MAX]
        except (OSError, ValueError):
            text = ""
        geaendert = bool(text.strip())
        return {
            "text": text if geaendert else standard,
            "geaendert": geaendert,
            "standard": standard,
            "max": POC_REGELN_MAX,
        }

    def setze_poc_regeln(self, text: str) -> None:
        """Einen geänderten Text speichern. Ein längerer als 4.000 Zeichen wird abgelehnt, ohne
        dass etwas geschrieben wird; ebenso ein leerer (einen Schalter „ohne POC-Regeln“ gibt es nicht)."""
        if len(text) > POC_REGELN_MAX:
            raise ForgeFehler(
                tr(
                    "Die POC-Regeln sind zu lang: {n} Zeichen, höchstens {max}.",
                    n=len(text),
                    max=POC_REGELN_MAX,
                )
            )
        if not text.strip():
            raise ForgeFehler(
                tr("Die POC-Regeln sind leer – „Auf Standard zurücksetzen“ holt den Standardtext zurück.")
            )
        try:
            self.poc_regeln_datei.parent.mkdir(parents=True, exist_ok=True)
            _atomar(self.poc_regeln_datei, text)
        except OSError as exc:
            raise ForgeFehler(tr("Die POC-Regeln ließen sich nicht speichern: {fehler}", fehler=exc)) from exc

    def poc_regeln_zuruecksetzen(self) -> None:
        """Auf den Standardtext zurück: Die Datei im Konfigurationsordner wird entfernt."""
        try:
            self.poc_regeln_datei.unlink(missing_ok=True)
        except OSError as exc:
            raise ForgeFehler(tr("Die POC-Regeln ließen sich nicht zurücksetzen: {fehler}", fehler=exc)) from exc

    def pruefe_poc(self, ort_raw: str, name: str) -> Path:
        """Ort und Name eines neuen POC prüfen, ohne etwas zu schreiben: liefert ``<Ort>/<Name>``,
        sonst ``ForgeFehler`` mit Grund (REQ-21, Kriterium 4)."""
        roh = (ort_raw or "").strip()
        ort = Path(roh).expanduser()
        if not roh or not ort.is_absolute() or not ort.is_dir():
            raise ForgeFehler(tr("Der Ordner fehlt: {pfad}", pfad=ort_raw))
        if not isinstance(name, str) or not _POC_NAME_RE.fullmatch(name):
            raise ForgeFehler(
                tr("Der Name passt nicht: erlaubt sind Buchstaben, Ziffern, „-“ und „_“, 1 bis 60 Zeichen.")
            )
        ort = ort.resolve()
        ziel = ort / name
        if os.path.lexists(ziel):
            raise ForgeFehler(tr("Am Ort liegt schon etwas mit diesem Namen: {pfad}", pfad=ziel))
        # Liegt der Ort in einem Git-Repo (Arbeitsordner oder dessen .git), nennt Git dessen Ordner.
        try:
            repo = self.git(ort, "rev-parse", "--git-dir").strip()
        except GitFehler:
            repo = ""
        if repo:
            raise ForgeFehler(
                tr("Der Ort liegt in einem Git-Repo ({pfad}) – ein neues POC braucht einen Ort außerhalb.", pfad=ort)
            )
        return ziel

    def neues_poc(self, ort_raw: str, name: str) -> None:
        """Ein neues POC anlegen und sofort ``bestaetigt`` anheften (REQ-21, Kriterien 4 bis 6) -
        ohne Agent, ohne KI-Aufruf: Ordner ``<Ort>/<Name>``, Git-Repo, Ausschlusszeile, ``CLAUDE.md``
        mit dem geltenden Text der POC-Regeln, genau ein Commit ``forge: new POC`` (nur die
        ``CLAUDE.md``), ``.forge/bestand.json``. Lehnt mit Grund ab, ohne etwas zu schreiben;
        scheitert ein Schritt, wird der angelegte Ordner wieder entfernt - nur er."""
        with self._lock:
            if self._stand is not None:
                raise ForgeFehler(tr("Es ist schon ein Projekt angeheftet – erst lösen."))
            self._belege(ARBEIT_ANLEGEN)
        angelegt: Path | None = None
        try:
            ziel = self.pruefe_poc(ort_raw, name)
            regeln = self.poc_regeln()["text"]
            try:
                ziel.mkdir()
                angelegt = ziel
                self.git(ziel, "init")
                # Eine Vorlage des Rechners (init.templateDir) kann Konfiguration mitbringen.
                self._pruefe_git_konfiguration(ziel)
                self._trage_ausschluss_ein(ziel, eigenes_poc=True)  # auch ``.DS_Store`` (G10)
                (ziel / SCHEMA_DATEI).write_text(regeln if regeln.endswith("\n") else regeln + "\n", encoding="utf-8")
                self.git(ziel, "add", "--", SCHEMA_DATEI)
                self.git(ziel, "commit", "--no-verify", "-m", POC_BETREFF)
                kopf = self.git(ziel, "rev-parse", "HEAD").strip()
                stand = Stand(
                    projekt=str(ziel),
                    zustand=BESTAETIGT,
                    bestandsbild={"kann": tr("neu angelegt"), "aufbau": "", "anforderungen": ""},
                )
                with self._lock:
                    self._stand = stand
                    self._meldung = None
                    self._einlesen = {"zeilen": [], "verbrauch": None}
                    self._geaendert = []
                    self._bestand_commit = kopf
                    self._aus_aufgehobenem = False
                    self._ablage_fuer = str(ziel)
                    self._schreibe_bestand(streng=True)
                    self._speichern()
                if self.git(ziel, "status", "--porcelain").strip():
                    raise ForgeFehler(tr("Nach dem Anlegen ist der Stand des neuen POC nicht sauber."))
            except (GitFehler, OSError, ForgeFehler) as exc:
                with self._lock:
                    if self._stand is not None and self._stand.projekt == str(ziel):
                        self._vergiss_speicher()
                if angelegt is not None:
                    shutil.rmtree(angelegt, ignore_errors=True)
                if isinstance(exc, ForgeFehler):
                    raise
                raise ForgeFehler(
                    tr("Das neue POC ließ sich nicht anlegen: {fehler}", fehler=" ".join(str(exc).split())[:300])
                ) from exc
            with self._lock:
                self._melde_bestand()
        finally:
            self._frei()
        # Beginn des Gesprächs: Was jetzt schon an Standbildern da ist, ist nicht „neu“.
        self._setze_bild_basis()

    def neu_einlesen(self) -> None:
        """Ein angeheftetes Projekt neu einlesen (Kriterium 8) - ersetzt Zusammenfassung,
        Startbefehle, Bestandsbild und das Aufgehobene. Solange Forge arbeitet, abgelehnt. Scheitert
        das Einlesen, bleibt der bisherige Stand samt Gespräch."""
        with self._lock:
            stand = self._stand
            if stand is None or stand.zustand == EINLESEN:
                raise ForgeFehler(tr("Es ist kein eingelesenes Projekt angeheftet."))
            self._belege(ARBEIT_EINLESEN)
            self._einlesen = {"zeilen": [], "verbrauch": None}
            self._loesen_verlangt = False
        self._starte(self._lauf_einlesen, "audioscribe-forge-einlesen", True)

    def _pruefe_ordner(self, roh: str) -> Path:
        pfad = Path((roh or "").strip()).expanduser()
        if not (roh or "").strip() or not pfad.is_absolute() or not pfad.is_dir():
            raise ForgeFehler(tr("Der Ordner fehlt: {pfad}", pfad=roh))
        pfad = pfad.resolve()
        try:
            wurzel = self.git(pfad, "rev-parse", "--show-toplevel").strip()
        except GitFehler as exc:
            self._pruefe_poc_ordner(pfad)  # lehnt Benutzerordner, Wurzel und Ordner in einem Repo ab
            # Kriterium 6a: kein Git-Repo und in keinem - nicht ablehnen, sondern einmal nachfragen.
            raise PocEinrichten(
                tr("Der Ordner ist kein Git-Repo: {pfad} – hier ein POC einrichten?", pfad=pfad), poc_auskunft(pfad)
            ) from exc
        if not wurzel or Path(wurzel).resolve() != pfad:
            raise ForgeFehler(
                tr("Der Ordner ist nicht die Wurzel eines Git-Repos (die liegt in {wurzel}).", wurzel=wurzel)
            )
        # Vor jedem Git-Aufruf, der Dateien anfasst: Filter und Ähnliches liefen sonst schon bei 'status'.
        self._pruefe_git_konfiguration(pfad)
        # Nachtrag 1 zu WP-21: ``.forge`` darf nicht über einen Symlink aus dem Projekt hinausführen.
        self._pruefe_ablage(pfad)
        try:
            self.git(pfad, "rev-parse", "--verify", "-q", "HEAD")
        except GitFehler as exc:
            raise ForgeFehler(tr("Das Git-Repo hat noch keinen Commit.")) from exc
        self._pruefe_sauber(pfad)
        return pfad

    def _lauf_einlesen(self, neu: bool = False) -> None:
        """``neu``: „Neu einlesen“ eines schon eingelesenen Projekts - ein Scheitern lässt dann den
        bisherigen Stand stehen, statt das Anheften zu entfernen."""
        with self._lock:
            stand = self._stand
        if stand is None:
            self._frei()
            return
        ergebnis: dict = {}
        grund: str | None = None
        kopf: str | None = None
        try:
            auftrag = {"art": ART_EINLESEN, "projekt": stand.projekt, "wiki": stand.wiki}
            code, fehler = self._kind(auftrag, self._einlesen, EINLESEN_GRENZE_S, ergebnis)
            geprueft = pruefe_einlesen(ergebnis.get("einlesen"))
            if code == 0 and geprueft is not None:
                with contextlib.suppress(GitFehler, ForgeFehler):
                    kopf = self.git(Path(stand.projekt), "rev-parse", "HEAD").strip() or None
            with self._lock:
                gestoppt, ende = self._stop, self._ende
            if ende and not gestoppt:
                return  # der nächste Start meldet das unterbrochene Einlesen
            if gestoppt:
                grund = tr("Einlesen abgebrochen.")
            elif code != 0:
                grund = tr("Einlesen gescheitert: {grund}", grund=fehler or tr("Exit-Code {code}", code=code))
            elif geprueft is None:
                grund = tr("Einlesen gescheitert: Der Agent hat kein lesbares Ergebnis geliefert.")
        except Exception as exc:  # noqa: BLE001 - der Lauf darf den Zustand nie offen lassen
            grund = tr("Einlesen gescheitert: {grund}", grund=exc)
            geprueft = None
        finally:
            with self._lock:
                if not (self._ende and not self._stop):
                    if grund is not None and neu and self._stand is not None and not self._loesen_verlangt:
                        # „Neu einlesen“ gescheitert oder abgebrochen: Der bisherige Stand bleibt.
                        self._meldung = grund
                        self._stand.pid = None
                        self._speichern()
                    elif grund is not None or self._stand is None:
                        # Nichts bleibt angeheftet.
                        rest = self._vergiss()
                        self._meldung = " ".join(t for t in (grund, rest) if t) or None
                    else:
                        assert geprueft is not None  # noqa: S101 - Typ-Verengung: ohne Grund gibt es ein Ergebnis
                        (
                            self._stand.zusammenfassung,
                            self._stand.startbefehle,
                            self._stand.bestandsbild,
                            self._stand.bestandsbild_gekuerzt,
                        ) = geprueft
                        self._stand.zustand = UNBESTAETIGT
                        self._geaendert = []
                        self._bestand_commit = kopf
                        self._aus_aufgehobenem = False
                        # Die Einlese-Sitzung wird nie fortgesetzt: Ihre Datei geht sofort.
                        reste = loesche_claude_sitzungen(self._stand.projekt, self._stand.sitzungen_einlesen)
                        self._stand.sitzungen_alt += [f.split(":", 1)[0] for f in reste]
                        self._stand.sitzungen_einlesen = []
                        self._meldung = _loesch_meldung(reste)
                        self._stand.pid = None
                        self._speichern()
                        self._schreibe_bestand()
                        self._melde_bestand()
                self._stop = False
                self._loesen_verlangt = False
                self._arbeit = None

    def aendern(self, zusammenfassung: str | None, startbefehle: object, bestandsbild: object = None) -> None:
        """Zusammenfassung und Bestandsbild berichtigen, Startbefehle ändern - danach wieder
        ``unbestaetigt``. Das Aufgehobene folgt."""
        sauber = pruefe_startbefehle(startbefehle)
        bild = None
        if bestandsbild is not None:
            bild = pruefe_bestandsbild(bestandsbild)
            if bild is None:
                raise ForgeFehler(tr("Das Bestandsbild braucht die drei Texte „kann“, „aufbau“ und „anforderungen“."))
        with self._lock:
            stand = self._stand
            if stand is None or stand.zustand == EINLESEN:
                raise ForgeFehler(tr("Es ist kein eingelesenes Projekt angeheftet."))
            if self._arbeit is not None:
                raise ForgeFehler(_arbeit_text(self._arbeit))
            if zusammenfassung is not None:
                stand.zusammenfassung = zusammenfassung.strip()
            stand.startbefehle = sauber
            if bild is not None:
                stand.bestandsbild, stand.bestandsbild_gekuerzt = bild
            stand.zustand = UNBESTAETIGT
            self._speichern()
            self._schreibe_bestand()
            self._melde_bestand()

    def bestaetigen(self) -> None:
        with self._lock:
            stand = self._stand
            if stand is None or stand.zustand == EINLESEN:
                raise ForgeFehler(tr("Es ist kein eingelesenes Projekt angeheftet."))
            stand.zustand = BESTAETIGT
            self._speichern()
            neu = not self._gespraech_offen
        if neu:
            # Beginn des Gesprächs: Was jetzt schon an Standbildern da ist, ist nicht „neu“.
            self._setze_bild_basis()

    def uebernimm_startbefehl(self, nachricht_id: str) -> None:
        """„Als Startbefehl übernehmen“ (REQ-21, Kriterium 12): Der Vorschlag aus der Antwort des
        Agenten kommt in die Liste, gekennzeichnet „vom Agenten genannt“. Das Anheften bleibt
        ``bestaetigt`` - der Klick ist die Bestätigung dieses einen Befehls. Abgelehnt, solange
        Forge arbeitet, und wenn das Anheften nicht ``bestaetigt`` ist."""
        with self._lock:
            stand = self._stand
            info = self._info.get(nachricht_id)
            vorschlag = info.get("vorschlag") if info is not None else None
            if stand is None or not vorschlag:
                raise ForgeFehler(tr("Zu dieser Nachricht gibt es keinen vorgeschlagenen Startbefehl."))
            if self._arbeit is not None:
                raise ForgeFehler(_arbeit_text(self._arbeit))
            if stand.zustand != BESTAETIGT:
                raise ForgeFehler(tr("Einen Startbefehl übernehmen geht erst, wenn die Startbefehle bestätigt sind."))
            assert info is not None  # noqa: S101 - Typ-Verengung: ohne Info gibt es keinen Vorschlag
            info["vorschlag"] = None  # der Vorschlag verschwindet - auch, wenn es den Befehl schon gibt
            if any(b.get("befehl") == vorschlag["befehl"] for b in stand.startbefehle):
                raise ForgeFehler(tr("Dieser Startbefehl steht schon in der Liste."))
            stand.startbefehle.append(
                {
                    "befehl": vorschlag["befehl"],
                    "fundstelle": "",
                    "adresse": vorschlag.get("adresse") or "",
                    "quelle": QUELLE_AGENT,
                }
            )
            self._speichern()
            self._schreibe_bestand()

    def loesen(self, aufgehobenes: bool = False) -> None:
        """Anheften samt Gespräch entfernen; Projekt und Sitzungsordner bleiben unberührt. Das
        Aufgehobene zum Projekt (``.forge/``) bleibt stehen - außer mit ``aufgehobenes=True``:
        Dann wird der Ordner ``.forge/`` entfernt."""
        with self._lock:
            if self._stand is None:
                raise ForgeFehler(tr("Es ist kein Projekt angeheftet."))
            # REQ-21, Kriterium 8: Das Aufgehobene ist der Ordner ``.forge/`` im Projekt.
            ordner = self._forge_ordner(self._stand.projekt) if aufgehobenes else None
            if self._arbeit == ARBEIT_EINLESEN:
                einlesen = True
                self._loesen_verlangt = True
            elif self._arbeit is not None:
                raise ForgeFehler(_arbeit_text(self._arbeit))
            else:
                einlesen = False
                play = self._play_proc if self._play["exit_code"] is None else None
                self._meldung = self._vergiss()
                # Auch die gehaltene Ausgabe des letzten Startbefehls gehört zum Anheften.
                self._play_proc = None
                self._play = {"befehl": "", "adresse": "", "exit_code": None, "gestartet": None, "seit": None}
                self._play_log.clear()
                self._play_dropped = 0
        if ordner is not None:
            shutil.rmtree(ordner, ignore_errors=True)
        if einlesen:
            self.stop()  # Zustandsdiagramm: einlesen -> Ende („gelöst“)
        elif play is not None:
            self._starte(_beende, "audioscribe-forge-play-stop", play)

    # --- Gespräch ---------------------------------------------------------------------------

    def run(self, text: str, bilder: Sequence[str] | None = None, *, build_bilder: Sequence[str] | None = None) -> str:
        """Eine Nachricht senden. Lehnt mit Grund ab; sonst läuft der Agent, und die Kennung der
        Nachricht kommt zurück.

        ``build_bilder`` (nicht ``None``) macht daraus eine **Build-Nachricht** aus dem Souffleur
        (REQ-18): Mit gehen genau die genannten Standbilder der laufenden Sitzung - das ersetzt für
        diese Nachricht „neu seit der letzten Nachricht“ -, und der Agent bekommt das Bestandsbild."""
        if build_bilder is not None:
            return self._run(text, build=True, feste_bilder=build_bilder)
        return self._run(text, bilder=bilder)

    def trotzdem(self, nachricht_id: str) -> str:
        """„Trotzdem bauen“ (REQ-21, Kriterium 17): dieselbe Nachricht noch einmal, mit dem Zusatz,
        dass der Moderator die Ablehnung gesehen hat und den Bau verlangt - in diesem Lauf darf der
        Agent weder fragen noch ablehnen. Je Ablehnung einmal. Übersteuert nur das Urteil des
        Agenten: Es gelten die Bedingungen von „Run“. Liefert die Kennung der neuen Nachricht."""
        with self._lock:
            stand = self._stand
            eintrag = next((n for n in stand.nachrichten if n["id"] == nachricht_id), None) if stand else None
            info = self._info.get(nachricht_id)
            if stand is None or eintrag is None:
                raise ForgeFehler(tr("Diese Nachricht gibt es nicht."))
            if eintrag["zustand"] != ABGELEHNT:
                raise ForgeFehler(tr("„Trotzdem bauen“ gibt es nur nach einer Ablehnung."))
            if info is None or not info.get("text"):
                raise ForgeFehler(tr("Der Wortlaut dieser Nachricht ist nicht mehr bekannt – bitte neu senden."))
            if info.get("trotzdem"):
                raise ForgeFehler(tr("„Trotzdem bauen“ gibt es je Ablehnung nur einmal."))
            text, build, namen = str(info["text"]), bool(info.get("build")), list(info.get("bilder") or [])
        return self._run(text, build=build, feste_bilder=namen, trotzdem_von=nachricht_id)

    def _run(
        self,
        text: str,
        *,
        bilder: Sequence[str] | None = None,
        build: bool = False,
        feste_bilder: Sequence[str] | None = None,
        trotzdem_von: str | None = None,
    ) -> str:
        """``feste_bilder`` (nicht ``None``): genau diese Standbilder der laufenden Sitzung gehen
        mit, statt der seit der letzten Nachricht neuen. ``trotzdem_von``: die abgelehnte Nachricht,
        die hier noch einmal gesendet wird."""
        text = (text or "").strip()
        if not text:
            raise ForgeFehler(tr("Bitte eine Nachricht eingeben."))
        with self._lock:
            stand = self._stand
            if stand is None or stand.zustand != BESTAETIGT:
                raise ForgeFehler(tr("„Run“ gibt es erst, wenn die Startbefehle bestätigt sind."))
            if trotzdem_von is not None and self._info.get(trotzdem_von, {}).get("trotzdem"):
                raise ForgeFehler(tr("„Trotzdem bauen“ gibt es je Ablehnung nur einmal."))
            self._belege(ARBEIT_NACHRICHT)
        try:
            projekt = Path(stand.projekt)
            # Die Konfiguration kann sich seit dem Anheften geändert haben.
            self._pruefe_git_konfiguration(projekt)
            self._pruefe_sauber(projekt)
            if feste_bilder is not None:
                sitzung, alle = self._marken()
                namen = set(feste_bilder)
                gewaehlt = [b for b in alle if b["name"] in namen][-MAX_BILDER:]
            else:
                sitzung, alle, gewaehlt = self._waehle_bilder(bilder)
            try:
                if stand.branch:
                    self._pruefe_branch(projekt, stand.branch)
                    branch = stand.branch
                else:
                    branch = self._neuer_branch(projekt)
                vorher = self.git(projekt, "rev-parse", "HEAD").strip()
            except GitFehler as exc:
                raise ForgeFehler(tr("Git-Schritt gescheitert: {fehler}", fehler=exc)) from exc
            eintrag = {
                "id": uuid.uuid4().hex[:10],
                "zustand": LAEUFT,
                "commit": None,
                "vorher": vorher,
                "zeit": _jetzt(),
                "zurueck": None,
            }
            pfade = [b["pfad"] for b in gewaehlt]
            regeln = self.poc_regeln()["text"]
            with self._lock:
                # REQ-21, G7: Fragen nur vor dem ersten Bau dieses Anheftens und nur in einer Runde;
                # ablehnen in jedem Lauf außer einem „Trotzdem bauen“.
                ablehnen_erlaubt = trotzdem_von is None
                fragen_erlaubt = ablehnen_erlaubt and not any(
                    n["zustand"] in (ERLEDIGT, RUECKFRAGE) for n in stand.nachrichten
                )
                stand.branch = branch
                stand.nachrichten.append(eintrag)
                self._info[eintrag["id"]] = {
                    **_leere_info(),
                    "text": text,
                    "bilder": [b["name"] for b in gewaehlt],
                    "im_gespraech": True,
                    "build": build,
                    "trotzdem_von": trotzdem_von,
                }
                if trotzdem_von is not None and trotzdem_von in self._info:
                    self._info[trotzdem_von]["trotzdem"] = eintrag["id"]  # je Ablehnung einmal
                self._bilder_gespraech.extend(p for p in pfade if p not in self._bilder_gespraech)
                if sitzung is not None:
                    self._bild_basis = {str(sitzung): {b["name"] for b in alle}}
                self._gespraech_offen = True
                # Kriterium 26: Der Stand vor der Nachricht steht auf der Platte, bevor der Agent startet.
                self._speichern()
                auftrag = {
                    "art": ART_NACHRICHT,
                    "projekt": stand.projekt,
                    "wiki": stand.wiki,
                    "nachricht": text,
                    "bilder": pfade,
                    "erlaubte_bilder": list(self._bilder_gespraech),
                    "resume": stand.sitzung,
                    "sitzungsordner": str(sitzung) if sitzung is not None else None,
                    "zusammenfassung": stand.zusammenfassung,
                    # Nur in derselben Claude-Sitzung: Der Agent glaubt sonst, seine Änderungen stünden noch.
                    "verworfen": bool(stand.verworfen and stand.sitzung),
                    # REQ-21: die POC-Regeln und was der Agent in diesem Lauf statt zu bauen darf.
                    "poc_regeln": regeln,
                    "fragen_erlaubt": fragen_erlaubt,
                    "ablehnen_erlaubt": ablehnen_erlaubt,
                    **({"build": True, "bestandsbild": self._bestand_text()} if build else {}),
                }
                stand.verworfen = False
                self._speichern()
        except BaseException:
            self._frei()
            raise
        self._starte(self._lauf_nachricht, "audioscribe-forge-nachricht", eintrag, auftrag)
        return eintrag["id"]

    def _neuer_branch(self, projekt: Path) -> str:
        """Bei der ersten Nachricht: ``forge/<JJJJ-MM-TT>-<HHMM>`` vom Stand in diesem Augenblick."""
        basis = "forge/" + datetime.now().strftime("%Y-%m-%d-%H%M")
        name, n = basis, 1
        while self.git(projekt, "rev-parse", "--verify", "-q", f"refs/heads/{name}", check=False).strip():
            n += 1
            name = f"{basis}-{n}"
        self.git(projekt, "checkout", "-b", name)
        with self._lock:
            if self._stand is not None:
                self._stand.branch = name
                self._speichern()
        return name

    def _lauf_nachricht(self, eintrag: dict, auftrag: dict) -> None:
        with self._lock:
            info = self._info.setdefault(eintrag["id"], _leere_info())
        projekt = Path(auftrag["projekt"])
        zustand, grund, commit, meldung = GESCHEITERT, None, None, None
        dateien: list[str] = []
        fragen: list[str] = []
        ablehnung: str | None = None
        lauf: dict = {}  # bekommt die Antwort des Agenten (``agent``) für die Auswertung der Blöcke
        offen_lassen = False
        verworfen = False  # die Änderungen dieser Antwort wurden zurückgesetzt
        with self._lock:
            branch = self._stand.branch if self._stand is not None else None
        try:
            code, fehler = self._kind(auftrag, info, NACHRICHT_GRENZE_S, lauf)
            with self._lock:
                gestoppt, ende = self._stop, self._ende
            if ende and not gestoppt:
                # Der Server fährt herunter: Die Nachricht bleibt „laeuft“; der nächste Start
                # setzt zurück und meldet sie als abgebrochen (Kriterium 26).
                offen_lassen = True
                return
            if gestoppt or code != 0:
                zustand = ABGEBROCHEN if gestoppt else GESCHEITERT
                anlass = (
                    tr("Vom Moderator gestoppt.")
                    if gestoppt
                    else tr("Der Lauf ist gescheitert ({grund}).", grund=fehler or tr("Exit-Code {code}", code=code))
                )
                hindernis = self._setze_zurueck(projekt, branch, eintrag["vorher"])
                if hindernis is not None and self._fremder_stand(projekt, branch, eintrag["vorher"]):
                    # Der Mensch hat inzwischen selbst gearbeitet (anderer Branch, eigene Commits).
                    zustand = GESCHEITERT
                verworfen = hindernis is None
                grund = _mit_ruecksetzung(anlass, hindernis)
            elif not self.git(projekt, "status", "--porcelain").strip():
                # Nichts geändert: eine gewöhnliche Antwort - oder Fragen bzw. eine Ablehnung (REQ-21,
                # Kriterien 14 und 16), ausgewertet nur aus der Antwort des Agenten.
                zustand, fragen, ablehnung = werte_klaerung(
                    "\n".join(lauf.get("agent") or ()),
                    fragen_erlaubt=auftrag.get("fragen_erlaubt") is True,
                    ablehnen_erlaubt=auftrag.get("ablehnen_erlaubt") is not False,
                )
            elif (hindernis := self._hindernis(projekt, branch, eintrag["vorher"])) is not None:
                # Kein Commit auf einen Stand, der nicht mehr der von Forge ist - und kein Zurücksetzen.
                grund = tr(
                    "Der Agent ist fertig, aber es gibt keinen Commit: {hindernis}. Das Projekt wurde NICHT "
                    "zurückgesetzt – seine Änderungen liegen ungesichert im Arbeitsordner.",
                    hindernis=hindernis,
                )
            else:
                try:
                    self.git(projekt, "add", "-A")
                    self.git(projekt, "commit", "--no-verify", "-m", betreff(auftrag["nachricht"]))
                except GitFehler as exc:
                    hindernis = self._setze_zurueck(projekt, branch, eintrag["vorher"])
                    verworfen = hindernis is None
                    grund = _mit_ruecksetzung(tr("Der Commit ist gescheitert ({grund}).", grund=exc), hindernis)
                else:
                    try:
                        commit = self.git(projekt, "rev-parse", "HEAD").strip() or None
                    except GitFehler as exc:
                        commit, fehler_kennung = None, " ".join(str(exc).split())[:300]
                    else:
                        fehler_kennung = "?"
                    if commit is None:
                        # Kein „erledigt“ ohne Kennung: „Zurücknehmen“ hätte nichts, woran es sich hält.
                        grund = tr(
                            "Der Commit ist entstanden, aber seine Kennung ließ sich nicht ermitteln ({grund}). "
                            "Das Projekt wurde NICHT zurückgesetzt – bitte „git log“ ansehen.",
                            grund=fehler_kennung,
                        )
                        return
                    zustand = ERLEDIGT
                    with contextlib.suppress(GitFehler):
                        dateien = [
                            z for z in self.git(projekt, "show", "--name-only", "--format=", commit).splitlines() if z
                        ]
                        if self.git(projekt, "status", "--porcelain").strip():
                            meldung = tr("Nach dem Commit ist der Stand nicht sauber – bitte „git status“ ansehen.")
        except Exception as exc:  # noqa: BLE001 - der Lauf darf den Zustand nie offen lassen
            # Etwa: Git läuft nicht (Ordner weg, kaputte Konfiguration). Ob zurückgesetzt wurde, ist
            # hier nicht bekannt - also wird es auch nicht behauptet.
            if zustand not in (ERLEDIGT, ABGEBROCHEN):
                zustand = GESCHEITERT
            if zustand != ERLEDIGT:
                grund = tr(
                    "Der Lauf ist gescheitert: {grund}. Das Projekt wurde NICHT zurückgesetzt.",
                    grund=" ".join(str(exc).split())[:300],
                )
        finally:
            with self._lock:
                if not offen_lassen:
                    eintrag["zustand"] = zustand
                    eintrag["commit"] = commit
                    info["grund"] = grund
                    info["dateien"] = dateien
                    info["fragen"] = fragen if zustand == RUECKFRAGE else []
                    info["ablehnung"] = ablehnung if zustand == ABGELEHNT else None
                    info["ausgewertet"] = (
                        ["forge-fragen"]
                        if zustand == RUECKFRAGE
                        else ["forge-ablehnung"]
                        if zustand == ABGELEHNT
                        else []
                    )
                    if zustand in (ERLEDIGT, OHNE_AENDERUNG) and self._stand is not None:
                        # REQ-21, Kriterium 11: der Startbefehl aus der Antwort - nur als Angebot, und
                        # nur, wenn er gültig ist und noch nicht in der Liste steht.
                        vorschlag = start_block("\n".join(lauf.get("agent") or ()))
                        if vorschlag is not None and not any(
                            b.get("befehl") == vorschlag["befehl"] for b in self._stand.startbefehle
                        ):
                            info["vorschlag"] = vorschlag
                            info["ausgewertet"] = ["forge-start"]
                    if zustand == ERLEDIGT and commit and self._stand is not None:
                        self._vermerke_commit(betreff(auftrag["nachricht"]), dateien, commit)
                    if meldung is not None:
                        info["meldung"] = meldung
                    if self._stand is not None:
                        self._stand.verworfen = self._stand.verworfen or verworfen
                        self._stand.pid = None
                        self._speichern()
                self._stop = False
                self._arbeit = None

    def stop(self) -> None:
        """Den laufenden Agenten beenden (Nachricht oder Einlesen)."""
        with self._lock:
            if self._arbeit not in (ARBEIT_NACHRICHT, ARBEIT_EINLESEN):
                raise ForgeFehler(tr("Es läuft kein Agent."))
            self._stop = True
            proc = self._proc
        if proc is not None and proc.poll() is None:
            self._starte(_beende, "audioscribe-forge-stop", proc)

    def neues_gespraech(self) -> None:
        """Ohne Verlauf weiter: Sitzungskennung und Verlauf im Speicher vergessen; der Branch bleibt."""
        with self._lock:
            stand = self._stand
            if stand is None or stand.zustand == EINLESEN:
                raise ForgeFehler(tr("Es ist kein eingelesenes Projekt angeheftet."))
            if self._arbeit is not None:
                raise ForgeFehler(_arbeit_text(self._arbeit))
            # Die Sitzungsdateien, die Claude Code zu diesem Gespräch abgelegt hat, gehen mit.
            kennungen = [
                *stand.sitzungen_einlesen,
                *stand.sitzungen_gespraech,
                *stand.sitzungen_alt,
                stand.sitzung or "",
            ]
            fehler = loesche_claude_sitzungen(stand.projekt, kennungen)
            stand.sitzungen_alt = [f.split(":", 1)[0] for f in fehler]  # „Lösen“ versucht es noch einmal
            stand.sitzungen_einlesen = []
            stand.sitzungen_gespraech = []
            self._meldung = _loesch_meldung(fehler)
            stand.sitzung = None
            stand.verworfen = False
            self._info.clear()
            self._bilder_gespraech.clear()
            self._gespraech_offen = False
            self._speichern()
        self._setze_bild_basis()

    def zuruecknehmen(self, nachricht_id: str) -> None:
        """Die Änderung einer Nachricht mit einem neuen Commit zurücknehmen (``git revert``)."""
        with self._lock:
            stand = self._stand
            eintrag = next((n for n in stand.nachrichten if n["id"] == nachricht_id), None) if stand else None
            if stand is None or eintrag is None:
                raise ForgeFehler(tr("Diese Nachricht gibt es nicht."))
            if self._arbeit is not None:
                raise ForgeFehler(_arbeit_text(self._arbeit))
            if eintrag["zustand"] != ERLEDIGT or not eintrag.get("commit"):
                raise ForgeFehler(tr("Zurücknehmen geht nur bei einer erledigten Nachricht."))
            self._belege(ARBEIT_ZURUECK)
        try:
            projekt = Path(stand.projekt)
            self._pruefe_git_konfiguration(projekt)
            self._pruefe_sauber(projekt)
            if stand.branch:
                self._pruefe_branch(projekt, stand.branch)
        except BaseException:
            self._frei()
            raise
        self._starte(self._lauf_zurueck, "audioscribe-forge-zurueck", projekt, eintrag)

    def _lauf_zurueck(self, projekt: Path, eintrag: dict) -> None:
        meldung, zurueck = None, None
        betreff_, dateien = "", []
        try:
            # 'git revert' kennt kein --no-verify; die Hooks sind über core.hooksPath abgeschaltet.
            self.git(projekt, "revert", "--no-edit", eintrag["commit"])
            zurueck = self.git(projekt, "rev-parse", "HEAD").strip()
            with contextlib.suppress(GitFehler, ForgeFehler):
                betreff_ = self.git(projekt, "log", "-1", "--format=%s", zurueck).strip()
                dateien = [z for z in self.git(projekt, "show", "--name-only", "--format=", zurueck).splitlines() if z]
        except (GitFehler, ForgeFehler) as exc:
            with contextlib.suppress(GitFehler, ForgeFehler):
                self.git(projekt, "revert", "--abort", check=False)
            meldung = tr(
                "Zurücknehmen geht nicht ohne Konflikt – der Stand bleibt unverändert. ({grund})",
                grund=" ".join(str(exc).split())[:300],
            )
        finally:
            with self._lock:
                info = self._info.setdefault(eintrag["id"], _leere_info())
                info["meldung"] = meldung
                if zurueck is not None:
                    eintrag["zustand"] = ZURUECKGENOMMEN
                    eintrag["zurueck"] = zurueck
                    if self._stand is not None:
                        self._speichern()
                        self._vermerke_commit(betreff_, dateien, zurueck, zurueck=True)
                self._arbeit = None

    # --- Kindprozess des Agenten ------------------------------------------------------------

    def _kind(self, auftrag: dict, ziel: dict, grenze: float, ergebnis: dict) -> tuple[int, str | None]:
        """Einen Agentenlauf als Kindprozess ausführen. ``ziel`` bekommt Verlauf (``zeilen``) und
        ``verbrauch``; liefert (Exit-Code, Fehlerzeile). Forge schreibt nichts davon auf die Platte."""
        with self._lock:
            if self._stop or self._ende:
                # „Stop“ kam, bevor das Kind lief: Der Agent startet gar nicht erst.
                return -1, None
        if self._zaehler is not None:
            self._zaehler.beginne(QUELLE_FORGE)
        try:
            proc = subprocess.Popen(  # noqa: S603 - Kommando aus build_forge_argv
                self._argv(auftrag["art"]),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                encoding="utf-8",
                errors="replace",
                env=child_env(),
                start_new_session=True,
            )
        except OSError as exc:
            return -1, tr("Prozessstart fehlgeschlagen: {fehler}", fehler=exc)
        with self._lock:
            self._proc = proc
            if self._stand is not None:
                self._stand.pid = proc.pid
                self._speichern()
            sofort_beenden = self._stop or self._ende
        zeit_um = threading.Event()

        def _grenze() -> None:
            zeit_um.set()
            _beende(proc)

        waechter = threading.Timer(grenze, _grenze)
        waechter.daemon = True
        waechter.start()
        fehler: str | None = None
        try:
            if sofort_beenden:
                _beende(proc)
            else:
                with contextlib.suppress(OSError):
                    assert proc.stdin is not None  # noqa: S101 - Typ-Verengung fuer Optional
                    proc.stdin.write(json.dumps(auftrag, ensure_ascii=False) + "\n")
                    proc.stdin.close()
            assert proc.stdout is not None  # noqa: S101 - Typ-Verengung fuer Optional
            for raw in proc.stdout:
                line = raw.rstrip("\n").rstrip("\r")
                if not line.strip():
                    continue
                if line.startswith(_STATUS_PREFIX):
                    self._nimm_status(line[len(_STATUS_PREFIX) :], ziel)
                    continue
                if line.startswith(_SITZUNG_PREFIX):
                    kennung = line[len(_SITZUNG_PREFIX) :].strip()
                    with self._lock:
                        if self._stand is not None and kennung:
                            # Jede Kennung merken: Zu ihr legt Claude Code eine Sitzungsdatei ab.
                            if auftrag["art"] == ART_NACHRICHT:
                                self._stand.sitzung = kennung
                                liste = self._stand.sitzungen_gespraech
                            else:
                                liste = self._stand.sitzungen_einlesen
                            if kennung not in liste:
                                liste.append(kennung)
                            self._speichern()
                    continue
                if line.startswith(_EINLESEN_PREFIX):
                    with contextlib.suppress(ValueError):
                        ergebnis["einlesen"] = json.loads(line[len(_EINLESEN_PREFIX) :])
                    continue
                if line.startswith(_FEHLER_PREFIX):
                    fehler = line[len(_FEHLER_PREFIX) :].strip()
                art, text = next(((a, line[len(p) :]) for p, a in _ARTEN if line.startswith(p)), ("info", line))
                if art == "agent":
                    # Die Antwort für die Auswertung der Blöcke - auch wenn der Verlauf schon voll ist.
                    ergebnis.setdefault("agent", deque(maxlen=ANTWORT_ZEILEN)).append(text)
                with self._lock:
                    if art == "werkzeug":
                        # Zahl und letzter Schritt - unabhängig von der Obergrenze des Verlaufs.
                        ziel["schritte"] = int(ziel.get("schritte") or 0) + 1
                        ziel["schritt"] = text
                    if len(ziel["zeilen"]) < _MAX_VERLAUF:
                        ziel["zeilen"].append({"art": art, "text": text})
            code = proc.wait()
        finally:
            waechter.cancel()
            with self._lock:
                self._proc = None
        if zeit_um.is_set():
            return code or -1, tr("Zeitgrenze von {min} Minuten überschritten", min=int(grenze // 60))
        return code, fehler

    def _nimm_status(self, roh: str, ziel: dict) -> None:
        try:
            daten = json.loads(roh)
        except ValueError:
            return
        verbrauch = daten.get("verbrauch") if isinstance(daten, dict) else None
        if not isinstance(verbrauch, dict):
            return
        stand = Verbrauch.aus_dict(verbrauch)
        with self._lock:
            ziel["verbrauch"] = stand.als_dict()
        if self._zaehler is not None:
            self._zaehler.setze(QUELLE_FORGE, stand)

    # --- Play -------------------------------------------------------------------------------

    def play(self, befehl: str, index: int | None = None) -> None:
        """Eine Befehlszeile des Moderators im Projektordner starten. Hat der Startbefehl eine Adresse
        und nimmt ihr Port schon Verbindungen an, startet nichts (REQ-21, Kriterium 12f)."""
        zeile = (befehl or "").strip()
        with self._lock:
            stand = self._stand
            if stand is None or stand.zustand != BESTAETIGT:
                raise ForgeFehler(tr("„Play“ gibt es erst, wenn die Startbefehle bestätigt sind."))
            if not zeile:
                raise ForgeFehler(tr("Die Befehlszeile ist leer."))
            if self._play_proc is not None and self._play["exit_code"] is None:
                raise ForgeFehler(tr("Es läuft schon ein Startbefehl – erst stoppen."))
            adresse = ""
            if index is not None and 0 <= index < len(stand.startbefehle):
                adresse = stand.startbefehle[index].get("adresse") or ""
            _pruefe_port(adresse)
            try:
                proc = subprocess.Popen(  # noqa: S602 - die Zeile schreibt und startet nur der Moderator („Play“); sie kommt nie vom Agenten und nie ungesehen aus einer Datei. Dokumentierte Startwege enthalten &&, Umleitungen und vorangestellte Variablen (REQ-17, Kriterium 21)
                    zeile,
                    shell=True,
                    cwd=stand.projekt,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    bufsize=1,
                    encoding="utf-8",
                    errors="replace",
                    env=play_env(),
                    start_new_session=True,
                )
            except (OSError, ValueError) as exc:
                # ValueError: eine Zeile, die sich nicht starten lässt (etwa ein NUL-Zeichen).
                raise ForgeFehler(tr("Prozessstart fehlgeschlagen: {fehler}", fehler=exc)) from exc
            self._play_proc = proc
            self._play = {
                "befehl": zeile,
                "adresse": adresse,
                "exit_code": None,
                "gestartet": _jetzt(),
                "seit": time.time(),  # Wanduhr: die Karte bildet daraus „läuft seit m:ss“
            }
            self._play_log.clear()
            self._play_dropped = 0
            # REQ-21, Kriterium 12e: Endet der Server, ohne den Befehl zu beenden, findet ihn der nächste Start.
            self._play_datei = {"pid": proc.pid, "startzeit": _prozess_startzeit(proc.pid), "befehl": zeile}
            self._schreibe_play_datei()
        self._starte(self._play_lesen, "audioscribe-forge-play", proc)

    def _play_lesen(self, proc: subprocess.Popen[str]) -> None:
        """Ausgabe einsammeln - nur in den Ringpuffer, nie in eine Datei oder ein Protokoll."""
        assert proc.stdout is not None  # noqa: S101 - Typ-Verengung fuer Optional
        with contextlib.suppress(OSError, ValueError):
            for raw in proc.stdout:
                with self._lock:
                    if self._play_proc is not proc:
                        continue
                    if len(self._play_log) == self._play_log.maxlen:
                        self._play_dropped += 1
                    self._play_log.append(raw.rstrip("\n").rstrip("\r"))
        code = proc.wait()
        with self._lock:
            self._loesche_play_datei(proc.pid)
            if self._play_proc is proc:
                self._play["exit_code"] = code

    # --- Starten aus der Souffleur-Karte (REQ-21, Kriterien 12b und 12c) ---------------------------

    def _startangebot(self) -> dict | None:
        """Aufrufer hält den Lock. Der Startbefehl, den die Karte anbietet: der gültige Vorschlag aus
        der jüngsten Nachricht, sonst der zuletzt in die Liste gekommene Startbefehl - nur bei einem
        bestätigten Projekt, sonst ``None``."""
        stand = self._stand
        if stand is None or stand.zustand != BESTAETIGT:
            return None
        if stand.nachrichten:
            juengste = stand.nachrichten[-1]["id"]
            vorschlag = (self._info.get(juengste) or {}).get("vorschlag")
            if vorschlag and not any(b.get("befehl") == vorschlag["befehl"] for b in stand.startbefehle):
                return {
                    "befehl": vorschlag["befehl"],
                    "adresse": vorschlag.get("adresse") or "",
                    "in_liste": False,
                    "nachricht": juengste,
                }
        if stand.startbefehle:
            letzter = stand.startbefehle[-1]
            return {
                "befehl": str(letzter.get("befehl") or ""),
                "adresse": str(letzter.get("adresse") or ""),
                "in_liste": True,
                "nachricht": None,
            }
        return None

    def startangebot(self) -> dict | None:
        """Was die Karte in ``bereit`` zum Starten anbietet: ``befehl`` im Wortlaut, ``adresse`` und
        ob er schon in der Liste steht - ``None``, wenn es nichts anzubieten gibt."""
        with self._lock:
            angebot = self._startangebot()
        return {k: angebot[k] for k in ("befehl", "adresse", "in_liste")} if angebot is not None else None

    def starte_angebot(self, befehl: str) -> None:
        """„Starten“ aus der Karte - ein Klick statt zweier Schritte: Die gezeigte Befehlszeile muss
        genau der angebotene Befehl sein (sonst ``StartGeaendert``, nichts geschieht). Ein noch
        nicht übernommener Vorschlag kommt über ``uebernimm_startbefehl`` in die Liste (das Anheften
        bleibt ``bestaetigt``), gestartet wird über ``play`` - derselbe Weg wie im Forge-Fenster,
        mit denselben Bedingungen (bestätigt; höchstens ein Startbefehl zur Zeit)."""
        with self._lock:
            stand = self._stand
            if stand is None or stand.zustand != BESTAETIGT:
                raise ForgeFehler(tr("„Play“ gibt es erst, wenn die Startbefehle bestätigt sind."))
            angebot = self._startangebot()
            if angebot is None:
                raise ForgeFehler(tr("Es gibt keinen Startbefehl zum Starten."))
            if not isinstance(befehl, str) or befehl != angebot["befehl"]:
                raise StartGeaendert(tr("Der Startbefehl hat sich geändert – bitte die neue Zeile ansehen."))
            if self._play_proc is not None and self._play["exit_code"] is None:
                # Wie bei „Play“ - und bevor ein Vorschlag übernommen wird: Abgelehnt ändert nichts.
                raise ForgeFehler(tr("Es läuft schon ein Startbefehl – erst stoppen."))
            # Ebenso ein belegter Port (Kriterium 12f) - ``play`` prüft unmittelbar vor dem Start noch einmal.
            _pruefe_port(angebot["adresse"])
        if not angebot["in_liste"]:
            self.uebernimm_startbefehl(angebot["nachricht"])
        with self._lock:
            liste = self._stand.startbefehle if self._stand is not None else []
            index = next((i for i in range(len(liste) - 1, -1, -1) if liste[i].get("befehl") == befehl), None)
        try:
            self.play(befehl, index)
        except (ValueError, OSError) as exc:
            # Kein unbehandelter Fehler beim Start: mit Grund ablehnen. Ein eben übernommener Vorschlag
            # bleibt in der Liste - der Moderator hat geklickt.
            raise ForgeFehler(tr("Prozessstart fehlgeschlagen: {fehler}", fehler=exc)) from exc

    def play_kurz(self) -> dict | None:
        """Der laufende bzw. zuletzt gelaufene Startbefehl für die Souffleur-Karte: läuft er, seit
        wann, Exit-Code, Adresse (solange er läuft) und die letzten fünf Zeilen seiner Ausgabe, jede
        auf 200 Zeichen gekürzt. ``None``, solange keiner gestartet wurde. **Nur für die Anzeige:**
        Die Ausgabe geht an keinen KI-Dienst und nicht auf die Platte (REQ-17, Kriterium 23)."""
        with self._lock:
            if self._play["gestartet"] is None:
                return None
            laeuft = self._play_proc is not None and self._play["exit_code"] is None
            zeilen = [_gekuerzt(z, KARTE_ZEILE_MAX) for z in list(self._play_log)[-KARTE_ZEILEN:]]
            return {
                "befehl": self._play["befehl"],
                "laeuft": laeuft,
                "seit": self._play.get("seit"),
                "gestartet": self._play["gestartet"],
                "exit_code": self._play["exit_code"],
                "adresse": self._play["adresse"] if laeuft else "",
                "zeilen": zeilen,
            }

    def play_stop(self) -> None:
        with self._lock:
            proc = self._play_proc
            if proc is None or self._play["exit_code"] is not None:
                raise ForgeFehler(tr("Es läuft kein Startbefehl."))
        self._starte(_beende, "audioscribe-forge-play-stop", proc)

    # --- Ende -------------------------------------------------------------------------------

    def beende(self, timeout: float = 15.0) -> None:
        """Beim Herunterfahren: laufende Kindprozesse beenden. Eine laufende Nachricht bleibt als
        „laeuft“ vermerkt; der nächste Start setzt das Projekt zurück (Kriterium 26)."""
        with self._lock:
            self._ende = True
            procs = [p for p in (self._proc, self._play_proc) if p is not None and p.poll() is None]
            threads = list(self._threads)
        for proc in procs:
            _beende(proc)
        for thread in threads:
            thread.join(timeout)


def _leere_info() -> dict:
    return {
        "text": None,
        "zeilen": [],
        "dateien": [],
        "bilder": [],
        "grund": None,
        "meldung": None,
        "verbrauch": None,
        "im_gespraech": False,
        "build": False,  # Build-Nachricht aus dem Souffleur (REQ-18)
        # REQ-21, nur im Speicher wie der Verlauf:
        "fragen": [],  # nach ``rueckfrage``: höchstens drei Fragen des Agenten
        "ablehnung": None,  # nach ``abgelehnt``: der Grund
        "vorschlag": None,  # Startbefehl aus der Antwort, bis der Moderator ihn übernimmt
        "trotzdem": None,  # nach ``abgelehnt``: Kennung der Nachricht „Trotzdem bauen“ (je Ablehnung eine)
        "trotzdem_von": None,  # diese Nachricht ist ein „Trotzdem bauen“ zu jener
        "ausgewertet": [],  # Namen der Blöcke, die Forge aus der Antwort ausgewertet hat (die Anzeige lässt sie weg)
        "schritte": 0,  # Werkzeugschritte des Laufs - gezählt auch über die Obergrenze des Verlaufs hinaus
        "schritt": None,  # der letzte davon
    }


def _arbeit_text(arbeit: str) -> str:
    return {
        ARBEIT_EINLESEN: tr("Das Einlesen läuft noch."),
        ARBEIT_NACHRICHT: tr("Der Agent bearbeitet gerade eine Nachricht – erst abwarten oder stoppen."),
        ARBEIT_ZURUECK: tr("Eine Änderung wird gerade zurückgenommen."),
        ARBEIT_AUFRAEUMEN: tr("Forge setzt das Projekt nach einem Neustart noch zurück."),
        ARBEIT_ANLEGEN: tr("Forge legt gerade ein neues POC an."),
    }.get(arbeit, arbeit)


def _loesch_meldung(fehler: Sequence[str]) -> str | None:
    if not fehler:
        return None
    return tr(
        "Sitzungsdateien von Claude Code ließen sich nicht löschen ({liste}) – bitte unter ~/.claude/projects nachsehen.",
        liste="; ".join(fehler),
    )


class _Teilweise(str):
    """Ergebnis von ``_setze_zurueck``, wenn nur ein Teil gelang - ein fertiger Satz."""

    __slots__ = ()


def _mit_ruecksetzung(anlass: str, hindernis: str | None) -> str:
    """Grund im Verlauf: der Anlass und - wahrheitsgemäß - ob das Projekt zurückgesetzt ist."""
    if hindernis is None:
        return anlass + " " + tr("Das Projekt ist zurückgesetzt.")
    if isinstance(hindernis, _Teilweise):
        return anlass + " " + hindernis
    return anlass + " " + tr("Das Projekt wurde NICHT zurückgesetzt: {grund}.", grund=hindernis)


def _beende(proc: subprocess.Popen[str]) -> None:
    from audioscribe.ui.runner import _terminate

    with contextlib.suppress(OSError):
        _terminate(proc)


def _pruefe_port(adresse: str) -> None:
    """REQ-21, Kriterium 12f: ``ForgeFehler``, wenn der Port der Adresse eines Startbefehls schon eine
    Verbindung annimmt - ein einzelner Verbindungsversuch mit kurzer Zeitgrenze. Ohne Adresse (oder
    mit einem Port außerhalb von 1 bis 65535) wird nichts geprüft."""
    treffer = _ADRESSE_PORT_RE.match(adresse or "")
    port = int(treffer.group(1)) if treffer else 0
    if not 1 <= port <= 65535:
        return
    try:
        socket.create_connection(("127.0.0.1", port), timeout=PORT_GRENZE_S).close()
    except OSError:
        return  # niemand nimmt an (oder keine Antwort in der Zeitgrenze): der Start darf es versuchen
    raise ForgeFehler(tr("Port {port} ist belegt – dort läuft schon etwas.", port=port))


def _prozess_startzeit(pid: int) -> str | None:
    """Die Startzeit eines Prozesses als Text - nur dazu da, mit einem zweiten Lesen **auf demselben
    Rechner** verglichen zu werden (dieselbe Prozessnummer, aber ein anderer Prozess: andere
    Startzeit). ``None``, wenn es den Prozess nicht gibt oder sich nichts lesen lässt.

    * Linux: Feld 22 aus ``/proc/<pid>/stat`` (Ticks seit dem Hochfahren), dazu die Kennung des
      Hochfahrens - beides ändert sich über die Lebenszeit des Prozesses nicht.
    * sonst (macOS, BSD): ``ps -o lstart=`` mit ``LC_ALL=C``, auf die Sekunde.
    * Windows: nicht gelöst (``None``), wie beim übrig gebliebenen Agenten (``_beende_pid``)."""
    if os.name == "nt":
        return None
    try:
        # Der Name des Programms steht in Klammern und darf selbst Klammern und Leerzeichen enthalten.
        felder = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace").rpartition(")")[2].split()
    except OSError:
        felder = []
    if len(felder) > 19 and felder[19].isdigit():
        try:
            start = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii", errors="replace").strip()
        except OSError:
            start = ""
        return f"proc:{start}:{felder[19]}"
    try:
        lauf = subprocess.run(  # noqa: S603 - festes Kommando
            ["ps", "-p", str(pid), "-o", "lstart="],  # noqa: S607 - festes Kommando aus PATH
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
            env={**os.environ, "LC_ALL": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = " ".join(lauf.stdout.split())
    return f"ps:{text}" if lauf.returncode == 0 and text else None


def _beende_startbefehl(pid: int, startzeit: str) -> None:
    """Einen übrig gebliebenen Startbefehl eines früheren Servers beenden wie „Stop“: erst sanft die
    ganze Prozessgruppe, nach der Zeitgrenze hart (REQ-21, Kriterium 12e).

    **Forge beendet nie einen Prozess, den es nicht selbst gestartet hat:** Es geschieht nur etwas,
    wenn unter der Nummer ein Prozess mit genau der vermerkten Startzeit lebt und er seine
    Prozessgruppe anführt (``play`` startet mit ``start_new_session``) - nie die eigene Gruppe.
    Unter Windows nicht gelöst (bekannte Lücke wie in ``_beende_pid``)."""
    if os.name == "nt" or pid <= 1 or pid == os.getpid():
        return
    try:
        if _prozess_startzeit(pid) != startzeit:
            return
        gruppe = os.getpgid(pid)
        if gruppe != pid or gruppe == os.getpgrp():
            return
        os.killpg(gruppe, signal.SIGTERM)
    except OSError:
        return
    ende = time.monotonic() + PLAY_ENDE_GRENZE_S
    while time.monotonic() < ende:
        try:
            os.killpg(gruppe, 0)
        except OSError:
            return  # in der Gruppe lebt nichts mehr
        if _prozess_startzeit(pid) != startzeit:
            # Der Befehl selbst ist weg. Was von seiner Gruppe noch lebt, hat das sanfte Signal
            # bekommen; hart wird nur beendet, was sich noch sicher zuordnen lässt.
            return
        time.sleep(0.05)
    with contextlib.suppress(OSError):
        if _prozess_startzeit(pid) == startzeit:
            os.killpg(gruppe, signal.SIGKILL)


def _beende_pid(pid: int | None) -> None:
    """Ein übrig gebliebenes Kind eines früheren Servers beenden - nur, wenn die Nummer wirklich
    noch einem Forge-Agenten gehört.

    **Bekannte Lücke unter Windows:** Dort gibt es weder ``ps`` noch Prozessgruppen in dieser
    Form; ein übrig gebliebenes Kind wird nicht gefunden und nicht beendet. Es kann also nach
    einem Absturz des Servers weiter im Projekt schreiben, während der nächste Start zurücksetzt.
    Nicht gelöst (WP-17, Nachtrag 1, Punkt 10)."""
    if not pid or os.name == "nt":
        return
    try:
        os.kill(pid, 0)
        ausgabe = subprocess.run(  # noqa: S603 - festes Kommando
            ["ps", "-p", str(pid), "-o", "command="],  # noqa: S607 - festes Kommando aus PATH
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        ).stdout
        if "forge-agent" in ausgabe:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
    except (OSError, subprocess.SubprocessError):
        pass


# --- Routen -----------------------------------------------------------------------------------


def haenge_routen_an(app, forge: Forge, modus=None) -> None:
    """Die Routen ``/api/forge/…`` in die App hängen (``ui/server.create_app``). ``modus`` ist der
    Forge-Modus (``ui/forge_modus.ForgeModus``, REQ-18): In einer Sitzung im Forge-Modus lehnt er
    Anheften und „Lösen“ ab, und „Lösen“ beendet ihn samt den Wünschen."""
    from fastapi import Body, HTTPException, Query
    from fastapi.responses import JSONResponse

    @app.middleware("http")
    async def _forge_nur_lokal(request, call_next):
        """Forge nimmt nur Anfragen an, deren ``Host``-Kopf dieser Rechner ist (Review-Befund S1:
        die allgemeine Prüfung vergleicht ``Origin`` nur mit ``Host``). Die übrigen Routen des
        Servers bleiben, wie sie sind."""
        pfad = request.url.path
        if pfad.rstrip("/") == "/forge" or pfad.startswith("/api/forge/"):
            port = (request.scope.get("server") or (None, None))[1]
            if not host_erlaubt(request.headers.get("host"), port):
                return JSONResponse(
                    {"detail": tr("Forge nimmt nur Anfragen an 127.0.0.1 oder localhost an.")}, status_code=403
                )
        return await call_next(request)

    def _tu(aktion: Callable[[], object]) -> JSONResponse:
        try:
            wert = aktion()
        except PocEinrichten as exc:
            # Kriterium 6a: keine Ablehnung, sondern die Rückfrage - maschinenlesbar, nichts geschrieben.
            return JSONResponse({"detail": str(exc), "frage": "poc_einrichten", "poc": exc.auskunft}, status_code=409)
        except ForgeFehler as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse({"ok": True, "id": wert if isinstance(wert, str) else None})

    def _text(body: dict, feld: str) -> str:
        wert = body.get(feld)
        if not isinstance(wert, str):
            raise HTTPException(422, tr("Feld „{feld}“ fehlt oder ist kein Text.", feld=feld))
        return wert

    def _text_oder_nichts(body: dict, feld: str) -> str | None:
        return None if body.get(feld) is None else _text(body, feld)

    @app.get("/api/forge/status")
    def api_forge_status(play_offset: int = Query(0, ge=0)):
        return JSONResponse(forge.status(play_offset))

    @app.post("/api/forge/anheften")
    def api_forge_anheften(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        def anheften() -> None:
            projekt = _text(body, "projekt")
            if modus is not None:
                modus.pruefe_anheften(projekt)
            forge.anheften(projekt, _text_oder_nichts(body, "wiki"), einrichten=body.get("einrichten") is True)

        return _tu(anheften)

    @app.post("/api/forge/poc")
    def api_forge_poc(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        """„Neues POC“ (REQ-21): Ordner, Git-Repo und ``CLAUDE.md`` anlegen und sofort anheften."""

        def anlegen() -> None:
            ort, name = _text(body, "ort"), _text(body, "name")
            if modus is not None:
                modus.pruefe_anheften(str(Path(ort.strip() or ".").expanduser() / name))
            forge.neues_poc(ort, name)

        return _tu(anlegen)

    @app.get("/api/forge/poc-regeln")
    def api_forge_poc_regeln():
        return JSONResponse(forge.poc_regeln())

    @app.post("/api/forge/poc-regeln")
    def api_forge_poc_regeln_setzen(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        return _tu(lambda: forge.setze_poc_regeln(_text(body, "text")))

    @app.post("/api/forge/poc-regeln/zuruecksetzen")
    def api_forge_poc_regeln_zuruecksetzen():
        return _tu(forge.poc_regeln_zuruecksetzen)

    @app.post("/api/forge/startbefehl")
    def api_forge_startbefehl(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        """„Als Startbefehl übernehmen“: der Vorschlag aus der Antwort zu dieser Nachricht."""
        return _tu(lambda: forge.uebernimm_startbefehl(_text(body, "id")))

    @app.post("/api/forge/trotzdem")
    def api_forge_trotzdem(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        """„Trotzdem bauen“ an einer abgelehnten Nachricht im Forge-Fenster."""
        return _tu(lambda: forge.trotzdem(_text(body, "id")))

    @app.post("/api/forge/einlesen")
    def api_forge_einlesen():
        """„Neu einlesen“ (REQ-18, Kriterium 8): das angeheftete Projekt neu lesen lassen."""
        return _tu(forge.neu_einlesen)

    @app.post("/api/forge/aendern")
    def api_forge_aendern(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        return _tu(
            lambda: forge.aendern(
                _text_oder_nichts(body, "zusammenfassung"), body.get("startbefehle"), body.get("bestandsbild")
            )
        )

    @app.post("/api/forge/bestaetigen")
    def api_forge_bestaetigen():
        return _tu(forge.bestaetigen)

    @app.post("/api/forge/loesen")
    def api_forge_loesen(body: dict | None = Body(None)):  # noqa: B008 - FastAPI liest den Rumpf so
        """``aufgehobenes: true`` (das Kreuz im Fenster) löscht auch das Aufgehobene dieses Projekts."""

        def loesen() -> None:
            if modus is not None:
                modus.pruefe_loesen()
            forge.loesen(aufgehobenes=bool(body) and body.get("aufgehobenes") is True)
            if modus is not None:
                modus.nach_loesen()

        return _tu(loesen)

    @app.post("/api/forge/run")
    def api_forge_run(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        bilder = body.get("bilder")
        if bilder is not None and not (isinstance(bilder, list) and all(isinstance(b, str) for b in bilder)):
            raise HTTPException(422, tr("Feld „{feld}“ fehlt oder ist kein Text.", feld="bilder"))
        return _tu(lambda: forge.run(_text(body, "text"), bilder))

    @app.post("/api/forge/stop")
    def api_forge_stop():
        return _tu(forge.stop)

    @app.post("/api/forge/neu")
    def api_forge_neu():
        return _tu(forge.neues_gespraech)

    @app.post("/api/forge/zuruecknehmen")
    def api_forge_zuruecknehmen(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        return _tu(lambda: forge.zuruecknehmen(_text(body, "id")))

    @app.post("/api/forge/play")
    def api_forge_play(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        index = body.get("index")
        return _tu(lambda: forge.play(_text(body, "befehl"), index if type(index) is int else None))

    @app.post("/api/forge/play/stop")
    def api_forge_play_stop():
        return _tu(forge.play_stop)


__all__ = [
    "ABGEBROCHEN",
    "ABGELEHNT",
    "BESTAETIGT",
    "EINLESEN",
    "ERLEDIGT",
    "GESCHEITERT",
    "LAEUFT",
    "OHNE_AENDERUNG",
    "RUECKFRAGE",
    "UNBESTAETIGT",
    "ZURUECKGENOMMEN",
    "Forge",
    "ForgeFehler",
    "PocEinrichten",
    "StartGeaendert",
    "build_forge_argv",
    "haenge_routen_an",
    "ohne_bloecke",
    "play_env",
]
