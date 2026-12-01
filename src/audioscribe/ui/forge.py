"""Forge (REQ-17): ein Code-Projekt anheften, im Gespräch von einem Agenten ändern lassen,
Startbefehle selbst starten („Play“).

* **Ein angeheftetes Projekt zur Zeit.** Auf der Platte (``<config_dir>/forge/forge.json``,
  atomar) steht nur, was „Zurücknehmen“ und ein Neustart brauchen: Ordner, Zusammenfassung,
  Startbefehle, Zustand, Branch, Kennung der Claude-Sitzung und je Nachricht Kennung, Zustand,
  Commit, Stand davor, Zeit. **Forge selbst schreibt** den Wortlaut von Nachrichten und
  Antworten, den Verlauf der Werkzeugaufrufe und die Ausgabe von Startbefehlen **nie auf die
  Platte** - bei Forge leben sie im Speicher des Servers. Das gilt nur für Forge: Claude Code
  legt seine Sitzung selbst ab, außerhalb von Forge.
* **Zurückgesetzt wird nur, was Forge gehört:** ``reset --hard`` und ``clean`` laufen nur, wenn
  ``HEAD`` auf dem Forge-Branch und genau auf dem Stand vor der Nachricht steht. Sonst fasst
  Forge das Projekt nicht an und sagt das im Grund.
* **Git führt der Server aus, nie der Agent**, und immer ohne Hooks (ADR-014: kein Code läuft,
  den der Agent geschrieben hat). Nie ``push``, ``fetch``, ``pull`` oder ``remote``.
* **Der Agent läuft je Lauf als eigener Kindprozess** (``audioscribe forge-agent``); den Auftrag
  bekommt er als JSON-Zeile auf stdin. Folgenachrichten setzen dieselbe Claude-Sitzung fort.
* **„Play“** startet eine Befehlszeile des Moderators über die Shell im Projektordner; die
  Ausgabe bleibt im Speicher (letzte 2.000 Zeilen) und geht an keinen KI-Dienst.
* **Die Aufnahme hat Vorrang:** kein gemeinsamer Zustand und keine gemeinsame Sperre mit dem
  ``LiveRunner``. Agentenläufe und alles, was nach dem Start einer Aktion geschieht (Commit,
  Zurücksetzen, Zurücknehmen), laufen in eigenen Threads; jeder Git-Aufruf hat eine Zeitgrenze.

Reine Standardbibliothek plus ``ui.jobs``/``ui.runner`` - das Agentenpaket wird nur im Kind
geladen (Variante cloud-compliant).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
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
NACHRICHT: tuple[str, ...] = (LAEUFT, ERLEDIGT, OHNE_AENDERUNG, GESCHEITERT, ABGEBROCHEN, ZURUECKGENOMMEN)

# Was der Server gerade für Forge tut (höchstens eines zur Zeit).
ARBEIT_EINLESEN = "einlesen"
ARBEIT_NACHRICHT = "nachricht"
ARBEIT_ZURUECK = "zuruecknehmen"
ARBEIT_AUFRAEUMEN = "aufraeumen"

DATEI = "forge.json"
MAX_BILDER = 5  # REQ-17, Kriterium 20
PLAY_ZEILEN = 2000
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
_PLAY_OHNE = frozenset({"UV_PROJECT_ENVIRONMENT", "VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH"})
_GIT_OHNE = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")


class ForgeFehler(Exception):  # noqa: N818 - deutsche Benennung: Fehler statt Error
    """Eine Aktion wird mit Grund abgelehnt; geändert wurde nichts."""


class GitFehler(Exception):  # noqa: N818 - deutsche Benennung: Fehler statt Error
    def __init__(self, argv: Sequence[str], ausgabe: str) -> None:
        super().__init__(ausgabe.strip() or " ".join(argv))
        self.argv = list(argv)


def _jetzt() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _atomar(pfad: Path, text: str) -> None:
    """Atomar schreiben über eine Zwischendatei im selben Ordner (Muster ``souffleur/auswertung._atomar``)."""
    fd, tmp = tempfile.mkstemp(dir=pfad.parent, prefix=f".{pfad.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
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


def pruefe_einlesen(daten: object) -> tuple[str, list[dict]] | None:
    """Ergebnis des Einlesens prüfen: (Zusammenfassung, Startbefehle) - ``None``, wenn es nicht
    die verlangte Form hat."""
    if not isinstance(daten, dict):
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
    return zusammenfassung.strip(), sauber


def pruefe_startbefehle(befehle: object) -> list[dict]:
    """Vom Moderator bearbeitete Startbefehle; ``ForgeFehler`` mit Grund, wenn einer nicht passt."""
    if not isinstance(befehle, list):
        raise ForgeFehler(tr("Die Startbefehle sind keine Liste."))
    sauber: list[dict] = []
    for b in befehle:
        befehl = str((b or {}).get("befehl") or "").strip() if isinstance(b, dict) else ""
        if not befehl or "\n" in befehl:
            raise ForgeFehler(tr("Ein Startbefehl ist leer oder mehrzeilig."))
        adresse = str(b.get("adresse") or "").strip()
        if adresse and not _ADRESSE_RE.match(adresse):
            raise ForgeFehler(
                tr("Adresse „{adresse}“ passt nicht – erwartet wird http://127.0.0.1:<Port>.", adresse=adresse)
            )
        sauber.append({"befehl": befehl, "fundstelle": str(b.get("fundstelle") or "").strip(), "adresse": adresse})
    return sauber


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
    ) -> None:
        """``live_sitzung`` nennt den Ordner der **laufenden** Live-Sitzung, sonst ``None``.
        ``starten=False``: nur den Stand laden, nichts aufräumen (Variante cloud-compliant)."""
        self.basis = Path(basis)
        self._zaehler = zaehler
        self._argv = argv_builder
        self._live_sitzung = live_sitzung or (lambda: None)
        self._lock = threading.Lock()
        self._stand: Stand | None = None
        self._arbeit: str | None = None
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
        self._play: dict = {"befehl": "", "adresse": "", "exit_code": None, "gestartet": None}
        self._play_log: deque[str] = deque(maxlen=PLAY_ZEILEN)
        self._play_dropped = 0
        self._laden(starten)

    # --- Persistenz -------------------------------------------------------------------------

    @property
    def datei(self) -> Path:
        return self.basis / DATEI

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
        self._info.clear()
        self._einlesen = {"zeilen": [], "verbrauch": None}
        self._bild_basis.clear()
        self._bilder_gespraech.clear()
        self._gespraech_offen = False
        shutil.rmtree(self.basis, ignore_errors=True)

    def _laden(self, starten: bool) -> None:
        try:
            daten = json.loads(self.datei.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        stand = Stand.aus_dict(daten)
        if stand is None:
            return
        self._stand = stand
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
            stand.pid = None
            self._speichern()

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
        # Ab hier zählt ein „Stop“ - auch wenn das Kind noch nicht gestartet ist.
        self._stop = False

    def _frei(self) -> None:
        with self._lock:
            self._arbeit = None

    def warte(self, timeout: float = 20.0) -> bool:
        """Für Tests: bis Forge nichts mehr tut (Agent, Git)."""
        import time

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

    def anheften(self, projekt_raw: str, wiki_raw: str | None = None) -> None:
        """Ordner prüfen (Git, sauber) und das Einlesen starten. Lehnt mit Grund ab, ohne etwas
        zu schreiben."""
        with self._lock:
            if self._stand is not None:
                raise ForgeFehler(tr("Es ist schon ein Projekt angeheftet – erst lösen."))
            self._belege(ARBEIT_EINLESEN)
        try:
            projekt = self._pruefe_ordner(projekt_raw)
            wiki = None
            if wiki_raw and wiki_raw.strip():
                wiki = Path(wiki_raw.strip()).expanduser()
                if not wiki.is_absolute() or not wiki.is_dir():
                    raise ForgeFehler(tr("Der Wiki-Ordner ist kein Ordner: {pfad}", pfad=wiki))
                wiki = wiki.resolve()
            stand = Stand(projekt=str(projekt), wiki=str(wiki) if wiki is not None else None)
            with self._lock:
                self._stand = stand
                self._meldung = None
                self._einlesen = {"zeilen": [], "verbrauch": None}
                self._speichern()
        except BaseException:
            self._frei()
            raise
        self._starte(self._lauf_einlesen, "audioscribe-forge-einlesen")

    def _pruefe_ordner(self, roh: str) -> Path:
        pfad = Path((roh or "").strip()).expanduser()
        if not (roh or "").strip() or not pfad.is_absolute() or not pfad.is_dir():
            raise ForgeFehler(tr("Der Ordner fehlt: {pfad}", pfad=roh))
        pfad = pfad.resolve()
        try:
            wurzel = self.git(pfad, "rev-parse", "--show-toplevel").strip()
        except GitFehler as exc:
            raise ForgeFehler(tr("Der Ordner ist kein Git-Repo: {pfad}", pfad=pfad)) from exc
        if not wurzel or Path(wurzel).resolve() != pfad:
            raise ForgeFehler(
                tr("Der Ordner ist nicht die Wurzel eines Git-Repos (die liegt in {wurzel}).", wurzel=wurzel)
            )
        # Vor jedem Git-Aufruf, der Dateien anfasst: Filter und Ähnliches liefen sonst schon bei 'status'.
        self._pruefe_git_konfiguration(pfad)
        try:
            self.git(pfad, "rev-parse", "--verify", "-q", "HEAD")
        except GitFehler as exc:
            raise ForgeFehler(tr("Das Git-Repo hat noch keinen Commit.")) from exc
        self._pruefe_sauber(pfad)
        return pfad

    def _lauf_einlesen(self) -> None:
        with self._lock:
            stand = self._stand
        if stand is None:
            self._frei()
            return
        ergebnis: dict = {}
        grund: str | None = None
        try:
            auftrag = {"art": ART_EINLESEN, "projekt": stand.projekt, "wiki": stand.wiki}
            code, fehler = self._kind(auftrag, self._einlesen, EINLESEN_GRENZE_S, ergebnis)
            geprueft = pruefe_einlesen(ergebnis.get("einlesen"))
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
                    if grund is not None or self._stand is None:
                        # Nichts bleibt angeheftet.
                        rest = self._vergiss()
                        self._meldung = " ".join(t for t in (grund, rest) if t) or None
                    else:
                        assert geprueft is not None  # noqa: S101 - Typ-Verengung: ohne Grund gibt es ein Ergebnis
                        self._stand.zusammenfassung, self._stand.startbefehle = geprueft
                        self._stand.zustand = UNBESTAETIGT
                        # Die Einlese-Sitzung wird nie fortgesetzt: Ihre Datei geht sofort.
                        reste = loesche_claude_sitzungen(self._stand.projekt, self._stand.sitzungen_einlesen)
                        self._stand.sitzungen_alt += [f.split(":", 1)[0] for f in reste]
                        self._stand.sitzungen_einlesen = []
                        self._meldung = _loesch_meldung(reste)
                        self._stand.pid = None
                        self._speichern()
                self._stop = False
                self._arbeit = None

    def aendern(self, zusammenfassung: str | None, startbefehle: object) -> None:
        """Zusammenfassung berichtigen, Startbefehle ändern - danach wieder ``unbestaetigt``."""
        sauber = pruefe_startbefehle(startbefehle)
        with self._lock:
            stand = self._stand
            if stand is None or stand.zustand == EINLESEN:
                raise ForgeFehler(tr("Es ist kein eingelesenes Projekt angeheftet."))
            if self._arbeit is not None:
                raise ForgeFehler(_arbeit_text(self._arbeit))
            if zusammenfassung is not None:
                stand.zusammenfassung = zusammenfassung.strip()
            stand.startbefehle = sauber
            stand.zustand = UNBESTAETIGT
            self._speichern()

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

    def loesen(self) -> None:
        """Anheften samt Gespräch entfernen; Projekt und Sitzungsordner bleiben unberührt."""
        with self._lock:
            if self._stand is None:
                raise ForgeFehler(tr("Es ist kein Projekt angeheftet."))
            if self._arbeit == ARBEIT_EINLESEN:
                einlesen = True
            elif self._arbeit is not None:
                raise ForgeFehler(_arbeit_text(self._arbeit))
            else:
                einlesen = False
                play = self._play_proc if self._play["exit_code"] is None else None
                self._meldung = self._vergiss()
                # Auch die gehaltene Ausgabe des letzten Startbefehls gehört zum Anheften.
                self._play_proc = None
                self._play = {"befehl": "", "adresse": "", "exit_code": None, "gestartet": None}
                self._play_log.clear()
                self._play_dropped = 0
        if einlesen:
            self.stop()  # Zustandsdiagramm: einlesen -> Ende („gelöst“)
        elif play is not None:
            self._starte(_beende, "audioscribe-forge-play-stop", play)

    # --- Gespräch ---------------------------------------------------------------------------

    def run(self, text: str, bilder: Sequence[str] | None = None) -> str:
        """Eine Nachricht senden. Lehnt mit Grund ab; sonst läuft der Agent, und die Kennung der
        Nachricht kommt zurück."""
        text = (text or "").strip()
        if not text:
            raise ForgeFehler(tr("Bitte eine Nachricht eingeben."))
        with self._lock:
            stand = self._stand
            if stand is None or stand.zustand != BESTAETIGT:
                raise ForgeFehler(tr("„Run“ gibt es erst, wenn die Startbefehle bestätigt sind."))
            self._belege(ARBEIT_NACHRICHT)
        try:
            projekt = Path(stand.projekt)
            # Die Konfiguration kann sich seit dem Anheften geändert haben.
            self._pruefe_git_konfiguration(projekt)
            self._pruefe_sauber(projekt)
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
            with self._lock:
                stand.branch = branch
                stand.nachrichten.append(eintrag)
                self._info[eintrag["id"]] = {
                    **_leere_info(),
                    "text": text,
                    "bilder": [b["name"] for b in gewaehlt],
                    "im_gespraech": True,
                }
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
        offen_lassen = False
        verworfen = False  # die Änderungen dieser Antwort wurden zurückgesetzt
        with self._lock:
            branch = self._stand.branch if self._stand is not None else None
        try:
            code, fehler = self._kind(auftrag, info, NACHRICHT_GRENZE_S, {})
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
                zustand = OHNE_AENDERUNG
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
        try:
            # 'git revert' kennt kein --no-verify; die Hooks sind über core.hooksPath abgeschaltet.
            self.git(projekt, "revert", "--no-edit", eintrag["commit"])
            zurueck = self.git(projekt, "rev-parse", "HEAD").strip()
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
                with self._lock:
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
        """Eine Befehlszeile des Moderators im Projektordner starten."""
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
            except OSError as exc:
                raise ForgeFehler(tr("Prozessstart fehlgeschlagen: {fehler}", fehler=exc)) from exc
            self._play_proc = proc
            self._play = {"befehl": zeile, "adresse": adresse, "exit_code": None, "gestartet": _jetzt()}
            self._play_log.clear()
            self._play_dropped = 0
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
            if self._play_proc is proc:
                self._play["exit_code"] = code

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
    }


def _arbeit_text(arbeit: str) -> str:
    return {
        ARBEIT_EINLESEN: tr("Das Einlesen läuft noch."),
        ARBEIT_NACHRICHT: tr("Der Agent bearbeitet gerade eine Nachricht – erst abwarten oder stoppen."),
        ARBEIT_ZURUECK: tr("Eine Änderung wird gerade zurückgenommen."),
        ARBEIT_AUFRAEUMEN: tr("Forge setzt das Projekt nach einem Neustart noch zurück."),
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


def _beende_pid(pid: int | None) -> None:
    """Ein übrig gebliebenes Kind eines früheren Servers beenden - nur, wenn die Nummer wirklich
    noch einem Forge-Agenten gehört.

    **Bekannte Lücke unter Windows:** Dort gibt es weder ``ps`` noch Prozessgruppen in dieser
    Form; ein übrig gebliebenes Kind wird nicht gefunden und nicht beendet. Es kann also nach
    einem Absturz des Servers weiter im Projekt schreiben, während der nächste Start zurücksetzt.
    Nicht gelöst (WP-17, Nachtrag 1, Punkt 10)."""
    import signal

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


def haenge_routen_an(app, forge: Forge) -> None:
    """Die Routen ``/api/forge/…`` in die App hängen (``ui/server.create_app``)."""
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
        return _tu(lambda: forge.anheften(_text(body, "projekt"), _text_oder_nichts(body, "wiki")))

    @app.post("/api/forge/aendern")
    def api_forge_aendern(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        return _tu(lambda: forge.aendern(_text_oder_nichts(body, "zusammenfassung"), body.get("startbefehle")))

    @app.post("/api/forge/bestaetigen")
    def api_forge_bestaetigen():
        return _tu(forge.bestaetigen)

    @app.post("/api/forge/loesen")
    def api_forge_loesen():
        return _tu(forge.loesen)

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
    "BESTAETIGT",
    "EINLESEN",
    "ERLEDIGT",
    "GESCHEITERT",
    "LAEUFT",
    "OHNE_AENDERUNG",
    "UNBESTAETIGT",
    "ZURUECKGENOMMEN",
    "Forge",
    "ForgeFehler",
    "build_forge_argv",
    "haenge_routen_an",
    "play_env",
]
