"""Forge-Modus (REQ-18): der Schalter der Sitzungsvorbereitung, die Zeile im Souffleur und „Build“.

* **Zustand des Servers, nicht des Souffleurs** (der stirbt mit der Sitzung): an/aus, das Projekt,
  der Build-Zustand (``sammelt``, ``vorschau``, ``baut`` - wörtlich aus
  ``contracts/state-machines.md``). Nichts davon wird gespeichert; nach einem Neustart ist der
  Modus aus, ein angeheftetes Projekt bleibt angeheftet.
* **Die Wünsche** liegen in ``souffleur.wuensche.Speicher`` - nur im Speicher, eigene Sperre. Der
  Souffleur-Thread legt dort ab; hierher und zu Forge ruft er nie.
* **„Build“ ist zweistufig.** Der erste Druck (``vorschau``) startet keinen Agenten, ändert nichts
  am Projekt und ruft keinen KI-Dienst: Das Paket sind die höchstens fünf ältesten offenen Wünsche.
  Der zweite („Run“) übergibt es als **eine** Nachricht an ``Forge.run`` - nur in der Fassung, die
  die Oberfläche zuletzt gezeigt hat. Kein Übergang geschieht durch Zeitablauf.
* **Kein eigener Thread.** Das Ende einer Build-Nachricht stellt der Modus fest, sobald er das
  nächste Mal gefragt wird (Status, Vorschau, Run). Sperren: erst die eigene, dann die von Forge
  bzw. des Speichers - nie umgekehrt; Forge und der Speicher rufen nicht hierher.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable
from pathlib import Path

from audioscribe import variante
from audioscribe.i18n import tr
from audioscribe.models import format_timecode
from audioscribe.souffleur import wuensche as wm
from audioscribe.ui.forge import ERLEDIGT, LAEUFT, MAX_BILDER, Forge, ForgeFehler

SAMMELT = "sammelt"
VORSCHAU = "vorschau"
BAUT = "baut"
ZUSTAENDE: tuple[str, ...] = (SAMMELT, VORSCHAU, BAUT)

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
    """Schalter, Zeile im Souffleur und Build - der Zustand des Forge-Modus im Server."""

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
        self._zustand = SAMMELT
        self._basis: dict[str, tuple] | None = None  # Vorschau: Stichpunkte beim Öffnen
        self._abgewaehlt: set[str] = set()  # in der Vorschau abgewählte Standbilder
        self._fassung = 0
        self._fassung_inhalt = ""
        self._build: dict | None = None  # laufender Build: Nachricht und Kennungen der Wünsche
        self._ergebnis: dict | None = None  # Ergebnis des letzten Builds, bis zur nächsten Vorschau
        self._grund: str | None = None  # warum der letzte „Run“ abgelehnt wurde

    # --- Schalter ---------------------------------------------------------------------------

    @property
    def an(self) -> bool:
        with self._lock:
            return self._an

    def _in_sitzung(self) -> bool:
        """Läuft eine Sitzung im Forge-Modus? Dann hat sie ihr Projekt, und es wird nicht gewechselt."""
        return self.an and self._laeuft()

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
            if self._build is None:
                self._zustand = SAMMELT
            self._basis = None
        if self._laeuft():
            # Kriterium 3a: Die laufende Sitzung sammelt ab dem nächsten Fenster, ohne Unterbrechung.
            souffleur = self._souffleur()
            if souffleur is not None and hasattr(souffleur, "setze_forge"):
                souffleur.setze_forge(self.speicher)

    def ausschalten(self) -> None:
        """Schalter aus - das Projekt bleibt angeheftet. In einer Sitzung im Forge-Modus gesperrt."""
        if self._in_sitzung():
            raise ForgeFehler(tr("Während einer Sitzung im Forge-Modus bleibt er an."))
        with self._lock:
            self._an = False
            self._basis = None
            if self._build is None:
                self._zustand = SAMMELT

    def pruefe_anheften(self, ordner: str) -> None:
        """Vor ``Forge.anheften`` aus dem Forge-Fenster: In einer Sitzung im Forge-Modus wird kein
        anderes Projekt angeheftet (nur dasselbe erneut, wenn sein Einlesen gescheitert war)."""
        if self._in_sitzung() and not (self.forge.projekt() is None and _gleicher_ordner(ordner, self._projekt)):
            raise ForgeFehler(tr("Während einer Sitzung im Forge-Modus bleibt das Projekt, wie es ist."))

    def pruefe_loesen(self) -> None:
        if self._in_sitzung():
            raise ForgeFehler(tr("Während einer Sitzung im Forge-Modus bleibt das Projekt, wie es ist."))

    def nach_loesen(self) -> None:
        """„Lösen“ beendet den Modus und alle Wünsche."""
        self.speicher.leere()
        with self._lock:
            self._an = False
            self._projekt = None
            self._basis = None
            self._abgewaehlt.clear()
            self._ergebnis = None
            self._grund = None
            if self._build is None:
                self._zustand = SAMMELT

    def sitzung_beginnt(self, *, forge: bool, resume_dir: Path | None = None) -> wm.Speicher | None:
        """Start einer Live-Sitzung: Die Wünsche der vorigen enden - außer bei der Wiederaufnahme
        derselben Sitzung. Liefert den Speicher, wenn die Sitzung im Forge-Modus läuft, sonst
        ``None``. ``forge=False`` (Demo, „Sofort aufnehmen“) schaltet den Modus aus."""
        if variante.aktiv():
            return None
        if not (resume_dir is not None and _gleicher_ordner(resume_dir, self.speicher.sitzung())):
            self.speicher.leere()
        with self._lock:
            if not forge:
                self._an = False
            self._basis = None
            self._abgewaehlt.clear()
            self._ergebnis = None
            self._grund = None
            if self._build is None:
                self._zustand = SAMMELT
            return self.speicher if self._an else None

    # --- Build ------------------------------------------------------------------------------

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
            self._zustand = SAMMELT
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

    def vorschau(self) -> dict:
        """Erster Druck auf „Build“: Die Antwort enthält die Liste sofort - kein Agent, kein
        KI-Dienst, nichts am Projekt. Zugleich wertet der Souffleur ein angefangenes Fenster aus."""
        self._gleiche_ab()
        with self._lock:
            if not self._an:
                raise ForgeFehler(tr("Der Forge-Modus ist nicht eingeschaltet."))
            if self._zustand == BAUT:
                raise ForgeFehler(tr("Forge baut gerade – eine neue Vorschau gibt es danach."))
            offen = self._zustand == VORSCHAU
        if not offen:
            wuensche = self.speicher.offene()[:PAKET_MAX]
            if not wuensche:
                raise ForgeFehler(tr("Es gibt noch keinen offenen Wunsch."))
            with self._lock:
                self._zustand = VORSCHAU
                self._basis = {w.kennung: (w.satz, w.rueckfrage) for w in wuensche}
                self._abgewaehlt.clear()
                self._ergebnis = None
                self._grund = None
        stand = self.status()
        souffleur = self._souffleur()
        if souffleur is not None and hasattr(souffleur, "werte_jetzt_aus"):
            souffleur.werte_jetzt_aus()  # kehrt sofort zurück; was es ergibt, zieht nach
        return stand

    def zurueck(self) -> None:
        """„Zurück“: Die Vorschau schließt; alle Wünsche bleiben offen."""
        with self._lock:
            if self._zustand == VORSCHAU:
                self._zustand = SAMMELT
                self._basis = None
                self._abgewaehlt.clear()
                self._grund = None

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
        """Zweiter Druck („Run“): das gezeigte Paket als eine Nachricht an Forge. Abgelehnt, wenn
        die Fassung nicht die aktuelle ist oder ``Forge.run`` ablehnt - die Vorschau bleibt dann."""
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
        with self._lock:
            self._build = {"nachricht": nachricht_id, "kennungen": kennungen}
            self._zustand = BAUT
            self._basis = None
            self._abgewaehlt.clear()
            self._grund = None
            self._ergebnis = None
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

    def status(self, souffleur_status: dict | None = None) -> dict | None:
        """Der Block für den Live-Status und das Forge-Fenster. In der Variante cloud-compliant
        gibt es keinen (``None``); ohne Forge-Modus nur ``{"an": False}``."""
        if variante.aktiv():
            return None
        self._gleiche_ab()
        with self._lock:
            if not self._an:
                return {"an": False}
            zustand, projekt = self._zustand, self._projekt
            ergebnis = dict(self._ergebnis) if self._ergebnis is not None else None
            grund = self._grund
        kurz = self.forge.kurzstand()
        alle = self.speicher.alle()
        block: dict = {
            "an": True,
            "ordner": projekt,
            "projekt": Path(projekt).name if projekt else "",
            "zustand": zustand,
            "offen": sum(1 for w in alle if w.zustand == wm.OFFEN),
            # Transkript-Zeilen, zu denen es schon einen Wunsch gibt - „an Forge“ ist dort erledigt.
            "zeilen": sorted({z.segment_id for w in alle for z in w.zitate}),
            "gesperrt": self._laeuft(),
            "forge": kurz,
            "sammeln": (souffleur_status or {}).get("forge") if self._laeuft() else None,
            "ergebnis": ergebnis,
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

    @app.post("/api/forge/build/vorschau")
    def api_forge_build_vorschau():
        try:
            stand = modus.vorschau()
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
    "BAUT",
    "SAMMELT",
    "VORSCHAU",
    "AnderesProjekt",
    "ForgeModus",
    "Veraltet",
    "build_nachricht",
    "haenge_routen_an",
]
