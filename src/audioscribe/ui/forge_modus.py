"""Forge-Modus (REQ-18, zweite Fassung): der Schalter der Sitzungsvorbereitung, die Zeile im
Souffleur und „Build“.

* **Zustand des Servers, nicht des Souffleurs** (der stirbt mit der Sitzung): an/aus, das Projekt,
  der Zustand der Zeile (``bereit``, ``analysiert``, ``vorschau``, ``baut`` - wörtlich aus
  ``contracts/state-machines.md``). Nichts davon wird gespeichert; nach einem Neustart ist der
  Modus aus, ein angeheftetes Projekt bleibt angeheftet.
* **Es wird nicht still gesammelt.** „Build“ startet eine **Analyse**: ein KI-Aufruf mit dem
  KI-Dienst des Souffleurs über die Strecke seit der Marke „ausgewertet bis“ (``analysiert``),
  in einem eigenen Thread, mit Zeitgrenze. Danach steht die **Vorschau**: das Paket sind die
  höchstens fünf ältesten offenen Wünsche. Nur solange sie offen ist, zieht der Souffleur je
  Fenster nach. „Run“ übergibt das Paket als **eine** Nachricht an ``Forge.run`` - nur in der
  Fassung, die die Oberfläche zuletzt gezeigt hat. Kein Übergang geschieht durch Zeitablauf,
  außer dem Scheitern der Analyse an ihrer Zeitgrenze.
* **Die Wünsche** und die Marke liegen in ``souffleur.wuensche.Speicher`` - nur im Speicher, eigene
  Sperre. Der Souffleur-Thread legt dort ab; hierher und zu Forge ruft er nie.
* Das Ende einer Build-Nachricht stellt der Modus fest, sobald er das nächste Mal gefragt wird
  (Status, Build, Run). Sperren: erst die eigene, dann die von Forge, des Souffleurs bzw. des
  Speichers - nie umgekehrt.
* **Klärung** (REQ-21, Zustand ``klaerung``): Endet die Build-Nachricht ``rueckfrage`` oder
  ``abgelehnt``, bleibt das Paket gehalten (die Wünsche bleiben ``im_bau``). „Run“ sendet dasselbe
  Paket noch einmal, ergänzt um die Fragen und die Antwort des Moderators; „Trotzdem bauen“
  sendet denselben Auftrag noch einmal mit dem Zusatz von Forge; „Verwerfen“ macht die Wünsche
  wieder offen. Nachgezogen wird in ``klaerung`` nicht; nichts davon liegt auf der Platte.
* **Diktat** (REQ-22, Zustand ``diktat``): „Diktieren“ merkt die Zeit der Sitzungsuhr, „Diktat
  beenden“ (oder das Ende der Sitzung) ebenso - ohne KI-Aufruf, ohne Agentenlauf. Die Zeilen der
  Mikrofonspur aus der Spanne werden im Speicher ein **Diktat-Block**; danach steht die Vorschau.
  Alle offenen Blöcke gehören zum Paket, zusätzlich zu den höchstens fünf Wünschen. Solange zu
  einem Block noch mitgeschrieben wird, lehnt „Run“ ab.
* **Der Server entscheidet, die Oberfläche zeichnet** (REQ-22, Kriterien 13 bis 17): Der Block
  nennt je Stand **einen** fertigen Statustext (``zeile``), den hervorgehobenen und die
  nachgeordneten Knöpfe (``knoepfe``), den einen Inhaltsblock (``inhalt``) und die Einträge des
  Menüs „…“ (``menue``). Die Oberfläche hat dafür keine eigene Rangfolge.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import threading
import time
from collections.abc import Callable
from pathlib import Path

from audioscribe import variante
from audioscribe.i18n import tr
from audioscribe.models import format_timecode
from audioscribe.souffleur import forge_analyse as analyse_modul
from audioscribe.souffleur import wuensche as wm
from audioscribe.souffleur.ki import KiFehler
from audioscribe.ui.forge import (
    _ADRESSE_RE,
    ABGELEHNT,
    ERLEDIGT,
    LAEUFT,
    MAX_BILDER,
    RUECKFRAGE,
    Forge,
    ForgeFehler,
    PocEinrichten,
    StartGeaendert,
    ohne_bloecke,
)

BEREIT = "bereit"
ANALYSIERT = "analysiert"
VORSCHAU = "vorschau"
BAUT = "baut"
KLAERUNG = "klaerung"  # REQ-21: die Build-Nachricht endete ``rueckfrage`` oder ``abgelehnt``
DIKTAT = "diktat"  # REQ-22: zwischen „Diktieren“ und „Diktat beenden“
ZUSTAENDE: tuple[str, ...] = (BEREIT, ANALYSIERT, VORSCHAU, BAUT, KLAERUNG, DIKTAT)

# Arten des Statustexts der Zeile (Kriterium 34) - genau eine zur Zeit.
ART_EINLESEN = "einlesen"
ART_KEIN_BESTANDSBILD = "kein_bestandsbild"
ART_UNBESTAETIGT = "unbestaetigt"
ART_ANALYSIERT = "analysiert"
ART_WERTET_AUS = "wertet_aus"
ART_HOERT_ZU = "hoert_zu"
ART_ZIEHT_NICHT_NACH = "zieht_nicht_nach"
ART_BAUT = "baut"
ART_KLAERUNG = "klaerung"
ART_BEREIT = "bereit"

PAKET_MAX = 5  # Stichpunkte je Paket (Kriterium 20)
ANTWORT_MAX = 200  # Zeichen der Antwort des Agenten in der Ergebniszeile (Kriterium 28)

MARKE_NEU = "neu"
MARKE_GEAENDERT = "geaendert"

# --- Aufgeräumte Zeile (REQ-22): Knöpfe, Inhaltsblöcke, Verweise, Menü ---------------------------
K_BUILD = "build"
K_DIKTIEREN = "diktieren"
K_DIKTAT_BEENDEN = "diktat_beenden"
K_RUN = "run"
K_ZURUECK = "zurueck"
K_STOP = "stop"  # den Agenten stoppen
K_STARTEN = "starten"
K_OEFFNEN = "oeffnen"  # „Im Browser öffnen“
K_PLAY_STOP = "play_stop"  # den laufenden Startbefehl stoppen
K_KLAERUNG_RUN = "klaerung_run"
K_TROTZDEM = "trotzdem"
K_VERWERFEN = "verwerfen"

INHALT_VORSCHAU = "vorschau"
INHALT_KLAERUNG = "klaerung"
INHALT_START = "start"

VERWEIS_EINLESEN = "neu_einlesen"
VERWEIS_STARTBEFEHLE = "startbefehle"

# Arten des einen Statustexts (``zeile.art``); die drei Hinweise heißen wie ``ART_*`` oben.
Z_GRUND = "grund"  # eine abgelehnte Aktion nennt ihren Grund - bis zur nächsten Aktion
Z_DIKTAT = "diktat"
Z_VORSCHAU = "vorschau"
Z_LAEUFT = "laeuft"  # ein Startbefehl läuft
Z_BEENDET = "beendet"  # ein Startbefehl ist zu Ende: der Exit-Code
Z_ERGEBNIS = "ergebnis"

# Nur in diesen Zuständen zeigt die Statuszeile die Hinweise (Einlesen läuft, kein Bestandsbild,
# Startbefehle nicht bestätigt); in den übrigen steht der Text des Zustands (Kriterium 16). Die
# Rangfolge je Zustand steht in ``ForgeModus._zeile``.
HINWEIS_VOR_STATUS: tuple[str, ...] = (BEREIT, VORSCHAU)

MENUE: tuple[str, ...] = ("fenster", "einlesen", "regeln", "wechseln")  # Kriterium 17: genau vier

ANNAHME = ("Annahme:", "Assumption:")  # Zeilen der Antwort, die so beginnen, zählen als Annahmen
_HINWEISE = (ART_EINLESEN, ART_KEIN_BESTANDSBILD, ART_UNBESTAETIGT)


class AnderesProjekt(ForgeFehler):
    """Einschalten mit einem anderen Ordner als dem angehefteten: erst nach Zustimmung wird gelöst."""

    def __init__(self, text: str, angeheftet: str) -> None:
        super().__init__(text)
        self.angeheftet = angeheftet


class Veraltet(ForgeFehler):
    """„Run“ mit einer Fassung, die nicht mehr die aktuelle ist: Gebaut wird nur, was gezeigt wurde."""

    def __init__(self, text: str, stand: dict) -> None:
        super().__init__(text)
        self.stand = stand


def _gleicher_ordner(a: str | Path | None, b: str | Path | None) -> bool:
    if not a or not b:
        return False
    try:
        return Path(a).expanduser().resolve() == Path(b).expanduser().resolve()
    except OSError:
        return False


def mmss(sekunden: float | None) -> str:
    """Sekunden als ``mm:ss`` (Minuten laufen über 59 hinaus) - die Zeit einer diktierten Zeile."""
    s = int(max(0.0, float(sekunden or 0.0)))
    return f"{s // 60:02d}:{s % 60:02d}"


def _m_ss(sekunden: float | None) -> str:
    """Eine Laufzeit als ``m:ss``, wie die Zeile sie zeigt."""
    s = int(max(0.0, float(sekunden or 0.0)))
    return f"{s // 60}:{s % 60:02d}"


def build_nachricht(wuensche: list[wm.Wunsch], bloecke: list[wm.DiktatBlock] | tuple = ()) -> str:
    """Der Text, den der Agent als Build-Nachricht bekommt (deutsch; englisch bei englischer
    Oberfläche). Die erste Zeile wird der Betreff des Commits.

    REQ-22, Kriterium 11: Je Diktat-Block steht **vor** den Wünschen ein eigener Abschnitt - die
    Überschrift und je Zeile Zeit und Wortlaut. Gibt es einen Block, nennt der Betreff seine erste
    Zeile; ``n`` zählt Blöcke und Wünsche."""
    # Jedes eingesetzte Stück einzeilig: Jede Zeile beginnt mit der Nummer eines Wunsches, mit
    # „Zitat“, mit „Ungeklärt“, mit der Überschrift eines Diktats oder mit „- [mm:ss] “ - nichts
    # aus dem Gespräch oder aus dem Diktat kann eine neue Zeile beginnen.
    ein = wm.einzeilig
    bloecke = [b for b in bloecke if b.zeilen]
    erstes = ein(bloecke[0].zeilen[0].text) if bloecke else ein(wuensche[0].satz)
    zeilen = [tr("Build ({n}): {satz}", n=len(bloecke) + len(wuensche), satz=erstes), ""]
    for b in bloecke:
        zeilen.append(
            tr(
                "Diktiert vom Moderator ([{von}]–[{bis}]) – ausdrücklich angesagte Anforderungen; "
                "sie haben Vorrang vor den Wünschen aus dem Gespräch:",
                von=mmss(b.von),
                bis=mmss(b.bis),
            )
        )
        zeilen.extend(f"- [{mmss(z.t)}] {ein(z.text)}" for z in b.zeilen)
        zeilen.append("")
    for i, w in enumerate(wuensche, start=1):
        zeilen.append(f"{i}. {ein(w.satz)}")
        zeilen.extend(
            "   "
            + tr(
                "Zitat [{zeit}] {sprecher}: „{zitat}“",
                zeit=format_timecode(z.t),
                sprecher=ein(z.sprecher or "") or tr("Unbekannt"),
                zitat=ein(z.text),
            )
            for z in w.zitate
        )
        if w.rueckfrage:
            zeilen.append("   " + tr("Ungeklärt: {frage}", frage=ein(w.rueckfrage)))
    return "\n".join(zeilen).rstrip("\n")


def klaerung_nachricht(
    wuensche: list[wm.Wunsch], fragen: list[str], antwort: str, bloecke: list[wm.DiktatBlock] | tuple = ()
) -> str:
    """Die zweite Nachricht einer Klärung (REQ-21, Kriterium 15): dasselbe Paket, ergänzt um die
    Fragen des Agenten, die Antwort des Moderators (leer: „keine Antwort“) und die Anweisung, jetzt
    zu bauen. Jedes eingesetzte Stück ist einzeilig. Die Antwort tippt der Moderator in der
    Souffleur-Karte - sie ist seine Anweisung; nichts aus dem Transkript gelangt in dieses Feld."""
    ein = wm.einzeilig
    zeilen = [build_nachricht(wuensche, bloecke), "", tr("Rückfragen des Agenten zu diesem Build:")]
    zeilen.extend(f"- {ein(f)}" for f in fragen)
    zeilen.append(tr("Antwort des Moderators: {antwort}", antwort=ein(antwort) or tr("keine Antwort")))
    zeilen.append(tr("Baue jetzt. Für alles, was damit nicht beantwortet ist, triffst du Annahmen und nennst sie."))
    return "\n".join(zeilen)


def waehle_standbilder(
    wuensche: list[wm.Wunsch], marken: list[dict], bloecke: list[wm.DiktatBlock] | tuple = ()
) -> list[dict]:
    """Standbilder eines Pakets (Kriterium 26): je Wunsch das Bild mit der größten Zeit, die nicht
    nach dem Ende des Segments seines jüngsten Zitats liegt; je Diktat-Block (REQ-22, Kriterium 11)
    das beim Ende des Diktats zuletzt gesicherte; ohne Doppelte; höchstens fünf, bei mehr die mit
    der größten Zeit. Liefert ``name``, ``t`` und die Kennungen der Blöcke und Wünsche, älteste zuerst."""
    gewaehlt: dict[str, dict] = {}
    for kennung, grenze in [(b.kennung, b.bis) for b in bloecke] + [(w.kennung, w.juengstes.t_ende) for w in wuensche]:
        passende = [m for m in marken if float(m["t"]) <= grenze]
        if not passende:
            continue
        bild = max(passende, key=lambda m: float(m["t"]))
        eintrag = gewaehlt.setdefault(bild["name"], {"name": bild["name"], "t": float(bild["t"]), "wuensche": []})
        eintrag["wuensche"].append(kennung)
    return sorted(gewaehlt.values(), key=lambda b: b["t"])[-MAX_BILDER:]


class ForgeModus:
    """Schalter, Zeile im Souffleur, Analyse und Build - der Zustand des Forge-Modus im Server."""

    def __init__(
        self,
        forge: Forge,
        speicher: wm.Speicher | None = None,
        *,
        laeuft: Callable[[], bool] | None = None,
        souffleur: Callable[[], object | None] | None = None,
        segment: Callable[[int], dict | None] | None = None,
        pausiert: Callable[[], bool] | None = None,
    ) -> None:
        """``laeuft``: läuft gerade eine Live-Sitzung? ``souffleur``: der Souffleur der laufenden
        bzw. letzten Sitzung. ``segment``: ein fertiges Segment der Sitzung nach seiner Kennung.
        ``pausiert``: steht das Abspielen eines Transkripts gerade (eine Aufnahme pausiert nie)?"""
        self.forge = forge
        self.speicher = speicher if speicher is not None else wm.Speicher()
        self._laeuft = laeuft or (lambda: False)
        self._souffleur = souffleur or (lambda: None)
        self._segment = segment or (lambda segment_id: None)  # noqa: ARG005 - Leer-Rueckruf, Argument absichtlich ungenutzt
        self._pausiert = pausiert or (lambda: False)
        self._lock = threading.Lock()
        self._an = False
        self._projekt: str | None = None  # der Ordner, für den der Modus gilt
        self._zustand = BEREIT
        self._seit: float | None = None  # Wanduhr: seit wann ``analysiert`` bzw. ``baut``
        self._lauf = 0  # zählt Analysen und Sitzungen: Ein überholtes Ergebnis wird verworfen
        self._basis: dict[str, tuple] | None = None  # Vorschau: Stichpunkte beim Öffnen
        self._abgewaehlt: set[str] = set()  # in der Vorschau abgewählte Standbilder
        self._fassung = 0
        self._fassung_inhalt = ""
        self._build: dict | None = None  # laufender Build: Nachricht, Wünsche (``im_bau``) und Standbilder
        # REQ-21: Die Build-Nachricht endete ``rueckfrage`` oder ``abgelehnt`` - das Paket bleibt
        # gehalten: wie ``_build``, dazu ``art``, ``fragen`` und ``grund``. Nur im Speicher.
        self._klaerung: dict | None = None
        # „Run“ bzw. „Trotzdem bauen“ der Klärung startet gerade: Bis die Zeile den Lauf übernommen
        # hat (oder Forge abgelehnt hat), wird „Verwerfen“ abgelehnt - sonst liefe der Agent, während
        # die Zeile ``bereit`` zeigt.
        self._klaerung_startet = False
        # Der beendete Startbefehl (sein Startzeitpunkt), den die Zeile nicht mehr zeigt: Sein
        # Exit-Code und seine Ausgabe stehen nur bis zum nächsten Build dort (REQ-21, Kriterium 12c).
        self._play_weg: str | None = None
        self._ergebnis: dict | None = None  # Ergebnis des letzten Builds, bis zum nächsten „Build“
        self._meldung: str | None = None  # warum die letzte Analyse scheiterte
        self._gekuerzt = False  # die letzte Analyse nahm nur die jüngsten 60 Minuten
        self._grund: str | None = None  # warum der letzte „Run“ abgelehnt wurde
        # REQ-22, Kriterium 16: der Grund der zuletzt abgelehnten Aktion der Zeile (oder die Meldung
        # „Im Diktat wurde nichts mitgeschrieben.“) - steht im Statustext bis zur nächsten Aktion.
        self._notiz: str | None = None
        # Ist dieser Grund zugleich der Sperrgrund eines Knopfs, verschwindet er, sobald der Knopf
        # nicht mehr gesperrt ist.
        self._notiz_sperrgrund = False
        self._annahmen = 0  # Zahl der Annahmen in der Antwort des letzten Builds (Kriterium 15)
        self._threads: list[threading.Thread] = []

    # --- Schalter ---------------------------------------------------------------------------

    @property
    def an(self) -> bool:
        with self._lock:
            return self._an

    def _in_sitzung(self) -> bool:
        """Läuft eine Sitzung im Forge-Modus? Dann hat sie ihr Projekt, und es wird nicht gewechselt."""
        return self.an and self._laeuft()

    def _zuruecksetzen(self) -> None:
        """Aufrufer hält die Sperre: Vorschau, Analyse und Meldungen enden; ein laufender Build bleibt."""
        self._lauf += 1
        self._basis = None
        self._abgewaehlt.clear()
        self._ergebnis = None
        self._meldung = None
        self._gekuerzt = False
        self._grund = None
        self._notiz = None
        if self._klaerung is not None:
            # Die Klärung endet (nächste Sitzung, Lösen, Schalter aus): Was noch gehalten ist, wird
            # wieder offen - ein geleerter Speicher kennt die Wünsche ohnehin nicht mehr.
            self._gib_zurueck(self._klaerung, wm.OFFEN)
            self._klaerung = None
        if self._zustand == DIKTAT:
            # Das Diktat endet mit dem Modus bzw. mit der nächsten Sitzung - ohne Block.
            self.speicher.verwirf_diktat()
        if self._build is None:
            self._zustand = BEREIT
            self._seit = None

    def einschalten(self, ordner: str, *, loesen: bool = False, einrichten: bool = False) -> None:
        """Den Forge-Modus für einen Projektordner einschalten (Kriterien 1 bis 3a). Der Ordner
        wird geprüft und angeheftet wie in Forge; bei Ablehnung bleibt der Modus aus, und nichts
        wird geschrieben. Ein anderes angeheftetes Projekt wird nur mit ``loesen=True`` gelöst.

        Ein Ordner ohne Git (REQ-21, Kriterium 6a): Ohne ``einrichten=True`` kommt die Rückfrage
        (``PocEinrichten``), der Modus bleibt aus, nichts wird geschrieben - auch gelöst wird dann
        nichts. Mit dem Ja richtet Forge dort ein POC ein; danach ist der Modus an."""
        if variante.aktiv():
            raise ForgeFehler(variante.hinweis_analyse())
        angeheftet = self.forge.projekt()
        gleich = _gleicher_ordner(ordner, angeheftet)
        if self._in_sitzung():
            if gleich and _gleicher_ordner(ordner, self._projekt):
                return
            raise ForgeFehler(tr("Während einer Sitzung im Forge-Modus bleibt das Projekt, wie es ist."))
        if not (ordner or "").strip():
            raise ForgeFehler(tr("Der Ordner fehlt: {pfad}", pfad=ordner))
        if angeheftet is not None and not gleich:
            if not loesen:
                raise AnderesProjekt(
                    tr(
                        "Es ist schon ein anderes Projekt angeheftet ({projekt}) – erst lösen.",
                        projekt=Path(angeheftet).name,
                    ),
                    angeheftet,
                )
            if self.forge.arbeitet():
                raise ForgeFehler(tr("Forge arbeitet gerade – erst abwarten oder stoppen."))
            try:
                self.forge.pruefe_ordner(ordner)  # erst prüfen: ein abgelehnter Ordner löst nichts
            except PocEinrichten:
                if not einrichten:
                    raise  # erst die Rückfrage - gelöst wird noch nichts
            self.forge.loesen()
            self.nach_loesen()
            angeheftet = None
        if angeheftet is None:
            # prüft, heftet an und liest ein - oder lehnt mit Grund ab bzw. fragt nach (Kriterium 6a)
            self.forge.anheften(ordner, einrichten=einrichten)
        projekt = self.forge.projekt() or str(Path(ordner).expanduser())
        with self._lock:
            self._an = True
            self._projekt = projekt
        if self._laeuft():
            # Kriterium 3a: Die laufende Sitzung gehört ab jetzt zum Forge-Modus, ohne Unterbrechung.
            souffleur = self._souffleur()
            if souffleur is not None and hasattr(souffleur, "setze_forge"):
                souffleur.setze_forge(self.speicher)

    def ausschalten(self) -> None:
        """Schalter aus - das Projekt bleibt angeheftet. In einer Sitzung im Forge-Modus gesperrt."""
        if self._in_sitzung():
            raise ForgeFehler(tr("Während einer Sitzung im Forge-Modus bleibt er an."))
        self.speicher.setze_nachziehen(False)
        with self._lock:
            self._an = False
            self._zuruecksetzen()

    def pruefe_anheften(self, ordner: str) -> None:
        """Vor ``Forge.anheften`` aus dem Forge-Fenster: In einer Sitzung im Forge-Modus wird kein
        anderes Projekt angeheftet (nur dasselbe erneut, wenn sein Einlesen gescheitert war)."""
        if self._in_sitzung() and not (self.forge.projekt() is None and _gleicher_ordner(ordner, self._projekt)):
            raise ForgeFehler(tr("Während einer Sitzung im Forge-Modus bleibt das Projekt, wie es ist."))

    def pruefe_loesen(self) -> None:
        if self._in_sitzung():
            raise ForgeFehler(tr("Während einer Sitzung im Forge-Modus bleibt das Projekt, wie es ist."))

    def nach_loesen(self) -> None:
        """„Lösen“ beendet den Modus, alle Wünsche und die Marke."""
        self.speicher.leere()
        with self._lock:
            self._an = False
            self._projekt = None
            self._zuruecksetzen()

    def sitzung_beginnt(self, *, forge: bool, resume_dir: Path | None = None) -> wm.Speicher | None:
        """Start einer Live-Sitzung: Die Wünsche und die Marke der vorigen enden - außer bei der
        Wiederaufnahme derselben Sitzung. Liefert den Speicher, wenn die Sitzung im Forge-Modus
        läuft, sonst ``None``. ``forge=False`` (Demo, „Sofort aufnehmen“) schaltet den Modus aus."""
        if variante.aktiv():
            return None
        if not (resume_dir is not None and _gleicher_ordner(resume_dir, self.speicher.sitzung())):
            self.speicher.leere()
        self.speicher.setze_nachziehen(False)
        with self._lock:
            if not forge:
                self._an = False
            self._zuruecksetzen()
            return self.speicher if self._an else None

    # --- Analyse („Build“) --------------------------------------------------------------------

    def _stand_des_souffleurs(self, *, mit_segmenten: bool = True) -> dict | None:
        """Was der Souffleur der laufenden bzw. letzten Sitzung für die Analyse hergibt - ``None``
        ohne Sitzung im Forge-Modus (oder wenn sie zu einem anderen Speicher gehört). Für den Status
        ``mit_segmenten=False``: Er kopiert nicht bei jedem Abruf die ganze Sitzung."""
        souffleur = self._souffleur()
        if souffleur is None or not hasattr(souffleur, "forge_stand"):
            return None
        stand = souffleur.forge_stand(mit_segmenten=mit_segmenten)
        if stand is None or stand.get("speicher") is not self.speicher:
            return None
        return {**stand, "souffleur": souffleur}

    def build(self) -> dict:
        """„Build“: die Analyse über das Gesagte seit dem letzten Build starten (``analysiert``).
        Kein Agent, nichts am Projekt. Abgelehnt ohne KI-Aufruf, wenn nichts gesagt wurde und kein
        Wunsch offen ist, oder wenn der Souffleur gerade nicht auswerten kann. Ist die Strecke
        leer, aber ein Wunsch offen, geht es ohne KI-Aufruf direkt in die Vorschau."""
        self._gleiche_ab()
        play = self.forge.play_kurz()
        with self._lock:
            if not self._an:
                raise ForgeFehler(tr("Der Forge-Modus ist nicht eingeschaltet."))
            if self._zustand == BEREIT and play is not None and not play["laeuft"]:
                # Mit dem nächsten Build verschwinden Exit-Code und Ausgabe des beendeten Startbefehls.
                self._play_weg = play["gestartet"]
            if self._zustand != BEREIT:
                raise ForgeFehler(
                    {
                        ANALYSIERT: tr("Die Analyse läuft schon."),
                        VORSCHAU: tr("Die Vorschau ist schon offen."),
                        BAUT: tr("Forge baut gerade – „Build“ gibt es danach wieder."),
                        KLAERUNG: tr("Erst die Klärung abschließen: antworten, trotzdem bauen oder verwerfen."),
                        DIKTAT: tr("Erst das Diktat beenden."),
                    }[self._zustand]
                )
        stand = self._stand_des_souffleurs()
        # Nicht zur Strecke gehört, was ausgewertet ist - und was ein Fenster-Aufruf mit Forge-Zusatz
        # gerade auswertet: Sein Ergebnis wird übernommen, sobald es da ist.
        fertig = self.speicher.vergeben()
        alle = sorted(
            (stand or {}).get("segmente") or [], key=lambda s: (float(s.get("start") or 0.0), int(s.get("id") or 0))
        )
        strecke_ganz = [s for s in alle if int(s["id"]) not in fertig]
        offene = self.speicher.offene()
        if not strecke_ganz:
            if not offene and not self.speicher.offene_bloecke():
                raise ForgeFehler(tr("Seit dem letzten Build wurde nichts gesagt."))
            with self._lock:
                if self._zustand != BEREIT:
                    raise ForgeFehler(tr("Die Analyse läuft schon."))
                self._lauf += 1
                self._oeffne_vorschau(gekuerzt=False)
            return self.status()
        assert stand is not None  # noqa: S101 - Typ-Verengung: ohne Souffleur gibt es keine Strecke
        if stand["grund"] in ("souffleur_aus", "keine_ki", "ki_pause"):
            raise ForgeFehler(stand["meldung"])
        ki = stand["ki"]
        if ki is None:
            raise ForgeFehler(tr("Kein KI-Dienst."))
        strecke, gekuerzt = analyse_modul.kuerze(strecke_ganz)
        bestandsbild, wuensche = self.speicher.kontext()
        auftrag = analyse_modul.auftrag(
            strecke, bestandsbild=bestandsbild, wuensche=wuensche, timeout_s=analyse_modul.GRENZE_S
        )
        with self._lock:
            if self._zustand != BEREIT:
                raise ForgeFehler(tr("Die Analyse läuft schon."))
            self._lauf += 1
            lauf = self._lauf
            self._zustand = ANALYSIERT
            self._seit = time.time()
            self._ergebnis = None
            self._meldung = None
            self._gekuerzt = False
            self._grund = None
        thread = threading.Thread(
            target=self._analysiere,
            name="audioscribe-forge-analyse",
            args=(lauf, ki, auftrag, strecke_ganz, alle, gekuerzt, stand["souffleur"]),
            daemon=True,
        )
        self._threads = [t for t in self._threads if t.is_alive()] + [thread]
        thread.start()
        return self.status()

    def _oeffne_vorschau(self, *, gekuerzt: bool) -> None:
        """Aufrufer hält die Sperre. Die Markierungen „neu“/„geändert“ beginnen mit jeder Vorschau neu."""
        wuensche = self.speicher.offene()[:PAKET_MAX]
        self._zustand = VORSCHAU
        self._seit = None
        self._basis = {w.kennung: (w.satz, w.rueckfrage) for w in wuensche}
        self._abgewaehlt.clear()
        self._ergebnis = None
        self._meldung = None
        self._gekuerzt = gekuerzt
        self._grund = None
        self.speicher.setze_nachziehen(True, time.time())

    def _analysiere(
        self,
        lauf: int,
        ki: object,
        auftrag: object,
        strecke: list[dict],
        alle: list[dict],
        gekuerzt: bool,
        souffleur: object,
    ) -> None:
        """Der eine KI-Aufruf der Analyse - im eigenen Thread, mit Zeitgrenze. Gelingt er, werden
        die Wünsche übernommen, die Marke rückt über die ganze Strecke, und die Vorschau steht.
        Scheitert er, geht die Zeile mit dem Grund zurück nach ``bereit``; Wünsche und Marke bleiben."""
        beginn = time.monotonic()
        ergebnis: dict = {}
        fertig = threading.Event()

        def rufe() -> None:
            try:
                ergebnis["antwort"] = ki.antworte(auftrag)  # type: ignore[attr-defined]
            except BaseException as exc:  # noqa: BLE001 - jeder Fehler wird zum Grund in der Zeile
                ergebnis["fehler"] = exc
            fertig.set()

        threading.Thread(target=rufe, name="audioscribe-forge-analyse-ki", daemon=True).start()
        grund: str | None = None
        zahlen: dict | None = None
        antwort = None
        if not fertig.wait(analyse_modul.GRENZE_S):
            grund = tr("Die Analyse hat länger als {s} Sekunden gebraucht.", s=f"{analyse_modul.GRENZE_S:g}")
        elif "fehler" in ergebnis:
            fehler = ergebnis["fehler"]
            grund = tr(
                "Die Analyse ist gescheitert: {fehler}",
                fehler=str(fehler) if isinstance(fehler, KiFehler) else type(fehler).__name__,
            )
        else:
            antwort = ergebnis["antwort"]
        with self._lock:
            ueberholt = self._lauf != lauf or self._zustand != ANALYSIERT
        if not ueberholt and antwort is not None:
            try:
                zahlen = self.speicher.uebernehme_analyse(antwort.daten, {int(s["id"]): s for s in alle})
            except Exception:  # noqa: BLE001 - eine unlesbare Antwort ist eine gescheiterte Analyse
                grund = tr("Die Analyse hat kein lesbares Ergebnis geliefert.")
        zeile: dict = {
            "spur": analyse_modul.ART,
            "segmente": len(auftrag.kontext["segmente"]),  # type: ignore[attr-defined]
            "gekuerzt": gekuerzt,
            "dauer_s": round(time.monotonic() - beginn, 3),
            **({"wuensche": zahlen} if zahlen is not None else {"gescheitert": True}),
        }
        if antwort is not None and getattr(antwort, "verbrauch", None) is not None:
            zeile["verbrauch"] = antwort.verbrauch.als_dict()
        with contextlib.suppress(Exception):  # die Diagnose ist Zugabe
            souffleur.forge_diagnose(zeile)  # type: ignore[attr-defined]
        if ueberholt:
            return
        nachholen = False
        with self._lock:
            if self._lauf != lauf or self._zustand != ANALYSIERT:
                return
            if grund is not None:
                self._zustand = BEREIT
                self._seit = None
                self._meldung = grund
            else:
                self.speicher.markiere(int(s["id"]) for s in strecke)  # auch über das Gekürzte
                self._oeffne_vorschau(gekuerzt=gekuerzt)
                nachholen = True
        if nachholen:
            # Was während der Analyse gesagt wurde, holt der Souffleur in seinem Thread nach.
            with contextlib.suppress(Exception):  # ohne Souffleur gibt es nichts nachzuholen
                souffleur.hole_nach()  # type: ignore[attr-defined]

    def warte(self, timeout: float = 20.0) -> bool:
        """Für Tests: bis keine Analyse mehr läuft."""
        ende = time.monotonic() + timeout
        while time.monotonic() < ende:
            with self._lock:
                if self._zustand != ANALYSIERT:
                    return True
            time.sleep(0.02)
        return False

    # --- Vorschau und „Run“ ---------------------------------------------------------------------

    def _gleiche_ab(self) -> None:
        """Ist die Build-Nachricht zu Ende, werden ihre Wünsche ``uebergeben`` (``erledigt``) oder
        wieder ``offen``, und die Zeile zeigt das Ergebnis. Hält die eigene Sperre nicht, während
        Forge gefragt wird."""
        self._pflege_diktat()
        with self._lock:
            build, klaerung = self._build, self._klaerung
        if build is None:
            if klaerung is None:
                return
            # Im Forge-Fenster wurde in der Klärung eine Nachricht gesendet (REQ-21, Kriterien 15 und
            # 16; Nachtrag 3 zu WP-21, M1). Es zählt die erste Nachricht nach der Klärungsnachricht:
            # - nach Fragen gilt sie als Antwort - die Zeile folgt dem Lauf mit dem gehaltenen Paket;
            # - nach einer Ablehnung baut nur „Trotzdem bauen“ das abgelehnte Paket. Eine gewöhnliche
            #   Nachricht beendet die Klärung beim Start: Zeile ``bereit``, Wünsche wieder offen -
            #   gleich wie sie endet; ihr Ergebnis gehört nicht zum Paket.
            folge = self.forge.nachricht_nach(klaerung["nachricht"])
            if folge is None:
                return
            folgt = klaerung["art"] == RUECKFRAGE
            if not folgt:
                n = self.forge.nachricht(folge)
                folgt = n is not None and n.get("trotzdem_von") == klaerung["nachricht"]
            with self._lock:
                if self._klaerung is not klaerung:
                    return
                if folgt:
                    self._uebernimm_build(folge, klaerung)
                    build = self._build
                else:
                    self._klaerung = None
                    self._zustand = BEREIT
                    self._seit = None
                    self._grund = None
                    self._ergebnis = None
            if not folgt:
                self._gib_zurueck(klaerung, wm.OFFEN)
                return
        n = self.forge.nachricht(build["nachricht"])
        if n is not None and n["zustand"] == LAEUFT:
            return
        with self._lock:
            if self._build is not build:
                return
            self._build = None
            self._seit = None
            if n is not None and n["zustand"] in (RUECKFRAGE, ABGELEHNT):
                # REQ-21, Kriterien 15 und 16: Das Paket bleibt gehalten, die Wünsche bleiben ``im_bau``.
                self._zustand = KLAERUNG
                self._klaerung = {
                    **build,
                    "art": n["zustand"],
                    "fragen": list(n.get("fragen") or []),
                    "grund": n.get("ablehnung") or "",
                }
                in_klaerung = True
            else:
                in_klaerung = False
                self._zustand = BEREIT
                erledigt = n is not None and n["zustand"] == ERLEDIGT
                antwort = "\n".join(z["text"] for z in n["zeilen"] if z["art"] == "agent") if n is not None else ""
                if n is not None:
                    # Ein ausgewerteter Block (Startvorschlag) steht nicht roh im Ergebnis (Nachtrag 1, N6).
                    antwort = ohne_bloecke(antwort, n.get("ausgewertet") or ())
                self._ergebnis = {
                    "nachricht": build["nachricht"],
                    "zustand": n["zustand"] if n is not None else None,
                    "dateien": len(n["dateien"]) if n is not None else 0,
                    "antwort": antwort[:ANTWORT_MAX],
                    "grund": n["grund"] if n is not None else None,
                }
                # REQ-22, Kriterium 15: Zeilen der Antwort, die mit „Annahme:“ beginnen - auf dem
                # Server gezählt, über die ganze Antwort (nicht nur ihren Anfang).
                self._annahmen = sum(1 for z in antwort.splitlines() if z.strip().startswith(ANNAHME))
        if in_klaerung:
            # Gleich weiter: Im Forge-Fenster kann schon eine Nachricht gesendet worden sein, bevor
            # die Karte das Ende des Builds bemerkt hat.
            self._gleiche_ab()
            return
        self._gib_zurueck(build, wm.UEBERGEBEN if erledigt else wm.OFFEN)

    def _gib_zurueck(self, paket: dict, nach: str) -> None:
        """Die Wünsche und Diktat-Blöcke eines Pakets verlassen ``im_bau``: ``uebergeben`` oder wieder
        ``offen`` - für Blöcke gilt dasselbe wie für Wünsche (REQ-22, Kriterium 12)."""
        self.speicher.setze_zustand(paket["kennungen"], wm.IM_BAU, nach)
        self.speicher.setze_block_zustand([b.kennung for b in paket.get("bloecke") or []], wm.IM_BAU, nach)

    def _uebernimm_build(self, nachricht_id: str, paket: dict) -> None:
        """Aufrufer hält die Sperre: Die Zeile baut - mit diesem Paket (Wünsche ``im_bau``, Standbilder)."""
        self._build = {
            "nachricht": nachricht_id,
            "kennungen": list(paket["kennungen"]),
            "wuensche": list(paket["wuensche"]),
            "bloecke": list(paket.get("bloecke") or []),
            "bilder": list(paket["bilder"]),
        }
        self._klaerung = None
        self._zustand = BAUT
        self._seit = time.time()
        self._basis = None
        self._abgewaehlt.clear()
        self._grund = None
        self._ergebnis = None
        self._gekuerzt = False

    def _paket(self) -> dict:
        """Das Paket der Vorschau: die höchstens fünf ältesten offenen Wünsche, die Zahl der
        wartenden, die Standbilder und die Fassungsnummer."""
        offene = self.speicher.offene()
        wuensche = offene[:PAKET_MAX]
        # REQ-22, Kriterium 10: Alle offenen Diktat-Blöcke gehören dazu; sie warten nie.
        bloecke = self.speicher.offene_bloecke()
        mitschrift = self.speicher.mitschrift_bloecke()
        bilder = waehle_standbilder(wuensche, self.forge.marken(), bloecke) if wuensche or bloecke else []
        with self._lock:
            basis = self._basis or {}
            for b in bilder:
                b["mit"] = b["name"] not in self._abgewaehlt
            teile: list = [[w.als_dict() for w in wuensche], [b["name"] for b in bilder if b["mit"]]]
            if bloecke:
                # Ändert sich ein Block (Nachrücken, Streichen), ändert sich die Fassung. Ohne Block
                # bleibt der Inhalt, wie er vor REQ-22 war.
                teile.append([b.als_dict() for b in bloecke])
            inhalt = json.dumps(
                teile,
                ensure_ascii=False,
                sort_keys=True,
            )
            kennzahl = hashlib.sha256(inhalt.encode("utf-8")).hexdigest()
            if kennzahl != self._fassung_inhalt:
                # Jede Änderung am Inhalt - nicht an der Zahl der wartenden - ergibt eine neue Fassung.
                self._fassung_inhalt = kennzahl
                self._fassung += 1
            eintraege = []
            for w in wuensche:
                vorher = basis.get(w.kennung)
                marke = None
                if self._basis is not None:
                    marke = (
                        MARKE_NEU if vorher is None else MARKE_GEAENDERT if vorher != (w.satz, w.rueckfrage) else None
                    )
                eintraege.append({**w.als_dict(), "markierung": marke})
            return {
                "fassung": self._fassung,
                "wuensche": eintraege,
                "warten": len(offene) - len(wuensche),
                "bilder": bilder,
                # Je Block: Kennung, Zustand, Zeiten, Zeilen (Kennung, Zeit, Wortlaut) und ob noch
                # mitgeschrieben wird.
                "bloecke": [{**b.als_dict(), "mitschrift": b.kennung in mitschrift} for b in bloecke],
                "_wuensche": wuensche,
                "_bloecke": bloecke,
            }

    def zurueck(self) -> None:
        """„Zurück“: ``bereit``. Die offenen Wünsche und die Marke bleiben; nachgezogen wird nicht mehr."""
        with self._lock:
            if self._zustand != VORSCHAU:
                return
            self._zustand = BEREIT
            self._basis = None
            self._abgewaehlt.clear()
            self._grund = None
        self.speicher.setze_nachziehen(False)

    def streiche(self, kennung: str) -> None:
        """Kreuz am Stichpunkt: der Wunsch ist endgültig gestrichen; ein wartender rückt nach."""
        with self._lock:
            if self._zustand != VORSCHAU:
                raise ForgeFehler(tr("Streichen geht nur in der Vorschau."))
        if not self.speicher.setze_zustand([kennung], wm.OFFEN, wm.GESTRICHEN):
            raise ForgeFehler(tr("Diesen offenen Wunsch gibt es nicht."))

    def streiche_block(self, kennung: str, segment_id: int | None = None) -> None:
        """Kreuz am Diktat-Block (REQ-22, Kriterium 9): der ganze Block ist endgültig gestrichen -
        oder, mit ``segment_id``, nur diese Zeile; die letzte gestrichene Zeile streicht den Block."""
        with self._lock:
            if self._zustand != VORSCHAU:
                raise ForgeFehler(tr("Streichen geht nur in der Vorschau."))
        if segment_id is None:
            if not self.speicher.streiche_block(kennung):
                raise ForgeFehler(tr("Diesen offenen Diktat-Block gibt es nicht."))
        elif not self.speicher.streiche_block_zeile(kennung, segment_id):
            raise ForgeFehler(tr("Diese Zeile gibt es in diesem offenen Diktat-Block nicht."))

    def waehle_bild(self, name: str, mit: bool) -> None:
        """Im Forge-Fenster ein Standbild des Pakets ab- oder wieder anwählen; die Abwahl gehört
        zum Paket und gilt auch, wenn „Run“ im Souffleur gedrückt wird."""
        with self._lock:
            if self._zustand != VORSCHAU:
                raise ForgeFehler(tr("Standbilder lassen sich nur in der Vorschau abwählen."))
            if mit:
                self._abgewaehlt.discard(name)
            else:
                self._abgewaehlt.add(name)

    def run(self, fassung: int) -> str:
        """„Run“: das gezeigte Paket als eine Nachricht an Forge. Abgelehnt, wenn die Fassung nicht
        die aktuelle ist oder ``Forge.run`` ablehnt - die Vorschau bleibt dann."""
        self._gleiche_ab()
        with self._lock:
            if not self._an or self._zustand != VORSCHAU:
                raise ForgeFehler(tr("„Run“ gibt es erst in der Vorschau."))
        paket = self._paket()
        wuensche: list[wm.Wunsch] = paket["_wuensche"]
        bloecke: list[wm.DiktatBlock] = paket["_bloecke"]
        if fassung != paket["fassung"]:
            raise Veraltet(tr("Das Paket hat sich geändert – bitte die neue Fassung ansehen."), self.status())
        if self.speicher.wird_mitgeschrieben():
            # REQ-22, Kriterium 5: Der letzte Satz fehlt nie im Bau - längstens 20 Sekunden Sitzungsuhr.
            grund = tr("Das Diktat wird noch mitgeschrieben – „Run“ geht in wenigen Sekunden.")
            with self._lock:
                self._grund = grund
            raise ForgeFehler(grund)
        if not wuensche and not bloecke:
            raise ForgeFehler(tr("Das Paket ist leer."))
        # In einem Schritt mit der Prüfung der Fassung: die Wünsche des Pakets werden ``im_bau``,
        # bevor Forge läuft. Was der Souffleur ab jetzt meldet, ändert sie nicht mehr.
        im_bau = self.speicher.nimm_in_bau([w.als_dict() for w in wuensche], PAKET_MAX)
        if im_bau is None:
            raise Veraltet(tr("Das Paket hat sich geändert – bitte die neue Fassung ansehen."), self.status())
        kennungen = [w.kennung for w in im_bau]
        # Ebenso die Blöcke: Rückt gerade noch eine Zeile nach, ist das eine neue Fassung.
        bloecke_im_bau = self.speicher.nimm_bloecke_in_bau([b.als_dict() for b in bloecke])
        if bloecke_im_bau is None:
            self.speicher.setze_zustand(kennungen, wm.IM_BAU, wm.OFFEN)
            raise Veraltet(tr("Das Paket hat sich geändert – bitte die neue Fassung ansehen."), self.status())
        bilder = [b["name"] for b in paket["bilder"] if b["mit"]]
        halten = {"kennungen": kennungen, "wuensche": im_bau, "bloecke": bloecke_im_bau, "bilder": bilder}
        try:
            nachricht_id = self.forge.run(build_nachricht(im_bau, bloecke_im_bau), build_bilder=bilder)
        except BaseException as exc:
            # Abgelehnt: wieder offen, in alter Reihenfolge; die Vorschau bleibt.
            self._gib_zurueck(halten, wm.OFFEN)
            if isinstance(exc, ForgeFehler):
                with self._lock:
                    self._grund = str(exc)
            raise
        # Während des Baus wird nichts nachgezogen: Was jetzt gesagt wird, ist die nächste Strecke.
        self.speicher.setze_nachziehen(False)
        with self._lock:
            self._uebernimm_build(nachricht_id, halten)
        return nachricht_id

    # --- Diktat (REQ-22) ------------------------------------------------------------------------

    def _uhr(self) -> float | None:
        """Die Sitzungsuhr des Souffleurs der laufenden bzw. letzten Sitzung - ``None`` ohne sie."""
        souffleur = self._souffleur()
        uhr = getattr(souffleur, "uhr", None)
        try:
            return float(uhr.jetzt()) if uhr is not None and uhr.jetzt() is not None else None
        except Exception:  # noqa: BLE001 - ohne lesbare Uhr gibt es keine Zeit
            return None

    def _pflege_diktat(self) -> None:
        """Was am Diktat ohne Klick geschieht: Endet die Sitzung im Diktat, endet das Diktat mit ihr
        (Kriterium 3). Und: Ist die Frist eines beendeten Diktats um - oder die Aufnahme beendet -,
        wird zu seinem Block nicht mehr mitgeschrieben (Kriterium 5). Ein Diktat ohne Zeile meldet
        sich dann in der Statuszeile (Kriterium 6)."""
        laeuft = self._laeuft()
        with self._lock:
            endet = self._an and self._zustand == DIKTAT and not laeuft
        if endet:
            self._beende_diktat()
        self.speicher.schliesse_diktate(self._uhr(), aufnahme_laeuft=laeuft)
        if self.speicher.hole_diktat_leer():
            with self._lock:
                # Läuft schon das nächste Diktat, bleibt dessen Laufzeit stehen (Kriterium 1): Die
                # Meldung des früheren verdrängt sie nicht.
                if self._zustand != DIKTAT:
                    self._notiz = tr("Im Diktat wurde nichts mitgeschrieben.")

    def diktat_start(self) -> None:
        """„Diktieren“: die Zeit der Sitzungsuhr merken, Zustand ``diktat``. Nur aus ``bereit`` oder
        ``vorschau``, bei eingeschaltetem Forge-Modus und laufender, nicht pausierter Sitzung. Kein
        KI-Aufruf, kein Agentenlauf; nachgezogen wird im Diktat nicht."""
        self._gleiche_ab()
        uhr = self._uhr()
        gesperrt = self._diktieren_gesperrt(uhr, self._stand_des_souffleurs(mit_segmenten=False))
        play = self.forge.play_kurz()
        with self._lock:
            if not self._an:
                raise ForgeFehler(tr("Der Forge-Modus ist nicht eingeschaltet."))
            if self._zustand not in (BEREIT, VORSCHAU):
                raise ForgeFehler(
                    {
                        ANALYSIERT: tr("Die Analyse läuft – „Diktieren“ gibt es danach wieder."),
                        BAUT: tr("Forge baut gerade – „Diktieren“ gibt es danach wieder."),
                        KLAERUNG: tr("Erst die Klärung abschließen: antworten, trotzdem bauen oder verwerfen."),
                        DIKTAT: tr("Das Diktat läuft schon."),
                    }[self._zustand]
                )
            if gesperrt is not None:
                raise ForgeFehler(gesperrt)
            assert uhr is not None  # noqa: S101 - Typ-Verengung: ohne Uhr ist „Diktieren“ gesperrt
            self._zustand = DIKTAT
            self._seit = time.time()
            # Die Meldung eines früheren Diktats ohne Zeile verdrängt die Laufzeit nie (Kriterium 6).
            self._notiz, self._notiz_sperrgrund = None, False
            self._basis = None
            self._abgewaehlt.clear()
            self._grund = None
            self._meldung = None
            self._gekuerzt = False
            self._ergebnis = None  # Kriterium 15: Das Ergebnis steht bis zum nächsten Build, Diktat oder Start
            if play is not None and not play["laeuft"]:
                # Ebenso Exit-Code und Ausgabe des beendeten Startbefehls: Mit dem Diktat beginnt der
                # nächste Build (REQ-21, Kriterium 12c) - wie in ``build``.
                self._play_weg = play["gestartet"]
            self.speicher.setze_nachziehen(False)
            self.speicher.beginne_diktat(uhr)

    def _diktieren_gesperrt(self, uhr: float | None, souffleur: dict | None) -> str | None:
        """Warum „Diktieren“ gerade nicht geht - ``None``, wenn es geht (den Zustand der Zeile prüft
        der Aufrufer). ``souffleur``: der Stand des Souffleurs der Sitzung im Forge-Modus. Hält die
        eigene Sperre nicht."""
        if not self._laeuft() or uhr is None or souffleur is None:
            return tr("„Diktieren“ geht nur in einer laufenden Sitzung.")
        if self._pausiert():
            return tr("Das Abspielen ist angehalten – „Diktieren“ geht erst, wenn es weiterläuft.")
        return None

    def _beende_diktat(self) -> None:
        """Das Diktat endet zur jetzigen Zeit der Sitzungsuhr; die Zeilen der Mikrofonspur aus der
        Spanne werden der Block. Danach steht die Vorschau - über den vorhandenen Weg, ohne Analyse."""
        stand = self._stand_des_souffleurs()
        uhr = self._uhr()
        with self._lock:
            if self._zustand != DIKTAT:
                return
            seit = self.speicher.diktat_seit()
            self.speicher.beende_diktat(uhr if uhr is not None else (seit or 0.0), (stand or {}).get("segmente") or [])
            self._lauf += 1
            self._oeffne_vorschau(gekuerzt=False)

    def diktat_ende(self) -> None:
        """„Diktat beenden“: ``vorschau`` mit dem Block und den offenen Wünschen - ohne KI-Aufruf."""
        with self._lock:
            if not self._an or self._zustand != DIKTAT:
                raise ForgeFehler(tr("Es läuft kein Diktat."))
        self._beende_diktat()
        self._pflege_diktat()

    # --- Starten aus der Karte (REQ-21, Kriterien 12b und 12c) ----------------------------------

    def starte(self, befehl: str) -> None:
        """„Starten“: genau die gezeigte Befehlszeile - ein Vorschlag des Agenten wird dabei
        übernommen, gestartet wird über den Weg von „Play“. Nur in ``bereit``; hat sich der
        angebotene Befehl geändert, wird abgelehnt und der neue Stand gezeigt (``Veraltet``)."""
        self._gleiche_ab()
        with self._lock:
            if not self._an or self._zustand != BEREIT:
                raise ForgeFehler(tr("„Starten“ gibt es in der Karte nur, wenn die Zeile bereit ist."))
        try:
            self.forge.starte_angebot(befehl)
        except StartGeaendert as exc:
            raise Veraltet(str(exc), self.status()) from exc

    # --- Klärung (REQ-21) ---------------------------------------------------------------------

    def _klaerung_der_art(self, art: str) -> dict:
        self._gleiche_ab()
        with self._lock:
            klaerung = self._klaerung
            if not self._an or self._zustand != KLAERUNG or klaerung is None:
                raise ForgeFehler(tr("Es steht keine Klärung an."))
            if klaerung["art"] != art:
                raise ForgeFehler(
                    tr("Der Agent hat abgelehnt – „Trotzdem bauen“ oder „Verwerfen“.")
                    if klaerung["art"] == ABGELEHNT
                    else tr("Der Agent hat Fragen gestellt – „Run“ oder „Verwerfen“.")
                )
            if self._klaerung_startet:
                raise ForgeFehler(tr("Der Lauf der Klärung startet gerade."))
            # In einem Schritt mit der Prüfung: Ab hier greift „Verwerfen“ nicht mehr dazwischen.
            self._klaerung_startet = True
            return klaerung

    def _nach_klaerung(self, klaerung: dict, starte: Callable[[], str]) -> str:
        """Den zweiten Lauf einer Klärung starten. Es gelten die Bedingungen von „Run“; lehnt Forge
        ab, bleibt die Klärung mit dem Grund stehen."""
        try:
            nachricht_id = starte()
        except BaseException as exc:
            with self._lock:
                self._klaerung_startet = False
                if isinstance(exc, ForgeFehler):
                    self._grund = str(exc)
            raise
        with self._lock:
            self._klaerung_startet = False
            if self._klaerung is klaerung:
                self._uebernimm_build(nachricht_id, klaerung)
        return nachricht_id

    def klaerung_run(self, antwort: str = "") -> str:
        """„Run“ nach Fragen - mit oder ohne Antwort: dasselbe Paket als neue Nachricht, ergänzt um
        die Fragen, die Antwort des Moderators und die Anweisung, jetzt zu bauen (Kriterium 15)."""
        klaerung = self._klaerung_der_art(RUECKFRAGE)

        def starte() -> str:
            text = klaerung_nachricht(klaerung["wuensche"], klaerung["fragen"], antwort, klaerung.get("bloecke") or ())
            return self.forge.run(text, build_bilder=klaerung["bilder"])

        return self._nach_klaerung(klaerung, starte)

    def klaerung_trotzdem(self) -> str:
        """„Trotzdem bauen“ nach einer Ablehnung: derselbe Auftrag noch einmal, mit dem Zusatz von
        Forge (Kriterium 17) - je Ablehnung einmal."""
        klaerung = self._klaerung_der_art(ABGELEHNT)
        return self._nach_klaerung(klaerung, lambda: self.forge.trotzdem(klaerung["nachricht"]))

    def klaerung_verwerfen(self) -> None:
        """„Verwerfen“: Die Wünsche des Pakets sind wieder offen, wie nach einem gescheiterten Build."""
        self._gleiche_ab()
        with self._lock:
            klaerung = self._klaerung
            if self._zustand != KLAERUNG or klaerung is None:
                raise ForgeFehler(tr("Es steht keine Klärung an."))
            if self._klaerung_startet:
                # „Run“ bzw. „Trotzdem bauen“ ist schon unterwegs: Der Lauf läuft (oder wird gleich abgelehnt).
                raise ForgeFehler(tr("Der Lauf der Klärung startet gerade."))
            self._klaerung = None
            self._zustand = BEREIT
            self._seit = None
            self._grund = None
            self._ergebnis = None
        self._gib_zurueck(klaerung, wm.OFFEN)

    # --- „an Forge“ -------------------------------------------------------------------------

    def an_forge(self, segment_id: int) -> dict:
        """Aus einer fertigen Transkript-Zeile einen Wunsch anlegen - ohne KI. Den Wortlaut nimmt
        der Server aus den Segmenten der Sitzung, nicht aus dem Aufruf."""
        if not self.an:
            raise ForgeFehler(tr("Der Forge-Modus ist nicht eingeschaltet."))
        segment = self._segment(segment_id)
        if segment is None or not str(segment.get("text") or "").strip():
            raise ForgeFehler(tr("Diese Transkript-Zeile gibt es nicht."))
        seit = self.speicher.diktat_seit()
        im_diktat = (
            seit is not None and segment.get("track") == wm.SPUR_MIKROFON and float(segment.get("start") or 0.0) >= seit
        )
        if im_diktat or self.speicher.ist_diktiert(segment_id):
            # REQ-22, Kriterium 7: Die Zeile gehört oder gehörte zu einem Diktat-Block - kein Wunsch.
            # Ebenso eine Zeile der Mikrofonspur, deren Beginn im laufenden Diktat liegt: Sie steht
            # beim Ende im Block.
            return {"neu": False, "meldung": tr("Diese Zeile ist schon diktiert.")}
        wunsch = self.speicher.von_hand({**segment, "id": segment_id})
        if wunsch is None:
            return {"neu": False, "meldung": tr("Zu dieser Zeile gibt es schon einen Wunsch.")}
        return {"neu": True, "kennung": wunsch.kennung, "meldung": ""}

    # --- Abfrage ----------------------------------------------------------------------------

    def _status(self, zustand: str, seit: float | None, kurz: dict, souffleur: dict | None) -> tuple[dict, str | None]:
        """Der Statustext der Zeile: genau eine Art (Kriterium 34), dazu Zeitpunkte - die Laufzeiten
        bildet die Oberfläche. Zweiter Wert: der Hinweis der zweiten, kleineren Zeile."""
        if kurz["arbeit"] == "einlesen":
            hinweis = ART_EINLESEN  # an erster Stelle (Kriterium 34)
        elif kurz["angeheftet"] and not kurz["bestandsbild"]:
            hinweis = ART_KEIN_BESTANDSBILD
        elif kurz["angeheftet"] and kurz["zustand"] == "unbestaetigt":
            hinweis = ART_UNBESTAETIGT
        else:
            hinweis = None
        if zustand == ANALYSIERT:
            return {"art": ART_ANALYSIERT, "seit": seit}, hinweis
        if zustand == BAUT:
            with self._lock:
                build = self._build
            n = self.forge.nachricht(build["nachricht"]) if build is not None else None
            # REQ-21, Kriterium 18: dazu die Zahl der bisherigen Schritte; ohne Schritt „denkt nach …“.
            # Forge zählt sie unabhängig von der Obergrenze des Verlaufs (Nachtrag 1, N4).
            return {
                "art": ART_BAUT,
                "seit": seit,
                "schritt": n["schritt"] if n is not None else None,
                "schritte": int(n["schritte"]) if n is not None else 0,
            }, hinweis
        if zustand == KLAERUNG:
            with self._lock:
                klaerung = self._klaerung or {}
            # Nach Fragen: die Fragen (höchstens drei); nach einer Ablehnung: der Grund.
            return {
                "art": ART_KLAERUNG,
                "klaerung": klaerung.get("art"),
                "fragen": list(klaerung.get("fragen") or []),
                "grund": klaerung.get("grund") or "",
            }, hinweis
        if zustand == VORSCHAU:
            laeuft, zuletzt = self.speicher.fenster_stand()
            if souffleur is None or not self._laeuft():
                grund = tr("Sitzung beendet")
            elif not souffleur["sammelt"]:
                grund = souffleur["meldung"]
            else:
                grund = None
            if grund is not None:
                return {"art": ART_ZIEHT_NICHT_NACH, "grund": grund}, hinweis
            if laeuft:
                return {"art": ART_WERTET_AUS}, hinweis
            return {"art": ART_HOERT_ZU, "seit": zuletzt}, hinweis
        # bereit: Ergebnis, Grund und Kürzung gehen nie verloren, gleich welche Art gilt. Gibt es
        # ein Ergebnis oder einen Grund, ist das der Haupttext (Art ``bereit``) und der Hinweis die
        # zweite Zeile; sonst ist der Hinweis selbst der Haupttext.
        with self._lock:
            ergebnis = dict(self._ergebnis) if self._ergebnis is not None else None
            bericht = {
                "ergebnis": ergebnis,
                "grund": self._meldung or (kurz["meldung"] if not kurz["angeheftet"] else None),
                "gekuerzt": self._gekuerzt,
            }
        if ergebnis is not None:
            # REQ-21, Kriterium 12: „Startbefehl vorgeschlagen“ - solange der Vorschlag im
            # Forge-Fenster noch nicht übernommen ist.
            n = self.forge.nachricht(ergebnis.pop("nachricht", None) or "")
            ergebnis["startbefehl"] = bool(n is not None and n.get("vorschlag"))
        if hinweis is None or bericht["ergebnis"] is not None or bericht["grund"]:
            return {"art": ART_BEREIT, **bericht}, hinweis
        if hinweis == ART_EINLESEN:
            return {
                "art": ART_EINLESEN,
                "seit": kurz["arbeit_seit"],
                "schritt": kurz["einlesen_schritt"],
                "schritte": kurz["einlesen_schritte"],
                **bericht,
            }, None
        return {"art": hinweis, **bericht}, None

    # --- Aufgeräumte Zeile (REQ-22): ein Statustext, ein hervorgehobener Knopf --------------------

    def _fortschritt(self, schritte: int, schritt: str | None) -> str:
        """Woran der Agent arbeitet (REQ-21, Kriterium 18): die Schrittzahl steht vorn."""
        if schritte > 0 and schritt:
            return f"{tr('Schritt {n}', n=schritte)} · {schritt}"
        return tr("denkt nach …")

    def _ergebnis_text(self, e: dict) -> str:
        """Kriterium 15: „gebaut · n Dateien · n Annahmen“, „ohne Änderung“, „gescheitert: Grund“, „abgebrochen“."""
        zustand = e.get("zustand")
        if zustand == ERLEDIGT:
            with self._lock:
                a = self._annahmen
            n = int(e.get("dateien") or 0)
            teile = [tr("gebaut"), tr("1 Datei") if n == 1 else tr("{n} Dateien", n=n)]
            if a:
                teile.append(tr("1 Annahme") if a == 1 else tr("{n} Annahmen", n=a))
            return " · ".join(teile)
        if zustand == "ohne_aenderung":
            return tr("ohne Änderung")
        if zustand == "gescheitert":
            grund = wm.einzeilig(e.get("grund") or "")
            return tr("gescheitert: {grund}", grund=grund) if grund else tr("gescheitert")
        if zustand == "abgebrochen":
            return tr("abgebrochen")
        return tr("bereit")

    def _zeile(self, block: dict, kurz: dict, notiz: str | None) -> dict:
        """Der **eine** Statustext der Zeile samt Art und wahlweisem Verweis (Kriterien 14 bis 16).
        Vor allem anderen steht der Grund einer abgelehnten Aktion (bis zur nächsten Aktion). In
        ``diktat``, ``analysiert``, ``baut`` und ``klaerung`` steht sonst der Status des Zustands. In
        der Vorschau gehen ihm die Hinweise vor (Einlesen läuft, kein Bestandsbild, Startbefehle
        nicht bestätigt). In ``bereit`` gilt: Einlesen läuft - ein laufender Startbefehl (danach
        sein Exit-Code) - das Ergebnis eines Builds - kein Bestandsbild - Startbefehle nicht
        bestätigt - „bereit“. Ein Dauerhinweis verdeckt also nie „gebaut“, „gescheitert“ oder
        „läuft seit“."""
        zustand, status, jetzt = block["zustand"], block["status"], block["jetzt"]
        hinweis = block["hinweis"] or (status["art"] if status["art"] in _HINWEISE else None)
        einlesen_laeuft = hinweis == ART_EINLESEN

        def zeile(text: str, art: str, verweis: str | None = None, *, balken: bool = False) -> dict:
            return {"text": text, "art": art, "verweis": verweis, "balken": balken or einlesen_laeuft}

        def zeile_des_hinweises() -> dict:
            if hinweis == ART_EINLESEN:
                text = tr("liest Projekt ein … {dauer}", dauer=_m_ss(jetzt - (kurz["arbeit_seit"] or jetzt)))
                return zeile(
                    f"{text} · {self._fortschritt(kurz['einlesen_schritte'], kurz['einlesen_schritt'])}", ART_EINLESEN
                )
            if hinweis == ART_KEIN_BESTANDSBILD:
                return zeile(tr("kein Bestandsbild"), ART_KEIN_BESTANDSBILD, VERWEIS_EINLESEN)
            return zeile(tr("Startbefehle nicht bestätigt"), ART_UNBESTAETIGT, VERWEIS_STARTBEFEHLE)

        if notiz:
            return zeile(notiz, Z_GRUND)
        if zustand not in HINWEIS_VOR_STATUS:
            hinweis = None
        if hinweis is not None and (zustand == VORSCHAU or hinweis == ART_EINLESEN):
            return zeile_des_hinweises()
        if zustand == DIKTAT:
            diktat = block["diktat"] or {}
            return zeile(tr("Diktat läuft seit {dauer}", dauer=_m_ss(diktat.get("dauer_s"))), Z_DIKTAT)
        if zustand == ANALYSIERT:
            dauer = _m_ss(jetzt - (status.get("seit") or jetzt))
            return zeile(tr("analysiert … {dauer}", dauer=dauer), ART_ANALYSIERT, balken=True)
        if zustand == BAUT:
            text = tr("baut seit {dauer}", dauer=_m_ss(jetzt - (status.get("seit") or jetzt)))
            schritt = self._fortschritt(int(status.get("schritte") or 0), status.get("schritt"))
            return zeile(f"{text} · {schritt}", ART_BAUT, balken=True)
        if zustand == KLAERUNG:
            if status.get("klaerung") == ABGELEHNT:
                return zeile(tr("abgelehnt – du entscheidest"), ART_KLAERUNG)
            n = len(status.get("fragen") or [])
            text = tr("1 Frage vor dem ersten Bau") if n == 1 else tr("{n} Fragen vor dem ersten Bau", n=n)
            return zeile(text, ART_KLAERUNG)
        if zustand == VORSCHAU:
            paket = block["paket"] or {}
            teile = []
            bloecke = len(paket.get("bloecke") or [])
            if bloecke:
                teile.append(tr("1 Diktat") if bloecke == 1 else tr("{n} Diktate", n=bloecke))
            if block["mitschrift"]:
                teile.append(tr("wird noch mitgeschrieben …"))
                return zeile(" · ".join(teile), Z_VORSCHAU)
            punkte = len(paket.get("wuensche") or [])
            if punkte or not bloecke:
                teile.append(tr("1 Punkt") if punkte == 1 else tr("{n} Punkte", n=punkte))
            if status["art"] == ART_WERTET_AUS:
                teile.append(tr("wertet aus …"))
            elif status["art"] == ART_ZIEHT_NICHT_NACH:
                teile.append(tr("zieht nicht nach: {grund}", grund=status.get("grund") or ""))
            else:
                teile.append(tr("hört weiter zu"))
            return zeile(" · ".join(teile), Z_VORSCHAU)
        # bereit: ein laufender Startbefehl - sein Exit-Code - das Ergebnis des letzten Builds - „bereit“.
        play = block["play"]
        if play is not None and play["laeuft"]:
            text = tr("läuft seit {dauer}", dauer=_m_ss(jetzt - (play.get("seit") or jetzt)))
            adresse = play.get("adresse") or ""
            return zeile(f"{text} · {adresse}" if _ADRESSE_RE.match(adresse) else text, Z_LAEUFT)
        if play is not None:
            return zeile(tr("Exit-Code {code}", code=play.get("exit_code")), Z_BEENDET)
        if status.get("ergebnis"):
            return zeile(self._ergebnis_text(status["ergebnis"]), Z_ERGEBNIS)
        if hinweis is not None:
            return zeile_des_hinweises()  # kein Bestandsbild, dann Startbefehle nicht bestätigt
        return zeile(tr("bereit"), ART_BEREIT)

    def _knoepfe(self, block: dict, diktieren_gesperrt: str | None) -> tuple[dict, str | None]:
        """Die Tabelle aus Kriterium 14: je Stand **ein** hervorgehobener Knopf (``haupt``, oder
        keiner) und die nachgeordneten (``neben``); ``gesperrt`` nennt je gesperrtem Knopf den
        Grund. Zweiter Wert: der eine Inhaltsblock (Vorschau, Klärung oder Start) - oder keiner."""
        zustand, status, play = block["zustand"], block["status"], block["play"]
        gesperrt: dict[str, str] = {}
        haupt: str | None = None
        neben: list[str] = []
        inhalt: str | None = None
        if zustand == DIKTAT:
            haupt = K_DIKTAT_BEENDEN
        elif zustand == VORSCHAU:
            haupt, neben, inhalt = K_RUN, [K_DIKTIEREN, K_ZURUECK], INHALT_VORSCHAU
            paket = block["paket"] or {}
            if block["mitschrift"]:
                gesperrt[K_RUN] = tr("Das Diktat wird noch mitgeschrieben – „Run“ geht in wenigen Sekunden.")
            elif not paket.get("wuensche") and not paket.get("bloecke"):
                gesperrt[K_RUN] = tr("Das Paket ist leer.")
        elif zustand == BAUT:
            haupt = K_STOP
        elif zustand == KLAERUNG:
            haupt = K_TROTZDEM if status.get("klaerung") == ABGELEHNT else K_KLAERUNG_RUN
            neben, inhalt = [K_VERWERFEN], INHALT_KLAERUNG
        elif zustand == BEREIT:
            if play is not None and play["laeuft"]:
                inhalt = INHALT_START
                if _ADRESSE_RE.match(play.get("adresse") or ""):
                    haupt, neben = K_OEFFNEN, [K_PLAY_STOP, K_BUILD, K_DIKTIEREN]
                else:
                    haupt, neben = K_PLAY_STOP, [K_BUILD, K_DIKTIEREN]
            elif block["start"] is not None and status.get("ergebnis"):
                # nach einem Build, mit Startbefehl: „Starten“ ist der nächste Schritt
                haupt, neben, inhalt = K_STARTEN, [K_BUILD, K_DIKTIEREN], INHALT_START
            elif block["start"] is not None:
                # nichts gebaut, aber das Projekt hat einen Startbefehl (REQ-21, Kriterium 12b): „Build“ bleibt
                # der hervorgehobene Knopf, „Starten“ steht nachgeordnet dabei.
                haupt, neben, inhalt = K_BUILD, [K_DIKTIEREN, K_STARTEN], INHALT_START
            else:
                haupt, neben = K_BUILD, [K_DIKTIEREN]
                if play is not None:
                    inhalt = INHALT_START  # der beendete Startbefehl: Befehl und letzte Zeilen der Ausgabe
        if K_DIKTIEREN in neben and diktieren_gesperrt is not None:
            gesperrt[K_DIKTIEREN] = diktieren_gesperrt
        return {"haupt": haupt, "neben": neben, "gesperrt": gesperrt}, inhalt

    def _menue(self, kurz: dict) -> list[dict]:
        """Kriterium 17: genau vier Einträge. Ein Eintrag, der gerade nicht geht, ist gesperrt und
        nennt den Grund (Agent arbeitet, Sitzung läuft)."""
        arbeitet = tr("geht nicht, solange Forge arbeitet") if kurz["arbeit"] is not None else None
        sitzung = tr("geht nicht, solange die Sitzung läuft") if self._laeuft() else None
        gruende = {"fenster": None, "einlesen": arbeitet, "regeln": None, "wechseln": sitzung or arbeitet}
        return [{"id": eintrag, "gesperrt": gruende[eintrag]} for eintrag in MENUE]

    def aktion(self, tu: Callable[[], object]) -> object:
        """Eine Aktion der Zeile (ein Klick): Der Grund der vorigen Ablehnung erlischt; lehnt diese
        ab, steht ihr Grund im Statustext - bis zur nächsten Aktion (Kriterium 16)."""
        with self._lock:
            self._notiz = None
            self._notiz_sperrgrund = False
        try:
            return tu()
        except ForgeFehler as exc:
            if not isinstance(exc, (AnderesProjekt, PocEinrichten)):  # das sind Rückfragen, keine Ablehnungen
                with self._lock:
                    self._notiz = str(exc)
                    self._notiz_sperrgrund = str(exc) in self._sperrgruende()
            raise

    @staticmethod
    def _sperrgruende() -> tuple[str, ...]:
        """Gründe, aus denen ein Knopf der Zeile gesperrt sein kann (``knoepfe.gesperrt``)."""
        return (
            tr("Das Diktat wird noch mitgeschrieben – „Run“ geht in wenigen Sekunden."),
            tr("Das Paket ist leer."),
            tr("„Diktieren“ geht nur in einer laufenden Sitzung."),
            tr("Das Abspielen ist angehalten – „Diktieren“ geht erst, wenn es weiterläuft."),
        )

    def _play_fuer_die_zeile(self) -> dict | None:
        play = self.forge.play_kurz()
        with self._lock:
            if play is None or (not play["laeuft"] and play["gestartet"] == self._play_weg):
                return None
        play.pop("gestartet")
        return play

    def status(self) -> dict | None:
        """Der Block für den Live-Status und das Forge-Fenster. In der Variante cloud-compliant
        gibt es keinen (``None``); ohne Forge-Modus nur ``{"an": False}``."""
        if variante.aktiv():
            return None
        self._gleiche_ab()
        with self._lock:
            if not self._an:
                return {"an": False}
            zustand, projekt, seit = self._zustand, self._projekt, self._seit
            grund, gekuerzt, notiz = self._grund, self._gekuerzt, self._notiz
        kurz = self.forge.kurzstand()
        stand = self._stand_des_souffleurs(mit_segmenten=False)
        status, hinweis = self._status(zustand, seit, kurz, stand)
        if zustand == VORSCHAU and gekuerzt:
            status["gekuerzt"] = True
        block: dict = {
            "an": True,
            "ordner": projekt,
            "projekt": Path(projekt).name if projekt else "",
            "zustand": zustand,
            "jetzt": time.time(),
            "status": status,
            "hinweis": hinweis,
            # Läuft das Einlesen als Hinweis der zweiten Zeile: seit wann.
            "hinweis_seit": kurz["arbeit_seit"] if hinweis == ART_EINLESEN else None,
            # ... und woran: letzter Schritt und Zahl der Schritte des Einlesens (REQ-21, Kriterium 18).
            "hinweis_schritt": kurz["einlesen_schritt"] if hinweis == ART_EINLESEN else None,
            "hinweis_schritte": kurz["einlesen_schritte"] if hinweis == ART_EINLESEN else 0,
            # Transkript-Zeilen, zu denen es schon einen Wunsch gibt - „an Forge“ ist dort erledigt.
            "zeilen": sorted({z.segment_id for w in self.speicher.alle() for z in w.zitate}),
            "gesperrt": self._laeuft(),
            "grund": grund,  # warum der letzte „Run“ abgelehnt wurde - in der Vorschau wie in der Klärung
            "paket": None,
            # REQ-21, Kriterium 12b: in ``bereit`` der Startbefehl, den „Starten“ startet - der Vorschlag
            # aus der jüngsten Nachricht, sonst der zuletzt in die Liste gekommene; sonst nichts.
            "start": self.forge.startangebot() if zustand == BEREIT else None,
            # Kriterium 12c: der laufende bzw. zuletzt gelaufene Startbefehl mit den letzten fünf Zeilen
            # seiner Ausgabe. Nur Anzeige - dieser Block geht in keinen Auftrag an einen KI-Dienst.
            "play": self._play_fuer_die_zeile(),
        }
        if zustand == VORSCHAU:
            paket = self._paket()
            paket.pop("_wuensche")
            paket.pop("_bloecke")
            block["paket"] = paket
        # REQ-22: Diktat und aufgeräumte Zeile. Die Zeiten des Diktats sind Sekunden der Sitzungsuhr.
        uhr = self._uhr()
        diktat_seit = self.speicher.diktat_seit() if zustand == DIKTAT else None
        block["diktat"] = (
            {"seit": diktat_seit, "dauer_s": max(0.0, (uhr if uhr is not None else diktat_seit) - diktat_seit)}
            if diktat_seit is not None
            else None
        )
        # Zu einem beendeten Diktat kann noch eine Zeile nachrücken - solange lehnt „Run“ ab.
        block["mitschrift"] = self.speicher.wird_mitgeschrieben()
        # Wer in der Vorschau oder in der Klärung „Run“ abgelehnt bekam, liest den Grund in der Zeile.
        # Ebenso in ``bereit``, warum die letzte Analyse scheiterte: Ein Grund geht den Hinweisen vor.
        block["knoepfe"], block["inhalt"] = self._knoepfe(block, self._diktieren_gesperrt(uhr, stand))
        # Ein Grund, der zugleich Sperrgrund eines Knopfs ist, verschwindet mit der Sperre (Kriterium 16).
        gesperrt = set(block["knoepfe"]["gesperrt"].values())
        sperrgruende = self._sperrgruende()
        with self._lock:
            if self._notiz is not None and self._notiz_sperrgrund and self._notiz not in gesperrt:
                self._notiz, self._notiz_sperrgrund = None, False
            if self._grund in sperrgruende and self._grund not in gesperrt:
                self._grund = None
            notiz, grund = self._notiz, self._grund
        block["grund"] = grund
        vorrang = notiz or (grund if zustand in (VORSCHAU, KLAERUNG) else None)
        block["zeile"] = self._zeile(block, kurz, vorrang or (status.get("grund") if zustand == BEREIT else None))
        block["menue"] = self._menue(kurz)
        return block


def haenge_routen_an(app, modus: ForgeModus) -> None:
    """Die Routen des Forge-Modus - alle unter ``/api/forge/``, damit die Sperre der Variante
    cloud-compliant und die Host-Prüfung von Forge greifen (``ui/forge.haenge_routen_an``)."""
    from fastapi import Body, HTTPException
    from fastapi.responses import JSONResponse

    def _stand() -> JSONResponse:
        return JSONResponse({"ok": True, "forge_modus": modus.status()})

    def _tu(aktion: Callable[[], object]) -> JSONResponse:
        try:
            aktion()
        except AnderesProjekt as exc:
            return JSONResponse({"detail": str(exc), "frage": "loesen", "angeheftet": exc.angeheftet}, status_code=409)
        except PocEinrichten as exc:
            # REQ-21, Kriterium 6a: Rückfrage statt Ablehnung - der Schalter bleibt aus, nichts ist geschrieben.
            return JSONResponse({"detail": str(exc), "frage": "poc_einrichten", "poc": exc.auskunft}, status_code=409)
        except Veraltet as exc:
            return JSONResponse({"detail": str(exc), "forge_modus": exc.stand}, status_code=409)
        except ForgeFehler as exc:
            raise HTTPException(409, str(exc)) from exc
        return _stand()

    @app.get("/api/forge/modus")
    def api_forge_modus():
        return JSONResponse(modus.status() or {"an": False})

    @app.post("/api/forge/modus")
    def api_forge_modus_setzen(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        if body.get("an") is not True:
            return _tu(modus.ausschalten)
        ordner = body.get("projekt")
        if not isinstance(ordner, str):
            raise HTTPException(422, tr("Feld „{feld}“ fehlt oder ist kein Text.", feld="projekt"))
        return _tu(
            lambda: modus.einschalten(
                ordner, loesen=body.get("loesen") is True, einrichten=body.get("einrichten") is True
            )
        )

    @app.post("/api/forge/wunsch")
    def api_forge_wunsch(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        segment_id = body.get("segment_id")
        if type(segment_id) is not int:
            raise HTTPException(422, tr("Feld „{feld}“ fehlt oder ist keine Zahl.", feld="segment_id"))
        try:
            ergebnis = modus.an_forge(segment_id)
        except ForgeFehler as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse({"ok": True, **ergebnis, "forge_modus": modus.status()})

    @app.post("/api/forge/build/analyse")
    def api_forge_build_analyse():
        """„Build“: startet die Analyse und antwortet sofort - das Ergebnis kommt mit dem Status."""
        try:
            stand = modus.aktion(modus.build)
        except ForgeFehler as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse({"ok": True, "forge_modus": stand})

    @app.post("/api/forge/build/zurueck")
    def api_forge_build_zurueck():
        return _tu(lambda: modus.aktion(modus.zurueck))

    @app.post("/api/forge/build/streichen")
    def api_forge_build_streichen(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        kennung = body.get("kennung")
        if not isinstance(kennung, str):
            raise HTTPException(422, tr("Feld „{feld}“ fehlt oder ist kein Text.", feld="kennung"))
        return _tu(lambda: modus.aktion(lambda: modus.streiche(kennung)))

    @app.post("/api/forge/diktat/start")
    def api_forge_diktat_start():
        """„Diktieren“ (REQ-22): merkt die Zeit der Sitzungsuhr - kein KI-Aufruf, kein Agentenlauf."""
        return _tu(lambda: modus.aktion(modus.diktat_start))

    @app.post("/api/forge/diktat/ende")
    def api_forge_diktat_ende():
        """„Diktat beenden“ (REQ-22): die Vorschau mit dem Diktat-Block - ohne Analyse."""
        return _tu(lambda: modus.aktion(modus.diktat_ende))

    @app.post("/api/forge/diktat/streichen")
    def api_forge_diktat_streichen(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        """Kreuz am Diktat-Block (REQ-22, Kriterium 9): der ganze Block."""
        kennung = body.get("kennung")
        if not isinstance(kennung, str):
            raise HTTPException(422, tr("Feld „{feld}“ fehlt oder ist kein Text.", feld="kennung"))
        return _tu(lambda: modus.aktion(lambda: modus.streiche_block(kennung)))

    @app.post("/api/forge/diktat/zeile/streichen")
    def api_forge_diktat_zeile_streichen(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        """Kreuz an einer Zeile des Blocks: nur sie; die letzte gestrichene Zeile streicht den Block."""
        kennung, segment_id = body.get("kennung"), body.get("segment_id")
        if not isinstance(kennung, str):
            raise HTTPException(422, tr("Feld „{feld}“ fehlt oder ist kein Text.", feld="kennung"))
        if type(segment_id) is not int:
            raise HTTPException(422, tr("Feld „{feld}“ fehlt oder ist keine Zahl.", feld="segment_id"))
        return _tu(lambda: modus.aktion(lambda: modus.streiche_block(kennung, segment_id)))

    @app.post("/api/forge/build/bild")
    def api_forge_build_bild(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        name = body.get("name")
        if not isinstance(name, str):
            raise HTTPException(422, tr("Feld „{feld}“ fehlt oder ist kein Text.", feld="name"))
        return _tu(lambda: modus.waehle_bild(name, body.get("mit") is True))

    @app.post("/api/forge/build/run")
    def api_forge_build_run(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        fassung = body.get("fassung")
        if type(fassung) is not int:
            raise HTTPException(422, tr("Feld „{feld}“ fehlt oder ist keine Zahl.", feld="fassung"))
        return _tu(lambda: modus.aktion(lambda: modus.run(fassung)))

    @app.post("/api/forge/start")
    def api_forge_start(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        """„Starten“ aus der Souffleur-Karte (REQ-21, Kriterium 12b): die gezeigte Befehlszeile."""
        befehl = body.get("befehl")
        if not isinstance(befehl, str):
            raise HTTPException(422, tr("Feld „{feld}“ fehlt oder ist kein Text.", feld="befehl"))
        return _tu(lambda: modus.aktion(lambda: modus.starte(befehl)))

    @app.post("/api/forge/klaerung/run")
    def api_forge_klaerung_run(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        """„Run“ nach Fragen (REQ-21): Die Antwort tippt der Moderator in der Souffleur-Karte; sie darf leer sein."""
        antwort = body.get("antwort", "")
        if not isinstance(antwort, str):
            raise HTTPException(422, tr("Feld „{feld}“ fehlt oder ist kein Text.", feld="antwort"))
        return _tu(lambda: modus.aktion(lambda: modus.klaerung_run(antwort)))

    @app.post("/api/forge/klaerung/trotzdem")
    def api_forge_klaerung_trotzdem():
        return _tu(lambda: modus.aktion(modus.klaerung_trotzdem))

    @app.post("/api/forge/klaerung/verwerfen")
    def api_forge_klaerung_verwerfen():
        return _tu(lambda: modus.aktion(modus.klaerung_verwerfen))


__all__ = [
    "ANALYSIERT",
    "BAUT",
    "BEREIT",
    "DIKTAT",
    "KLAERUNG",
    "VORSCHAU",
    "AnderesProjekt",
    "ForgeModus",
    "Veraltet",
    "build_nachricht",
    "haenge_routen_an",
]
