"""Wünsche im Forge-Modus (REQ-18): was der Souffleur im Gespräch an Änderungswünschen sammelt.

Ein **Wunsch** ist ein wörtliches Zitat aus dem Transkript und ein Satz dazu - von der KI im
Abgleich-Aufruf des Fensters gemeldet oder vom Moderator über „an Forge“ an einer Transkript-Zeile
angelegt. Zustände wörtlich aus ``contracts/state-machines.md``, Abschnitt „Forge-Modus (REQ-18)“.

Der ``Speicher`` lebt im Server, nicht im Souffleur (der stirbt mit der Sitzung), und hat eine
eigene Sperre: Der Souffleur-Thread legt hier ab und liest hier das Bestandsbild - er ruft Forge
nie auf und wartet nie auf dessen Sperre. Der Speicher ruft selbst nichts auf.

**Nur im Speicher.** Nichts hiervon wird auf die Platte geschrieben (Kriterium 18).
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass, field, replace

OFFEN = "offen"
IM_BAU = "im_bau"
UEBERGEBEN = "uebergeben"
GESTRICHEN = "gestrichen"
ZURUECKGENOMMEN = "zurueckgenommen"
ZUSTAENDE: tuple[str, ...] = (OFFEN, IM_BAU, UEBERGEBEN, GESTRICHEN, ZURUECKGENOMMEN)

NEU = "neu"
SCHAERFT = "schaerft"
NIMMT_ZURUECK = "zurueckgenommen"
WIRKUNGEN: tuple[str, ...] = (NEU, SCHAERFT, NIMMT_ZURUECK)

VON_KI = "ki"
VON_HAND = "hand"

MAX_JE_FENSTER = 3  # Kriterium 10
TEXT_MAX = 140  # Satz und Rückfrage, Kriterium 11


def _norm(text: str) -> str:
    """Wie ``kern._norm``: Groß-/Kleinschreibung und Leerraum zählen bei der Wörtlichkeit nicht."""
    return re.sub(r"\s+", " ", text.strip().lower())


@dataclass(frozen=True)
class Zitat:
    segment_id: int
    text: str
    sprecher: str | None
    t: float  # Sitzungsuhr: Start des Segments
    t_ende: float

    def als_dict(self) -> dict:
        return {
            "segment_id": self.segment_id,
            "text": self.text,
            "sprecher": self.sprecher,
            "t": self.t,
            "t_ende": self.t_ende,
        }


@dataclass
class Wunsch:
    nr: int
    satz: str
    zitate: list[Zitat] = field(default_factory=list)
    rueckfrage: str | None = None
    zustand: str = OFFEN
    herkunft: str = VON_KI  # Satz und Rückfrage: von der KI erzeugt oder von Hand übernommen

    @property
    def kennung(self) -> str:
        return f"W{self.nr}"

    @property
    def juengstes(self) -> Zitat:
        return max(self.zitate, key=lambda z: (z.t, z.segment_id))

    def als_dict(self) -> dict:
        return {
            "kennung": self.kennung,
            "nr": self.nr,
            "satz": self.satz,
            "rueckfrage": self.rueckfrage,
            "zustand": self.zustand,
            "herkunft": self.herkunft,
            "zitate": [z.als_dict() for z in self.zitate],
        }


def einzeilig(text: object) -> str:
    """Jede Folge von Leerraum - auch Zeilenumbruch, Tabulator, Zeilentrenner (U+2028/U+2029),
    senkrechter Tabulator, Seitenvorschub - wird ein Leerzeichen. Nichts aus dem Gespräch oder von
    der KI kann so in einer Nachricht oder einem Prompt eine neue Zeile beginnen."""
    return re.sub(r"\s+", " ", str(text)).strip()


def wortlaut(segment_text: str, zitat: str) -> str:
    """Das Zitat in der Schreibweise des Transkripts: der Ausschnitt des Segmenttexts, auf den das
    geprüfte Zitat passt (einzeilig). Lässt er sich nicht bestimmen, das ganze Segment."""
    ganz = einzeilig(segment_text)
    klein, gesucht = ganz.lower(), _norm(zitat)
    ort = klein.find(gesucht) if len(klein) == len(ganz) else -1
    return ganz[ort : ort + len(gesucht)] if ort >= 0 and gesucht else ganz


def _zitat(seg: dict, text: str) -> Zitat:
    return Zitat(
        segment_id=int(seg["id"]),
        text=text,
        sprecher=seg.get("speaker"),
        t=float(seg.get("start") or 0.0),
        t_ende=float(seg.get("end") or seg.get("start") or 0.0),
    )


def pruefe(roh: list, je_id: dict[int, dict]) -> tuple[list[dict], int]:
    """Die Meldungen der KI zu einem Fenster prüfen: (gültige Einträge, Zahl der verworfenen).

    Mehr als drei Einträge: die ersten drei. Kein Objekt, Segment nicht im Fenster, Zitat leer oder
    nicht wörtlich im genannten Segment, unbekannte Wirkung: verworfen. Satz und Rückfrage werden
    auf 140 Zeichen gekürzt; ein neuer oder geschärfter Wunsch ohne Satz ist verworfen."""
    gueltig: list[dict] = []
    verworfen = max(0, len(roh) - MAX_JE_FENSTER)
    for eintrag in roh[:MAX_JE_FENSTER]:
        if not isinstance(eintrag, dict):
            verworfen += 1
            continue
        try:
            segment_id = int(eintrag.get("segment_id"))
        except (TypeError, ValueError):
            verworfen += 1
            continue
        seg = je_id.get(segment_id)
        zitat = str(eintrag.get("zitat") or "").strip()
        wirkung = str(eintrag.get("wirkung") or "")
        if seg is None or not zitat or _norm(zitat) not in _norm(str(seg["text"])) or wirkung not in WIRKUNGEN:
            verworfen += 1
            continue
        satz = einzeilig(eintrag.get("satz") or "")[:TEXT_MAX]
        if not satz and wirkung != NIMMT_ZURUECK:
            verworfen += 1
            continue
        rueckfrage = eintrag.get("rueckfrage")
        rueckfrage = einzeilig(rueckfrage)[:TEXT_MAX] if isinstance(rueckfrage, str) else ""
        bezug = eintrag.get("bezug")
        gueltig.append(
            {
                "wirkung": wirkung,
                "bezug": bezug.strip() if isinstance(bezug, str) else "",
                "satz": satz,
                "rueckfrage": rueckfrage or None,
                # Gespeichert wird der Wortlaut des Transkripts, nicht die Fassung der KI.
                "zitat": _zitat(seg, wortlaut(str(seg["text"]), zitat)),
            }
        )
    return gueltig, verworfen


class Speicher:
    """Wünsche einer Sitzung und das Bestandsbild für den Souffleur - nur im Speicher des Servers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._wuensche: list[Wunsch] = []
        self._naechste = 1
        self._bestandsbild = ""
        self._sitzung: str | None = None  # Ordner der Sitzung, zu der die Wünsche gehören

    # --- Sitzung und Bestandsbild --------------------------------------------------------------

    def leere(self) -> None:
        """Start der nächsten Sitzung oder „Lösen“: alle Wünsche enden."""
        with self._lock:
            self._wuensche = []
            self._naechste = 1
            self._sitzung = None

    def setze_sitzung(self, ordner: object) -> None:
        with self._lock:
            self._sitzung = str(ordner) if ordner is not None else None

    def sitzung(self) -> str | None:
        with self._lock:
            return self._sitzung

    def setze_bestandsbild(self, text: str) -> None:
        with self._lock:
            self._bestandsbild = text or ""

    def bestandsbild(self) -> str:
        with self._lock:
            return self._bestandsbild

    # --- Lesen ----------------------------------------------------------------------------------

    def alle(self) -> list[Wunsch]:
        """Kopien, älteste zuerst."""
        with self._lock:
            return [replace(w, zitate=list(w.zitate)) for w in self._wuensche]

    def offene(self) -> list[Wunsch]:
        return [w for w in self.alle() if w.zustand == OFFEN]

    def kontext(self) -> tuple[str, list[dict]]:
        """Was der KI-Aufruf eines Fensters zusätzlich trägt: Bestandsbild und offene Wünsche."""
        with self._lock:
            return self._bestandsbild, [{"id": w.kennung, "satz": w.satz} for w in self._wuensche if w.zustand == OFFEN]

    # --- Schreiben ------------------------------------------------------------------------------

    def _neu(self, satz: str, zitat: Zitat, rueckfrage: str | None, herkunft: str) -> Wunsch:
        """Aufrufer hält die Sperre."""
        wunsch = Wunsch(nr=self._naechste, satz=satz, zitate=[zitat], rueckfrage=rueckfrage, herkunft=herkunft)
        self._naechste += 1
        self._wuensche.append(wunsch)
        return wunsch

    def uebernehme(self, roh: object, je_id: dict[int, dict]) -> dict[str, int]:
        """Das Feld ``wuensche`` einer KI-Antwort auswerten. Wirft ``TypeError``, wenn es keine
        Liste ist - dann und bei jedem anderen Fehler ist nichts übernommen. Liefert nur Zahlen."""
        if roh is None:
            roh = []
        if not isinstance(roh, list):
            raise TypeError("wuensche ist keine Liste")
        gueltig, verworfen = pruefe(roh, je_id)  # kann werfen - bis hier ist nichts geändert
        zahlen = {"neu": 0, "geschaerft": 0, "zurueckgenommen": 0, "verworfen": verworfen}
        with self._lock:
            for e in gueltig:
                ziel = next((w for w in self._wuensche if w.kennung == e["bezug"] and w.zustand == OFFEN), None)
                if e["wirkung"] == NIMMT_ZURUECK:
                    if ziel is None:
                        zahlen["verworfen"] += 1  # übergangen
                    else:
                        ziel.zustand = ZURUECKGENOMMEN
                        zahlen["zurueckgenommen"] += 1
                elif e["wirkung"] == SCHAERFT and ziel is not None:
                    ziel.satz = e["satz"]
                    ziel.rueckfrage = e["rueckfrage"]
                    ziel.zitate.append(e["zitat"])
                    ziel.herkunft = VON_KI
                    zahlen["geschaerft"] += 1
                else:
                    # „neu“ - oder ein Schärfen, das keinen offenen Wunsch nennt.
                    self._neu(e["satz"], e["zitat"], e["rueckfrage"], VON_KI)
                    zahlen["neu"] += 1
        return zahlen

    def von_hand(self, segment: dict) -> Wunsch | None:
        """„an Forge“: aus einer Transkript-Zeile einen Wunsch anlegen - ohne KI. ``None``, wenn es
        zu dieser Zeile schon einen Wunsch gibt (in irgendeinem Zustand)."""
        text = einzeilig(segment.get("text") or "")
        segment_id = int(segment["id"])
        with self._lock:
            if any(z.segment_id == segment_id for w in self._wuensche for z in w.zitate):
                return None
            wunsch = self._neu(text[:TEXT_MAX], _zitat(segment, text), None, VON_HAND)
            return replace(wunsch, zitate=list(wunsch.zitate))

    def nimm_in_bau(self, erwartet: list[dict], anzahl: int) -> list[Wunsch] | None:
        """Die ``anzahl`` ältesten offenen Wünsche auf ``im_bau`` setzen - nur, wenn sie genau die
        erwarteten sind (wie die Vorschau sie zeigte). In einem Schritt unter der Sperre: Was der
        Souffleur danach meldet, trifft sie nicht mehr. ``None``, wenn sich etwas geändert hat."""
        with self._lock:
            paket = [w for w in self._wuensche if w.zustand == OFFEN][:anzahl]
            if [w.als_dict() for w in paket] != erwartet:
                return None
            kopien = [replace(w, zitate=list(w.zitate)) for w in paket]
            for w in paket:
                w.zustand = IM_BAU
            return kopien

    def setze_zustand(self, kennungen: list[str], von: str, nach: str) -> list[str]:
        """Die genannten Wünsche von ``von`` nach ``nach`` setzen; liefert die geänderten Kennungen."""
        geaendert: list[str] = []
        with self._lock:
            for w in self._wuensche:
                if w.kennung in kennungen and w.zustand == von:
                    w.zustand = nach
                    geaendert.append(w.kennung)
        return geaendert
