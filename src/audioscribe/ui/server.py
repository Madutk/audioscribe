"""Lokaler Webserver der Oberflaeche: Startseite, Projekte, Live-Sitzung, Aufnahme transkribieren.

Der Server haelt einen aktiven Kontext (``ui/kontext.py``, PRD §21): Startseite, ein geoeffnetes
Projekt, die projektlose Transkription einer Aufnahme, "Sofort aufnehmen" oder die Demo. Ordner,
KI-Modell und Sprache kommen im Projekt aus dem Projekt bzw. den globalen Einstellungen.
``serve(aufnahme=True)`` (``audioscribe ui --aufnahme``, Desktop-Verknuepfung) beginnt im Modus
"Sofort aufnehmen" und startet die Aufnahme mit den gemerkten Geraeten (``ui/sofort.py``).

Optionale Komponente (Extra-Gruppe ``review``): benoetigt ``fastapi`` + ``uvicorn``.
Bindet ausschliesslich an ``localhost`` (NFR-8); kein Upload. An Dateiinhalten liefert der
Server nur zweierlei aus: die Standbilder der eigenen Live-Sitzung und die Vorschau eines
fertigen Transkripts (``/api/transkript``: nur ``transkript(.annotiert).md``, im Projekt nur
aus dessen Sitzungsordner). fastapi/uvicorn werden erst INNERHALB der Funktionen importiert,
damit der Kern-CLI ohne diese Pakete lauffaehig bleibt.

Der Fortschritt wird per Polling geholt (``GET /api/status?offset=N`` liefert Status
UND neue Log-Zeilen in einer Antwort). Das genuegt fuer minutenlange Laeufe, kommt
ohne zweiten Kanal aus und uebersteht ein Neuladen der Seite.
"""

# Bewusst OHNE 'from __future__ import annotations': FastAPI loest String-Annotationen
# nur gegen die Modul-Globals auf. Die Request-Modelle werden hier aber erst INNERHALB
# von create_app() definiert (damit pydantic nicht beim Import gebraucht wird) - als
# String waeren sie unauffindbar und der Body landete faelschlich als Query-Parameter.

import contextlib
import functools
import json
import threading
import time
import webbrowser
from pathlib import Path

from audioscribe import variante
from audioscribe.config import settings
from audioscribe.i18n import tr
from audioscribe.live import llm_wiki
from audioscribe.pipeline.media import probe_duration
from audioscribe.projekt import eingang, einstellungen, modell, wiki_ablage
from audioscribe.projekt.modell import ProjektFehler
from audioscribe.ui import browse, dialog_nativ, jobs, state
from audioscribe.ui import forge_modus as forge_modus_modul
from audioscribe.ui import kontext as kontext_modul
from audioscribe.ui import sofort as sofort_modul
from audioscribe.ui.einarbeitung import Warteschlange
from audioscribe.ui.forge import Forge, haenge_routen_an
from audioscribe.ui.runner import AnalyseRunner, BatchRunner, LiveRunner
from audioscribe.verbrauch import QUELLE_MITDENKER, QUELLE_SOUFFLEUR, Zaehler

_STATIC_DIR = Path(__file__).parent / "static"
# Ausgeliefert werden nur diese Dateiarten aus static/ (samt Unterordnern js/, css/).
_STATIC_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
}
# Vorschau eines Transkripts in der Oberflaeche: nur diese beiden Dateien, gedeckelt.
_TRANSKRIPT_DATEIEN = ("transkript.annotiert.md", "transkript.md")
_TRANSKRIPT_MAX = 400_000

# Lebensdauer des Beschleuniger-Probe-Ergebnisses (CUDA/MPS/MLX). Kurz genug, dass ein
# Wechsel der Installation von selbst sichtbar wird; lang genug, dass Seitenaufrufe
# keinen Subprozess kosten.
_CUDA_TTL_S = 120.0
_cuda_cache: tuple[float, dict | None] | None = None


# Umgebungs-Check ('audioscribe doctor --json' als Subprozess): dauert Sekunden (torch-
# Import, Hugging-Face-Anfrage), darum laenger gecacht; der Reiter hat einen Knopf
# "Aktualisieren", der den Cache umgeht.
_ENV_TTL_S = 600.0
_env_cache: tuple[float, list[dict] | None] | None = None


def _environment(*, refresh: bool = False) -> tuple[list[dict] | None, float]:
    """Ergebnis des Umgebungs-Checks samt Zeitstempel (``time.time``), kurz gecacht."""
    global _env_cache
    jetzt = time.monotonic()
    if not refresh and _env_cache is not None and jetzt - _env_cache[0] < _ENV_TTL_S:
        return _env_cache[1], time.time() - (jetzt - _env_cache[0])
    checks = jobs.probe_environment()
    _env_cache = (time.monotonic(), checks)
    return checks, time.time()


def _accelerator() -> dict | None:
    """Beschleuniger-Probe (Wegwerf-Subprozess), kurz gecacht: ``{"cuda", "mps", "backend"}``.

    Die Probe startet Python samt torch-Import und kostet Sekunden - pro Seitenaufruf
    waere das zu teuer. Ein Cache ohne Ablauf haelt aber auch eine laengst geaenderte
    Installation fest: nach 'uv sync --extra cu124' stuende in der Oberflaeche weiter
    'cuda (nicht verfuegbar)', bis jemand den Server neu startet - und niemand vermutet
    die Ursache im Server.
    """
    global _cuda_cache
    jetzt = time.monotonic()
    if _cuda_cache is not None and jetzt - _cuda_cache[0] < _CUDA_TTL_S:
        return _cuda_cache[1]
    wert = jobs.probe_accelerator()
    _cuda_cache = (jetzt, wert)
    return wert


def _cuda() -> bool | None:
    acc = _accelerator()
    return None if acc is None else acc["cuda"]


def _size_mb(path: Path) -> float:
    """Dateigroesse in MB; 0.0, wenn ``stat`` nicht erlaubt ist (Windows-Systemdateien)."""
    try:
        return round(path.stat().st_size / (1024 * 1024), 1)
    except OSError:
        return 0.0


@functools.lru_cache(maxsize=512)
def _duration_cached(path: str, mtime_ns: int, size: int) -> float | None:  # noqa: ARG001 - nur Teil des Cache-Schluessels
    """Gemessene Laufzeit; der Schluessel invalidiert sich bei jeder Dateiaenderung selbst."""
    return probe_duration(Path(path))


def _media_seconds(media: Path, out_dir: Path) -> float | None:
    """Laufzeit einer Datei - moeglichst ohne ffmpeg-Aufruf.

    Fuer bereits transkribierte Dateien steht sie exakt in ``transcript.json`` (dort
    schreibt ``export.transcript_to_dict`` sie hin); erst sonst wird gemessen.
    Achtung Namensfalle: ``transkript.md`` mit k, ``transcript.json`` mit c.
    """
    meta = Path(out_dir) / media.stem / "transcript.json"
    try:
        value = json.loads(meta.read_text(encoding="utf-8")).get("duration_s")
        if isinstance(value, (int, float)) and value > 0:
            return float(value)
    except (OSError, ValueError, AttributeError):
        pass
    try:
        stat = media.stat()
    except OSError:
        return None
    return _duration_cached(str(media), stat.st_mtime_ns, stat.st_size)


def _souffleur_models() -> list[dict]:
    """KI-Modelle fuer den Souffleur mit neutralen Bezeichnungen (kein Produktname in der Oberflaeche)."""
    from audioscribe.souffleur.ki import SOUFFLEUR_MODELS

    labels = (
        tr("Standard (schnell)"),
        tr("Sparsam (am schnellsten)"),
        tr("Stark (langsamer)"),
        tr("Maximal (am langsamsten)"),
    )
    return [{"id": m, "label": labels[i] if i < len(labels) else m} for i, m in enumerate(SOUFFLEUR_MODELS)]


def _remembered_dir(raw: object, fallback: Path) -> str:
    """Gemerkten Ordner uebernehmen - aber nur, wenn er auf diesem Rechner existiert.

    Der Zustand ueberdauert einen Wechsel des Betriebssystems (WSL <-> Windows) und den
    Umzug auf einen anderen Rechner; ein Pfad von dort waere sonst eine Sackgasse, die
    der Nutzer erst von Hand ueberschreiben muesste. Der Ausgangsordner darf fehlen,
    solange sein uebergeordneter Ordner steht - angelegt wird er erst beim Start.
    """
    if not isinstance(raw, str) or not raw.strip():
        return str(fallback)
    path = browse.normalize_path(raw, default=fallback)
    try:
        plausibel = path.is_dir() or path.parent.is_dir()
    except OSError:
        plausibel = False
    return str(path if plausibel else fallback)


def _folder_info(raw: str, *, default: Path, files: bool = False) -> dict:
    """Verzeichnis-Inhalt fuer den Ordner-Dialog (Unterordner + Medien-Uebersicht).

    Mit ``files`` kommen die Mediendateien des Ordners mit - fuer die Dateiauswahl von
    "Aufnahme transkribieren". Ein Dateipfad oeffnet seinen Ordner.
    """
    folder = browse.normalize_path(raw, default=default)
    try:
        if folder.is_file():
            folder = folder.parent
    except OSError:
        pass
    dirs = browse.list_dirs(folder)
    try:
        media = jobs.scan_media(folder)
    except OSError:
        # Die Medien-Zahl ist nur ein Hinweis - sie darf das Blaettern nie blockieren.
        media = []
    return {
        "path": str(folder),
        "parent": None if folder.parent == folder else str(folder.parent),
        "crumbs": [{"name": n, "path": p} for n, p in browse.breadcrumbs(folder)],
        "dirs": [{"name": d.name, "path": str(d)} for d in dirs],
        "media_count": len(media),
        "files": [{"name": m.name, "path": str(m), "mb": _size_mb(m)} for m in media] if files else [],
    }


def inject_theme(html: str) -> str:
    """Gemerktes Design (system/light/dark) und die Sprache der Oberfläche in das <html>-Tag
    schreiben.

    Die Attribute stehen damit schon vor dem ersten Zeichnen - kein Aufblitzen des
    falschen Designs. Die Werte kommen gefiltert aus ``state._clean`` und sind einer von
    ``state.THEMES`` bzw. ``state.UI_SPRACHEN``; sie brauchen kein Escaping.
    """
    gemerkt = state.load_state()
    theme = gemerkt.get("theme", "system")
    sprache = gemerkt.get("ui_sprache", "de")
    return html.replace('<html lang="de">', f'<html lang="{sprache}" data-theme="{theme}">', 1)


def create_app():
    """Baut die FastAPI-App der Oberflaeche (je ein Stapel-, Analyse- und Live-Runner, ein Kontext)."""
    from fastapi import FastAPI, HTTPException, Query, Request
    from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
    from pydantic import BaseModel

    # KI-Verbrauch seit Programmstart: Souffleur bucht je Aufruf, die Analyse meldet ihren Stand.
    zaehler = Zaehler()
    # Einarbeiten ins Wiki: Warteschlange auf der Platte, unabhaengig vom geoeffneten Projekt;
    # nach einem Neustart setzt sie unterbrochene Laeufe fort (ui/einarbeitung.py).
    wiki_jobs = Warteschlange(
        state.state_path().parent / "wiki-einarbeitung", zaehler=zaehler, starten=not variante.aktiv()
    )

    @contextlib.asynccontextmanager
    async def _lebenszyklus(_app):
        yield
        # Laufender Agent endet mit dem Server; der Auftrag bleibt "laeuft" und wird beim
        # naechsten Start in derselben Claude-Sitzung fortgesetzt.
        wiki_jobs.beende()
        # Forge (REQ-17): laufende Kindprozesse (Agent, Startbefehl) enden mit dem Server.
        forge.beende()

    app = FastAPI(title="AudioScribe UI", lifespan=_lebenszyklus)
    app.state.wiki_jobs = wiki_jobs
    runner = BatchRunner()
    analyse = AnalyseRunner(zaehler=zaehler)
    live = LiveRunner()
    kontext = kontext_modul.Kontext()
    # Forge (REQ-17, ui/forge.py): eigener Zustand, eigene Sperre. Von der Live-Sitzung liest es
    # nur den Ordner der laufenden Sitzung (Standbilder).
    # Forge-Modus (REQ-18, ui/forge_modus.py): Die Wünsche liegen in einem eigenen Speicher mit
    # eigener Sperre - der Souffleur legt dort ab und liest dort das Bestandsbild, Forge ruft er nie.
    from audioscribe.souffleur.wuensche import Speicher as WunschSpeicher

    wunsch_speicher = WunschSpeicher()
    forge = Forge(
        state.state_path().parent / "forge",
        zaehler=zaehler,
        live_sitzung=lambda: live.session_dir() if live.laeuft() else None,
        starten=not variante.aktiv(),
        on_bestand=wunsch_speicher.setze_bestandsbild,
    )
    app.state.forge = forge
    modus = forge_modus_modul.ForgeModus(
        forge,
        wunsch_speicher,
        laeuft=live.laeuft,
        souffleur=live.souffleur,
        segment=live.segment,
        pausiert=live.pausiert,
    )
    app.state.forge_modus = modus
    haenge_routen_an(app, forge, modus)
    forge_modus_modul.haenge_routen_an(app, modus)
    # Verknuepfung "Sofort aufnehmen" (ui/sofort.py): Stand des automatischen Starts fuer die
    # Live-Ansicht - laeuft | gestartet | fehler; None, sobald der Nutzer selbst handelt.
    sofort: dict = {"status": None, "fehler": None}

    @app.middleware("http")
    async def _variante_sperre(request: Request, call_next):
        """cloud-compliant: die KI-Analyse (Claude Agent SDK) ist nicht erreichbar. Die Liste der
        Sitzungen (``sources``) bleibt - die Nachbereitung legt damit ohne KI ins Wiki ab."""
        pfad = request.url.path
        gesperrt = (
            (pfad.startswith("/api/agent/") and pfad != "/api/agent/sources")
            or pfad.startswith(("/api/wiki/einarbeiten", "/api/wiki/einarbeitung", "/api/forge/"))
            or pfad == "/forge"  # Forge (REQ-17) braucht Claude - in cloud-compliant gibt es es nicht
        )
        if variante.aktiv() and gesperrt:
            return JSONResponse({"detail": variante.hinweis_analyse()}, status_code=404)
        return await call_next(request)

    # --- Kontext (PRD §21) ----------------------------------------------------------------

    def _projekt():
        return kontext.projekt

    def _eingang_dir() -> Path:
        return eingang.eingang_dir(state.load_state())

    def _ausgabe_dir(raw: str = "") -> Path:
        """Wohin Transkripte gehen: im Projekt der Sitzungsordner, bei "Sofort aufnehmen" der
        Eingangsordner, sonst die Angabe des Clients."""
        p = _projekt()
        if p is not None:
            return p.sitzungen_dir
        if kontext.modus == kontext_modul.MODUS_AUFNAHME:
            return _eingang_dir()
        return browse.normalize_path(raw, default=settings.output_dir)

    def _analysen_dir(raw: str = "") -> Path:
        p = _projekt()
        if p is not None:
            return p.analysen_dir
        return browse.normalize_path(raw, default=settings.agent_output_dir)

    def _eff() -> einstellungen.Effektiv:
        return einstellungen.effektiv(state.load_state(), _projekt())

    def _beschaeftigt() -> str | None:
        if live.laeuft():
            return tr("Es läuft noch eine Live-Sitzung.")
        if analyse.laeuft():
            return tr("Es läuft noch eine KI-Analyse.")
        if runner.laeuft():
            return tr("Es läuft noch eine Transkription.")
        return None

    def _wechsle(modus: str, projekt=None) -> None:
        """Kontext wechseln - nie waehrend eines Laufs. Die Ansichten beginnen danach leer."""
        # Die Demo-Sitzung ist Wegwerfware: "Demo beenden" bricht sie ab, statt zu sperren.
        grund = None if kontext.modus == kontext_modul.MODUS_DEMO else _beschaeftigt()
        if grund:
            raise HTTPException(409, tr("{grund} Bitte erst beenden.", grund=grund))
        try:
            live.reset()
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        analyse.leeren()
        runner.leeren()
        kontext.setze(modus, projekt)
        sofort.update(status=None, fehler=None)

    def _kontext_antwort() -> dict:
        saved = state.load_state()
        p = _projekt()
        return {
            "modus": kontext.modus,
            "projekt": kontext_modul.projekt_dict(p, saved) if p is not None else None,
            "zuletzt": kontext_modul.zuletzt(saved),
            "demo_verfuegbar": kontext_modul.demo_verfuegbar(),
            "unterbrochen": kontext_modul.unterbrochene(saved, p),
            # Aufnahmen ohne Projekt, die noch auf ein Projekt warten
            "eingang": eingang.liste(eingang.eingang_dir(saved)),
            "eingang_dir": str(eingang.eingang_dir(saved)),
            "laeuft": {"live": live.laeuft(), "analyse": analyse.laeuft(), "stapel": runner.laeuft()},
            # Einarbeiten ins Wiki blockiert keinen Kontextwechsel - laeuft im Hintergrund weiter.
            # Vorbelegung des Assistenten: Speicherort fuer den Projektordner und - aus einer
            # Installation von vor den Projekten - ein schon bekanntes Wiki.
            "neu": {
                "speicherort": kontext_modul.vorschlag_speicherort(saved),
                "wiki_dir": saved.get("wiki_dir", "") or settings.wiki_dir,
            },
            "platform": browse.PLATFORM,
            "variante": variante.VARIANTE,
            # Ordnerdialog des Betriebssystems (ui/dialog_nativ.py) - sonst blaettert der Browser.
            "dialog_nativ": dialog_nativ.verfuegbar(),
        }

    class KontextIn(BaseModel):
        modus: str

    class ProjektIn(BaseModel):
        name: str = ""
        wurzel: str = ""  # Projektordner
        sitzungen_dir: str = ""
        wiki_art: str = modell.WIKI_KEINS
        wiki_dir: str = ""  # nur bei wiki_art "vorhanden"
        assets_dir: str = ""
        ki_dienst: str | None = None
        souffleur_model: str | None = None
        agent_model: str | None = None
        sprache: str | None = None
        wiki_speichern: str = modell.WIKI_FRAGEN
        wiki_bilder: bool = True
        wiki_markierungen: bool = False
        wiki_format: str = modell.FORMAT_MEETINGS  # neue Projekte: eine Datei je Meeting unter raw/meetings/

    class PfadIn(BaseModel):
        pfad: str

    class OrdnerDialogIn(BaseModel):
        start: str = ""
        titel: str = ""  # leer = "Ordner wählen" in der Sprache der Oberfläche (dialog_nativ)

    class FelderIn(BaseModel):
        felder: dict

    class WikiWechselnIn(BaseModel):
        pfad: str | None = None  # None/leer = Wiki loesen

    class EinstellungenIn(BaseModel):
        ki_dienst: str | None = None
        souffleur_model: str | None = None
        agent_model: str | None = None
        sprache: str | None = None

    class WikiSpeichernIn(BaseModel):
        sitzung: str
        titel: str = ""
        art: str = ""  # Art des Meetings; leer = die beim Start gewaehlte (sitzung.json)
        bilder: bool = True
        markierungen: bool = False  # Markierungen des Souffleurs (KI-erzeugt) nur auf Wunsch
        immer: bool = False
        # "Speichern unter ...": Basisordner der Ablage. Leer = raw/ des Projekt-Wikis; ein anderer
        # Ordner ist eine freie Ablage (ohne "immer"), die Bilder liegen dann in ihrem assets/.
        raw_basis: str = ""

    class NachbereitungIn(BaseModel):
        workspace: str
        bilder: bool = True

    class SitzungIn(BaseModel):
        sitzung: str

    class ZuordnenIn(BaseModel):
        sitzung: str
        projekt: str  # Projektordner

    class LeitfadenNeuIn(BaseModel):
        hinweis_id: int

    class LeitfadenPunktIn(BaseModel):
        punkt_id: str
        status: str

    class LiveTitelIn(BaseModel):
        sitzung: str
        titel: str = ""

    class LiveStartIn(BaseModel):
        output_dir: str = ""
        # Sitzungstitel (PRD §21): benennt die Sitzung und spaeter den Ordner im Wiki.
        titel: str = ""
        art: str = ""  # Art des Meetings (modell.MEETING_ARTEN) - optional, Pflicht erst beim Speichern
        # Meeting-Vorbereitung (Pfad zu einer .md, ueblich <wiki>/raw/vorbereitung/) - optional.
        leitfaden: str = ""
        # Wiederaufnahme: Ordner einer unterbrochenen Sitzung, die fortgesetzt wird.
        resume: str = ""
        monitor: int = 1
        window: int = 0  # HWND; hat Vorrang vor monitor
        # Geraeteindex | "default" | "none"; die Namen dienen nur dem Merken der Auswahl.
        mic: str = "default"
        loopback: str = "default"
        mic_name: str = ""
        loopback_name: str = ""
        window_label: str = ""
        model: str = "auto"
        language: str = "de"
        device: str = "auto"
        sensitivity: str = "mittel"
        format: str = "jpg-1600"
        zwischenablage: bool = False  # Screenshots aus der Zwischenablage uebernehmen
        partials: bool = True
        speakers: bool = True
        # Vor-Ort-Meeting: mehrere Personen am Mikrofon. Bewusst nicht gemerkt - gilt je Sitzung.
        raum: bool = False
        refine: bool = True
        refine_model: str = "large-v3"
        # Testmodus (FR-64): Transkriptdatei oder Sitzungsordner; leer = echte Aufnahme.
        replay_transcript: str = ""
        replay_speed: float = 1.0
        # Forge-Modus (REQ-18): Die Oberfläche verlangt ihn, wenn ihr Schalter an ist. Maßgeblich
        # ist der Zustand des Servers; hier wird nur abgelehnt, was er nicht erfüllen kann.
        forge: bool = False

    class StateIn(BaseModel):
        input_dir: str | None = None
        output_dir: str | None = None
        agent_output_dir: str | None = None
        model: str | None = None
        language: str | None = None
        device: str | None = None
        diarize: bool | None = None
        frames: bool | None = None
        frame_sensitivity: str | None = None
        frame_format: str | None = None
        theme: str | None = None
        ui_sprache: str | None = None
        # Testmodus (FR-64): Transkript und Tempo schon bei der Auswahl merken, nicht erst beim Start
        replay_transcript: str | None = None
        replay_speed: str | None = None
        # Souffleur (PRD §20)
        wiki_dir: str | None = None
        souffleur_model: str | None = None
        souffleur_aktiv: bool | None = None
        souffleur_sensibel: bool | None = None
        souffleur_mitdenken: bool | None = None
        # Aufnahmen ohne Projekt; leer = Vorgabe im Dokumente-Ordner
        eingang_dir: str | None = None

    class EssenzIn(BaseModel):
        minuten: int = 2

    class SouffleurToggleIn(BaseModel):
        aktiv: bool = True

    class PauseIn(BaseModel):
        pausiert: bool = True

    class ZwischenablageIn(BaseModel):
        """Screenshots aus der Zwischenablage waehrend der Aufnahme uebernehmen oder nicht."""

        an: bool

    class BildquelleIn(BaseModel):
        """Bildquelle waehrend der Aufnahme wechseln (FR-37): wie beim Start, ohne alles andere."""

        monitor: int = 0
        window: int = 0  # HWND; hat Vorrang vor monitor
        window_label: str = ""  # "Prozess – Titel", nur zum Merken

    class StartIn(BaseModel):
        input_dir: str
        output_dir: str
        # Nur Dateinamen, keine Pfade - der Server schneidet sie gegen scan_media().
        files: list[str] = []
        model: str = "large-v3"
        language: str = "de"
        device: str = "auto"
        diarize: bool = True
        frames: bool = False
        frame_sensitivity: str = "mittel"
        frame_format: str = "jpg-1600"

    class AgentStartIn(BaseModel):
        source: str
        name: str
        output_dir: str
        context_text: str = ""
        # Ein Pfad je Eintrag; Windows- und WSL-Schreibweise werden umgesetzt.
        context_files: list[str] = []
        skills: list[str] = []
        model: str = "claude-opus-5"
        bash: bool = True

    @app.middleware("http")
    async def _same_origin_only(request: Request, call_next):
        """Schuetzt vor Zugriffen fremder Seiten im Browser (Loopback-CSRF).

        Jede Webseite im Windows-Browser kann ``127.0.0.1`` erreichen; ohne diese
        Pruefung waere ``/api/browse`` ein Dateisystem-Orakel und ``/api/start``
        fremdausloesbar. Anfragen ohne ``Origin`` (die Seite selbst, curl) passieren.
        """
        origin = request.headers.get("origin")
        if origin:
            host = request.headers.get("host", "")
            if origin not in (f"http://{host}", f"https://{host}"):
                return JSONResponse({"detail": tr("Fremde Herkunft abgelehnt.")}, status_code=403)
        return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return inject_theme((_STATIC_DIR / "index.html").read_text(encoding="utf-8"))

    @app.get("/forge", response_class=HTMLResponse)
    def forge_seite() -> str:
        """Forge (REQ-17): eigenes Browserfenster neben der Hauptoberflaeche."""
        return inject_theme((_STATIC_DIR / "forge.html").read_text(encoding="utf-8"))

    # Nur Stylesheets und Skripte aus static/ (samt js/, css/) - kein Verzeichnis-Mount, und
    # der aufgeloeste Pfad muss unter static/ bleiben. no-cache: der Browser fragt per ETag
    # nach, nach einem Update ist das CSS sofort aktuell.
    @app.api_route("/static/{name:path}", methods=["GET", "HEAD"])
    def static_asset(name: str):
        media = _STATIC_TYPES.get(Path(name).suffix.lower())
        datei = (_STATIC_DIR / name).resolve()
        if media is None or not datei.is_relative_to(_STATIC_DIR.resolve()) or not datei.is_file():
            raise HTTPException(404, tr("Unbekannte Datei."))
        return FileResponse(datei, media_type=media, headers={"Cache-Control": "no-cache"})

    # --- Kontext, Projekte, Einstellungen (PRD §21) ------------------------------------------

    @app.get("/api/kontext")
    def api_kontext():
        return JSONResponse(_kontext_antwort())

    @app.post("/api/kontext")
    def api_kontext_setzen(body: KontextIn):
        """Startseite, "Sofort aufnehmen", "Aufnahme transkribieren" oder Demo waehlen
        (Projekte: /api/projekt/...)."""
        if body.modus not in (
            kontext_modul.MODUS_START,
            kontext_modul.MODUS_DATEI,
            kontext_modul.MODUS_DEMO,
            kontext_modul.MODUS_AUFNAHME,
        ):
            raise HTTPException(400, tr("Unbekannter Modus: {modus}", modus=body.modus))
        if body.modus == kontext_modul.MODUS_DEMO:
            if not kontext_modul.demo_verfuegbar():
                raise HTTPException(400, tr("Die Demo-Daten fehlen (Ordner demo/llm-wiki)."))
            _wechsle(body.modus, kontext_modul.demo_projekt())
        else:
            _wechsle(body.modus)
        return JSONResponse(_kontext_antwort())

    def _projekt_pfade(body: ProjektIn) -> tuple[Path | None, Path | None, Path | None, Path | None]:
        def pfad(raw: str) -> Path | None:
            return browse.normalize_path(raw, default=Path("")) if raw.strip() else None

        return pfad(body.wurzel), pfad(body.wiki_dir), pfad(body.sitzungen_dir), pfad(body.assets_dir)

    @app.post("/api/projekt/pruefen")
    def api_projekt_pruefen(body: ProjektIn):
        """Sofortpruefung des Assistenten: Meldung je Feld, Wiki-Zustand, Vorschlaege fuer die Ordner."""
        from audioscribe.souffleur.wiki import ZUSTAND_OK, pruefe_wiki

        wurzel, wiki_dir, sitzungen, assets = _projekt_pfade(body)
        wiki = modell.wiki_ordner(body.wiki_art, wurzel, wiki_dir)
        vorschlag = modell.vorschlag(wurzel, wiki) if wurzel is not None else {}
        fehler = modell.pruefe(
            name=body.name,
            wurzel=wurzel,
            sitzungen_dir=sitzungen,
            wiki_art=body.wiki_art,
            wiki_dir=wiki_dir,
            assets_dir=assets,
        )
        # Der gewaehlte Projektordner ist selbst ein Wiki (so sahen Projekte frueher aus): der
        # Assistent kann dann "Vorhandenes Wiki verknuepfen" mit diesem Ordner vorbelegen.
        wurzel_ist_wiki = False
        if wurzel is not None:
            try:
                wurzel_ist_wiki = (wurzel / modell.SEITEN_ORDNER).is_dir() and pruefe_wiki(wurzel).zustand == ZUSTAND_OK
            except OSError:
                wurzel_ist_wiki = False
        return JSONResponse(
            {
                "fehler": fehler,
                "wiki": pruefe_wiki(wiki).als_dict()
                if body.wiki_art == modell.WIKI_VORHANDEN and wiki is not None
                else None,
                "vorschlag": vorschlag,
                "pfade": {
                    "wurzel": str(wurzel or ""),
                    "wiki_dir": str(wiki or ""),
                    "sitzungen_dir": str(sitzungen or ""),
                    "assets_dir": str(assets or ""),
                },
                "wurzel_ist_wiki": wurzel_ist_wiki,
            }
        )

    @app.post("/api/projekt/neu")
    def api_projekt_neu(body: ProjektIn):
        wurzel, wiki_dir, sitzungen, assets = _projekt_pfade(body)
        if _beschaeftigt():
            raise HTTPException(409, tr("{grund} Bitte erst beenden.", grund=_beschaeftigt()))
        if wurzel is None or sitzungen is None:
            raise HTTPException(400, tr("Bitte Projektordner und Sitzungsordner angeben."))
        try:
            projekt = modell.lege_an(
                name=body.name,
                wurzel=wurzel,
                sitzungen_dir=sitzungen,
                wiki_art=body.wiki_art,
                wiki_dir=wiki_dir,
                assets_dir=assets,
                ki_dienst=body.ki_dienst,
                souffleur_model=body.souffleur_model,
                agent_model=body.agent_model,
                sprache=body.sprache,
                wiki_speichern=body.wiki_speichern,
                wiki_bilder=body.wiki_bilder,
                wiki_markierungen=body.wiki_markierungen,
                wiki_format=body.wiki_format,
            )
        except ProjektFehler as exc:
            raise HTTPException(400, str(exc)) from exc
        _wechsle(kontext_modul.MODUS_PROJEKT, projekt)
        state.merke_projekt(projekt.wurzel, projekt.name)
        return JSONResponse(_kontext_antwort())

    @app.post("/api/projekt/oeffnen")
    def api_projekt_oeffnen(body: PfadIn):
        if not body.pfad.strip():
            raise HTTPException(400, tr("Bitte einen Projektordner angeben."))
        try:
            projekt = modell.lade(browse.normalize_path(body.pfad, default=Path("")))
        except ProjektFehler as exc:
            text = str(exc)
            if isinstance(exc.__cause__, FileNotFoundError):  # kein AudioScribe-Projekt in diesem Ordner
                text = tr(
                    "{fehler} – bitte den Projektordner wählen (er enthält .audioscribe/; bei älteren Projekten ist "
                    "das der Wiki-Ordner).",
                    fehler=text,
                )
            raise HTTPException(400, text) from exc
        _wechsle(kontext_modul.MODUS_PROJEKT, projekt)
        state.merke_projekt(projekt.wurzel, projekt.name)
        return JSONResponse(_kontext_antwort())

    @app.get("/api/projekt/vorlage")
    def api_projekt_vorlage(pfad: str = Query("")):
        """Einstellungen eines vorhandenen Projekts als Vorlage fuer den Assistenten "Neues
        Projekt" - nur lesen, kein Kontextwechsel."""
        if not pfad.strip():
            raise HTTPException(400, tr("Bitte ein Projekt angeben."))
        try:
            vorlage = modell.lade(browse.normalize_path(pfad, default=Path("")))
        except ProjektFehler as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(kontext_modul.projekt_dict(vorlage, state.load_state(), mit_wiki=False))

    @app.put("/api/projekt")
    def api_projekt_aendern(body: FelderIn):
        """Projekteinstellungen aendern; ``null`` bei KI/Sprache heisst: globale Einstellung."""
        p = _projekt()
        if p is None or p.demo:
            raise HTTPException(409, tr("Kein Projekt geöffnet."))
        felder = dict(body.felder)
        for key in ("sitzungen_dir", "assets_dir", "wiki_dir"):
            if isinstance(felder.get(key), str) and felder[key].strip():
                felder[key] = str(browse.normalize_path(felder[key], default=Path("")))
        if "sitzungen_dir" in felder and _beschaeftigt():
            raise HTTPException(
                409, tr("{grund} Der Sitzungsordner lässt sich erst danach ändern.", grund=_beschaeftigt())
            )
        wiki_geaendert = "wiki_art" in felder or "wiki_dir" in felder
        # Waehrend einer Live-Sitzung darf das Wiki wechseln - der Souffleur liest es sofort ein.
        # Analyse und Transkription haengen am Wiki-Ordner, da bleibt die Sperre.
        if wiki_geaendert and (analyse.laeuft() or runner.laeuft()):
            raise HTTPException(409, tr("{grund} Das Wiki lässt sich erst danach ändern.", grund=_beschaeftigt()))
        try:
            neu = modell.aendere(p, felder)
        except ProjektFehler as exc:
            raise HTTPException(400, str(exc)) from exc
        kontext.setze(kontext_modul.MODUS_PROJEKT, neu)
        state.merke_projekt(neu.wurzel, neu.name)
        if wiki_geaendert:
            _souffleur_wiki(neu.wiki_dir)
        return JSONResponse(_kontext_antwort())

    def _souffleur_wiki(pfad: Path | None) -> None:
        """Laufende Live-Sitzung: dem Souffleur das neue Wiki mitgeben."""
        souffleur = live.souffleur()
        if souffleur is not None and live.laeuft():
            souffleur.wechsle_wiki(pfad)

    @app.post("/api/projekte/vergessen")
    def api_projekt_vergessen(body: PfadIn):
        """Aus der Liste der zuletzt geoeffneten nehmen - die Projektdatei bleibt liegen."""
        state.vergiss_projekt(body.pfad)
        return JSONResponse(_kontext_antwort())

    @app.get("/api/einstellungen")
    def api_einstellungen():
        saved = state.load_state()
        return JSONResponse(_einstellungen_antwort(saved))

    def _einstellungen_antwort(saved: dict) -> dict:
        return {
            "werte": einstellungen.globale(saved),
            "optionen": einstellungen.optionen(saved),
            "hinweis": einstellungen.hinweis(saved),
        }

    @app.post("/api/einstellungen")
    def api_einstellungen_setzen(body: EinstellungenIn):
        """Globale Einstellungen (KI, Sprache) - gelten fuer alle Projekte, die nichts Eigenes setzen."""
        werte = {k: v for k, v in body.model_dump().items() if v is not None}
        for wert in werte.values():
            if not wert.strip() or wert.startswith("-") or not all(c.isalnum() or c in "-_.:[]" for c in wert):
                raise HTTPException(400, tr("Ungültiger Wert: {wert}", wert=wert))
        if "ki_dienst" in werte and (hinweis := variante.pruefe_dienst(werte["ki_dienst"])):
            raise HTTPException(400, hinweis)
        state.save_state(einstellungen.als_state(werte))
        saved = state.load_state()
        return JSONResponse(_einstellungen_antwort(saved))

    @app.get("/api/verbrauch")
    def api_verbrauch():
        """KI-Verbrauch seit Programmstart (Tokens, Preis zu API-Tarifen) - nur Aufrufe, die das
        Haus verlassen; je Quelle die laufende Aktivitaet und die Summe."""
        return JSONResponse(zaehler.snapshot())

    # --- Wiki-Ablage (PRD §21) ----------------------------------------------------------------

    def _in_ordner(raw: str, basis: Path, fehler: str) -> Path:
        ordner = browse.normalize_path(raw, default=Path(""))
        try:
            ok = ordner.is_dir() and ordner.resolve().is_relative_to(basis.resolve())
        except OSError:
            ok = False
        if not ok:
            raise HTTPException(400, f"{fehler}: {raw}")
        return ordner

    def _sitzungsordner(raw: str) -> Path:
        """Sitzungsordner des geoeffneten Projekts - nichts ausserhalb des Projekts."""
        p = _projekt()
        if p is None or p.demo:
            raise HTTPException(409, tr("Kein Projekt geöffnet."))
        return _in_ordner(raw, p.sitzungen_dir, tr("Kein Sitzungsordner dieses Projekts"))

    def _live_sitzungsordner(raw: str) -> Path:
        """Wie ``_sitzungsordner``; bei "Sofort aufnehmen" gilt der Eingangsordner."""
        if kontext.modus == kontext_modul.MODUS_AUFNAHME:
            return _in_ordner(raw, _eingang_dir(), tr("Keine Aufnahme ohne Projekt"))
        return _sitzungsordner(raw)

    def _wiki_ohne_projekt() -> Path | None:
        """Das Wiki bei "Sofort aufnehmen": der Pfad der Installation (Einstellungen). Im Projekt
        gilt er ausdruecklich nicht - dort traegt das Projekt den Pfad oder hat keins."""
        from audioscribe.souffleur.konfig import wiki_pfad

        if kontext.modus != kontext_modul.MODUS_AUFNAHME:
            return None
        pfad = wiki_pfad(state.load_state(), None)
        return pfad if pfad is not None and str(pfad) not in ("", ".") and pfad.is_dir() else None

    def _ablage_vorgabe() -> dict | None:
        """Vorbelegung fuer "Speichern unter ...": raw/ des Projekt-Wikis, ohne Projekt das des
        Wikis aus den Einstellungen - sonst None (der Nutzer waehlt frei)."""
        p = _projekt()
        if p is not None:
            if p.raw_dir is None or p.demo:
                return None
            return {"raw_basis": str(p.raw_dir)}
        wiki = _wiki_ohne_projekt()
        if wiki is None:
            return None
        return {"raw_basis": str(wiki / modell.RAW_ORDNER)}

    def _seiten_dir() -> Path | None:
        """Die Wiki-Seiten, unter die nie geschrieben wird - auch bei freien Zielen."""
        p = _projekt()
        if p is not None:
            return p.seiten_dir
        wiki = _wiki_ohne_projekt()
        return wiki / modell.SEITEN_ORDNER if wiki is not None else None

    @app.post("/api/eingang/zuordnen")
    def api_eingang_zuordnen(body: ZuordnenIn):
        """Aufnahme ohne Projekt in den Sitzungsordner eines Projekts verschieben und das
        Projekt oeffnen."""
        ordner = _in_ordner(body.sitzung, _eingang_dir(), tr("Keine Aufnahme ohne Projekt"))
        if not body.projekt.strip():
            raise HTTPException(400, tr("Bitte ein Projekt wählen."))
        laufend = live.session_dir()
        betrifft_live = laufend is not None and laufend.resolve() == ordner.resolve()
        if betrifft_live and live.laeuft():
            raise HTTPException(409, tr("Diese Sitzung läuft noch – zuordnen lässt sie sich nach dem Stopp."))
        try:
            projekt = modell.lade(browse.normalize_path(body.projekt, default=Path("")))
        except ProjektFehler as exc:
            raise HTTPException(400, str(exc)) from exc
        try:
            eingang.pruefe_sitzung(ordner)
        except ProjektFehler as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        # Erst den Kontext wechseln (prueft, dass nichts laeuft, und laesst die Live-Ansicht los),
        # dann verschieben - so zeigt nichts mehr auf den alten Ordner.
        _wechsle(kontext_modul.MODUS_PROJEKT, projekt)
        state.merke_projekt(projekt.wurzel, projekt.name)
        try:
            ziel = eingang.verschiebe(ordner, projekt)
        except ProjektFehler as exc:
            raise HTTPException(400, str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        except OSError as exc:
            raise HTTPException(400, tr("Verschieben fehlgeschlagen: {fehler}", fehler=exc)) from exc
        return JSONResponse({**_kontext_antwort(), "ziel": str(ziel)})

    def _art(wert: str) -> str:
        """Art des Meetings aus der Oberflaeche: leer oder eine der bekannten."""
        wert = wert.strip().lower()
        if wert and wert not in modell.MEETING_ARTEN:
            raise HTTPException(400, tr("Unbekannte Art des Meetings: {art}", art=wert))
        return wert

    @app.post("/api/wiki/speichern")
    def api_wiki_speichern(body: WikiSpeichernIn):
        """Sitzung als neue Quelle nach raw/ legen, Bilder in den Assets-Ordner; die Markierungen
        des Souffleurs nur auf Wunsch (KI-erzeugt). Mit ``raw_basis`` abseits des Projekt-Wikis
        ist es "Speichern unter ...": dieselbe Ablage in einen freien Ordner, die Bilder in dessen
        ``assets/`` - auch bei "Sofort aufnehmen" ohne Projekt."""
        ordner = _live_sitzungsordner(body.sitzung)
        p = _projekt()
        laufend = live.session_dir() if live.laeuft() else None
        if laufend is not None and laufend.resolve() == ordner.resolve():
            raise HTTPException(409, tr("Diese Sitzung läuft noch – ins Wiki geht sie nach dem Stopp."))
        raw = browse.normalize_path(body.raw_basis, default=Path("")) if body.raw_basis.strip() else None
        # Standard = das Ziel des Projekt-Wikis (nicht angegeben oder genau dieses): strenge Wiki-Ablage.
        standard = (
            p is not None and p.raw_dir is not None and not p.demo and (raw is None or modell.gleich(raw, p.raw_dir))
        )
        if not standard and raw is None:
            if p is not None:
                raise HTTPException(
                    409, tr("Dieses Projekt hat kein Wiki – in den Projekteinstellungen anlegen oder verknüpfen.")
                )
            raise HTTPException(409, tr("Bitte einen Ordner für das Transkript wählen."))
        try:
            if standard:
                ablage = wiki_ablage.speichere_sitzung(
                    ordner,
                    p,
                    titel=body.titel,
                    art=_art(body.art),
                    bilder=body.bilder,
                    markierungen=body.markierungen,
                )
            else:
                ablage = wiki_ablage.speichere_nach(
                    ordner,
                    raw_basis=raw,
                    seiten_dir=_seiten_dir(),
                    titel=body.titel,
                    bilder=body.bilder,
                    markierungen=body.markierungen,
                )
        except (OSError, RuntimeError) as exc:
            raise HTTPException(400, str(exc)) from exc
        antwort = ablage.als_dict()
        if standard and p.wiki_einarbeiten == modell.WIKI_IMMER and not variante.aktiv():
            try:
                antwort["einarbeitung"] = _mit_pfad(_einreihen(p, antwort))
            except ValueError as exc:
                antwort["hinweis"] = str(exc)
        # "Immer" gilt nur fuer die Ablage ins Projekt-Wiki - freie Ziele merkt sich das Projekt nicht.
        if body.immer and standard:
            # Die Ablage ist geschrieben - scheitert nur das Merken von "immer", bleibt es dabei.
            try:
                kontext.setze(
                    kontext_modul.MODUS_PROJEKT,
                    modell.aendere(
                        p,
                        {
                            "wiki_speichern": modell.WIKI_IMMER,
                            "wiki_bilder": body.bilder,
                            "wiki_markierungen": body.markierungen,
                        },
                    ),
                )
            except ProjektFehler as exc:
                antwort["hinweis"] = tr("„Immer speichern“ ließ sich nicht merken: {fehler}", fehler=exc)
        return JSONResponse(antwort)

    @app.post("/api/wiki/speichern-nachbereitung")
    def api_wiki_speichern_nachbereitung(body: NachbereitungIn):
        """Dokumente einer KI-Analyse zur Sitzung ins Wiki legen (als KI-erzeugt gekennzeichnet)."""
        from audioscribe.agent.manifest import load_manifest

        p = _projekt()
        if p is None or p.demo:
            raise HTTPException(409, tr("Kein Projekt geöffnet."))
        if p.wiki_dir is None:
            raise HTTPException(
                409, tr("Dieses Projekt hat kein Wiki – in den Projekteinstellungen anlegen oder verknüpfen.")
            )
        workspace = browse.normalize_path(body.workspace, default=Path(""))
        try:
            ok = workspace.is_dir() and workspace.resolve().is_relative_to(p.analysen_dir.resolve())
        except OSError:
            ok = False
        manifest = load_manifest(workspace) if ok else None
        if manifest is None:
            raise HTTPException(400, tr("Keine Analyse dieses Projekts: {pfad}", pfad=body.workspace))
        sitzung = _sitzungsordner(manifest.quelle)
        try:
            ablage = wiki_ablage.speichere_nachbereitung(
                workspace, p, sitzung, bilder=body.bilder, markierungen=p.wiki_markierungen
            )
        except (OSError, RuntimeError) as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(ablage.als_dict())

    # --- Einarbeiten ins Wiki (Warteschlange, ui/einarbeitung.py) --------------------------

    class EinarbeitenIn(BaseModel):
        sitzung: str = ""  # Sitzungsordner, dessen juengste Ablage eingearbeitet wird
        rohquelle: str = ""  # oder direkt ein Eintrag unter raw/ (Pfad)

    class AntwortIn(BaseModel):
        frage_id: str
        antworten: dict[str, str] | None = None  # None = nicht beantworten

    class NachrichtIn(BaseModel):
        text: str

    def _einreihen(p, ablage: dict) -> dict:
        """Eine Ablage des Projekt-Wikis einreihen; ``ValueError``, wenn sie nicht im Wiki liegt."""
        from audioscribe.souffleur.ki import BACKEND_OLLAMA

        if p.wiki_dir is None:
            raise ValueError(tr("Dieses Projekt hat kein Wiki – in den Projekteinstellungen anlegen oder verknüpfen."))
        ziel = Path(str(ablage.get("ordner") or ""))
        try:
            rel = ziel.resolve().relative_to(p.wiki_dir.resolve()).as_posix()
        except (OSError, ValueError) as exc:
            raise ValueError(tr("Die Ablage liegt nicht im Wiki des Projekts: {pfad}", pfad=ziel)) from exc
        assets = ablage.get("assets")
        eff = _eff()
        return wiki_jobs.einreihen(
            wiki_dir=p.wiki_dir,
            rohquelle=rel,
            seiten_dir=p.seiten_dir,
            assets=Path(str(assets)) if assets else None,
            projekt=p.name,
            titel=str(ablage.get("titel") or ""),
            modell=eff["agent_model"],
            dienst=BACKEND_OLLAMA if eff["ki_dienst"] == BACKEND_OLLAMA else "claude-agent",
        )

    def _mit_pfad(d: dict) -> dict:
        """Absoluter Pfad der Rohquelle - so findet die Oberflaeche den Auftrag zu einer Ablage."""
        return {**d, "pfad": str(Path(d["wiki_dir"]) / d["rohquelle"])}

    @app.post("/api/wiki/einarbeiten")
    def api_wiki_einarbeiten(body: EinarbeitenIn):
        """Eine Sitzung (ihre juengste Ablage im Projekt-Wiki) oder eine Rohquelle einreihen."""
        p = _projekt()
        if p is None or p.demo:
            raise HTTPException(409, tr("Kein Projekt geöffnet."))
        if p.wiki_dir is None or p.raw_dir is None:
            raise HTTPException(
                409, tr("Dieses Projekt hat kein Wiki – in den Projekteinstellungen anlegen oder verknüpfen.")
            )
        if not (p.wiki_dir / "CLAUDE.md").is_file():
            raise HTTPException(409, tr("Im Wiki fehlt CLAUDE.md – ohne Schema kann nicht eingearbeitet werden."))
        if body.sitzung.strip():
            ablage = wiki_ablage.letzte_ablage(_sitzungsordner(body.sitzung), p, auch_freie=False)
            if ablage is None:
                raise HTTPException(
                    409, tr("Diese Sitzung liegt noch nicht im Wiki – bitte zuerst ins Wiki speichern.")
                )
        elif body.rohquelle.strip():
            ziel = browse.normalize_path(body.rohquelle, default=Path(""))
            if not ziel.exists() or not modell.ist_unter(ziel, p.raw_dir) or modell.gleich(ziel, p.raw_dir):
                raise HTTPException(
                    400, tr("Keine Rohquelle unter {ordner}: {pfad}", ordner=p.raw_dir, pfad=body.rohquelle)
                )
            ablage = {"ordner": str(ziel)}
        else:
            raise HTTPException(400, tr("Bitte eine Sitzung oder Rohquelle angeben."))
        try:
            auftrag = _einreihen(p, ablage)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse(_mit_pfad(auftrag))

    @app.get("/api/wiki/einarbeitung")
    def api_wiki_einarbeitung():
        d = wiki_jobs.uebersicht()
        return JSONResponse({**d, "auftraege": [_mit_pfad(e) for e in d["auftraege"]]})

    def _auftrag(auftrag_id: str, fn):  # noqa: ARG001 - Bestand, ungeprüft (REQ-11)
        try:
            return fn()
        except KeyError as exc:
            raise HTTPException(404, tr("Auftrag nicht gefunden.")) from exc
        except (RuntimeError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/wiki/einarbeitung/{auftrag_id}")
    def api_wiki_einarbeitung_detail(auftrag_id: str, offset: int = Query(0, ge=0)):
        return JSONResponse(_mit_pfad(_auftrag(auftrag_id, lambda: wiki_jobs.detail(auftrag_id, offset))))

    @app.post("/api/wiki/einarbeitung/{auftrag_id}/antwort")
    def api_wiki_einarbeitung_antwort(auftrag_id: str, body: AntwortIn):
        _auftrag(auftrag_id, lambda: wiki_jobs.antworte(auftrag_id, body.frage_id, body.antworten))
        return JSONResponse({"ok": True})

    @app.post("/api/wiki/einarbeitung/{auftrag_id}/nachricht")
    def api_wiki_einarbeitung_nachricht(auftrag_id: str, body: NachrichtIn):
        return JSONResponse(_mit_pfad(_auftrag(auftrag_id, lambda: wiki_jobs.nachricht(auftrag_id, body.text))))

    @app.post("/api/wiki/einarbeitung/{auftrag_id}/abbrechen")
    def api_wiki_einarbeitung_abbrechen(auftrag_id: str):
        _auftrag(auftrag_id, lambda: wiki_jobs.abbrechen(auftrag_id))
        return JSONResponse({"ok": True})

    @app.post("/api/wiki/einarbeitung/{auftrag_id}/wiederholen")
    def api_wiki_einarbeitung_wiederholen(auftrag_id: str):
        return JSONResponse(_mit_pfad(_auftrag(auftrag_id, lambda: wiki_jobs.wiederholen(auftrag_id))))

    @app.delete("/api/wiki/einarbeitung/{auftrag_id}")
    def api_wiki_einarbeitung_entfernen(auftrag_id: str):
        _auftrag(auftrag_id, lambda: wiki_jobs.entfernen(auftrag_id))
        return JSONResponse({"ok": True})

    @app.get("/api/transkript")
    def api_transkript(pfad: str = Query("")):
        """Vorschau eines fertigen Transkripts (annotiert bevorzugt) - nur diese eine Datei.
        Im Projekt (und in der Demo) nur aus dem Sitzungsordner des Projekts."""
        ordner = browse.normalize_path(pfad, default=Path(""))
        p = _projekt()
        if p is not None:
            try:
                erlaubt = ordner.resolve().is_relative_to(p.sitzungen_dir.resolve())
            except OSError:
                erlaubt = False
            if not erlaubt:
                raise HTTPException(404, tr("Kein Transkript in diesem Ordner."))
        for name in _TRANSKRIPT_DATEIEN:
            datei = ordner / name
            try:
                if datei.is_file():
                    text = datei.read_text(encoding="utf-8", errors="replace")
                    return JSONResponse(
                        {"datei": str(datei), "text": text[:_TRANSKRIPT_MAX], "gekuerzt": len(text) > _TRANSKRIPT_MAX}
                    )
            except OSError as exc:
                raise HTTPException(400, tr("Transkript nicht lesbar: {fehler}", fehler=exc)) from exc
        raise HTTPException(404, tr("Kein Transkript in diesem Ordner."))

    @app.post("/api/oeffnen")
    def api_oeffnen(body: PfadIn):
        """Ordner im Dateimanager des Systems zeigen (Explorer, Finder). Eine Datei - etwa eine
        Ablage im Meetings-Format - wird in ihrem Ordner markiert gezeigt."""
        import subprocess
        import sys

        ordner = browse.normalize_path(body.pfad, default=Path(""))
        datei = ordner.is_file()
        if not body.pfad.strip() or not (ordner.is_dir() or datei):
            raise HTTPException(400, tr("Ordner nicht gefunden: {pfad}", pfad=body.pfad))
        try:
            if browse.IS_WINDOWS:
                import os

                if datei:
                    subprocess.Popen(["explorer", f"/select,{ordner}"])  # noqa: S603, S607
                else:
                    os.startfile(str(ordner))  # type: ignore[attr-defined]  # noqa: S606
            elif sys.platform == "darwin":
                subprocess.Popen(["open", *(["-R"] if datei else []), str(ordner)])  # noqa: S603, S607
            else:
                subprocess.Popen(["xdg-open", str(ordner.parent if datei else ordner)])  # noqa: S603, S607
        except OSError as exc:
            raise HTTPException(500, tr("Ordner lässt sich nicht öffnen: {fehler}", fehler=exc)) from exc
        return JSONResponse({"ok": True})

    @app.get("/api/defaults")
    def api_defaults():
        # Zuletzt benutzte Werte gewinnen ueber die Config-Defaults.
        chosen = state.merge_defaults(
            {
                "input_dir": str(settings.input_dir),
                "output_dir": str(settings.output_dir),
                "model": settings.whisper_model,
                "language": settings.whisper_language,
                "device": settings.device,
                "diarize": settings.enable_diarization,
                "frames": settings.enable_screens,
                "frame_sensitivity": settings.screen_sensitivity,
                "frame_format": settings.screen_format,
                "theme": "system",
                # Die drei Standardordner pflegt der Reiter "Einstellungen"; der
                # Analyse-Ordner steht darum auch hier, nicht nur in /api/agent/defaults.
                "agent_output_dir": str(settings.agent_output_dir),
            },
            state.load_state(),
        )
        chosen["input_dir"] = _remembered_dir(chosen["input_dir"], settings.input_dir)
        chosen["output_dir"] = _remembered_dir(chosen["output_dir"], settings.output_dir)
        chosen["agent_output_dir"] = _remembered_dir(chosen["agent_output_dir"], settings.agent_output_dir)
        # Im Projekt (und in der Demo) bestimmt das Projekt die Ordner; KI und Sprache kommen
        # aus den Einstellungen (global, vom Projekt ueberschreibbar) statt aus dem letzten Lauf.
        p = _projekt()
        if p is not None:
            chosen["output_dir"] = str(p.sitzungen_dir)
            chosen["agent_output_dir"] = str(p.analysen_dir)
        elif kontext.modus == kontext_modul.MODUS_AUFNAHME:
            chosen["output_dir"] = str(_eingang_dir())
        eff = _eff()
        chosen["language"] = eff["sprache"]
        chosen["souffleur_model"] = eff["souffleur_model"]
        # Im Projekt gilt nur dessen Wiki - ohne Wiki keins, auch nicht das der Installation.
        if p is not None:
            chosen["wiki_dir"] = str(p.wiki_dir) if p.wiki_dir is not None else ""
        else:
            chosen["wiki_dir"] = chosen.get("wiki_dir") or settings.wiki_dir
        chosen.setdefault("souffleur_aktiv", True)
        chosen.setdefault("souffleur_mitdenken", False)
        chosen["souffleur_models"] = _souffleur_models()
        chosen["modus"] = kontext.modus
        acc = _accelerator()  # None = Probe nicht moeglich -> alle Geraete anbieten
        return JSONResponse(
            {
                **chosen,
                "models": list(jobs.WHISPER_MODELS),
                "languages": list(jobs.LANGUAGES),
                "devices": list(jobs.DEVICES),
                "sensitivities": list(jobs.SENSITIVITIES),
                "frame_formats": list(jobs.FRAME_FORMATS),
                "cuda": None if acc is None else acc["cuda"],
                "mps": None if acc is None else acc["mps"],
                "backend": None if acc is None else acc["backend"],
                # Steuert nur den Hinweistext der Oberflaeche: unter Windows werden
                # Pfade nach C:\... umgesetzt, unter WSL nach /mnt/c/...., auf dem Mac
                # bleiben Pfade, wie der Finder sie liefert.
                "platform": browse.PLATFORM,
                "quick_links": [
                    {"label": label, "path": path}
                    for label, path in browse.quick_links(
                        project_root=settings.project_root,
                        input_dir=settings.input_dir,
                        output_dir=settings.output_dir,
                    )
                ],
            }
        )

    @app.get("/api/browse")
    def api_browse(path: str = Query(""), files: bool = Query(False)):
        try:
            return JSONResponse(_folder_info(path, default=settings.input_dir, files=files))
        except (NotADirectoryError, FileNotFoundError) as exc:
            raise HTTPException(400, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, tr("Keine Leseberechtigung fuer: {pfad}", pfad=path)) from exc

    @app.post("/api/dialog/ordner")
    def api_dialog_ordner(body: OrdnerDialogIn):
        """Ordnerdialog des Betriebssystems oeffnen und auf die Wahl warten (Minuten sind erlaubt;
        die Route ist synchron und blockiert nur ihren Thread). ``verfuegbar: false`` heisst: die
        Oberflaeche nimmt ihren eingebauten Dialog."""
        if not dialog_nativ.verfuegbar():
            return JSONResponse({"pfad": None, "verfuegbar": False})
        if not dialog_nativ.sperre.acquire(blocking=False):
            raise HTTPException(409, tr("Es ist schon ein Ordner-Dialog offen."))
        try:
            start = browse.normalize_path(body.start, default=Path("")) if body.start.strip() else None
            pfad = dialog_nativ.waehle_ordner(
                start if start is not None and str(start) not in ("", ".") else None, body.titel
            )
        except dialog_nativ.DialogFehler as exc:
            return JSONResponse({"pfad": None, "verfuegbar": False, "fehler": str(exc)})
        finally:
            dialog_nativ.sperre.release()
        return JSONResponse({"pfad": str(pfad) if pfad is not None else None, "verfuegbar": True})

    @app.get("/api/scan")
    def api_scan(input_dir: str = Query(""), output_dir: str = Query("")):
        """Vorschau: welche Medien liegen im Eingangsordner, welche sind schon fertig?"""
        folder = browse.normalize_path(input_dir, default=settings.input_dir)
        out_dir = _ausgabe_dir(output_dir)
        try:
            media = jobs.scan_media(folder)
        except (NotADirectoryError, FileNotFoundError) as exc:
            raise HTTPException(400, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, tr("Keine Leseberechtigung fuer: {pfad}", pfad=folder)) from exc

        files = [
            {
                "name": m.name,
                "mb": _size_mb(m),
                "seconds": _media_seconds(m, out_dir),
                "done": jobs.is_done(m, out_dir),
            }
            for m in media
        ]
        return JSONResponse(
            {
                "input_dir": str(folder),
                "output_dir": str(out_dir),
                "files": files,
                "count": len(files),
                "open": sum(1 for f in files if not f["done"]),
            }
        )

    @app.post("/api/state")
    def api_state(body: StateIn):
        """Zuletzt benutzte Ordner/Optionen merken (einzige Speicherstelle)."""
        werte = {k: v for k, v in body.model_dump().items() if v is not None}
        if werte.get("eingang_dir", "").strip():
            werte["eingang_dir"] = str(browse.normalize_path(werte["eingang_dir"], default=Path("")))
        state.save_state(werte)
        return JSONResponse({"ok": True})

    @app.get("/api/environment")
    def api_environment(refresh: bool = Query(False)):
        """Karte "Umgebung" im Reiter Einstellungen: die Zeilen von ``audioscribe doctor``.

        Laeuft synchron im Threadpool von FastAPI - die Status-Abfragen der anderen
        Reiter laufen derweil weiter. ``checks`` ist ``null``, wenn der Check selbst
        nicht ausfuehrbar war.
        """
        checks, stamp = _environment(refresh=refresh)
        return JSONResponse(
            {
                "checks": checks,
                "checked_at": time.strftime("%H:%M:%S", time.localtime(stamp)),
            }
        )

    @app.post("/api/start")
    def api_start(body: StartIn):
        if body.device not in jobs.DEVICES:
            raise HTTPException(400, tr("Unbekanntes Geraet: {geraet}", geraet=body.device))
        if not body.model.strip():
            raise HTTPException(400, tr("Kein Modell gewaehlt."))
        if body.frames and body.frame_sensitivity not in jobs.SENSITIVITIES:
            raise HTTPException(400, tr("Unbekannte Empfindlichkeit: {wert}", wert=body.frame_sensitivity))
        if body.frames and body.frame_format not in jobs.FRAME_FORMATS:
            raise HTTPException(400, tr("Unbekanntes Bildformat: {wert}", wert=body.frame_format))

        folder = browse.normalize_path(body.input_dir, default=settings.input_dir)
        out_dir = _ausgabe_dir(body.output_dir)
        try:
            media = jobs.select_files(folder, body.files)
        except (NotADirectoryError, FileNotFoundError) as exc:
            raise HTTPException(400, str(exc)) from exc
        if not media:
            raise HTTPException(400, tr("Keine der gewaehlten Dateien liegt in {ordner}.", ordner=folder))

        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HTTPException(400, tr("Ausgangsordner nicht anlegbar: {fehler}", fehler=exc)) from exc

        opts = jobs.JobOptions(
            input_dir=folder,
            output_dir=out_dir,
            model=body.model.strip(),
            language=body.language.strip() or "de",
            device=body.device,
            diarize=body.diarize,
            frames=body.frames,
            frame_sensitivity=body.frame_sensitivity,
            frame_format=body.frame_format,
        )
        state.save_state(
            {
                "input_dir": str(folder),
                **({} if _projekt() is not None else {"output_dir": str(out_dir)}),
                "model": opts.model,
                "device": opts.device,
                "diarize": opts.diarize,
                "frames": opts.frames,
                "frame_sensitivity": opts.frame_sensitivity,
                "frame_format": opts.frame_format,
            }
        )
        # Laufzeiten VOR dem Start messen - im Runner darf nie gemessen werden, das
        # wuerde den Lesethread hinter dem Lock blockieren.
        durations = {m.name: _media_seconds(m, out_dir) for m in media}
        try:
            runner.start(opts, media, durations=durations)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse({"ok": True, "count": len(media)})

    @app.get("/api/status")
    def api_status(offset: int = Query(0, ge=0)):
        return JSONResponse(runner.snapshot(offset))

    @app.post("/api/cancel")
    def api_cancel():
        runner.cancel()
        return JSONResponse({"ok": True})

    # --- KI-Analyse (PRD §16) -------------------------------------------------

    @app.get("/api/agent/defaults")
    def api_agent_defaults():
        from audioscribe.agent.skills import discover_skills
        from audioscribe.souffleur.ki import modell_fuer

        saved = state.load_state()
        skills = discover_skills(settings.agent_skills_dir)
        known = {s.name for s in skills}
        chosen = saved.get("agent_skills")
        if not isinstance(chosen, list):
            chosen = [n for n in settings.agent_skills if n in known]
        eff = _eff()
        dienst = eff["ki_dienst"]
        return JSONResponse(
            {
                "skills_dir": str(settings.agent_skills_dir),
                "skills": [
                    {"name": s.name, "description": s.description, "selected": s.name in chosen} for s in skills
                ],
                # Modell und Liste passend zum wirksamen KI-Dienst (lokal: Ollama-Tags).
                "dienst": dienst,
                "model": modell_fuer(dienst, eff["agent_model"]),
                "models": list(einstellungen.modelle(dienst, "agent")),
                "output_dir": str(_projekt().analysen_dir)
                if _projekt() is not None
                else _remembered_dir(saved.get("agent_output_dir"), settings.agent_output_dir),
                "bash": saved.get("agent_bash", True),
            }
        )

    @app.get("/api/agent/sources")
    def api_agent_sources(output_dir: str = Query("")):
        """Fertige Transkriptionen im Ausgangsordner der Transkription."""
        folder = _ausgabe_dir(output_dir)
        p = _projekt()
        try:
            if p is not None and not folder.is_dir():  # noqa: SIM108 - if/else bleibt; Ternary waere Umschreiben
                results = []  # neues Projekt: der Sitzungsordner entsteht mit der ersten Sitzung
            else:
                results = jobs.scan_results(folder)
        except (NotADirectoryError, FileNotFoundError) as exc:
            raise HTTPException(400, str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(403, tr("Keine Leseberechtigung fuer: {pfad}", pfad=folder)) from exc
        if p is not None and not p.demo:
            results = _mit_projektstand(results, p)
        return JSONResponse({"output_dir": str(folder), "sources": results})

    def _mit_projektstand(results: list[dict], p) -> list[dict]:
        """Sitzungen des Projekts um Titel, Status, Wiki-Ablagen und Analysen ergaenzen."""
        from audioscribe.agent.manifest import load_manifest

        analysen: dict[str, list[dict]] = {}
        try:
            ordner = sorted(d for d in p.analysen_dir.iterdir() if d.is_dir())
        except OSError:
            ordner = []
        for ws in ordner:
            manifest = load_manifest(ws)
            if manifest is None:
                continue
            index = ws / "INDEX.md"
            analysen.setdefault(Path(manifest.quelle).name, []).append(
                {
                    "name": manifest.name,
                    "workspace": str(ws),
                    "status": manifest.status,
                    "index": str(index) if index.is_file() else None,
                    "ablagen": wiki_ablage.ablagen(ws),
                }
            )
        out = []
        for r in results:
            sitzung = Path(r["path"])
            info: dict = {}
            try:
                info = json.loads((sitzung / "sitzung.json").read_text(encoding="utf-8"))
            except (OSError, ValueError):
                info = {}
            out.append(
                {
                    **r,
                    "titel": str(info.get("titel") or "") if isinstance(info, dict) else "",
                    "art": wiki_ablage.art_der_sitzung(sitzung),
                    "status": str(info.get("status") or "") if isinstance(info, dict) else "",
                    "ablagen": wiki_ablage.ablagen(sitzung),
                    "analysen": analysen.get(sitzung.name, []),
                }
            )
        return out

    @app.post("/api/agent/start")
    def api_agent_start(body: AgentStartIn):
        from audioscribe.agent.material import find_transcript
        from audioscribe.agent.skills import discover_skills

        name = body.name.strip()
        if not name:
            raise HTTPException(400, tr("Bitte einen Prozessnamen angeben."))
        model = body.model.strip()
        # Der Modellname wandert als eigenes argv-Element in den Subprozess; trotzdem
        # nur harmlose Zeichen zulassen, damit die CLI keine Option daraus liest.
        if not model or model.startswith("-") or not all(c.isalnum() or c in "-_.:[]" for c in model):
            raise HTTPException(400, tr("Ungueltiger Modellname: {modell}", modell=body.model))

        source = browse.normalize_path(body.source, default=settings.output_dir)
        try:
            find_transcript(source)
        except FileNotFoundError as exc:
            raise HTTPException(400, str(exc)) from exc

        known = {s.name for s in discover_skills(settings.agent_skills_dir)}
        unknown = [s for s in body.skills if s not in known]
        if unknown:
            raise HTTPException(400, tr("Unbekannte Skills: {skills}", skills=", ".join(unknown)))

        context_files = []
        for raw in body.context_files:
            if not raw.strip():
                continue
            path = browse.normalize_path(raw.strip(), default=settings.project_root)
            if not path.is_file():
                raise HTTPException(400, tr("Kontextdatei nicht gefunden: {pfad}", pfad=raw))
            context_files.append(path)

        out_dir = _analysen_dir(body.output_dir)
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HTTPException(400, tr("Ausgabeordner nicht anlegbar: {fehler}", fehler=exc)) from exc

        opts = jobs.AnalyseOptions(
            source=source,
            name=name,
            output_dir=out_dir,
            context_text=body.context_text,
            context_files=tuple(context_files),
            skills=tuple(body.skills),
            skills_dir=settings.agent_skills_dir,
            model=model,
            bash=body.bash,
            dienst=_eff()["ki_dienst"],
        )
        # Modell und Ordner gehoeren zu den Einstellungen bzw. zum Projekt - gemerkt werden
        # hier nur die Angaben des Laufs (ohne Projekt auch der zuletzt benutzte Ordner).
        state.save_state(
            {
                **({} if _projekt() is not None else {"agent_output_dir": str(out_dir)}),
                "agent_skills": list(body.skills),
                "agent_bash": body.bash,
            }
        )
        try:
            workspace = analyse.start(opts)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        # Ein neuer Lauf in denselben Ordner ersetzt das alte Ergebnis - dessen Vermerk
        # "im Wiki" gilt fuer das neue nicht mehr.
        try:  # noqa: SIM105 - try/except/pass bleibt; contextlib.suppress waere Umschreiben
            (Path(workspace) / wiki_ablage.VERMERK).unlink(missing_ok=True)
        except OSError:
            pass
        return JSONResponse({"ok": True, "workspace": str(workspace)})

    @app.get("/api/agent/status")
    def api_agent_status(offset: int = Query(0, ge=0)):
        return JSONResponse(analyse.snapshot(offset))

    @app.post("/api/agent/cancel")
    def api_agent_cancel():
        analyse.cancel()
        return JSONResponse({"ok": True})

    # --- Live-Transkription (PRD §17) ------------------------------------------

    @app.get("/api/live/defaults")
    def api_live_defaults():
        from audioscribe.live.kommando import inventory

        saved = state.load_state()
        hinweis = ""
        if browse.IS_MAC:
            try:
                from audioscribe.live.berechtigungen import hinweis as perm_hinweis

                hinweis = perm_hinweis()
            except Exception:  # noqa: BLE001 - Hinweis ist Zugabe
                hinweis = ""
        return JSONResponse(
            {
                **inventory(),
                "platform": browse.PLATFORM,
                "loopback_label": (
                    tr("System-Audio (ScreenCaptureKit, Gegenseite)")
                    if browse.IS_MAC
                    else tr("System-Audio (Ausgabe, Gegenseite)")
                ),
                "permission_hint": hinweis,
                "models": list(jobs.LIVE_WHISPER_MODELS),
                "refine_models": list(jobs.WHISPER_MODELS),
                "source": saved.get("live_source", "monitor"),
                "monitor": saved.get("live_monitor", "1"),
                "window": saved.get("live_window", ""),  # "Prozess – Titel", kein HWND
                "mic": saved.get("live_mic", "default"),
                "loopback": saved.get("live_loopback", "default"),
                "model": saved.get("live_model", "auto"),
                "language": _eff()["sprache"],
                "device": saved.get("live_device", settings.device),
                "sensitivity": saved.get("live_sensitivity", settings.screen_sensitivity),
                "format": saved.get("live_format", settings.screen_format),
                "zwischenablage": saved.get("live_zwischenablage", False),
                "partials": saved.get("live_partials", True),
                "speakers": saved.get("live_speakers", True),
                "refine": saved.get("live_refine", True),
                "refine_model": saved.get("live_refine_model", settings.whisper_model),
                # Testmodus (FR-64)
                "replay_transcript": saved.get("replay_transcript", ""),
                "replay_speed": saved.get("replay_speed", "1"),
                "replay_speeds": list(jobs.REPLAY_SPEEDS),
            }
        )

    @app.get("/api/live/monitor/{index}")
    def api_live_monitor(index: int):
        """Vorschaubild eines Monitors fuer die Monitorwahl."""
        from audioscribe.live.screen import preview_jpeg

        try:
            return Response(preview_jpeg(index), media_type="image/jpeg")
        except (ImportError, IndexError) as exc:
            raise HTTPException(404, str(exc)) from exc

    @app.get("/api/live/window/{hwnd}")
    def api_live_window(hwnd: int):
        """Vorschaubild eines Anwendungsfensters; 404 wenn weg oder minimiert."""
        from audioscribe.live.fenster import WindowGone, preview_window_jpeg

        if not 0 < hwnd < 2**32:
            raise HTTPException(404, tr("Kein solches Fenster."))
        try:
            data = preview_window_jpeg(hwnd)
        except (ImportError, RuntimeError, WindowGone) as exc:
            raise HTTPException(404, str(exc)) from exc
        if data is None:
            raise HTTPException(404, tr("Fenster ist minimiert."))
        return Response(data, media_type="image/jpeg")

    @app.get("/api/live/windows")
    def api_live_windows():
        """Nur die Fensterliste - fuer den Aktualisieren-Knopf im Auswahldialog."""
        from audioscribe.live.fenster import list_windows

        try:
            return JSONResponse({"windows": list_windows()})
        except Exception as exc:
            raise HTTPException(500, tr("Fenster nicht lesbar: {fehler}", fehler=exc)) from exc

    def _souffleur_factory(opts: jobs.LiveJobOptions):
        """Souffleur je Sitzung (PRD §20). Konfiguration kommt aus dem Einstellungsstand -
        der Wiki-Pfad wird nur in ``souffleur.konfig`` gelesen (K1)."""
        from audioscribe.souffleur.kern import Souffleur
        from audioscribe.souffleur.ki import BACKEND_CLAUDE, make_ki
        from audioscribe.souffleur.konfig import lade_konfig

        # Forge-Modus (REQ-18): Mit dem Start enden die Wünsche der vorigen Sitzung (außer bei der
        # Wiederaufnahme derselben); ``None`` heißt: diese Sitzung sammelt nicht.
        wuensche = modus.sitzung_beginnt(forge=opts.forge_modus, resume_dir=opts.resume_dir)
        speed = opts.replay_speed if opts.replay_transcript is not None else 1.0
        konfig = lade_konfig(state.load_state(), projekt=_projekt(), speed=speed)
        leitfaden = None
        if opts.leitfaden is not None:
            from audioscribe.souffleur.leitfaden import LeitfadenFehler, lade_datei

            try:
                leitfaden = lade_datei(opts.leitfaden)
                live._append(tr("Leitfaden: {name} ({n} Punkte)", name=opts.leitfaden.name, n=len(leitfaden.punkte)))
            except LeitfadenFehler as exc:  # beim Start schon geprueft - hier nur noch melden
                live._append(tr("Leitfaden nicht lesbar: {fehler}", fehler=exc))
        zaehler.beginne(QUELLE_SOUFFLEUR)
        ki, ki_status = make_ki(
            konfig.backend,
            konfig.modell,
            cache_dir=settings.cache_dir,
            log=live._append,
            on_verbrauch=lambda verbrauch: zaehler.buche(QUELLE_SOUFFLEUR, verbrauch),
        )
        # Der Mitdenker bekommt einen eigenen Dienst, damit sein Verbrauch getrennt erscheint. Mit
        # der lokalen KI läuft er vorerst nicht - dort genügt der eine Dienst für die Statusmeldung.
        zaehler.beginne(QUELLE_MITDENKER)
        mitdenk_ki = None
        if ki is not None and ki.backend == BACKEND_CLAUDE:
            mitdenk_ki, _ = make_ki(
                konfig.backend,
                konfig.modell,
                cache_dir=settings.cache_dir,
                log=live._append,
                on_verbrauch=lambda verbrauch: zaehler.buche(QUELLE_MITDENKER, verbrauch),
            )
        # Die Analyse auf „Build“ (REQ-18) läuft neben dem Abgleich in einem anderen Thread: Mit
        # Claude bekommt sie wie der Mitdenker einen eigenen Dienst - ihr Verbrauch zählt beim
        # Souffleur. Attrappe und lokale KI halten keinen Zustand je Aufruf; dort genügt der eine.
        forge_ki = None
        if wuensche is not None and ki is not None and ki.backend == BACKEND_CLAUDE:
            forge_ki, _ = make_ki(
                konfig.backend,
                konfig.modell,
                cache_dir=settings.cache_dir,
                log=live._append,
                on_verbrauch=lambda verbrauch: zaehler.buche(QUELLE_SOUFFLEUR, verbrauch),
            )
        return Souffleur(
            konfig,
            ki=ki,
            ki_status=ki_status,
            log=live._append,
            leitfaden=leitfaden,
            mitdenk_ki=mitdenk_ki,
            forge=wuensche,
            forge_ki=forge_ki,
        )

    def _leitfaden_pfad(roh: str) -> Path | None:
        """Pfad der Vorbereitung pruefen (400, wenn sie kein brauchbarer Leitfaden ist)."""
        from audioscribe.souffleur.leitfaden import LeitfadenFehler, lade_datei

        if not roh.strip():
            return None
        pfad = browse.normalize_path(roh.strip(), default=Path(""))
        if not pfad.is_file():
            raise HTTPException(400, tr("Leitfaden nicht gefunden: {pfad}", pfad=pfad))
        try:
            lade_datei(pfad)
        except LeitfadenFehler as exc:
            raise HTTPException(400, tr("Leitfaden unbrauchbar: {fehler}", fehler=exc)) from exc
        return pfad

    @app.post("/api/live/start")
    def api_live_start(body: LiveStartIn):
        sofort.update(status=None, fehler=None)  # der Nutzer startet selbst - kein Hinweis mehr
        if body.forge:
            # Der Forge-Stand wird auch in cloud-compliant geladen und ist kein Signal - die Variante
            # wird direkt gefragt (REQ-18, Kriterium 4).
            if variante.aktiv():
                raise HTTPException(409, variante.hinweis_analyse())
            if not modus.an:
                raise HTTPException(409, tr("Der Forge-Modus ist nicht eingeschaltet."))
        return _starte_live(body, forge=modus.an)

    def _starte_live(body: LiveStartIn, *, forge: bool = False):
        """Live-Sitzung starten - fuer den Knopf in der Oberflaeche und den automatischen Start
        der Verknuepfung "Sofort aufnehmen". ``forge``: die Sitzung laeuft im Forge-Modus (REQ-18);
        "Sofort aufnehmen" startet immer ohne."""
        if body.replay_transcript.strip():
            if body.resume.strip():
                raise HTTPException(400, tr("Fortsetzen geht nur mit einer Aufnahme, nicht im Testmodus."))
            return _live_start_replay(body, forge=forge)
        if body.device not in jobs.DEVICES:
            raise HTTPException(400, tr("Unbekanntes Geraet: {geraet}", geraet=body.device))
        if body.sensitivity not in jobs.SENSITIVITIES:
            raise HTTPException(400, tr("Unbekannte Empfindlichkeit: {wert}", wert=body.sensitivity))
        if body.format not in jobs.FRAME_FORMATS:
            raise HTTPException(400, tr("Unbekanntes Bildformat: {wert}", wert=body.format))
        # Alle Werte wandern als argv in den Subprozess - nur harmlose Zeichen zulassen.
        for wert in (body.model, body.refine_model, body.language, body.mic, body.loopback):
            if not wert or wert.startswith("-") or not all(c.isalnum() or c in "-_." for c in wert):
                raise HTTPException(400, tr("Ungueltiger Wert: {wert}", wert=wert))
        # Das HWND wandert als reiner int in argv; 32 Bit sind fuer Fenster-Handles signifikant.
        if body.monitor < 0 or not 0 <= body.window < 2**32:
            raise HTTPException(400, tr("Ungueltige Bildquelle."))
        if not (body.monitor or body.window) and body.mic == "none" and body.loopback == "none":
            raise HTTPException(400, tr("Weder Audio noch Bildquelle gewaehlt."))

        out_dir = _ausgabe_dir(body.output_dir)
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HTTPException(400, tr("Ausgangsordner nicht anlegbar: {fehler}", fehler=exc)) from exc
        resume_dir = _unterbrochene_sitzung(body.resume) if body.resume.strip() else None
        # Beim Fortsetzen gilt der Stand im Sitzungsordner (souffleur-leitfaden.json).
        leitfaden = _leitfaden_pfad(body.leitfaden) if resume_dir is None else None

        opts = jobs.LiveJobOptions(
            output_dir=out_dir,
            titel=body.titel.strip()[:120],
            art=_art(body.art),
            leitfaden=leitfaden,
            resume_dir=resume_dir,
            monitor=0 if body.window else body.monitor,
            window=body.window,
            mic=body.mic,
            loopback=body.loopback,
            model=body.model,
            language=body.language,
            device=body.device,
            frame_sensitivity=body.sensitivity,
            frame_format=body.format,
            zwischenablage=body.zwischenablage,
            partials=body.partials,
            speakers=body.speakers,
            raum=body.raum,
            refine=body.refine,
            refine_model=body.refine_model,
            forge_modus=forge,
        )
        # Bei Fensterwahl den zuletzt gemerkten Monitor stehen lassen.
        gemerkt = {"live_monitor": str(body.monitor)} if body.monitor else {}
        state.save_state(
            {
                **gemerkt,
                "live_source": "window" if body.window else ("monitor" if body.monitor else "none"),
                "live_window": body.window_label.strip()[:200],
                "live_mic": body.mic_name or body.mic,
                "live_loopback": body.loopback_name or body.loopback,
                "live_model": body.model,
                "live_device": body.device,
                "live_sensitivity": body.sensitivity,
                "live_format": body.format,
                "live_zwischenablage": body.zwischenablage,
                "live_partials": body.partials,
                "live_speakers": body.speakers,
                "live_refine": body.refine,
                "live_refine_model": body.refine_model,
            }
        )
        try:
            live.start(opts, souffleur_factory=_souffleur_factory, on_ende=_nach_sitzung)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse({"ok": True})

    # --- Verknuepfung "Sofort aufnehmen" (ui/sofort.py) ----------------------------------------

    def _sofort_vorbereiten() -> None:
        """In den Modus "Aufnahme ohne Projekt" wechseln (409, wenn etwas laeuft) und den
        automatischen Start ankuendigen - die Oberflaeche zeigt ihn, sobald sie laedt."""
        _wechsle(kontext_modul.MODUS_AUFNAHME)
        sofort.update(status="laeuft", fehler=None)

    def _sofort_starten() -> dict:
        """Aufnahme mit den gemerkten Geraeten starten. Laeuft in einem eigenen Thread (die
        Geraete-Bestandsaufnahme dauert) - jeder Fehler wird zum Stand, nie zum Absturz."""
        from audioscribe.live.kommando import inventory

        try:
            body = LiveStartIn(
                **sofort_modul.aus_einstellungen(state.load_state(), inventory(), sprache=_eff()["sprache"])
            )
            _starte_live(body)
            sofort.update(status="gestartet", fehler=None)
            live._append(tr('Automatisch gestartet ueber die Verknuepfung "Sofort aufnehmen".'))
        except HTTPException as exc:
            sofort.update(status="fehler", fehler=str(exc.detail))
        except Exception as exc:  # noqa: BLE001
            sofort.update(status="fehler", fehler=tr("Automatischer Start fehlgeschlagen: {fehler}", fehler=exc))
        return dict(sofort)

    app.state.sofort_vorbereiten = _sofort_vorbereiten
    app.state.sofort_starten = _sofort_starten

    @app.post("/api/aufnahme/sofort")
    def api_aufnahme_sofort():
        """Verknuepfung bei laufendem Server (zweiter Doppelklick): in den Modus wechseln und mit
        den gemerkten Geraeten starten. Laeuft schon eine Aufnahme ohne Projekt, bleibt sie."""
        if kontext.modus == kontext_modul.MODUS_AUFNAHME and live.laeuft():
            return JSONResponse({**_kontext_antwort(), "sofort": {"status": "gestartet", "fehler": None}})
        _sofort_vorbereiten()
        ergebnis = _sofort_starten()
        if ergebnis["status"] == "fehler":
            raise HTTPException(400, ergebnis["fehler"])
        return JSONResponse({**_kontext_antwort(), "sofort": ergebnis})

    def _nach_sitzung(session_dir: Path) -> dict | None:
        """Nachlauf einer Sitzung: immer den LLM-Wiki-Ordner in der Sitzung anlegen; steht das
        Projekt auf "immer speichern", geht sie ausserdem ins Wiki."""
        ergebnis: dict = {}
        try:
            datei = llm_wiki.erzeuge(session_dir)
            ergebnis["llm_wiki"] = str(datei.parent)
            live._append(tr("LLM-Wiki-Ordner angelegt: {ordner}", ordner=datei.parent))
        except (OSError, RuntimeError) as exc:
            live._append(tr("LLM-Wiki-Ordner fehlgeschlagen: {fehler}", fehler=exc))
            ergebnis["llm_wiki_fehler"] = str(exc)
        p = _projekt()
        if p is None or p.demo or p.wiki_dir is None or p.wiki_speichern != modell.WIKI_IMMER:
            return ergebnis
        try:
            ablage = wiki_ablage.speichere_sitzung(
                session_dir, p, bilder=p.wiki_bilder, markierungen=p.wiki_markierungen
            )
        except (OSError, RuntimeError) as exc:
            live._append(tr("Wiki-Ablage fehlgeschlagen: {fehler}", fehler=exc))
            return {**ergebnis, "wiki_fehler": str(exc)}
        live._append(tr("Ins Wiki gespeichert: {ordner}", ordner=ablage.ordner))
        ergebnis = {**ergebnis, "wiki_ablage": ablage.als_dict()}
        if p.wiki_einarbeiten == modell.WIKI_IMMER and not variante.aktiv():
            try:
                auftrag = _einreihen(p, ablage.als_dict())
            except (OSError, ValueError) as exc:
                live._append(tr("Einarbeiten nicht eingereiht: {fehler}", fehler=exc))
            else:
                live._append(tr("Zum Einarbeiten ins Wiki eingereiht: {quelle}", quelle=auftrag["rohquelle"]))
                ergebnis["einarbeitung"] = auftrag
        return ergebnis

    def _unterbrochene_sitzung(raw: str) -> Path:
        """Ordner einer nicht sauber beendeten Sitzung des geoeffneten Projekts."""
        from audioscribe.live import journal

        ordner = _live_sitzungsordner(raw)
        status = journal.lies_status(ordner)
        if status is None or status.get("replay") or status.get("status") not in (journal.LAEUFT, journal.UNTERBROCHEN):
            raise HTTPException(400, tr("Diese Sitzung ist nicht unterbrochen."))
        if journal.lebt(ordner):
            raise HTTPException(409, tr("Die Sitzung läuft noch in einem anderen Prozess."))
        return ordner

    @app.get("/api/live/unterbrochen")
    def api_live_unterbrochen():
        return JSONResponse({"sitzungen": kontext_modul.unterbrochene(state.load_state(), _projekt())})

    @app.post("/api/live/abschliessen")
    def api_live_abschliessen(body: SitzungIn):
        """Unterbrochene Sitzung ohne weitere Aufnahme abschliessen: Transkript aus dem
        Gesicherten schreiben, danach wie gewohnt nachschaerfen."""
        # Abschliessen setzt die Live-Ansicht zurueck - nie, waehrend eine andere Sitzung aufnimmt.
        if live.laeuft():
            raise HTTPException(409, tr("Es läuft gerade eine Live-Sitzung – bitte erst stoppen."))
        ordner = _unterbrochene_sitzung(body.sitzung)
        saved = state.load_state()
        opts = jobs.LiveJobOptions(
            output_dir=ordner.parent,
            resume_dir=ordner,
            monitor=0,
            mic="none",
            loopback="none",
            language=_eff()["sprache"],
            device=saved.get("live_device", settings.device),
            refine=bool(saved.get("live_refine", True)) and (ordner / "audio").is_dir(),
            refine_model=saved.get("live_refine_model", settings.whisper_model),
            forge_modus=modus.an,  # der Abschluss derselben Sitzung behält Modus und Wünsche
        )
        try:
            live.reset()
            live.start(
                opts,
                souffleur_factory=_souffleur_factory,
                on_ende=_nach_sitzung,
                finalize_builder=jobs.build_finalize_argv,
            )
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse({"ok": True})

    @app.post("/api/live/titel")
    def api_live_titel(body: LiveTitelIn):
        """Titel einer beendeten Sitzung nachtraeglich aendern: ``sitzung.json`` und der
        LLM-Wiki-Ordner folgen sofort. Waehrend der Aufnahme schreibt das Kind ``sitzung.json`` -
        dann nicht."""
        from audioscribe.live import journal

        ordner = _live_sitzungsordner(body.sitzung)
        laufend = live.laeuft() and (live.session_dir() or Path()).resolve() == ordner.resolve()
        if laufend or journal.lebt(ordner):
            raise HTTPException(409, tr("Die Sitzung läuft noch – der Titel lässt sich nach dem Ende ändern."))
        if journal.lies_status(ordner) is None:
            raise HTTPException(400, tr("Keine Live-Sitzung: {ordner}", ordner=ordner))
        titel = body.titel.strip()[:120]
        journal.schreibe_status(ordner, titel=titel)
        live.setze_titel(ordner, titel)
        try:
            datei = llm_wiki.erzeuge(ordner)
        except (OSError, RuntimeError) as exc:
            raise HTTPException(500, tr("LLM-Wiki-Ordner fehlgeschlagen: {fehler}", fehler=exc)) from exc
        return JSONResponse({"ok": True, "titel": titel, "llm_wiki": str(datei.parent), "datei": str(datei)})

    @app.post("/api/live/verwerfen")
    def api_live_verwerfen(body: SitzungIn):
        """Unterbrochene Sitzung nicht mehr anbieten - die Dateien bleiben liegen."""
        from audioscribe.live import journal

        ordner = _unterbrochene_sitzung(body.sitzung)
        journal.schreibe_status(ordner, status=journal.VERWORFEN)
        return JSONResponse({"ok": True})

    def _live_start_replay(body: LiveStartIn, *, forge: bool = False):
        """Testmodus (FR-64): Transkript abspielen - ohne Geraete, ohne Nachschaerfen."""
        from audioscribe.live.replay_transkript import finde_transkript

        quelle = browse.normalize_path(body.replay_transcript, default=settings.output_dir)
        try:
            finde_transkript(quelle)
        except FileNotFoundError as exc:
            raise HTTPException(400, str(exc)) from exc
        if not 0 < body.replay_speed <= 100:
            raise HTTPException(400, tr("Tempo muss zwischen 0 und 100 liegen."))
        out_dir = _ausgabe_dir(body.output_dir)
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HTTPException(400, tr("Ausgangsordner nicht anlegbar: {fehler}", fehler=exc)) from exc
        opts = jobs.LiveJobOptions(
            output_dir=out_dir,
            monitor=0,
            mic="none",
            loopback="none",
            refine=False,
            replay_transcript=quelle,
            replay_speed=body.replay_speed,
            titel=body.titel.strip()[:120],
            art=_art(body.art),
            leitfaden=_leitfaden_pfad(body.leitfaden),
            forge_modus=forge,
        )
        state.save_state(
            {"live_source": "transcript", "replay_transcript": str(quelle), "replay_speed": f"{body.replay_speed:g}"}
        )
        try:
            # Ohne Nachlauf: ein abgespieltes Transkript geht nie von selbst ins Wiki.
            live.start(opts, souffleur_factory=_souffleur_factory)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse({"ok": True})

    @app.get("/api/demo/vorgeschichte")
    def api_demo_vorgeschichte():
        """Demo: die Meetings, die schon im Demo-Wiki stehen - Zeitstrahl und Herkunft der Hinweise."""
        if not kontext_modul.demo_verfuegbar():
            raise HTTPException(400, tr("Die Demo-Daten fehlen (Ordner demo/llm-wiki)."))
        return JSONResponse(kontext_modul.demo_vorgeschichte())

    @app.post("/api/demo/start")
    def api_demo_start():
        """Demo (PRD §21): das Test-Meeting gegen das Demo-Wiki abspielen - ein Knopf, sonst nichts.
        Die Sitzung landet im Cache und wird beim naechsten Start ersetzt."""
        import shutil

        p = _projekt()
        if kontext.modus != kontext_modul.MODUS_DEMO or p is None:
            raise HTTPException(409, tr("Die Demo ist nicht geöffnet."))
        if live.laeuft():
            raise HTTPException(409, tr("Die Demo läuft bereits."))
        try:
            live.reset()
            shutil.rmtree(p.sitzungen_dir, ignore_errors=True)
            p.sitzungen_dir.mkdir(parents=True, exist_ok=True)
        except (OSError, RuntimeError) as exc:
            raise HTTPException(400, tr("Demo nicht startbar: {fehler}", fehler=exc)) from exc
        opts = jobs.LiveJobOptions(
            output_dir=p.sitzungen_dir,
            monitor=0,
            mic="none",
            loopback="none",
            refine=False,
            replay_transcript=kontext_modul.demo_wurzel() / kontext_modul.DEMO_TRANSKRIPT,
            replay_speed=kontext_modul.DEMO_TEMPO,
            # Ohne die Gespraechspausen des echten Meetings: nach rund 30 s ist die Demo beim Thema.
            replay_raffen=True,
            titel="Demo",
        )
        try:
            live.start(opts, souffleur_factory=_souffleur_factory)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse({"ok": True})

    # --- Souffleur (PRD §20) -----------------------------------------------------

    @app.post("/api/souffleur/essenz")
    def api_souffleur_essenz(body: EssenzIn):
        """C1: Essenz der letzten 2 oder 5 Minuten - KI-erzeugt, so gekennzeichnet."""
        from dataclasses import asdict

        from audioscribe.souffleur.essenz import MINUTEN
        from audioscribe.souffleur.ki import KiFehler

        if body.minuten not in MINUTEN:
            raise HTTPException(
                400, tr("Fenster muss {minuten} Minuten sein.", minuten=tr(" oder ").join(map(str, MINUTEN)))
            )
        souffleur = live.souffleur()
        if souffleur is None:
            raise HTTPException(409, tr("Keine Sitzung mit Souffleur."))
        try:
            essenz = souffleur.essenz(body.minuten)
        except KiFehler as exc:
            raise HTTPException(400, str(exc)) from exc
        return JSONResponse({**asdict(essenz), "fenster": essenz.fenster})

    @app.get("/api/wiki/status")
    def api_wiki_status(path: str = Query("")):
        """K1: Wiki-Pfad pruefen - leer = der gemerkte Pfad. Drei Zustaende: keins | ok | fehler."""
        from audioscribe.souffleur.konfig import wiki_pfad
        from audioscribe.souffleur.wiki import pruefe_wiki

        pfad = (
            browse.normalize_path(path, default=Path("")) if path.strip() else wiki_pfad(state.load_state(), _projekt())
        )
        status = pruefe_wiki(pfad if str(pfad) not in ("", ".") else None)
        antwort = status.als_dict()
        if not path.strip():
            # Vorbelegung fuer "Speichern unter ..." (raw/ und Assets) - nur fuer das eigene Wiki.
            antwort["ablage"] = _ablage_vorgabe()
        return JSONResponse(antwort)

    @app.post("/api/wiki/wechseln")
    def api_wiki_wechseln(body: WikiWechselnIn):
        """Wiki "on the fly" wechseln oder loesen - im Projekt dauerhaft (projekt.json), bei
        "Sofort aufnehmen" als globaler Wiki-Pfad. Eine laufende Sitzung liest es sofort ein."""
        from audioscribe.souffleur.wiki import ZUSTAND_OK, pruefe_wiki

        p = _projekt()
        if kontext.modus not in (kontext_modul.MODUS_PROJEKT, kontext_modul.MODUS_AUFNAHME) or (
            p is not None and p.demo
        ):
            raise HTTPException(409, tr("Das Wiki lässt sich nur im Projekt oder bei „Sofort aufnehmen“ wechseln."))
        pfad = browse.normalize_path(body.pfad, default=Path("")) if body.pfad and body.pfad.strip() else None
        if pfad is not None and str(pfad) in ("", "."):
            pfad = None
        status = pruefe_wiki(pfad)
        if pfad is not None and status.zustand != ZUSTAND_OK:
            raise HTTPException(400, status.meldung)
        if p is not None:
            felder = (
                {"wiki_art": modell.WIKI_VORHANDEN, "wiki_dir": str(pfad)}
                if pfad is not None
                else {"wiki_art": modell.WIKI_KEINS}
            )
            try:
                neu = modell.aendere(p, felder)
            except ProjektFehler as exc:
                raise HTTPException(400, str(exc)) from exc
            kontext.setze(kontext_modul.MODUS_PROJEKT, neu)
            state.merke_projekt(neu.wurzel, neu.name)
        else:
            state.save_state({"wiki_dir": str(pfad) if pfad is not None else ""})  # leer loescht den Schluessel
        _souffleur_wiki(pfad)
        return JSONResponse({**_kontext_antwort(), "wiki": status.als_dict()})

    # --- Leitfaden: Meeting-Vorbereitung als Checkliste des Souffleurs ---------------------

    @app.get("/api/leitfaden/liste")
    def api_leitfaden_liste():
        """Die Vorbereitungen unter <wiki>/raw/vorbereitung/ des aktuellen Wikis - neueste zuerst."""
        from audioscribe.souffleur.konfig import wiki_pfad
        from audioscribe.souffleur.leitfaden import VORBEREITUNG_ORDNER, vorbereitungen

        wiki = wiki_pfad(state.load_state(), _projekt())
        ordner = str(Path(wiki) / "raw" / VORBEREITUNG_ORDNER) if wiki is not None else None
        return JSONResponse({"ordner": ordner, "dateien": vorbereitungen(wiki)})

    # Wiki-Index fuer die Vorschau: einmal gelesen, kurz wiederverwendet (Auswahl wechselt oft).
    vorschau_wiki: dict[str, tuple[float, object]] = {}

    def _vorschau_index(wiki: Path | None):
        from audioscribe.souffleur.wiki import WikiIndex

        if wiki is None:
            return None
        schluessel = str(wiki)
        treffer = vorschau_wiki.get(schluessel)
        if treffer is not None and time.monotonic() - treffer[0] < 120:
            return treffer[1]
        try:
            index = WikiIndex.laden(wiki)
        except Exception:  # noqa: BLE001 - ohne Wiki bleibt die Vorschau eben ohne Wiki-Bezug
            index = None
        vorschau_wiki.clear()
        vorschau_wiki[schluessel] = (time.monotonic(), index)
        return index

    @app.get("/api/leitfaden/vorschau")
    def api_leitfaden_vorschau(pfad: str = Query("")):
        """Vorbereitung lesen und als Checkliste zeigen - vor dem Start, ohne etwas zu schreiben.
        Mit Wiki-Bezug je Punkt, sofern das Projekt ein Wiki hat."""
        from audioscribe.souffleur.konfig import wiki_pfad
        from audioscribe.souffleur.leitfaden import lade_datei, verknuepfe_wiki

        ziel = _leitfaden_pfad(pfad)
        if ziel is None:
            raise HTTPException(400, tr("Kein Leitfaden angegeben."))
        lf = lade_datei(ziel)
        verknuepfe_wiki(lf, _vorschau_index(wiki_pfad(state.load_state(), _projekt())))
        return JSONResponse(lf.als_dict())

    @app.post("/api/leitfaden/status")
    def api_leitfaden_status(body: LeitfadenPunktIn):
        """Der Moderator setzt einen Punkt von Hand - das gilt vor jeder KI-Einschaetzung."""
        from audioscribe.souffleur.leitfaden import STATUS

        if body.status not in STATUS:
            raise HTTPException(400, tr("Unbekannter Status: {status}", status=body.status))
        souffleur = live.souffleur()
        if souffleur is None or souffleur.leitfaden() is None:
            raise HTTPException(409, tr("Keine Sitzung mit Leitfaden."))
        try:
            return JSONResponse(souffleur.setze_punkt(body.punkt_id, body.status))
        except KeyError as exc:
            raise HTTPException(404, tr("Unbekannter Punkt: {punkt}", punkt=body.punkt_id)) from exc

    @app.post("/api/leitfaden/punkt")
    def api_leitfaden_punkt(body: LeitfadenNeuIn):
        """Einen Hinweis des Souffleurs (offener Punkt, Frage ohne Antwort) in den Leitfaden übernehmen."""
        souffleur = live.souffleur()
        if souffleur is None:
            raise HTTPException(409, tr("Keine laufende Sitzung mit Souffleur."))
        try:
            return JSONResponse(souffleur.ergaenze_punkt(body.hinweis_id))
        except KeyError as exc:
            raise HTTPException(404, tr("Kein solcher Hinweis: {hinweis}", hinweis=body.hinweis_id)) from exc

    @app.get("/api/souffleur/offene-punkte")
    def api_souffleur_offene_punkte():
        souffleur = live.souffleur()
        return JSONResponse({"punkte": souffleur.offene_punkte() if souffleur is not None else []})

    @app.post("/api/souffleur/toggle")
    def api_souffleur_toggle(body: SouffleurToggleIn):
        state.save_state({"souffleur_aktiv": body.aktiv})
        souffleur = live.souffleur()
        if souffleur is not None:
            souffleur.setze_aktiv(body.aktiv)
        return JSONResponse({"ok": True, "aktiv": body.aktiv})

    @app.post("/api/souffleur/mitdenken")
    def api_souffleur_mitdenken(body: SouffleurToggleIn):
        """Mitdenker ein- oder ausschalten - merkt die Wahl und wirkt in der laufenden Sitzung sofort."""
        state.save_state({"souffleur_mitdenken": body.aktiv})
        souffleur = live.souffleur()
        if souffleur is not None:
            souffleur.setze_mitdenken(body.aktiv)
        return JSONResponse({"ok": True, "aktiv": body.aktiv})

    @app.get("/api/live/status")
    def api_live_status(offset: int = Query(0, ge=0), ev_offset: int = Query(0, ge=0)):
        snap = live.snapshot(offset, ev_offset)
        # Nach dem Ende: liegt die Sitzung schon im Wiki? Der Vermerk im Sitzungsordner weiss es -
        # auch nach einem Neuladen der Seite (sonst boete die Oberflaeche das Speichern doppelt an).
        p = _projekt()
        im_projekt = p is not None and not p.demo
        if (
            (im_projekt or kontext.modus == kontext_modul.MODUS_AUFNAHME)
            and snap.get("dir")
            and not snap.get("running")
        ):
            snap["wiki_ablage"] = wiki_ablage.letzte_ablage(Path(snap["dir"]), p if im_projekt else None)
        if sofort["status"]:
            snap["sofort"] = dict(sofort)
        # Forge-Modus (REQ-18): Schalter, Zeile im Souffleur, Vorschau. In cloud-compliant kein Block.
        block = modus.status()
        if block is not None:
            snap["forge_modus"] = block
        return JSONResponse(snap)

    @app.post("/api/live/pause")
    def api_live_pause(body: PauseIn):
        """Abspielen eines Transkripts anhalten oder fortsetzen (Pauseknopf der Demo)."""
        try:
            live.pause(body.pausiert)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse({"ok": True, "pausiert": body.pausiert})

    @app.post("/api/live/bildquelle")
    def api_live_bildquelle(body: BildquelleIn):
        """Bildquelle der laufenden Aufnahme wechseln: Monitor, Fenster oder nur Ton (FR-37).
        Die Wahl wird wie beim Start gemerkt, damit der naechste Start sie vorschlaegt."""
        if body.monitor < 0 or not 0 <= body.window < 2**32:
            raise HTTPException(400, tr("Ungueltige Bildquelle."))
        monitor = 0 if body.window else body.monitor
        try:
            live.bildquelle(monitor, body.window)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        gemerkt = {"live_monitor": str(monitor)} if monitor else {}
        state.save_state(
            {
                **gemerkt,
                "live_source": "window" if body.window else ("monitor" if monitor else "none"),
                "live_window": body.window_label.strip()[:200],
            }
        )
        return JSONResponse({"ok": True, "monitor": monitor, "window": body.window})

    @app.post("/api/live/zwischenablage")
    def api_live_zwischenablage(body: ZwischenablageIn):
        """Screenshots aus der Zwischenablage in der laufenden Aufnahme uebernehmen oder nicht.
        Die Wahl wird gemerkt, damit der naechste Start sie vorschlaegt."""
        try:
            live.zwischenablage(body.an)
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        state.save_state({"live_zwischenablage": body.an})
        return JSONResponse({"ok": True, "an": body.an})

    @app.post("/api/live/stop")
    def api_live_stop():
        live.stop()
        return JSONResponse({"ok": True})

    @app.post("/api/live/reset")
    def api_live_reset():
        """Alles auf Anfang - eine laufende Sitzung wird dabei verworfen."""
        lief = live.laeuft()
        try:
            discarded = live.reset()
        except RuntimeError as exc:
            raise HTTPException(409, str(exc)) from exc
        if lief and discarded is not None:
            # Bewusst verworfen: sonst boete die Oberflaeche die Sitzung als "unterbrochen" an.
            from audioscribe.live import journal

            try:
                if journal.lies_status(discarded) is not None and not journal.lebt(discarded):
                    journal.schreibe_status(discarded, status=journal.VERWORFEN)
            except OSError:
                pass
        return JSONResponse({"ok": True, "discarded": str(discarded) if discarded else None})

    @app.get("/api/live/frame/{name}")
    def api_live_frame(name: str):
        """Standbild der laufenden bzw. letzten Sitzung - nur aus deren ``frames/``."""
        session = live.session_dir()
        if session is None or Path(name).name != name:
            raise HTTPException(404, tr("Kein solches Standbild."))
        path = session / "frames" / name
        if not path.is_file():
            raise HTTPException(404, tr("Kein solches Standbild."))
        return FileResponse(path)

    return app


def serve(*, host: str = "127.0.0.1", port: int = 8766, open_browser: bool = True, aufnahme: bool = False) -> None:
    """Startet die Oberflaeche (blockierend bis Strg+C). ``aufnahme``: Verknuepfung "Sofort
    aufnehmen" - im Modus "Aufnahme ohne Projekt" beginnen und sofort aufnehmen."""
    import uvicorn

    app = create_app()
    url = f"http://{host}:{port}/"
    url_browser = url
    if aufnahme:
        # Der Modus steht, bevor der Browser /api/kontext fragt; der Start selbst laeuft nebenher
        # (Geraete ermitteln, Kindprozess starten) und braucht den Webserver nicht.
        app.state.sofort_vorbereiten()
        url_browser = url + sofort_modul.ROUTE_AUFNAHME
    # Adresse ZUERST ausgeben: unter WSL oeffnet webbrowser.open haeufig nichts,
    # dann muss der Nutzer die URL selbst in den Windows-Browser kopieren.
    print(f"AudioScribe UI laeuft auf {url}  (Strg+C zum Beenden)")
    if not browse.IS_WINDOWS and not browse.IS_MAC:
        print("Unter WSL: die Adresse notfalls von Hand im Windows-Browser oeffnen.")
    if open_browser:
        try:  # noqa: SIM105 - try/except/pass bleibt; contextlib.suppress waere Umschreiben
            webbrowser.open(url_browser)
        except Exception:  # noqa: BLE001, S110 - Browser oeffnen ist Zugabe
            pass
    if aufnahme:
        threading.Thread(target=app.state.sofort_starten, name="audioscribe-sofort", daemon=True).start()
    uvicorn.run(app, host=host, port=port, log_level="warning")
