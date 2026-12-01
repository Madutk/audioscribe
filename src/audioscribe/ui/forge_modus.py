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
from audioscribe.ui.forge import ERLEDIGT, LAEUFT, MAX_BILDER, Forge, ForgeFehler

BEREIT = "bereit"
ANALYSIERT = "analysiert"
VORSCHAU = "vorschau"
BAUT = "baut"
ZUSTAENDE: tuple[str, ...] = (BEREIT, ANALYSIERT, VORSCHAU, BAUT)

# Arten des Statustexts der Zeile (Kriterium 34) - genau eine zur Zeit.
ART_EINLESEN = "einlesen"
ART_KEIN_BESTANDSBILD = "kein_bestandsbild"
ART_UNBESTAETIGT = "unbestaetigt"
ART_ANALYSIERT = "analysiert"
ART_WERTET_AUS = "wertet_aus"
ART_HOERT_ZU = "hoert_zu"
ART_ZIEHT_NICHT_NACH = "zieht_nicht_nach"
ART_BAUT = "baut"
ART_BEREIT = "bereit"

PAKET_MAX = 5  # Stichpunkte je Paket (Kriterium 20)
ANTWORT_MAX = 200  # Zeichen der Antwort des Agenten in der Ergebniszeile (Kriterium 28)

MARKE_NEU = "neu"
MARKE_GEAENDERT = "geaendert"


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


def build_nachricht(wuensche: list[wm.Wunsch]) -> str:
    """Der Text, den der Agent als Build-Nachricht bekommt (deutsch; englisch bei englischer
    Oberfläche). Die erste Zeile wird der Betreff des Commits."""
    # Jedes eingesetzte Stück einzeilig: Jede Zeile beginnt mit der Nummer eines Wunsches, mit
    # „Zitat“ oder mit „Ungeklärt“ - nichts aus dem Gespräch kann eine neue Zeile beginnen.
    ein = wm.einzeilig
    zeilen = [tr("Build ({n}): {satz}", n=len(wuensche), satz=ein(wuensche[0].satz)), ""]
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
    return "\n".join(zeilen)


def waehle_standbilder(wuensche: list[wm.Wunsch], marken: list[dict]) -> list[dict]:
    """Standbilder eines Pakets (Kriterium 26): je Wunsch das Bild mit der größten Zeit, die nicht
    nach dem Ende des Segments seines jüngsten Zitats liegt; ohne Doppelte; höchstens fünf, bei mehr
    die mit der größten Zeit. Liefert ``name``, ``t`` und die Kennungen der Wünsche, älteste zuerst."""
    gewaehlt: dict[str, dict] = {}
    for w in wuensche:
        grenze = w.juengstes.t_ende
        passende = [m for m in marken if float(m["t"]) <= grenze]
        if not passende:
            continue
        bild = max(passende, key=lambda m: float(m["t"]))
        eintrag = gewaehlt.setdefault(bild["name"], {"name": bild["name"], "t": float(bild["t"]), "wuensche": []})
        eintrag["wuensche"].append(w.kennung)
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
    ) -> None:
        """``laeuft``: läuft gerade eine Live-Sitzung? ``souffleur``: der Souffleur der laufenden
        bzw. letzten Sitzung. ``segment``: ein fertiges Segment der Sitzung nach seiner Kennung."""
        self.forge = forge
        self.speicher = speicher if speicher is not None else wm.Speicher()
        self._laeuft = laeuft or (lambda: False)
        self._souffleur = souffleur or (lambda: None)
        self._segment = segment or (lambda segment_id: None)  # noqa: ARG005 - Leer-Rueckruf, Argument absichtlich ungenutzt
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
        self._build: dict | None = None  # laufender Build: Nachricht und Kennungen der Wünsche
        self._ergebnis: dict | None = None  # Ergebnis des letzten Builds, bis zum nächsten „Build“
        self._meldung: str | None = None  # warum die letzte Analyse scheiterte
        self._gekuerzt = False  # die letzte Analyse nahm nur die jüngsten 60 Minuten
        self._grund: str | None = None  # warum der letzte „Run“ abgelehnt wurde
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
        if self._build is None:
            self._zustand = BEREIT
            self._seit = None

    def einschalten(self, ordner: str, *, loesen: bool = False) -> None:
        """Den Forge-Modus für einen Projektordner einschalten (Kriterien 1 bis 3a). Der Ordner
        wird geprüft und angeheftet wie in Forge; bei Ablehnung bleibt der Modus aus, und nichts
        wird geschrieben. Ein anderes angeheftetes Projekt wird nur mit ``loesen=True`` gelöst."""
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
            self.forge.pruefe_ordner(ordner)  # erst prüfen: ein abgelehnter Ordner löst nichts
            self.forge.loesen()
            self.nach_loesen()
            angeheftet = None
        if angeheftet is None:
            self.forge.anheften(ordner)  # prüft, heftet an und liest ein - oder lehnt mit Grund ab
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
        with self._lock:
            if not self._an:
                raise ForgeFehler(tr("Der Forge-Modus ist nicht eingeschaltet."))
            if self._zustand != BEREIT:
                raise ForgeFehler(
                    {
                        ANALYSIERT: tr("Die Analyse läuft schon."),
                        VORSCHAU: tr("Die Vorschau ist schon offen."),
                        BAUT: tr("Forge baut gerade – „Build“ gibt es danach wieder."),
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
            if not offene:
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
        with self._lock:
            build = self._build
        if build is None:
            return
        n = self.forge.nachricht(build["nachricht"])
        if n is not None and n["zustand"] == LAEUFT:
            return
        with self._lock:
            if self._build is not build:
                return
            self._build = None
            self._zustand = BEREIT
            self._seit = None
            erledigt = n is not None and n["zustand"] == ERLEDIGT
            antwort = "\n".join(z["text"] for z in n["zeilen"] if z["art"] == "agent") if n is not None else ""
            self._ergebnis = {
                "zustand": n["zustand"] if n is not None else None,
                "dateien": len(n["dateien"]) if n is not None else 0,
                "antwort": antwort[:ANTWORT_MAX],
                "grund": n["grund"] if n is not None else None,
            }
        self.speicher.setze_zustand(build["kennungen"], wm.IM_BAU, wm.UEBERGEBEN if erledigt else wm.OFFEN)

    def _paket(self) -> dict:
        """Das Paket der Vorschau: die höchstens fünf ältesten offenen Wünsche, die Zahl der
        wartenden, die Standbilder und die Fassungsnummer."""
        offene = self.speicher.offene()
        wuensche = offene[:PAKET_MAX]
        bilder = waehle_standbilder(wuensche, self.forge.marken()) if wuensche else []
        with self._lock:
            basis = self._basis or {}
            for b in bilder:
                b["mit"] = b["name"] not in self._abgewaehlt
            inhalt = json.dumps(
                [[w.als_dict() for w in wuensche], [b["name"] for b in bilder if b["mit"]]],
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
                "_wuensche": wuensche,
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
        if fassung != paket["fassung"]:
            raise Veraltet(tr("Das Paket hat sich geändert – bitte die neue Fassung ansehen."), self.status())
        if not wuensche:
            raise ForgeFehler(tr("Das Paket ist leer."))
        # In einem Schritt mit der Prüfung der Fassung: die Wünsche des Pakets werden ``im_bau``,
        # bevor Forge läuft. Was der Souffleur ab jetzt meldet, ändert sie nicht mehr.
        im_bau = self.speicher.nimm_in_bau([w.als_dict() for w in wuensche], PAKET_MAX)
        if im_bau is None:
            raise Veraltet(tr("Das Paket hat sich geändert – bitte die neue Fassung ansehen."), self.status())
        kennungen = [w.kennung for w in im_bau]
        try:
            nachricht_id = self.forge.run(
                build_nachricht(im_bau), build_bilder=[b["name"] for b in paket["bilder"] if b["mit"]]
            )
        except BaseException as exc:
            # Abgelehnt: wieder offen, in alter Reihenfolge; die Vorschau bleibt.
            self.speicher.setze_zustand(kennungen, wm.IM_BAU, wm.OFFEN)
            if isinstance(exc, ForgeFehler):
                with self._lock:
                    self._grund = str(exc)
            raise
        # Während des Baus wird nichts nachgezogen: Was jetzt gesagt wird, ist die nächste Strecke.
        self.speicher.setze_nachziehen(False)
        with self._lock:
            self._build = {"nachricht": nachricht_id, "kennungen": kennungen}
            self._zustand = BAUT
            self._seit = time.time()
            self._basis = None
            self._abgewaehlt.clear()
            self._grund = None
            self._ergebnis = None
            self._gekuerzt = False
        return nachricht_id

    # --- „an Forge“ -------------------------------------------------------------------------

    def an_forge(self, segment_id: int) -> dict:
        """Aus einer fertigen Transkript-Zeile einen Wunsch anlegen - ohne KI. Den Wortlaut nimmt
        der Server aus den Segmenten der Sitzung, nicht aus dem Aufruf."""
        if not self.an:
            raise ForgeFehler(tr("Der Forge-Modus ist nicht eingeschaltet."))
        segment = self._segment(segment_id)
        if segment is None or not str(segment.get("text") or "").strip():
            raise ForgeFehler(tr("Diese Transkript-Zeile gibt es nicht."))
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
            schritte = [z["text"] for z in n["zeilen"] if z["art"] == "werkzeug"] if n is not None else []
            return {"art": ART_BAUT, "seit": seit, "schritt": schritte[-1] if schritte else None}, hinweis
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
            bericht = {
                "ergebnis": dict(self._ergebnis) if self._ergebnis is not None else None,
                "grund": self._meldung or (kurz["meldung"] if not kurz["angeheftet"] else None),
                "gekuerzt": self._gekuerzt,
            }
        if hinweis is None or bericht["ergebnis"] is not None or bericht["grund"]:
            return {"art": ART_BEREIT, **bericht}, hinweis
        if hinweis == ART_EINLESEN:
            return {"art": ART_EINLESEN, "seit": kurz["arbeit_seit"], **bericht}, None
        return {"art": hinweis, **bericht}, None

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
            grund, gekuerzt = self._grund, self._gekuerzt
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
            # Transkript-Zeilen, zu denen es schon einen Wunsch gibt - „an Forge“ ist dort erledigt.
            "zeilen": sorted({z.segment_id for w in self.speicher.alle() for z in w.zitate}),
            "gesperrt": self._laeuft(),
            "grund": grund,
            "paket": None,
        }
        if zustand == VORSCHAU:
            paket = self._paket()
            paket.pop("_wuensche")
            block["paket"] = paket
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
        return _tu(lambda: modus.einschalten(ordner, loesen=body.get("loesen") is True))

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
            stand = modus.build()
        except ForgeFehler as exc:
            raise HTTPException(409, str(exc)) from exc
        return JSONResponse({"ok": True, "forge_modus": stand})

    @app.post("/api/forge/build/zurueck")
    def api_forge_build_zurueck():
        return _tu(modus.zurueck)

    @app.post("/api/forge/build/streichen")
    def api_forge_build_streichen(body: dict = Body(...)):  # noqa: B008 - FastAPI liest den Rumpf so
        kennung = body.get("kennung")
        if not isinstance(kennung, str):
            raise HTTPException(422, tr("Feld „{feld}“ fehlt oder ist kein Text.", feld="kennung"))
        return _tu(lambda: modus.streiche(kennung))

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
        return _tu(lambda: modus.run(fassung))


__all__ = [
    "ANALYSIERT",
    "BAUT",
    "BEREIT",
    "VORSCHAU",
    "AnderesProjekt",
    "ForgeModus",
    "Veraltet",
    "build_nachricht",
    "haenge_routen_an",
]
