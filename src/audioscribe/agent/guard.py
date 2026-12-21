"""Zugriffsregeln des Analyse-Agenten (NFR-12): schreiben nur im Arbeitsordner.

Reine Funktion ohne SDK-Bezug. Der Runner ruft sie aus dem ``can_use_tool``-Callback
des Agent SDK auf - also fuer jeden Werkzeugaufruf, der nicht vorab erlaubt ist.

Grenze der Regel: ``Bash`` laesst sich nicht pfadgenau pruefen. Es ist nur dabei, weil
die Skills Python-Skripte starten; wer das nicht will, schaltet es mit ``--no-bash`` ab.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from audioscribe.i18n import tr

# Werkzeug -> Name des Pfad-Parameters.
WRITE_TOOLS: dict[str, str] = {
    "Write": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "NotebookEdit": "notebook_path",
}
READ_TOOLS: dict[str, str] = {"Read": "file_path", "Glob": "path", "Grep": "path"}
# Ohne Pfadbezug, immer erlaubt.
FREE_TOOLS: frozenset[str] = frozenset({"Skill", "TodoWrite", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet"})


@dataclass(frozen=True)
class Entscheidung:
    erlaubt: bool
    grund: str = ""


def _inside(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _resolve(raw: object, workspace: Path) -> Path | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = workspace / p
    # resolve() loest '..' und Symlinks auf - ein Link im Arbeitsordner, der nach
    # draussen zeigt, gilt damit als draussen.
    return p.resolve()


def check_tool(
    tool: str,
    tool_input: Mapping[str, object],
    workspace: Path,
    *,
    read_roots: Sequence[Path] = (),
    bash: bool = True,
) -> Entscheidung:
    """Darf der Agent dieses Werkzeug mit dieser Eingabe benutzen?"""
    ws = Path(workspace).resolve()

    if tool in FREE_TOOLS:
        return Entscheidung(True)

    if tool == "Bash":
        if bash:
            return Entscheidung(True)
        return Entscheidung(False, tr("Bash ist fuer diesen Lauf abgeschaltet (--no-bash)."))

    if tool in WRITE_TOOLS:
        target = _resolve(tool_input.get(WRITE_TOOLS[tool]), ws)
        if target is None:
            return Entscheidung(False, tr("Kein Zielpfad angegeben."))
        if not _inside(target, ws):
            return Entscheidung(
                False,
                tr("Schreiben nur im Ergebnisordner erlaubt ({ordner}), nicht in {ziel}.", ordner=ws, ziel=target),
            )
        if _inside(target, ws / ".claude"):
            return Entscheidung(False, tr("Die Skill-Kopien unter .claude/ sind schreibgeschuetzt."))
        return Entscheidung(True)

    if tool in READ_TOOLS:
        target = _resolve(tool_input.get(READ_TOOLS[tool]), ws)
        if target is None:  # Glob/Grep ohne Pfad -> Arbeitsordner
            return Entscheidung(True)
        roots = [ws, *(Path(r).resolve() for r in read_roots)]
        if any(_inside(target, r) for r in roots):
            return Entscheidung(True)
        return Entscheidung(False, tr("Lesen nur im Ergebnisordner erlaubt, nicht in {ziel}.", ziel=target))

    return Entscheidung(False, tr("Werkzeug '{werkzeug}' ist fuer die Analyse nicht freigegeben.", werkzeug=tool))


# Rückfrage an den Menschen: beantwortet die Oberfläche, nicht der Guard (agent/einarbeitung.py).
FRAGE_TOOL = "AskUserQuestion"


def check_wiki_tool(
    tool: str,
    tool_input: Mapping[str, object],
    wiki_dir: Path,
    *,
    seiten_dir: Path | None = None,
    read_roots: Sequence[Path] = (),
) -> Entscheidung:
    """Zugriffsregeln beim Einarbeiten ins LLM-Wiki: lesen im ganzen Wiki (Rohquellen, Bilder,
    Schema), schreiben nur unter ``wiki/`` - ``raw/`` und ``CLAUDE.md`` bleiben unberührt. Kein Bash."""
    wurzel = Path(wiki_dir).resolve()
    seiten = Path(seiten_dir).resolve() if seiten_dir is not None else wurzel / "wiki"

    if tool in FREE_TOOLS:
        return Entscheidung(True)

    if tool in WRITE_TOOLS:
        target = _resolve(tool_input.get(WRITE_TOOLS[tool]), wurzel)
        if target is None:
            return Entscheidung(False, tr("Kein Zielpfad angegeben."))
        if not _inside(target, seiten) or _inside(target, seiten / ".claude"):
            return Entscheidung(
                False,
                tr("Schreiben nur unter {ordner} erlaubt, nicht in {ziel}.", ordner=seiten, ziel=target),
            )
        return Entscheidung(True)

    if tool in READ_TOOLS:
        target = _resolve(tool_input.get(READ_TOOLS[tool]), wurzel)
        if target is None:
            return Entscheidung(True)
        roots = [wurzel, *(Path(r).resolve() for r in read_roots)]
        if any(_inside(target, r) for r in roots):
            return Entscheidung(True)
        return Entscheidung(False, tr("Lesen nur im Wiki erlaubt, nicht in {ziel}.", ziel=target))

    return Entscheidung(False, tr("Werkzeug '{werkzeug}' ist für das Einarbeiten nicht freigegeben.", werkzeug=tool))


# --- Forge (REQ-17, ADR-014): ein Agent ändert ein fremdes Code-Projekt ------------------------

# Feste Liste, nicht einstellbar: lesen, schreiben, Aufgabenliste. Keine Shell, kein Netz,
# keine Unteragenten, keine Skills.
FORGE_LESEN: frozenset[str] = frozenset({"Read", "Glob", "Grep"})
FORGE_SCHREIBEN: frozenset[str] = frozenset({"Write", "Edit"})
FORGE_PLAN: frozenset[str] = frozenset({"TodoWrite", "TaskCreate", "TaskUpdate", "TaskList", "TaskGet"})
FORGE_TOOLS: frozenset[str] = FORGE_LESEN | FORGE_SCHREIBEN | FORGE_PLAN
_FORGE_SHELL: frozenset[str] = frozenset({"Bash", "BashOutput", "KillBash", "KillShell", "PowerShell"})
_FORGE_NETZ: frozenset[str] = frozenset({"WebFetch", "WebSearch"})
_GLOB_ZEICHEN = frozenset("*?[{")


def _unter_git(target: Path, wurzel: Path) -> bool:
    """Liegt ``target`` (unter ``wurzel``) in einem ``.git``? Ohne Rücksicht auf Groß-/Kleinschreibung:
    auf macOS und Windows ist ``.GIT/config`` dieselbe Datei wie ``.git/config``."""
    return any(teil.casefold() == ".git" for teil in target.relative_to(wurzel).parts)


def _unter_forge(target: Path, wurzel: Path) -> bool:
    """Ist ``target`` (unter ``wurzel``) der Ordner ``.forge`` des Projekts oder liegt es darin?
    Ohne Rücksicht auf Groß-/Kleinschreibung, wie bei ``.git``."""
    teile = target.relative_to(wurzel).parts
    return bool(teile) and teile[0].casefold() == ".forge"


def _glob_wurzel(muster: object, wurzel: Path) -> Path | None | bool:
    """Für ein Glob-Muster mit eigenem Pfad (absolut, ``~`` oder ``..``): der feste Anfang, aufgelöst.
    ``None`` = das Muster bleibt im Suchordner; ``False`` = nicht prüfbar, also verweigern."""
    if not isinstance(muster, str) or not muster.strip():
        return None
    p = Path(muster).expanduser()
    if not p.is_absolute() and ".." not in p.parts:
        return None
    fest: list[str] = []
    for teil in p.parts:
        if _GLOB_ZEICHEN & set(teil):
            break
        fest.append(teil)
    if not fest:
        return False
    return _resolve(str(Path(*fest)), wurzel) or False


# Dieselben Schutzoptionen wie alle Git-Aufrufe von Forge (ui/forge.py, GIT_OHNE_HOOKS): keine
# Hooks, kein Dateisystem-Wächter. Hier wiederholt, weil die Oberfläche das Agentenpaket nicht lädt.
_GIT_SCHUTZ: tuple[str, ...] = ("-c", f"core.hooksPath={os.devnull}", "-c", "core.fsmonitor=false")


def git_ignoriert(wurzel: Path, ziel: Path) -> bool | None:
    """Ignoriert Git diesen Pfad im Projekt (``git check-ignore``)? ``None``, wenn es sich nicht
    feststellen lässt (kein Git-Repo, Git fehlt, Zeitgrenze) - der Aufrufer verweigert dann."""
    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        lauf = subprocess.run(  # noqa: S603 - festes Kommando, der Pfad steht hinter "--"
            ["git", *_GIT_SCHUTZ, "check-ignore", "-q", "--", str(ziel.relative_to(wurzel))],  # noqa: S607 - Git aus PATH wie in ui/forge.py
            cwd=wurzel,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env=env,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    return {0: True, 1: False}.get(lauf.returncode)


def check_forge_tool(
    tool: str,
    tool_input: Mapping[str, object],
    projekt: Path,
    *,
    wiki_dir: Path | None = None,
    bilder: Sequence[Path] = (),
    nur_lesen: bool = False,
) -> Entscheidung:
    """Schranke des Forge-Agenten (REQ-17, Kriterium 11) - fest im Code, kein Schalter lockert sie.

    Keine Shell und kein Werkzeug, das ins Netz geht. Schreiben nur im Projekt, nie unter
    ``.git/``, nie unter ``.forge/`` (REQ-21: dort liegt, was Forge aufhebt), nie in eine Datei, die
    Git ignoriert, und nie in eine ``.gitignore``. Lesen nur im Projekt, im Wiki-Ordner und genau die Dateien in ``bilder`` (die
    Standbilder, die mit einer Nachricht dieses Gesprächs mitgegangen sind). Jedes Werkzeug, das
    nicht auf der Liste steht, wird verweigert. ``nur_lesen``: der Lauf „Einlesen“ - nur
    ``Read``, ``Glob``, ``Grep``.
    """
    wurzel = Path(projekt).resolve()

    if tool in _FORGE_SHELL:
        return Entscheidung(False, tr("Der Forge-Agent hat keine Shell – Befehle startet nur der Moderator („Play“)."))
    if tool in _FORGE_NETZ:
        return Entscheidung(False, tr("Der Forge-Agent hat kein Werkzeug, das ins Netz geht."))
    if tool not in FORGE_TOOLS or (nur_lesen and tool not in FORGE_LESEN):
        return Entscheidung(False, tr("Werkzeug '{werkzeug}' ist für Forge nicht freigegeben.", werkzeug=tool))

    if tool in FORGE_PLAN:
        return Entscheidung(True)

    if tool in FORGE_SCHREIBEN:
        target = _resolve(tool_input.get(WRITE_TOOLS[tool]), wurzel)
        if target is None:
            return Entscheidung(False, tr("Kein Zielpfad angegeben."))
        if not _inside(target, wurzel):
            return Entscheidung(
                False, tr("Schreiben nur im Projekt erlaubt ({ordner}), nicht in {ziel}.", ordner=wurzel, ziel=target)
            )
        if _unter_git(target, wurzel):
            return Entscheidung(False, tr("Unter .git/ schreibt der Forge-Agent nie ({ziel}).", ziel=target))
        if _unter_forge(target, wurzel):
            # REQ-21, Kriterium 9: ausdrücklich - auch wenn ``.forge/`` (noch) nicht ausgeschlossen ist.
            return Entscheidung(
                False,
                tr("Unter .forge/ schreibt der Forge-Agent nie – dort liegt, was Forge aufhebt ({ziel}).", ziel=target),
            )
        if target.name.casefold() == ".gitignore":
            # Sonst höbe der Agent das Verbot unten selbst auf: Regel streichen, dann ist die Datei schreibbar.
            return Entscheidung(
                False, tr("Ignorier-Regeln ändert der Forge-Agent nie – {ziel} bleibt, wie es ist.", ziel=target)
            )
        ignoriert = git_ignoriert(wurzel, target)
        if ignoriert is None:
            return Entscheidung(
                False, tr("Nicht prüfbar, ob Git {ziel} ignoriert – der Forge-Agent schreibt dann nicht.", ziel=target)
            )
        if ignoriert:
            return Entscheidung(
                False,
                tr(
                    "Git ignoriert {ziel} – dort schreibt der Forge-Agent nie (die Änderung wäre kein Commit "
                    "und nicht zurücknehmbar).",
                    ziel=target,
                ),
            )
        return Entscheidung(True)

    # Lesen: Projekt, Wiki-Ordner, mitgegangene Standbilder.
    roots = [wurzel] + ([Path(wiki_dir).resolve()] if wiki_dir is not None else [])
    erlaubt = {Path(b).resolve() for b in bilder}

    def lesbar(ziel: Path) -> bool:
        return ziel in erlaubt or any(_inside(ziel, r) for r in roots)

    target = _resolve(tool_input.get(READ_TOOLS[tool]), wurzel)
    if target is None and tool == "Read":
        return Entscheidung(False, tr("Kein Zielpfad angegeben."))
    if target is not None and not lesbar(target):
        return Entscheidung(
            False,
            tr("Lesen nur im Projekt, im Wiki-Ordner und in mitgegangenen Standbildern, nicht in {ziel}.", ziel=target),
        )
    if tool == "Glob":
        anfang = _glob_wurzel(tool_input.get("pattern"), target or wurzel)
        if anfang is False or (isinstance(anfang, Path) and not lesbar(anfang)):
            return Entscheidung(
                False,
                tr(
                    "Lesen nur im Projekt, im Wiki-Ordner und in mitgegangenen Standbildern, nicht in {ziel}.",
                    ziel=tool_input.get("pattern"),
                ),
            )
    return Entscheidung(True)
