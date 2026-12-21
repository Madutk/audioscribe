"""Wünsche im Forge-Modus (REQ-18): was der Souffleur im Gespräch an Änderungswünschen sammelt.

Ein **Wunsch** ist ein Satz und mindestens ein wörtliches Zitat aus dem Transkript - von der
Analyse auf „Build“ gemeldet (zweite Fassung), in der Vorschau vom Abgleich-Aufruf eines Fensters
nachgezogen oder vom Moderator über „an Forge“ an einer Transkript-Zeile angelegt. Der Speicher
führt dazu die Marke „ausgewertet bis“ als Menge der Segmente, die schon zu Wünschen ausgewertet
sind: Kein Segment wird zweimal ausgewertet. Zustände wörtlich aus ``contracts/state-machines.md``, Abschnitt „Forge-Modus (REQ-18)“.

Der ``Speicher`` lebt im Server, nicht im Souffleur (der stirbt mit der Sitzung), und hat eine
eigene Sperre: Der Souffleur-Thread legt hier ab und liest hier das Bestandsbild - er ruft Forge
nie auf und wartet nie auf dessen Sperre. Der Speicher ruft selbst nichts auf.

**Nur im Speicher.** Nichts hiervon wird auf die Platte geschrieben (Kriterium 18).

**Diktat (REQ-22).** Neben den Wünschen führt der Speicher die **Diktat-Blöcke**: die Zeilen der
Mikrofonspur, deren Beginn in der Spanne zwischen „Diktieren“ und „Diktat beenden“ liegt - im
Wortlaut des Transkripts, ungekürzt, ohne KI. Zustände wörtlich aus ``contracts/state-machines.md``,
Abschnitt „Diktat und aufgeräumte Zeile (REQ-22)“. Diktierte Zeilen gelten als ausgewertet: Sie
gehören zu keiner Strecke einer Analyse und zu keinem Fenster des Nachziehens, auch gestrichen nicht.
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
ZUSAMMENGEFASST = "zusammengefasst"  # die Analyse hat ihn mit anderen zu einem neuen Wunsch gefasst
ZUSTAENDE: tuple[str, ...] = (OFFEN, IM_BAU, UEBERGEBEN, GESTRICHEN, ZURUECKGENOMMEN, ZUSAMMENGEFASST)

NEU = "neu"
SCHAERFT = "schaerft"
NIMMT_ZURUECK = "zurueckgenommen"
WIRKUNGEN: tuple[str, ...] = (NEU, SCHAERFT, NIMMT_ZURUECK)

VON_KI = "ki"
VON_HAND = "hand"

MAX_JE_FENSTER = 3  # Kriterium 12
MAX_JE_ANALYSE = 10  # Kriterium 21
TEXT_MAX = 140  # Satz und Rückfrage, Kriterium 11

SPUR_MIKROFON = "mic"  # nur diese Spur wird diktiert (REQ-22, Kriterium 4)
# So lange nach dem Ende eines Diktats rückt eine spät eintreffende Zeile noch in den Block nach -
# Sekunden der Sitzungsuhr (REQ-22, Kriterium 5).
MITSCHRIFT_S = 20.0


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


@dataclass(frozen=True)
class DiktatZeile:
    """Eine diktierte Transkript-Zeile: Wortlaut und Schreibweise des Transkripts, ungekürzt."""

    segment_id: int
    text: str
    t: float  # Sitzungsuhr: Beginn der Zeile
    t_ende: float

    def als_dict(self) -> dict:
        return {"segment_id": self.segment_id, "t": self.t, "text": self.text}


@dataclass
class DiktatBlock:
    """Die Zeilen eines Diktats (REQ-22). Kein Satz, keine Rückfrage, keine KI: nur der Wortlaut."""

    nr: int
    von: float  # Sitzungsuhr: „Diktieren“
    bis: float  # Sitzungsuhr: „Diktat beenden“ (oder das Ende der Sitzung)
    zeilen: list[DiktatZeile] = field(default_factory=list)
    zustand: str = OFFEN

    @property
    def kennung(self) -> str:
        return f"D{self.nr}"

    def als_dict(self) -> dict:
        return {
            "kennung": self.kennung,
            "nr": self.nr,
            "zustand": self.zustand,
            "von": self.von,
            "bis": self.bis,
            "zeilen": [z.als_dict() for z in self.zeilen],
        }


@dataclass
class _Diktat:
    """Eine Spanne der Sitzungsuhr. ``bis`` fehlt, solange diktiert wird; ``fertig``: Es rückt keine
    Zeile mehr in den Block nach. ``block``: die Nummer des Blocks, sobald es eine Zeile gab."""

    von: float
    bis: float | None = None
    block: int | None = None
    fertig: bool = False
    # Zeilen der Mikrofonspur, die während des laufenden Diktats eingetroffen sind: So fällt keine
    # aus dem Block, die genau im Augenblick von „Diktat beenden“ ankommt.
    eingang: list[dict] = field(default_factory=list)
    # Nach diesem Diktat hat schon ein weiteres begonnen: Bleibt es ohne Zeile, entfällt die
    # Meldung „Im Diktat wurde nichts mitgeschrieben.“ (Kriterium 6).
    stumm: bool = False


def _diktat_zeile(segment: dict) -> DiktatZeile:
    start = float(segment.get("start") or 0.0)
    return DiktatZeile(
        segment_id=int(segment["id"]),
        text=str(segment.get("text") or ""),
        t=start,
        t_ende=float(segment.get("end") or start),
    )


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


def pruefe_analyse(daten: object, je_id: dict[int, dict]) -> tuple[list[dict], list[str], int]:
    """Die Antwort einer Analyse prüfen: (gültige Einträge, zurückgenommene Kennungen, verworfen).
    Wirft ``TypeError``, wenn sie als Ganzes unlesbar ist (kein Objekt, ``wuensche`` keine Liste).

    Mehr als zehn Einträge: die ersten zehn. Je Eintrag zählen nur Zitate, die wörtlich in dem
    genannten Segment der Sitzung stehen; gespeichert wird der Wortlaut des Transkripts, einzeilig.
    Bleibt kein Zitat oder ist der Satz leer, ist der Eintrag verworfen."""
    if not isinstance(daten, dict) or not isinstance(daten.get("wuensche"), list):
        raise TypeError("Analyse ohne lesbares Ergebnis")
    roh = daten["wuensche"]
    gueltig: list[dict] = []
    verworfen = max(0, len(roh) - MAX_JE_ANALYSE)
    for eintrag in roh[:MAX_JE_ANALYSE]:
        if not isinstance(eintrag, dict):
            verworfen += 1
            continue
        satz = einzeilig(eintrag.get("satz") or "")[:TEXT_MAX] if isinstance(eintrag.get("satz"), str) else ""
        zitate: list[Zitat] = []
        for z in eintrag.get("zitate") if isinstance(eintrag.get("zitate"), list) else []:
            if not isinstance(z, dict):
                continue
            try:
                seg = je_id.get(int(z.get("segment_id")))
            except (TypeError, ValueError):
                continue
            text = str(z.get("zitat") or "").strip()
            if seg is None or not text or _norm(text) not in _norm(str(seg["text"])):
                continue
            zitate.append(_zitat(seg, wortlaut(str(seg["text"]), text)))
        if not satz or not zitate:
            verworfen += 1
            continue
        rueckfrage = eintrag.get("rueckfrage")
        rueckfrage = einzeilig(rueckfrage)[:TEXT_MAX] if isinstance(rueckfrage, str) else ""
        ersetzt = eintrag.get("ersetzt")
        gueltig.append(
            {
                "satz": satz,
                "rueckfrage": rueckfrage or None,
                "zitate": zitate,
                "ersetzt": [k for k in ersetzt if isinstance(k, str)] if isinstance(ersetzt, list) else [],
            }
        )
    zurueck = daten.get("zurueckgenommen")
    return gueltig, [k for k in zurueck if isinstance(k, str)] if isinstance(zurueck, list) else [], verworfen


def _ohne_doppelte(zitate: list[Zitat]) -> list[Zitat]:
    """In zeitlicher Reihenfolge, jedes Zitat einmal."""
    gesehen: set[tuple[int, str]] = set()
    out: list[Zitat] = []
    for z in sorted(zitate, key=lambda z: (z.t, z.segment_id)):
        if (z.segment_id, z.text) not in gesehen:
            gesehen.add((z.segment_id, z.text))
            out.append(z)
    return out


class Speicher:
    """Wünsche einer Sitzung und das Bestandsbild für den Souffleur - nur im Speicher des Servers."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._wuensche: list[Wunsch] = []
        self._naechste = 1
        self._bestandsbild = ""
        self._sitzung: str | None = None  # Ordner der Sitzung, zu der die Wünsche gehören
        # Die Marke „ausgewertet bis“: Segmente, die schon zu Wünschen ausgewertet sind.
        self._ausgewertet: set[int] = set()
        # Nachziehen (nur in der Vorschau): Der Abgleich je Fenster trägt dann den Forge-Zusatz.
        self._nachziehen = False
        self._fenster_laeuft = False
        self._fenster_zuletzt: float | None = None  # Wanduhr: wann zuletzt ein Fenster ausgewertet wurde
        # Segmente eines Fenster-Aufrufs, der mit Forge-Zusatz hinausgegangen und noch nicht zurück
        # ist: Sie gehören nicht zur Strecke einer Analyse, die währenddessen beginnt.
        self._unterwegs: set[int] = set()
        # Diktat (REQ-22): die laufende Spanne, die beendeten Spannen, die Blöcke und die Zeilen,
        # die je zu einem Block gehörten (auch gestrichene) - sie gelten als ausgewertet.
        self._diktat: _Diktat | None = None
        self._diktate: list[_Diktat] = []
        self._bloecke: list[DiktatBlock] = []
        self._naechster_block = 1
        self._diktiert: set[int] = set()
        self._diktat_leer = False  # ein Diktat ist ohne Zeile zu Ende mitgeschrieben - noch nicht gemeldet

    # --- Sitzung und Bestandsbild --------------------------------------------------------------

    def leere(self) -> None:
        """Start der nächsten Sitzung oder „Lösen“: alle Wünsche enden."""
        with self._lock:
            self._wuensche = []
            self._naechste = 1
            self._sitzung = None
            self._ausgewertet = set()
            self._unterwegs = set()
            self._nachziehen = False
            self._fenster_laeuft = False
            self._fenster_zuletzt = None
            self._diktat = None
            self._diktate = []
            self._bloecke = []
            self._naechster_block = 1
            self._diktiert = set()
            self._diktat_leer = False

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

    # --- Marke und Nachziehen -------------------------------------------------------------------

    def markiere(self, segment_ids: object) -> None:
        """Diese Segmente sind zu Wünschen ausgewertet - die Marke rückt über sie."""
        with self._lock:
            self._ausgewertet.update(int(i) for i in segment_ids)  # type: ignore[union-attr]

    def ausgewertet(self) -> set[int]:
        """Segmente, die nicht mehr zu Wünschen ausgewertet werden - auch die diktierten (REQ-22)."""
        with self._lock:
            return self._ausgewertet | self._diktiert

    def setze_nachziehen(self, an: bool, zeit: float | None = None) -> None:
        """Beginn bzw. Ende der Vorschau. ``zeit`` (Wanduhr) ist der Bezugspunkt für „hört weiter zu“."""
        with self._lock:
            self._nachziehen = bool(an)
            self._fenster_laeuft = False
            self._fenster_zuletzt = zeit if an else None

    def zieht_nach(self) -> bool:
        with self._lock:
            return self._nachziehen

    def beginne_fenster(self, segment_ids: object) -> None:
        """Der Souffleur meldet: Ein Aufruf mit Forge-Zusatz geht für diese Segmente hinaus."""
        with self._lock:
            self._fenster_laeuft = True
            self._unterwegs.update(int(i) for i in segment_ids)  # type: ignore[union-attr]

    def beende_fenster(self, segment_ids: object, *, ausgewertet: bool, zeit: float | None = None) -> None:
        """Der Aufruf ist zurück. ``ausgewertet``: Die Segmente sind zu Wünschen ausgewertet, die
        Marke rückt über sie. Sonst (der Aufruf ist gescheitert) sind sie wieder unmarkiert und
        gehören zur Strecke der nächsten Analyse."""
        ids = {int(i) for i in segment_ids}  # type: ignore[union-attr]
        with self._lock:
            self._fenster_laeuft = False
            self._unterwegs -= ids
            if ausgewertet:
                self._ausgewertet |= ids
                if zeit is not None:
                    self._fenster_zuletzt = zeit

    def vergeben(self) -> set[int]:
        """Segmente, die nicht mehr zur Strecke einer Analyse gehören: ausgewertet, unterwegs oder
        diktiert (REQ-22, Kriterium 7 - auch gestrichene Zeilen eines Blocks)."""
        with self._lock:
            return self._ausgewertet | self._unterwegs | self._diktiert

    def fenster_stand(self) -> tuple[bool, float | None]:
        with self._lock:
            return self._fenster_laeuft, self._fenster_zuletzt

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
        # REQ-22: Ein Wunsch, dessen Zitat aus einer diktierten Zeile stammt, wird verworfen.
        je_id = self._ohne_diktierte(je_id)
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

    def uebernehme_analyse(self, daten: object, je_id: dict[int, dict]) -> dict[str, int]:
        """Das Ergebnis einer Analyse übernehmen (Kriterium 21). Wirft ``TypeError``, wenn es als
        Ganzes unlesbar ist - dann ist nichts geändert. Liefert nur Zahlen.

        Ein gültiger Eintrag wird ein neuer offener Wunsch. Nennt er in ``ersetzt`` offene Wünsche,
        bekommt er deren Zitate dazu, sie werden ``zusammengefasst``, und er steht an der Stelle des
        ältesten von ihnen - sonst am Ende. Kennungen, die es nicht gibt oder die nicht offen sind,
        werden übergangen."""
        je_id = self._ohne_diktierte(je_id)  # REQ-22: kein Zitat aus einer diktierten Zeile
        gueltig, zurueck, verworfen = pruefe_analyse(daten, je_id)  # kann werfen - bis hier nichts geändert
        zahlen = {"neu": 0, "zusammengefasst": 0, "zurueckgenommen": 0, "verworfen": verworfen}
        with self._lock:
            for e in gueltig:
                ersetzte = [w for w in self._wuensche if w.zustand == OFFEN and w.kennung in e["ersetzt"]]
                zitate = _ohne_doppelte([*(z for w in ersetzte for z in w.zitate), *e["zitate"]])
                wunsch = Wunsch(nr=self._naechste, satz=e["satz"], zitate=zitate, rueckfrage=e["rueckfrage"])
                self._naechste += 1
                if ersetzte:
                    self._wuensche.insert(self._wuensche.index(ersetzte[0]), wunsch)
                    for w in ersetzte:
                        w.zustand = ZUSAMMENGEFASST
                    zahlen["zusammengefasst"] += len(ersetzte)
                else:
                    self._wuensche.append(wunsch)
                zahlen["neu"] += 1
            for w in self._wuensche:
                if w.zustand == OFFEN and w.kennung in zurueck:
                    w.zustand = ZURUECKGENOMMEN
                    zahlen["zurueckgenommen"] += 1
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

    # --- Diktat (REQ-22) ------------------------------------------------------------------------

    def _ohne_diktierte(self, je_id: dict[int, dict]) -> dict[int, dict]:
        with self._lock:
            if not self._diktiert:
                return je_id
            return {i: s for i, s in je_id.items() if int(i) not in self._diktiert}

    def _block(self, nr: int | None) -> DiktatBlock | None:
        """Aufrufer hält die Sperre."""
        return next((b for b in self._bloecke if b.nr == nr), None) if nr is not None else None

    def _neuer_block(self, diktat: _Diktat, zeilen: list[DiktatZeile]) -> DiktatBlock:
        """Aufrufer hält die Sperre."""
        assert diktat.bis is not None  # noqa: S101 - Typ-Verengung: Blöcke entstehen erst nach dem Ende
        block = DiktatBlock(nr=self._naechster_block, von=diktat.von, bis=diktat.bis, zeilen=zeilen)
        self._naechster_block += 1
        self._bloecke.append(block)
        self._diktiert.update(z.segment_id for z in zeilen)
        return block

    def _schliesse(self, diktat: _Diktat) -> None:
        """Aufrufer hält die Sperre: Zu diesem Diktat wird nicht mehr mitgeschrieben."""
        if diktat.fertig:
            return
        diktat.fertig = True
        if diktat.block is None and not diktat.stumm:
            self._diktat_leer = True  # Kriterium 6: nichts gesagt, oder nur die andere Spur

    @staticmethod
    def _diktierbar(segment: dict) -> bool:
        return segment.get("track") == SPUR_MIKROFON and bool(str(segment.get("text") or "").strip())

    def beginne_diktat(self, uhr: float) -> None:
        """„Diktieren“: Die Spanne beginnt zu dieser Zeit der Sitzungsuhr."""
        with self._lock:
            # Die Meldung eines früheren Diktats ohne Zeile entfällt, sobald ein weiteres beginnt -
            # auch wenn dessen Frist erst später abläuft oder schon unbemerkt abgelaufen ist.
            for frueher in self._diktate:
                frueher.stumm = True
            self._diktat_leer = False
            self._diktat = _Diktat(von=float(uhr))

    def verwirf_diktat(self) -> None:
        """Das laufende Diktat endet ohne Block (der Modus endet, die nächste Sitzung beginnt)."""
        with self._lock:
            self._diktat = None

    def diktat_seit(self) -> float | None:
        """Sitzungsuhr, seit der diktiert wird - ``None``, wenn kein Diktat läuft."""
        with self._lock:
            return self._diktat.von if self._diktat is not None else None

    def beende_diktat(self, uhr: float, segmente: list[dict]) -> DiktatBlock | None:
        """„Diktat beenden“ (oder das Ende der Sitzung): Die Spanne endet zu dieser Zeit. Zum Block
        gehört jede fertige Zeile der Mikrofonspur, deren Beginn in der Spanne liegt (beide Grenzen
        eingeschlossen) - im Wortlaut, ungekürzt, nach Beginn sortiert. Ohne solche Zeile entsteht
        (noch) kein Block; was später eintrifft, meldet ``zeile``. Liefert eine Kopie des Blocks."""
        with self._lock:
            diktat = self._diktat
            if diktat is None:
                return None
            self._diktat = None
            diktat.bis = max(float(uhr), diktat.von)
            self._diktate.append(diktat)
            # Was der Aufrufer von der Sitzung kopiert hat - und was seither eingetroffen ist
            # (``zeile`` hat es unter derselben Sperre abgelegt); jede Zeile einmal.
            je_id = {int(s["id"]): s for s in [*segmente, *diktat.eingang]}
            segmente = list(je_id.values())
            diktat.eingang = []
            zeilen = sorted(
                (
                    _diktat_zeile(s)
                    for s in segmente
                    if self._diktierbar(s)
                    and diktat.von <= float(s.get("start") or 0.0) <= diktat.bis
                    and int(s["id"]) not in self._diktiert
                ),
                key=lambda z: (z.t, z.segment_id),
            )
            block = None
            if zeilen:
                block = self._neuer_block(diktat, zeilen)
                diktat.block = block.nr
            # Ist schon eine spätere Zeile der Mikrofonspur da, rückt nichts mehr nach.
            if any(self._diktierbar(s) and float(s.get("start") or 0.0) > diktat.bis for s in segmente):
                self._schliesse(diktat)
            return replace(block, zeilen=list(block.zeilen)) if block is not None else None

    def zeile(self, segment: dict, uhr: float | None) -> None:
        """Eine fertige Transkript-Zeile trifft ein (der Souffleur ruft das je Segment, ``uhr`` ist
        die Sitzungsuhr beim Eintreffen). Liegt ihr Beginn in der Spanne eines beendeten Diktats,
        rückt sie in dessen Block nach - solange noch mitgeschrieben wird: bis eine Zeile der
        Mikrofonspur mit späterem Beginn eingetroffen ist, längstens ``MITSCHRIFT_S`` Sekunden
        Sitzungsuhr nach dem Ende. Danach bildet sie einen eigenen offenen Block; verloren geht sie
        nicht. Zeilen der anderen Spur zählen nie."""
        if not self._diktierbar(segment):
            return
        start = float(segment.get("start") or 0.0)
        segment_id = int(segment["id"])
        with self._lock:
            if self._diktat is not None and start >= self._diktat.von:
                # Das Diktat läuft: Die Zeile wird beim Ende Teil des Blocks - auch wenn sie eintrifft,
                # nachdem das Ende die Segmente der Sitzung schon kopiert hat.
                self._diktat.eingang.append(dict(segment))
                # Für jedes frühere Diktat ist sie eine spätere Zeile der Mikrofonspur: Dort rückt
                # nichts mehr nach.
                for frueher in self._diktate:
                    self._schliesse(frueher)
                return
            for diktat in self._diktate:
                assert diktat.bis is not None  # noqa: S101 - Typ-Verengung: nur beendete Diktate
                if uhr is not None and uhr >= diktat.bis + MITSCHRIFT_S:
                    self._schliesse(diktat)
                if start > diktat.bis:
                    self._schliesse(diktat)  # eine spätere Zeile der Mikrofonspur ist da
                    continue
                if start < diktat.von or segment_id in self._diktiert:
                    continue
                block = self._block(diktat.block)
                if diktat.fertig:
                    self._neuer_block(diktat, [_diktat_zeile(segment)])
                elif block is None:
                    diktat.block = self._neuer_block(diktat, [_diktat_zeile(segment)]).nr
                elif block.zustand == OFFEN:
                    block.zeilen.append(_diktat_zeile(segment))
                    block.zeilen.sort(key=lambda z: (z.t, z.segment_id))
                    self._diktiert.add(segment_id)
                else:
                    # Der Block ist schon gestrichen: Die Zeile bildet einen eigenen offenen Block -
                    # still verworfen wird keine (Kriterium 5). Was gestrichen ist, bleibt gestrichen.
                    diktat.block = self._neuer_block(diktat, [_diktat_zeile(segment)]).nr
                return

    def schliesse_diktate(self, uhr: float | None, *, aufnahme_laeuft: bool) -> None:
        """Die Frist prüfen: Steht die Sitzungsuhr ``MITSCHRIFT_S`` Sekunden über dem Ende eines
        Diktats, wird zu ihm nicht mehr mitgeschrieben. Läuft die Aufnahme nicht mehr, gilt das
        sofort - die Frist zählt dann nicht (Kriterium 5, ergänzt 02.12.2026)."""
        with self._lock:
            for diktat in self._diktate:
                assert diktat.bis is not None  # noqa: S101 - Typ-Verengung: nur beendete Diktate
                if not aufnahme_laeuft or (uhr is not None and uhr >= diktat.bis + MITSCHRIFT_S):
                    self._schliesse(diktat)

    def wird_mitgeschrieben(self) -> bool:
        """Kann zu einem beendeten Diktat noch eine Zeile nachrücken? Solange ist „Run“ gesperrt."""
        with self._lock:
            return any(not d.fertig for d in self._diktate)

    def hole_diktat_leer(self) -> bool:
        """Einmal ``True``, wenn seit der letzten Frage ein Diktat ohne Zeile zu Ende mitgeschrieben wurde."""
        with self._lock:
            leer, self._diktat_leer = self._diktat_leer, False
            return leer

    def ist_diktiert(self, segment_id: int) -> bool:
        """Gehört oder gehörte diese Transkript-Zeile zu einem Diktat-Block (auch gestrichen)?"""
        with self._lock:
            return int(segment_id) in self._diktiert

    def bloecke(self) -> list[DiktatBlock]:
        """Kopien aller Blöcke, älteste zuerst."""
        with self._lock:
            return [replace(b, zeilen=list(b.zeilen)) for b in self._bloecke]

    def offene_bloecke(self) -> list[DiktatBlock]:
        return [b for b in self.bloecke() if b.zustand == OFFEN]

    def mitschrift_bloecke(self) -> set[str]:
        """Kennungen der Blöcke, zu denen noch mitgeschrieben wird."""
        with self._lock:
            nummern = {d.block for d in self._diktate if not d.fertig and d.block is not None}
            return {b.kennung for b in self._bloecke if b.nr in nummern}

    def streiche_block(self, kennung: str) -> bool:
        """Kreuz am Block: der ganze Block ist endgültig gestrichen. Seine Zeilen bleiben diktiert."""
        with self._lock:
            block = next((b for b in self._bloecke if b.kennung == kennung and b.zustand == OFFEN), None)
            if block is None:
                return False
            block.zustand = GESTRICHEN
            return True

    def streiche_block_zeile(self, kennung: str, segment_id: int) -> bool:
        """Kreuz an einer Zeile: nur sie ist gestrichen (sie bleibt diktiert). Die letzte
        gestrichene Zeile streicht den Block."""
        with self._lock:
            block = next((b for b in self._bloecke if b.kennung == kennung and b.zustand == OFFEN), None)
            if block is None or not any(z.segment_id == segment_id for z in block.zeilen):
                return False
            block.zeilen = [z for z in block.zeilen if z.segment_id != segment_id]
            if not block.zeilen:
                block.zustand = GESTRICHEN
            return True

    def nimm_bloecke_in_bau(self, erwartet: list[dict]) -> list[DiktatBlock] | None:
        """Alle offenen Blöcke auf ``im_bau`` setzen - nur, wenn sie genau die erwarteten sind (wie
        die Vorschau sie zeigte). ``None``, wenn sich etwas geändert hat."""
        with self._lock:
            offene = [b for b in self._bloecke if b.zustand == OFFEN]
            if [b.als_dict() for b in offene] != erwartet:
                return None
            kopien = [replace(b, zeilen=list(b.zeilen)) for b in offene]
            for b in offene:
                b.zustand = IM_BAU
            return kopien

    def setze_block_zustand(self, kennungen: list[str], von: str, nach: str) -> list[str]:
        """Die genannten Blöcke von ``von`` nach ``nach`` setzen; liefert die geänderten Kennungen."""
        geaendert: list[str] = []
        with self._lock:
            for b in self._bloecke:
                if b.kennung in kennungen and b.zustand == von:
                    b.zustand = nach
                    geaendert.append(b.kennung)
        return geaendert
