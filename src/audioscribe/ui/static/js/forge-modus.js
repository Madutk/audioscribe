// Forge-Modus (REQ-18, zweite Fassung): Schalter in der Souffleur-Karte (neben „Mitdenken“), die feste Zeile in der
// Souffleur-Karte (Statustext, „Build“ = Analyse, Vorschau, „Run“, Ergebnis) und der Knopf „an Forge“
// an der Transkript-Zeile.
// Der Stand kommt mit dem Live-Poll (s.forge_modus); die Aktionen gehen an /api/forge/… Die Zeile
// liegt in der Souffleur-Karte und wandert mit ihr ins ausgekoppelte Fenster - $() findet sie dort.

import { tr } from './i18n.js';
import { $, S, post, esc, icon, toast, cloudCompliant } from './kern.js';
import { askConfirm, pickFolder } from './dialoge.js';

let stand = null;          // letzter Block aus dem Live-Poll
let gezeigt = null;        // Fassung des Pakets, die gerade in der Zeile steht - nur sie wird gebaut
let schaltet = false;      // der Schalter wartet auf den Server
let wechsel = null;        // ausgekoppelt: Projektwechsel wartet auf den zweiten Schritt {ordner, bis}
let arbeitet = false;      // ein Knopf der Zeile wartet auf den Server
let stopScharf = null;     // Timer der Rueckfrage „Wirklich stoppen?“
let einlesenScharf = null; // Timer der Rueckfrage „Wirklich neu einlesen?“ (nur ausgekoppelt)
let listeBild = '';        // zuletzt gezeichnete Liste (nur bei Aenderung neu zeichnen)
const basisname = (pfad) => String(pfad || '').replace(/[\\/]+$/, '').split(/[\\/]/).pop();

/** Verlangt die naechste Sitzung den Forge-Modus? (startLive in live.js) */
export const forgeAn = () => !!(stand && stand.an);

// --- Schalter in der Sitzungsvorbereitung ---------------------------------------------------

function zeichneSchalter() {
  const schalter = $('souffleurForgeOn');
  if (!schalter) return;
  const an = forgeAn();
  if (!schaltet) schalter.checked = an;
  // In einer Sitzung im Forge-Modus bleibt das Projekt, wie es ist (Kriterium 3).
  schalter.disabled = schaltet || !!(an && stand.gesperrt);
}

/** Meldung des Schalters: in der Fehlerzeile der Karte - sichtbar auch bei ausgeschaltetem Forge-Modus. */
const melde = (text) => { $('souffleurErr').textContent = text || ''; };

/** Der Text der Rückfrage „POC einrichten?“ (REQ-21, Kriterium 6a): Pfad und Zahl der Dateien, die im
 *  Ordner liegen (ohne .DS_Store). Derselbe Wortlaut wie im Forge-Fenster (forge.js). */
function pocFrage(poc) {
  const zahl = poc.leer ? tr('Der Ordner ist leer.')
    : poc.mehr ? tr('Mehr als 10.000 Dateien liegen im Ordner.')
      : poc.dateien === 1 ? tr('1 Datei liegt im Ordner.')
        : tr('{n} Dateien liegen im Ordner.', { n: poc.dateien });
  return tr('Der Ordner ist kein Git-Repo. Hier ein POC einrichten? {pfad}', { pfad: poc.pfad }) + ' ' + zahl;
}

/** Den Modus einschalten. Ist der Ordner kein Git-Repo, fragt der Server nach („POC einrichten?“) und schreibt
 *  nichts: Erst nach „POC einrichten“ geht dieselbe Anfrage mit der Bestätigung noch einmal hinaus.
 *  Liefert die Antwort - oder null, wenn abgebrochen wurde bzw. (ausgekoppelt) der zweite Schritt aussteht. */
async function schalteEin(body) {
  try {
    return await post('/api/forge/modus', body);
  } catch (err) {
    if (!(err.data && err.data.frage === 'poc_einrichten') || body.einrichten) throw err;
    const frage = pocFrage(err.data.poc);
    if (istAusgekoppelt()) {
      // Der Dialog der Oberflaeche gehoert zum Hauptfenster: ausgekoppelt zweistufig, wie beim Projektwechsel.
      wechsel = { ordner: body.projekt, bis: Date.now() + 15000, einrichten: true };
      melde(frage + ' ' + tr('Zum Bestätigen den Schalter „Forge“ noch einmal einschalten.'));
      return null;
    }
    if (!(await askConfirm({ title: tr('POC einrichten'), text: frage, ok: tr('POC einrichten') }))) return null;
    return post('/api/forge/modus', { ...body, einrichten: true });
  }
}

async function schalte() {
  const an = $('souffleurForgeOn').checked;
  melde('');
  schaltet = true;
  $('souffleurForgeOn').disabled = true;
  try {
    if (!an) {
      wechsel = null;
      uebernimm((await post('/api/forge/modus', { an: false })).forge_modus);
      return;
    }
    // Ausgekoppelt, zweiter Schritt der Rueckfrage: derselbe Ordner, jetzt mit Zustimmung.
    if (wechsel && Date.now() < wechsel.bis) {
      const { ordner, einrichten } = wechsel;
      wechsel = null;
      const zweite = await schalteEin({ an: true, projekt: ordner, loesen: true, einrichten: !!einrichten });
      if (zweite) uebernimm(zweite.forge_modus);
      return;
    }
    wechsel = null;
    // Start: das zuletzt gewaehlte Projekt, sonst der Benutzerordner.
    const start = (stand && stand.ordner) || (S.kontext && S.kontext.neu && S.kontext.neu.speicherort) || '';
    // Den Dialog des Betriebssystems oeffnet der Server - er geht auch aus dem ausgekoppelten Fenster auf.
    // Der eingebaute Ausweichdialog gehoert zum Hauptfenster: Ausgekoppelt sagt die Karte, wo er offen ist.
    if (istAusgekoppelt() && !(S.kontext && S.kontext.dialog_nativ)) {
      melde(tr('Ordner im Hauptfenster wählen – der Ordnerdialog ist dort offen.'));
    }
    const ordner = await pickFolder({ title: tr('Code-Projekt für Forge wählen'), start });
    melde('');
    if (!ordner) return;   // abgebrochen: der Schalter bleibt aus
    let antwort;
    try {
      antwort = await schalteEin({ an: true, projekt: ordner });
    } catch (err) {
      if (!(err.data && err.data.frage === 'loesen')) throw err;
      // Ein anderes Projekt ist angeheftet: erst nach Ja wird geloest und neu angeheftet (Kriterium 2).
      const frage = tr('„{alt}“ lösen und „{neu}“ anheften? Das Gespräch in Forge geht dabei verloren; die Projekte bleiben, wie sie sind.',
        { alt: basisname(err.data.angeheftet), neu: basisname(ordner) });
      if (istAusgekoppelt()) {
        // Der Dialog der Oberflaeche gehoert zum Hauptfenster: ausgekoppelt zweistufig, wie „Stop“.
        wechsel = { ordner, bis: Date.now() + 15000 };
        melde(frage + ' ' + tr('Zum Bestätigen den Schalter „Forge“ noch einmal einschalten.'));
        return;
      }
      if (!(await askConfirm({ title: tr('Projekt wechseln'), text: frage, ok: tr('Lösen und anheften') }))) return;
      antwort = await schalteEin({ an: true, projekt: ordner, loesen: true });
    }
    if (!antwort) return;   // „POC einrichten?“ abgebrochen (oder ausgekoppelt: wartet auf den zweiten Schritt)
    uebernimm(antwort.forge_modus);
  } catch (err) {
    melde(err.message);   // der Grund steht in der Fehlerzeile der Karte; der Schalter bleibt aus
  } finally {
    schaltet = false;
    zeichneSchalter();
  }
}

// --- Zeile in der Souffleur-Karte -----------------------------------------------------------
// Kein Zaehler: Die Zeile sagt immer genau eines (Statustext) und zeigt den Knopf des Zustands -
// bereit: „Build“; analysiert: keinen; vorschau: „Zurück“ und „Run“; baut: „Stop“;
// klaerung (REQ-21): nach Fragen Textfeld, „Run“ und „Verwerfen“, nach einer Ablehnung „Trotzdem bauen“ und „Verwerfen“.

const ENDE = {
  erledigt: tr('erledigt'), ohne_aenderung: tr('ohne Änderung'), gescheitert: tr('gescheitert'), abgebrochen: tr('abgebrochen'),
};
const HINWEIS = {
  unbestaetigt: tr('Startbefehle nicht bestätigt – „Run“ geht erst danach.'),
  kein_bestandsbild: tr('Zu diesem Projekt gibt es kein Bestandsbild – „Neu einlesen“ legt es an.'),
};

/** Laufzeit seit einem Zeitpunkt des Servers als m:ss - der Server liefert Zeitpunkte, keine fertigen Texte. */
function dauer(seit, jetzt) {
  const s = Math.max(0, Math.floor((jetzt || 0) - (seit || jetzt || 0)));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

/** Woran der Agent arbeitet (REQ-21, Kriterium 18): Schrittzahl und letzter Schritt - die Zahl steht vorn.
 *  Hat er noch kein Werkzeug benutzt: „denkt nach …“. */
function fortschritt(schritte, schritt) {
  return schritte > 0 && schritt ? `${tr('Schritt {n}', { n: schritte })} · ${schritt}` : tr('denkt nach …');
}

/** Der Statustext: genau eine Art (Kriterium 34). Laufzeit und Schrittzahl stehen immer vorn. */
function statusText(f) {
  const st = f.status || {};
  switch (st.art) {
    case 'einlesen': return `${tr('liest Projekt ein … {dauer}', { dauer: dauer(st.seit, f.jetzt) })} · ${fortschritt(st.schritte, st.schritt)}`;
    case 'kein_bestandsbild': return tr('kein Bestandsbild');
    case 'unbestaetigt': return tr('Startbefehle nicht bestätigt');
    case 'analysiert': return tr('analysiert … {dauer}', { dauer: dauer(st.seit, f.jetzt) });
    case 'wertet_aus': return tr('wertet aus …');
    case 'hoert_zu': return tr('hört weiter zu · zuletzt ausgewertet vor {s} s', { s: Math.max(0, Math.floor(f.jetzt - (st.seit || f.jetzt))) });
    case 'zieht_nicht_nach': return tr('zieht nicht nach: {grund}', { grund: st.grund || '' });
    case 'baut': return `${tr('baut seit {dauer}', { dauer: dauer(st.seit, f.jetzt) })} · ${fortschritt(st.schritte, st.schritt)}`;
    case 'klaerung': return st.klaerung === 'abgelehnt' ? tr('abgelehnt – du entscheidest') : tr('Rückfrage des Agenten');
    default: return tr('bereit');
  }
}

function stichpunkt(w) {
  const marke = w.markierung === 'neu' ? `<span class="tag neu">${esc(tr('neu'))}</span>`
    : w.markierung === 'geaendert' ? `<span class="tag geaendert">${esc(tr('geändert'))}</span>` : '';
  // Satz und Rueckfrage sind von der KI - oder der Wortlaut der Zeile, von Hand uebernommen.
  const herkunft = w.herkunft === 'hand' ? `<span class="tag hand">${esc(tr('von Hand'))}</span>`
    : `<span class="tag ki">${icon('sparkles')}${esc(tr('KI'))}</span>`;
  const frage = w.rueckfrage ? `<span class="frage">${esc(tr('Ungeklärt: {frage}', { frage: w.rueckfrage }))}</span>` : '';
  return `<li data-wunsch="${esc(w.kennung)}"><span class="satz">${esc(w.satz)}${herkunft}${marke}</span>`
    + `<button class="icon-btn" type="button" data-streichen="${esc(w.kennung)}" title="${esc(tr('Wunsch streichen'))}" `
    + `aria-label="${esc(tr('Wunsch streichen: {satz}', { satz: w.satz }))}">${icon('x')}</button>${frage}</li>`;
}

function zeichneZeile() {
  const zeile = $('souffleurForge');
  if (!zeile) return;
  const f = stand;
  const an = forgeAn() && !cloudCompliant();
  zeile.hidden = !an;
  document.body.classList.toggle('forge-modus', an);
  if (!an) { gezeigt = null; listeBild = ''; entschaerfe(); return; }
  const st = f.status || {};
  const vorschau = f.zustand === 'vorschau' && !!f.paket;
  const baut = f.zustand === 'baut';
  const bereit = f.zustand === 'bereit';
  const klaerung = f.zustand === 'klaerung';
  $('sfForgeProjekt').textContent = f.projekt;
  $('sfForgeProjekt').title = f.ordner || '';
  const text = statusText(f);
  $('sfForgeStatus').textContent = text;
  $('sfForgeStatus').title = text;   // bricht auf hoechstens zwei Zeilen um; der ganze Text steht im Tooltip
  // Laufender Balken ohne Prozent, solange Einlesen, Analyse oder Bau laeuft (REQ-21, Kriterium 19).
  $('sfForgeBalken').hidden = !(['einlesen', 'analysiert', 'baut'].includes(st.art) || f.hinweis === 'einlesen');

  $('sfForgeZurueck').hidden = !vorschau;
  $('sfForgeStop').hidden = !baut;
  if (!baut) entschaerfe();
  const knopf = $('sfForgeBuild');
  knopf.hidden = !(bereit || vorschau);
  // Derselbe Knopf: in bereit „Build“ (startet die Analyse), in der Vorschau „Run“ (bauen) - nie von selbst.
  knopf.textContent = vorschau ? tr('Run') : tr('Build');
  knopf.className = vorschau ? 'sm' : 'secondary sm';
  // Einlesen, fehlendes Bestandsbild und unbestaetigte Startbefehle sperren „Build“ nicht.
  knopf.disabled = arbeitet || (vorschau && f.paket.wuensche.length === 0);
  knopf.title = vorschau ? tr('Das gezeigte Paket an Forge übergeben')
    : tr('Aus dem seit dem letzten Build Gesagten die Wünsche lesen – es wird noch nichts gebaut');

  // Zweite, kleinere Zeile: Einlesen, fehlendes Bestandsbild oder unbestaetigte Startbefehle, mit dem
  // Knopf dazu. Ist der Hinweis selbst der Haupttext (bereit, nichts zu berichten), steht er hier erklaert.
  const hinweis = bereit && HINWEIS[st.art] ? st.art : f.hinweis;
  $('sfForgeHinweis').hidden = !hinweis;
  $('sfForgeHinweisText').textContent = !hinweis ? ''
    : einlesenScharf && hinweis === 'kein_bestandsbild' ? EINLESEN_FRAGE
      : hinweis === 'einlesen' ? tr('liest Projekt ein … {dauer}', { dauer: dauer(f.hinweis_seit, f.jetzt) }) + ` · ${fortschritt(f.hinweis_schritte, f.hinweis_schritt)}`
        : HINWEIS[hinweis];
  // Derselbe Knopf fuehrt ins Forge-Fenster, wenn der Agent einen Startbefehl vorgeschlagen hat (REQ-21, Kriterium 12).
  // Bietet die Zeile den Befehl selbst zum Starten an (Kriterium 12b), ersetzt dieser Block den Hinweis.
  const vorschlag = bereit && !!(st.ergebnis && st.ergebnis.startbefehl) && !f.start;
  if (vorschlag && !hinweis) {
    $('sfForgeHinweis').hidden = false;
    $('sfForgeHinweisText').textContent = tr('Startbefehl vorgeschlagen');
  }
  $('sfForgeFenster').hidden = !(hinweis === 'unbestaetigt' || vorschlag);
  $('sfForgeEinlesen').hidden = hinweis !== 'kein_bestandsbild';
  $('sfForgeEinlesen').disabled = arbeitet;
  if (hinweis !== 'kein_bestandsbild') entschaerfeEinlesen();

  // In bereit: warum die letzte Analyse scheiterte. In der Vorschau: warum „Run“ abgelehnt wurde.
  $('sfForgeErr').textContent = vorschau ? (f.grund || '') : (bereit && st.grund) || '';
  zeichneKlaerung(f, klaerung);

  const liste = $('sfForgeListe');
  liste.hidden = !vorschau;
  const gekuerzt = !!st.gekuerzt;
  $('sfForgeWarten').hidden = !(gekuerzt || (vorschau && f.paket.warten > 0));
  $('sfForgeWarten').textContent = [
    vorschau && f.paket.warten > 0 ? tr('+{n} warten auf den nächsten Build', { n: f.paket.warten }) : '',
    gekuerzt ? tr('Analysiert wurden nur die letzten 60 Minuten.') : '',
  ].filter(Boolean).join(' · ');
  if (vorschau) {
    gezeigt = f.paket.fassung;
    const bild = JSON.stringify(f.paket.wuensche);
    if (bild !== listeBild) {
      listeBild = bild;
      liste.innerHTML = f.paket.wuensche.map(stichpunkt).join('')
        || `<li class="leer">${esc(tr('Kein Wunsch erkannt – die Vorschau bleibt offen und hört weiter zu.'))}</li>`;
    }
  } else {
    gezeigt = null;
    listeBild = '';
    liste.innerHTML = '';
  }

  // In bereit gehen Ergebnis und Grund nie verloren - auch wenn daneben ein Hinweis ansteht.
  const e = bereit ? st.ergebnis : null;
  const box = $('sfForgeErgebnis');
  box.hidden = !e;
  if (e) {
    const dateien = e.dateien === 1 ? tr('1 Datei geändert') : tr('{n} Dateien geändert', { n: e.dateien });
    const antwort = e.antwort || e.grund || '';
    box.innerHTML = `<span class="tag forge" translate="no">Forge</span> <b>${esc(ENDE[e.zustand] || e.zustand || '')}</b> · ${esc(dateien)}`
      + (e.startbefehl && !f.start ? ` · <b>${esc(tr('Startbefehl vorgeschlagen'))}</b>` : '')
      + (antwort ? ` · <span class="antwort">${esc(antwort)}</span>` : '');
  }
  zeichneStart(f, bereit);
}

let gezeigterBefehl = '';   // die Befehlszeile, die im Block steht - nur sie startet „Starten“
// Gesehen heisst: lange genug gezeigt (REQ-21, Kriterium 12b-2). Wechselt die angebotene Befehlszeile - auch: erscheint
// sie zum ersten Mal -, ist „Starten“ zwei Sekunden gesperrt, und der Block zeigt solange „neuer Befehl“.
const START_SPERRE_MS = 2000;
let angeboten = { befehl: '', seit: 0 };   // die zuletzt angebotene Zeile und seit wann sie gezeigt wird

/** Rein, mit Zeitstempel: der neue Stand der Sperre und ob „Starten“ zur Zeit ``jetzt`` gesperrt ist. Bleibt die
 *  Zeile gleich, aendert ein Status-Abruf nichts; ohne Angebot ist nichts gesperrt. */
function startSperre(alt, befehl, jetzt) {
  if (!befehl) return { stand: { befehl: '', seit: 0 }, gesperrt: false };
  const stand = alt.befehl === befehl ? alt : { befehl, seit: jetzt };
  return { stand, gesperrt: jetzt - stand.seit < START_SPERRE_MS };
}
// Dieselbe Pruefung wie im Server (ui/forge.py: _ADRESSE_RE): nur eine lokale Adresse wird zum Link.
const LOKALE_ADRESSE = /^http:\/\/127\.0\.0\.1:\d{1,5}(\/\S*)?$/;

/** Starten aus der Karte (REQ-21, Kriterien 12b und 12c): die Befehlszeile im Wortlaut und „Starten“; laeuft der
 *  Befehl: „läuft seit m:ss“, „Stop“, die letzten fuenf Zeilen der Ausgabe und - bei einer Adresse - „Im Browser
 *  öffnen“. Die Ausgabe sieht nur der Moderator. Nichts startet ohne Klick. */
function zeichneStart(f, bereit) {
  const block = $('sfForgeStart');
  if (!block) return;
  const p = f.play;
  const laeuft = !!(p && p.laeuft);
  const angebot = bereit ? f.start : null;
  block.hidden = !(laeuft || (bereit && (angebot || p)));
  const sperre = startSperre(angeboten, angebot ? angebot.befehl : '', Date.now());
  angeboten = sperre.stand;
  $('sfForgeNeu').hidden = !(sperre.gesperrt && !laeuft);
  if (block.hidden) { gezeigterBefehl = ''; return; }
  // Laeuft ein Befehl, steht seine Zeile dort; sonst die angebotene (oder die des beendeten Befehls).
  gezeigterBefehl = laeuft ? p.befehl : angebot ? angebot.befehl : p.befehl;
  $('sfForgeBefehl').textContent = gezeigterBefehl;
  $('sfForgeStarten').hidden = laeuft || !angebot;
  $('sfForgeStarten').disabled = arbeitet || sperre.gesperrt;
  $('sfForgePlayStop').hidden = !laeuft;
  const stand = $('sfForgeLaeuft');
  // Nach dem Ende: der Exit-Code - solange die Zeile noch den Befehl zeigt, zu dem er gehoert.
  const beendet = !laeuft && !!p && p.befehl === gezeigterBefehl;
  stand.hidden = !(laeuft || beendet);
  stand.textContent = laeuft ? tr('läuft seit {dauer}', { dauer: dauer(p.seit, f.jetzt) })
    : beendet ? tr('Exit-Code {code}', { code: p.exit_code }) : '';
  const link = $('sfForgeOeffnen');
  const adresse = laeuft && LOKALE_ADRESSE.test(p.adresse || '') ? p.adresse : '';
  link.hidden = !adresse;
  if (adresse) link.href = adresse; else link.removeAttribute('href');
  const zeilen = (laeuft || beendet) ? (p.zeilen || []) : [];
  $('sfForgeAusgabe').hidden = zeilen.length === 0;
  $('sfForgeAusgabe').textContent = zeilen.join('\n');
}

/** Klaerung (REQ-21): Der Agent hat gefragt oder abgelehnt. Das Paket bleibt gehalten; nachgezogen wird nicht.
 *  Was du in das Feld tippst, ist deine Anweisung an den Agenten - aus dem Transkript gelangt nichts hinein. */
function zeichneKlaerung(f, klaerung) {
  const box = $('sfForgeKlaerung');
  if (!box) return;
  box.hidden = !klaerung;
  if (!klaerung) { $('sfForgeAntwort').value = ''; return; }
  const st = f.status || {};
  const fragt = st.klaerung === 'rueckfrage';
  $('sfForgeKlaerungTitel').textContent = fragt ? tr('Der Agent fragt, bevor er baut:') : tr('Hier lässt sich nichts bauen:');
  const fragen = $('sfForgeFragen');
  fragen.hidden = !fragt;
  const bild = JSON.stringify(st.fragen || []);
  if (fragen.dataset.bild !== bild) {
    fragen.dataset.bild = bild;
    fragen.innerHTML = (st.fragen || []).map((frage) => `<li>${esc(frage)}</li>`).join('');
  }
  $('sfForgeGrund').hidden = fragt;
  $('sfForgeGrund').textContent = fragt ? '' : (st.grund || '');
  $('sfForgeAntwort').hidden = !fragt;
  $('sfForgeKlaerungRun').hidden = !fragt;
  $('sfForgeTrotzdem').hidden = fragt;
  for (const id of ['sfForgeKlaerungRun', 'sfForgeTrotzdem', 'sfForgeVerwerfen']) $(id).disabled = arbeitet;
  // Warum „Run“ bzw. „Trotzdem bauen“ abgelehnt wurde (etwa: ungesicherte Aenderungen) - die Klaerung bleibt.
  $('sfForgeErr').textContent = f.grund || '';
}

// Derselbe Wortlaut wie im Forge-Fenster (forge.js).
const EINLESEN_FRAGE = tr('Projekt neu einlesen? Zusammenfassung, Startbefehle und Bestandsbild werden ersetzt; danach bestätigst du die Startbefehle neu.');
/** Liegt die Souffleur-Karte gerade im ausgekoppelten Fenster? Dort gibt es keinen Dialog der Seite. */
function istAusgekoppelt() { const z = $('souffleurForge'); return !!z && z.ownerDocument !== document; }

function entschaerfeEinlesen() {
  if (einlesenScharf) { clearTimeout(einlesenScharf); einlesenScharf = null; }
  const knopf = $('sfForgeEinlesen');
  if (!knopf) return;
  knopf.classList.remove('scharf');
  knopf.textContent = tr('Neu einlesen');
}

function entschaerfe() {
  if (stopScharf) { clearTimeout(stopScharf); stopScharf = null; }
  const knopf = $('sfForgeStop');
  if (!knopf) return;
  knopf.classList.remove('scharf');
  $('sfForgeStopLabel').textContent = tr('Stop');
}

function uebernimm(block) {
  if (block === undefined) return;
  stand = block || null;
  zeichneSchalter();
  zeichneZeile();
  zeichneZeilenknoepfe();
}

/** Eine Aktion der Zeile: Die Antwort traegt den neuen Stand; ein Grund erscheint in der Zeile. */
async function tu(pfad, body) {
  if (arbeitet) return;
  arbeitet = true;
  $('sfForgeErr').textContent = '';
  try {
    uebernimm((await post(pfad, body || {})).forge_modus);
  } catch (err) {
    // Etwa: Das Paket hat sich geaendert - die Antwort traegt dann die neue Fassung, die jetzt gezeigt wird.
    if (err.data && err.data.forge_modus) uebernimm(err.data.forge_modus);
    $('sfForgeErr').textContent = err.message;
  } finally {
    arbeitet = false;
    zeichneZeile();
  }
}

if ($('souffleurForge')) {
  $('souffleurForgeOn').addEventListener('change', schalte);
  $('sfForgeBuild').onclick = () => {
    if (stand && stand.zustand === 'vorschau') tu('/api/forge/build/run', { fassung: gezeigt });
    else tu('/api/forge/build/analyse');
  };
  // Kriterium 35: das Forge-Fenster oeffnen oder nach vorn holen - dasselbe benannte Fenster wie der
  // Knopf „Forge“ der Hauptoberflaeche (main.js); dort werden die Startbefehle gezeigt. Geht auch aus
  // dem ausgekoppelten Fenster. Bestaetigt wird nur im Forge-Fenster.
  $('sfForgeFenster').onclick = () => {
    const fenster = window.open('/forge#startbefehle', 'audioscribe-forge', 'popup,width=1320,height=900');
    if (fenster) fenster.focus();
  };
  // Kriterium 36: „Neu einlesen“ ruft die vorhandene Route; von selbst wird nicht eingelesen. Das
  // Einlesen kostet - der Knopf fragt deshalb nach, mit demselben Wortlaut wie im Forge-Fenster. Im
  // ausgekoppelten Fenster gibt es keinen Dialog: dort zweistufig wie „Stop“ (die Frage steht in der Zeile).
  $('sfForgeEinlesen').onclick = async () => {
    $('sfForgeErr').textContent = '';
    if (istAusgekoppelt()) {
      if (!einlesenScharf) {
        $('sfForgeEinlesen').textContent = tr('Wirklich neu einlesen?');
        $('sfForgeEinlesen').classList.add('scharf');
        einlesenScharf = setTimeout(() => { entschaerfeEinlesen(); zeichneZeile(); }, 6000);
        zeichneZeile();
        return;
      }
      entschaerfeEinlesen();
    } else if (!(await askConfirm({ title: tr('Neu einlesen'), text: EINLESEN_FRAGE, ok: tr('Neu einlesen') }))) {
      return;
    }
    try { await post('/api/forge/einlesen', {}); } catch (err) { $('sfForgeErr').textContent = err.message; }
  };
  $('sfForgeZurueck').onclick = () => tu('/api/forge/build/zurueck');
  // Starten aus der Karte: genau die gezeigte Zeile; „Stop“ nimmt die vorhandene Route von „Play“.
  $('sfForgeStarten').onclick = () => {
    // Ein Klick in den zwei Sekunden nach einem Wechsel der Zeile sendet nichts (Kriterium 12b-2).
    if (startSperre(angeboten, gezeigterBefehl, Date.now()).gesperrt) return;
    tu('/api/forge/start', { befehl: gezeigterBefehl });
  };
  $('sfForgePlayStop').onclick = () => post('/api/forge/play/stop', {}).catch((err) => { $('sfForgeErr').textContent = err.message; });
  // Klaerung (REQ-21): „Run“ mit oder ohne Antwort, „Trotzdem bauen“, „Verwerfen“.
  $('sfForgeKlaerungRun').onclick = () => tu('/api/forge/klaerung/run', { antwort: $('sfForgeAntwort').value });
  $('sfForgeTrotzdem').onclick = () => tu('/api/forge/klaerung/trotzdem');
  $('sfForgeVerwerfen').onclick = () => tu('/api/forge/klaerung/verwerfen');
  $('sfForgeListe').addEventListener('click', (ev) => {
    const knopf = ev.target.closest('[data-streichen]');
    if (knopf) tu('/api/forge/build/streichen', { kennung: knopf.dataset.streichen });
  });
  // Wie der Stop-Knopf der Aufnahmeleiste: Der erste Klick fragt nur nach.
  $('sfForgeStop').onclick = () => {
    if (!stopScharf) {
      $('sfForgeStopLabel').textContent = tr('Wirklich stoppen?');
      $('sfForgeStop').classList.add('scharf');
      stopScharf = setTimeout(entschaerfe, 3000);
      return;
    }
    entschaerfe();
    post('/api/forge/stop', {}).catch((err) => { $('sfForgeErr').textContent = err.message; });
  };
}

// --- „an Forge“ an der Transkript-Zeile -------------------------------------------------------

/** Den Knopf an eine fertige Transkript-Zeile haengen (live.js: addLiveEvent). Sichtbar ist er nur
 *  im Forge-Modus (style.css: body.forge-modus); Vorschauzeilen bekommen keinen. */
export function forgeKnopf(zeile, segmentId) {
  if (cloudCompliant() || zeile.querySelector('.an-forge')) return;
  const knopf = document.createElement('button');
  knopf.type = 'button';
  knopf.className = 'an-forge';
  knopf.dataset.anForge = segmentId;
  knopf.textContent = tr('an Forge');
  knopf.title = tr('Diese Zeile als Wunsch für Forge festhalten');
  zeile.append(knopf);
  if (stand && stand.an && (stand.zeilen || []).includes(Number(segmentId))) erledigt(knopf);
}

function erledigt(knopf) {
  knopf.disabled = true;
  knopf.textContent = tr('bei Forge');
  knopf.title = tr('Zu dieser Zeile gibt es schon einen Wunsch.');
}

function zeichneZeilenknoepfe() {
  if (!forgeAn()) return;
  const zeilen = new Set(stand.zeilen || []);
  for (const knopf of document.querySelectorAll('#liveText .an-forge:not(:disabled)')) {
    if (zeilen.has(Number(knopf.dataset.anForge))) erledigt(knopf);
  }
}

document.addEventListener('click', async (ev) => {
  const knopf = ev.target.closest && ev.target.closest('.an-forge');
  if (!knopf || knopf.disabled) return;
  knopf.disabled = true;
  try {
    const antwort = await post('/api/forge/wunsch', { segment_id: Number(knopf.dataset.anForge) });
    erledigt(knopf);
    uebernimm(antwort.forge_modus);
    toast(antwort.neu ? tr('Als Wunsch für Forge festgehalten.') : antwort.meldung);
  } catch (err) {
    knopf.disabled = false;
    toast(err.message, 'fehler');
  }
});

/** Aus dem Live-Poll (live.js: pollLive). */
export function renderForgeModus(s) {
  uebernimm(s.forge_modus || null);
}
