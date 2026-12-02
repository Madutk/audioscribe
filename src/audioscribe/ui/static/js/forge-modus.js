// Forge-Modus (REQ-18, zweite Fassung; aufgeraeumt mit REQ-22): Schalter in der Souffleur-Karte (neben „Mitdenken“),
// die feste Zeile in der Souffleur-Karte und der Knopf „an Forge“ an der Transkript-Zeile.
// Der Stand kommt mit dem Live-Poll (s.forge_modus); die Aktionen gehen an /api/forge/… Die Zeile
// liegt in der Souffleur-Karte und wandert mit ihr ins ausgekoppelte Fenster - $() findet sie dort.
// Die Zeile zeichnet nur: Welcher Statustext gilt, welcher Knopf hervorgehoben ist, welche daneben stehen und
// welcher Inhaltsblock zu sehen ist, entscheidet der Server (forge_modus.zeile, .knoepfe, .inhalt, .menue).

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
let bloeckeBild = '';      // zuletzt gezeichnete Diktat-Bloecke
const aufgeklappt = new Set();   // Kennungen der Diktat-Bloecke, die ganz gezeigt werden
let ablehnung = '';        // Grund einer Ablehnung, die der Stand des Servers nicht traegt - bis zur naechsten Aktion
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
async function schalteEin(body, quelle) {
  try {
    return await post('/api/forge/modus', body);
  } catch (err) {
    if (!(err.data && err.data.frage === 'poc_einrichten') || body.einrichten) throw err;
    const frage = pocFrage(err.data.poc);
    if (istAusgekoppelt()) {
      // Der Dialog der Oberflaeche gehoert zum Hauptfenster: ausgekoppelt zweistufig, wie beim Projektwechsel.
      wechsel = { ordner: body.projekt, bis: Date.now() + 15000, einrichten: true };
      melde(frage + ' ' + nochmal(quelle));
      return null;
    }
    if (!(await askConfirm({ title: tr('POC einrichten'), text: frage, ok: tr('POC einrichten') }))) return null;
    return post('/api/forge/modus', { ...body, einrichten: true });
  }
}

/** Wie der zweite Schritt einer Rueckfrage im ausgekoppelten Fenster bestaetigt wird - am Schalter oder im Menue „…“. */
const nochmal = (quelle) => (quelle === 'menue'
  ? tr('Zum Bestätigen noch einmal „Projekt wechseln“ wählen.')
  : tr('Zum Bestätigen den Schalter „Forge“ noch einmal einschalten.'));

/** Den Ordner des Code-Projekts waehlen und den Modus dafuer einschalten - der eine Weg fuer den Schalter und fuer
 *  „Projekt wechseln“ im Menue „…“ (REQ-18, Kriterium 2). Liefert die Antwort des Servers - oder null, wenn
 *  abgebrochen wurde bzw. (ausgekoppelt) der zweite Schritt aussteht. */
async function waehleProjekt(quelle) {
  // Start: das zuletzt gewaehlte Projekt, sonst der Benutzerordner.
  const start = (stand && stand.ordner) || (S.kontext && S.kontext.neu && S.kontext.neu.speicherort) || '';
  // Den Dialog des Betriebssystems oeffnet der Server - er geht auch aus dem ausgekoppelten Fenster auf.
  // Der eingebaute Ausweichdialog gehoert zum Hauptfenster: Ausgekoppelt sagt die Karte, wo er offen ist.
  if (istAusgekoppelt() && !(S.kontext && S.kontext.dialog_nativ)) {
    melde(tr('Ordner im Hauptfenster wählen – der Ordnerdialog ist dort offen.'));
  }
  const ordner = await pickFolder({ title: tr('Code-Projekt für Forge wählen'), start });
  melde('');
  if (!ordner) return null;   // abgebrochen
  try {
    return await schalteEin({ an: true, projekt: ordner }, quelle);
  } catch (err) {
    if (!(err.data && err.data.frage === 'loesen')) throw err;
    // Ein anderes Projekt ist angeheftet: erst nach Ja wird geloest und neu angeheftet (Kriterium 2).
    const frage = tr('„{alt}“ lösen und „{neu}“ anheften? Das Gespräch in Forge geht dabei verloren; die Projekte bleiben, wie sie sind.',
      { alt: basisname(err.data.angeheftet), neu: basisname(ordner) });
    if (istAusgekoppelt()) {
      // Der Dialog der Oberflaeche gehoert zum Hauptfenster: ausgekoppelt zweistufig, wie „Stop“.
      wechsel = { ordner, bis: Date.now() + 15000 };
      melde(frage + ' ' + nochmal(quelle));
      return null;
    }
    if (!(await askConfirm({ title: tr('Projekt wechseln'), text: frage, ok: tr('Lösen und anheften') }))) return null;
    return schalteEin({ an: true, projekt: ordner, loesen: true }, quelle);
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
      const zweite = await schalteEin({ an: true, projekt: ordner, loesen: true, einrichten: !!einrichten }, 'schalter');
      if (zweite) uebernimm(zweite.forge_modus);
      return;
    }
    wechsel = null;
    const antwort = await waehleProjekt('schalter');
    if (!antwort) return;   // abgebrochen (oder ausgekoppelt: wartet auf den zweiten Schritt) - der Schalter bleibt aus
    uebernimm(antwort.forge_modus);
  } catch (err) {
    melde(err.message);   // der Grund steht in der Fehlerzeile der Karte; der Schalter bleibt aus
  } finally {
    schaltet = false;
    zeichneSchalter();
  }
}

// --- Zeile in der Souffleur-Karte -----------------------------------------------------------
// Immer in dieser Reihenfolge (REQ-22, Kriterium 13): Kopf mit „…“ – eine Statuszeile – Balken – hoechstens ein
// Inhaltsblock – eine Knopfreihe mit genau einem hervorgehobenen Knopf. Der Server liefert dazu fertig:
// zeile {text, art, verweis, balken}, knoepfe {haupt, neben, gesperrt}, inhalt, menue.

/** Die Knoepfe der Knopfreihe nach ihrem Namen im Stand des Servers (data-knopf). */
const knoepfe = () => [...$('sfForgeKnoepfe').querySelectorAll('[data-knopf]')];
// Aussehen: der hervorgehobene Knopf gefuellt - wer etwas anhaelt, in der Farbe von „Stop“; daneben nachgeordnet.
const ROT = ['diktat_beenden', 'stop'];
const STILL = ['zurueck', 'verwerfen'];
const VERWEIS = { neu_einlesen: tr('Neu einlesen'), startbefehle: tr('ansehen') };

/** mm:ss einer Zeit der Sitzungsuhr - wie in der Build-Nachricht. */
function uhrzeit(t) {
  const s = Math.max(0, Math.floor(t || 0));
  return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
}
/** Dauer einer Spanne als m:ss. */
function spanne(von, bis) {
  const s = Math.max(0, Math.round((bis || 0) - (von || 0)));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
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

// Die Karte zeigt die ersten vier Zeilen eines Diktat-Blocks; ein Klick klappt alle auf (REQ-22, Kriterium 8).
const BLOCK_ZEILEN = 4;

/** Ein Diktat-Block (REQ-22): dein Wortlaut, ungekuerzt und ohne KI. Kennzeichen „diktiert“, Dauer, Zahl der
 *  Zeilen, ein Kreuz fuer den ganzen Block - und aufgeklappt eines je Zeile. */
function diktatBlock(b) {
  const auf = aufgeklappt.has(b.kennung);
  const zeilen = auf ? b.zeilen : b.zeilen.slice(0, BLOCK_ZEILEN);
  const rest = b.zeilen.length - zeilen.length;
  const zahl = b.zeilen.length === 1 ? tr('1 Zeile') : tr('{n} Zeilen', { n: b.zeilen.length });
  const klappen = auf ? tr('Diktat zuklappen') : tr('Diktat aufklappen – dann hat jede Zeile ihr eigenes Kreuz');
  const kopf = `<div class="sf-forge-block-kopf"><span class="tag diktiert">${esc(tr('diktiert'))}</span>`
    + `<span class="meta">${esc(spanne(b.von, b.bis))} · ${esc(zahl)}</span>`
    + `<span class="spacer"></span>`
    + `<button class="icon-btn klappe" type="button" data-block-auf="${esc(b.kennung)}" aria-expanded="${auf}" title="${esc(klappen)}" aria-label="${esc(klappen)}">${icon('chevron-right')}</button>`
    + `<button class="icon-btn" type="button" data-block-streichen="${esc(b.kennung)}" title="${esc(tr('Diktat streichen'))}" `
    + `aria-label="${esc(tr('Diktat streichen'))}">${icon('x')}</button></div>`;
  const liste = zeilen.map((z) => `<li><time>${esc(uhrzeit(z.t))}</time><span class="wortlaut">${esc(z.text)}</span>`
    + (auf ? `<button class="icon-btn" type="button" data-block="${esc(b.kennung)}" data-zeile-streichen="${z.segment_id}" `
      + `title="${esc(tr('Zeile streichen'))}" aria-label="${esc(tr('Zeile streichen: {text}', { text: z.text }))}">${icon('x')}</button>` : '')
    + '</li>').join('');
  const mehr = rest > 0
    ? `<button class="link sf-forge-block-mehr" type="button" data-block-auf="${esc(b.kennung)}">${esc(tr('+{n} weitere', { n: rest }))}</button>` : '';
  // Solange eine spaet eintreffende Zeile noch nachruecken kann, steht es am Block (Kriterium 5).
  const mitschrift = b.mitschrift ? `<p class="mitschrift">${esc(tr('wird noch mitgeschrieben …'))}</p>` : '';
  return `<section class="sf-forge-block${auf ? ' auf' : ''}" data-block="${esc(b.kennung)}">${kopf}<ol>${liste}</ol>${mehr}${mitschrift}</section>`;
}

function zeichneZeile() {
  const zeile = $('souffleurForge');
  if (!zeile) return;
  const f = stand;
  const an = forgeAn() && !cloudCompliant();
  zeile.hidden = !an;
  document.body.classList.toggle('forge-modus', an);
  if (!an) { gezeigt = null; listeBild = ''; bloeckeBild = ''; ablehnung = ''; entschaerfe(); menueAuf(false); return; }
  const z = f.zeile || {};
  const k = f.knoepfe || { haupt: null, neben: [], gesperrt: {} };
  $('sfForgeProjekt').textContent = f.projekt;
  $('sfForgeProjekt').title = f.ordner || '';

  // Die eine Statuszeile. Eine Rueckfrage (ausgekoppelt, zweistufig) oder ein Grund, den nur diese Seite kennt,
  // steht solange an ihrer Stelle - bis zur naechsten Aktion.
  // Ausgekoppelt, erster Schritt von „Neu einlesen“: die kurze Frage, der Verweis daneben bestaetigt (der ganze
  // Wortlaut des Forge-Fensters steht im Tooltip).
  const frage = einlesenScharf ? tr('Wirklich neu einlesen? Startbefehle und Bestandsbild werden ersetzt.') : '';
  const text = frage || ablehnung || z.text || '';
  $('sfForgeStatusText').textContent = text;
  $('sfForgeStatus').title = frage ? EINLESEN_FRAGE : text;   // hoechstens zwei Zeilen; der ganze Text steht im Tooltip
  $('sfForgeStatus').dataset.art = frage || ablehnung ? 'grund' : (z.art || '');
  // Der Verweis ist Teil der Zeile, kein Knopf der Knopfreihe (Kriterium 16).
  const verweis = frage ? 'neu_einlesen' : ablehnung ? null : z.verweis;
  $('sfForgeVerweis').hidden = !verweis;
  $('sfForgeVerweis').textContent = frage ? tr('Ja, neu einlesen') : verweis ? VERWEIS[verweis] : '';
  $('sfForgeVerweis').dataset.verweis = verweis || '';
  // Laufender Balken ohne Prozent, solange Einlesen, Analyse oder Bau laeuft (REQ-21, Kriterium 19).
  $('sfForgeBalken').hidden = !z.balken;

  zeichneVorschau(f, f.inhalt === 'vorschau' && !!f.paket);
  zeichneKlaerung(f, f.inhalt === 'klaerung');
  const sperre = zeichneStart(f, f.inhalt === 'start');

  // Die eine Knopfreihe: der hervorgehobene Knopf vorn, die nachgeordneten in der Reihenfolge des Servers.
  if (k.haupt !== 'stop') entschaerfe();
  for (const knopf of knoepfe()) {
    const name = knopf.dataset.knopf;
    const haupt = name === k.haupt;
    const stelle = k.neben.indexOf(name);
    knopf.hidden = !(haupt || stelle >= 0);
    if (knopf.hidden) continue;
    knopf.style.order = haupt ? 0 : stelle + 1;
    knopf.classList.toggle('haupt', haupt);
    if (knopf.tagName === 'BUTTON') {
      knopf.className = (ROT.includes(name) || (haupt && name === 'play_stop') ? 'start danger sm'
        : haupt ? 'sm' : STILL.includes(name) ? 'ghost sm' : 'secondary sm') + (haupt ? ' haupt' : '')
        + (knopf.classList.contains('scharf') ? ' scharf' : '');
      const grund = (k.gesperrt || {})[name];
      knopf.disabled = arbeitet || !!grund || (name === 'starten' && sperre);
      // Ein gesperrter Knopf nennt seinen Grund; sonst gilt der Erklaertext aus dem HTML.
      if (knopf.dataset.titel === undefined) knopf.dataset.titel = knopf.title || '';
      knopf.title = grund || knopf.dataset.titel;
    }
  }
  $('sfForgeKnoepfe').hidden = !k.haupt && k.neben.length === 0;
  // Vier Knoepfe (ein Startbefehl laeuft) ruecken enger zusammen - die Reihe passt auch bei 360 Pixeln (Kriterium 19).
  $('sfForgeKnoepfe').dataset.anzahl = String((k.haupt ? 1 : 0) + k.neben.length);
  zeichneMenue(f);
}

/** Inhaltsblock „Vorschau“: die Diktat-Bloecke ueber den Stichpunkten, darunter „+n warten“. */
function zeichneVorschau(f, vorschau) {
  $('sfForgeVorschau').hidden = !vorschau;
  if (!vorschau) {
    gezeigt = null; listeBild = ''; bloeckeBild = '';
    $('sfForgeListe').innerHTML = ''; $('sfForgeBloecke').innerHTML = '';
    return;
  }
  const paket = f.paket;
  gezeigt = paket.fassung;
  const bloecke = paket.bloecke || [];
  for (const kennung of [...aufgeklappt]) if (!bloecke.some((b) => b.kennung === kennung)) aufgeklappt.delete(kennung);
  const bildB = JSON.stringify([bloecke, [...aufgeklappt]]);
  if (bildB !== bloeckeBild) {
    bloeckeBild = bildB;
    $('sfForgeBloecke').innerHTML = bloecke.map(diktatBlock).join('');
  }
  const bild = JSON.stringify([paket.wuensche, bloecke.length]);
  if (bild !== listeBild) {
    listeBild = bild;
    $('sfForgeListe').innerHTML = paket.wuensche.map(stichpunkt).join('')
      || (bloecke.length ? '' : `<li class="leer">${esc(tr('Kein Wunsch erkannt – die Vorschau bleibt offen und hört weiter zu.'))}</li>`);
  }
  const gekuerzt = !!(f.status && f.status.gekuerzt);
  $('sfForgeWarten').hidden = !(gekuerzt || paket.warten > 0);
  $('sfForgeWarten').textContent = [
    paket.warten > 0 ? tr('+{n} warten auf den nächsten Build', { n: paket.warten }) : '',
    gekuerzt ? tr('Analysiert wurden nur die letzten 60 Minuten.') : '',
  ].filter(Boolean).join(' · ');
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

/** Inhaltsblock „Start“ (REQ-21, Kriterien 12b und 12c): die Befehlszeile im Wortlaut; laeuft der Befehl oder ist er
 *  zu Ende, die letzten fuenf Zeilen der Ausgabe. Laufzeit, Adresse und Exit-Code stehen in der Statuszeile, die
 *  Knoepfe in der Knopfreihe. Die Ausgabe sieht nur der Moderator. Nichts startet ohne Klick.
 *  Liefert, ob „Starten“ gerade gesperrt ist (die Zeile hat eben gewechselt). */
function zeichneStart(f, zeigen) {
  const block = $('sfForgeStart');
  const p = f.play;
  const laeuft = !!(p && p.laeuft);
  const angebot = zeigen && !laeuft ? f.start : null;
  block.hidden = !zeigen;
  const sperre = startSperre(angeboten, angebot ? angebot.befehl : '', Date.now());
  angeboten = sperre.stand;
  $('sfForgeNeu').hidden = !(zeigen && sperre.gesperrt);
  const link = $('sfForgeOeffnen');
  const adresse = zeigen && laeuft && LOKALE_ADRESSE.test(p.adresse || '') ? p.adresse : '';
  if (adresse) link.href = adresse; else link.removeAttribute('href');
  if (!zeigen) { gezeigterBefehl = ''; return false; }
  // Laeuft ein Befehl, steht seine Zeile dort; sonst die angebotene (oder die des beendeten Befehls).
  gezeigterBefehl = laeuft ? p.befehl : angebot ? angebot.befehl : p ? p.befehl : '';
  $('sfForgeBefehl').textContent = gezeigterBefehl;
  // Nach dem Ende: die Ausgabe - solange die Zeile noch den Befehl zeigt, zu dem sie gehoert.
  const beendet = !laeuft && !!p && p.befehl === gezeigterBefehl;
  const zeilen = (laeuft || beendet) ? (p.zeilen || []) : [];
  const ausgabe = $('sfForgeAusgabe');
  ausgabe.hidden = zeilen.length === 0;
  ausgabe.textContent = zeilen.join('\n');
  // Die Ausgabe zeigt ihr Ende (REQ-21, Kriterium 12g): nach jedem Zeichnen am unteren Rand - die letzte Zeile, bei
  // einem Abbruch die Fehlermeldung, ist ohne Scrollen zu lesen. Erst nach dem Einblenden: versteckt gibt es keine Hoehe.
  ausgabe.scrollTop = ausgabe.scrollHeight;
  return sperre.gesperrt;
}

/** Inhaltsblock „Klaerung“ (REQ-21): Der Agent hat gefragt oder abgelehnt. Das Paket bleibt gehalten; nachgezogen
 *  wird nicht. Was du in das Feld tippst, ist deine Anweisung an den Agenten - aus dem Transkript gelangt nichts hinein. */
function zeichneKlaerung(f, klaerung) {
  const box = $('sfForgeKlaerung');
  box.hidden = !klaerung;
  if (!klaerung) { $('sfForgeAntwort').value = ''; return; }
  const st = f.status || {};
  const fragt = st.klaerung === 'rueckfrage';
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
}

// --- Menue „…“ (REQ-22, Kriterium 17) ---------------------------------------------------------
// Genau vier Eintraege, auch im ausgekoppelten Fenster. Was gerade nicht geht, sperrt der Server und nennt den Grund.

function zeichneMenue(f) {
  for (const eintrag of f.menue || []) {
    const knopf = $('sfForgeMenu').querySelector(`[data-menue="${eintrag.id}"]`);
    if (!knopf) continue;
    knopf.disabled = !!eintrag.gesperrt;
    knopf.querySelector('small').textContent = eintrag.gesperrt || '';
    knopf.title = eintrag.gesperrt || '';
  }
}

function menueAuf(auf) {
  const m = $('sfForgeMenu');
  if (!m || m.hidden === !auf) return;
  m.hidden = !auf;
  $('sfForgeMehr').setAttribute('aria-expanded', String(auf));
  if (auf) { const erst = m.querySelector('button:not(:disabled)'); if (erst) erst.focus(); }
}

/** Das Forge-Fenster oeffnen oder nach vorn holen - dasselbe benannte Fenster wie der Knopf „Forge“ der
 *  Hauptoberflaeche (main.js). Geht auch aus dem ausgekoppelten Fenster. Bestaetigt wird nur im Forge-Fenster. */
function oeffneFenster(anker) {
  const fenster = window.open('/forge' + (anker || ''), 'audioscribe-forge', 'popup,width=1320,height=900');
  if (fenster) fenster.focus();
}

// Derselbe Wortlaut wie im Forge-Fenster (forge.js).
const EINLESEN_FRAGE = tr('Projekt neu einlesen? Zusammenfassung, Startbefehle und Bestandsbild werden ersetzt; danach bestätigst du die Startbefehle neu.');
/** Liegt die Souffleur-Karte gerade im ausgekoppelten Fenster? Dort gibt es keinen Dialog der Seite. */
function istAusgekoppelt() { const z = $('souffleurForge'); return !!z && z.ownerDocument !== document; }

function entschaerfeEinlesen() {
  if (einlesenScharf) { clearTimeout(einlesenScharf); einlesenScharf = null; }
}

/** „Neu einlesen“ (REQ-18, Kriterium 36) ruft die vorhandene Route; von selbst wird nicht eingelesen. Das Einlesen
 *  kostet - deshalb die Rueckfrage, mit demselben Wortlaut wie im Forge-Fenster. Im ausgekoppelten Fenster gibt es
 *  keinen Dialog: dort zweistufig (die Frage steht in der Statuszeile, der zweite Klick bestaetigt). */
async function neuEinlesen() {
  ablehnung = '';
  if (istAusgekoppelt()) {
    if (!einlesenScharf) {
      einlesenScharf = setTimeout(() => { entschaerfeEinlesen(); zeichneZeile(); }, 6000);
      zeichneZeile();
      return;
    }
    entschaerfeEinlesen();
  } else if (!(await askConfirm({ title: tr('Neu einlesen'), text: EINLESEN_FRAGE, ok: tr('Neu einlesen') }))) {
    return;
  }
  try { await post('/api/forge/einlesen', {}); } catch (err) { ablehnung = err.message; }
  zeichneZeile();
}

/** „Projekt wechseln“: derselbe Weg wie am Schalter (REQ-18, Kriterium 2) - Ordner waehlen, dann die Rueckfrage
 *  „lösen und anheften?“. Ausgekoppelt zweistufig: Der zweite Klick auf den Eintrag bestaetigt. */
async function projektWechseln() {
  ablehnung = '';
  melde('');
  try {
    if (wechsel && Date.now() < wechsel.bis) {
      const { ordner, einrichten } = wechsel;
      wechsel = null;
      const zweite = await schalteEin({ an: true, projekt: ordner, loesen: true, einrichten: !!einrichten }, 'menue');
      if (zweite) uebernimm(zweite.forge_modus);
      return;
    }
    wechsel = null;
    const antwort = await waehleProjekt('menue');
    if (antwort) uebernimm(antwort.forge_modus);
  } catch (err) {
    melde(err.message);   // wie am Schalter: der Grund steht in der Fehlerzeile der Karte
  } finally {
    zeichneSchalter();
    zeichneZeile();
  }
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

/** Eine Aktion der Zeile: Die Antwort traegt den neuen Stand. Lehnt der Server ab, steht sein Grund in der
 *  Statuszeile - er kommt mit dem Stand (forge_modus.zeile) und bleibt bis zur naechsten Aktion. */
async function tu(pfad, body) {
  if (arbeitet) return;
  arbeitet = true;
  ablehnung = '';
  try {
    uebernimm((await post(pfad, body || {})).forge_modus);
  } catch (err) {
    // Etwa: Das Paket hat sich geaendert - die Antwort traegt dann die neue Fassung, die jetzt gezeigt wird.
    if (err.data && err.data.forge_modus) uebernimm(err.data.forge_modus);
    else ablehnung = err.message;
  } finally {
    arbeitet = false;
    zeichneZeile();
  }
}

/** Eine Route von Forge selbst („Stop“ des Agenten, „Stop“ des Startbefehls): Ihr Grund steht ebenso in der Statuszeile. */
function rufe(pfad) {
  ablehnung = '';
  post(pfad, {}).catch((err) => { ablehnung = err.message; zeichneZeile(); });
}

if ($('souffleurForge')) {
  $('souffleurForgeOn').addEventListener('change', schalte);
  // „Build“ startet die Analyse; „Run“ uebergibt genau die Fassung, die in der Zeile steht - nie von selbst.
  $('sfForgeBuild').onclick = () => tu('/api/forge/build/analyse');
  $('sfForgeRun').onclick = () => tu('/api/forge/build/run', { fassung: gezeigt });
  $('sfForgeZurueck').onclick = () => tu('/api/forge/build/zurueck');
  // Diktat (REQ-22): ein Druck startet, ein zweiter beendet - ohne KI, ohne Wartezeit.
  $('sfForgeDiktieren').onclick = () => tu('/api/forge/diktat/start');
  $('sfForgeDiktatEnde').onclick = () => tu('/api/forge/diktat/ende');
  // Der Verweis der Statuszeile: „Neu einlesen“ (Kriterium 36) oder „ansehen“ - das Forge-Fenster bei den
  // Startbefehlen (Kriterium 35).
  $('sfForgeVerweis').onclick = () => {
    if ($('sfForgeVerweis').dataset.verweis === 'startbefehle') oeffneFenster('#startbefehle');
    else neuEinlesen();
  };
  // Starten aus der Karte: genau die gezeigte Zeile; „Stop“ nimmt die vorhandene Route von „Play“.
  $('sfForgeStarten').onclick = () => {
    // Ein Klick in den zwei Sekunden nach einem Wechsel der Zeile sendet nichts (Kriterium 12b-2).
    if (startSperre(angeboten, gezeigterBefehl, Date.now()).gesperrt) return;
    tu('/api/forge/start', { befehl: gezeigterBefehl });
  };
  $('sfForgePlayStop').onclick = () => rufe('/api/forge/play/stop');
  // Klaerung (REQ-21): „Run“ mit oder ohne Antwort, „Trotzdem bauen“, „Verwerfen“.
  $('sfForgeKlaerungRun').onclick = () => tu('/api/forge/klaerung/run', { antwort: $('sfForgeAntwort').value });
  $('sfForgeTrotzdem').onclick = () => tu('/api/forge/klaerung/trotzdem');
  $('sfForgeVerwerfen').onclick = () => tu('/api/forge/klaerung/verwerfen');
  $('sfForgeListe').addEventListener('click', (ev) => {
    const knopf = ev.target.closest('[data-streichen]');
    if (knopf) tu('/api/forge/build/streichen', { kennung: knopf.dataset.streichen });
  });
  // Diktat-Bloecke: auf- und zuklappen; das Kreuz am Block streicht ihn ganz, das an der Zeile nur sie.
  $('sfForgeBloecke').addEventListener('click', (ev) => {
    const auf = ev.target.closest('[data-block-auf]');
    if (auf) {
      const kennung = auf.dataset.blockAuf;
      if (aufgeklappt.has(kennung)) aufgeklappt.delete(kennung); else aufgeklappt.add(kennung);
      zeichneZeile();
      return;
    }
    const block = ev.target.closest('[data-block-streichen]');
    if (block) { tu('/api/forge/diktat/streichen', { kennung: block.dataset.blockStreichen }); return; }
    const zeile = ev.target.closest('[data-zeile-streichen]');
    if (zeile) tu('/api/forge/diktat/zeile/streichen', { kennung: zeile.dataset.block, segment_id: Number(zeile.dataset.zeileStreichen) });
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
    rufe('/api/forge/stop');
  };
  // Menue „…“: oeffnen, waehlen, schliessen. Esc und ein Klick daneben schliessen nur das Menue - nicht die Karte.
  // Die Lauscher haengen an der Karte selbst: Sie wandert mit ins ausgekoppelte Fenster.
  $('sfForgeMehr').onclick = (e) => { e.stopPropagation(); menueAuf($('sfForgeMenu').hidden); };
  $('sfForgeMenu').addEventListener('click', (e) => {
    const knopf = e.target.closest('[data-menue]');
    if (!knopf || knopf.disabled) return;
    const eintrag = knopf.dataset.menue;
    // Der zweite Klick der zweistufigen Rueckfrage braucht das Menue noch einmal - es schliesst trotzdem.
    menueAuf(false);
    if (eintrag === 'fenster') oeffneFenster('');
    else if (eintrag === 'regeln') oeffneFenster('#poc-regeln');
    else if (eintrag === 'einlesen') neuEinlesen();
    else if (eintrag === 'wechseln') projektWechseln();
  });
  for (const el of [$('sfForgeMenu'), $('sfForgeMehr')]) {
    el.addEventListener('keydown', (e) => {
      if (e.key !== 'Escape' || $('sfForgeMenu').hidden) return;
      e.stopPropagation();  // sonst blendet Esc den ganzen Souffleur aus (live.js)
      menueAuf(false);
      $('sfForgeMehr').focus();
    });
  }
  const daneben = (e) => {
    if (!e.target.closest || !e.target.closest('#sfForgeMenu, #sfForgeMehr')) menueAuf(false);
  };
  $('souffleur').addEventListener('click', daneben);   // gilt auch im ausgekoppelten Fenster
  document.addEventListener('click', daneben);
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
