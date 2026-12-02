// Forge (REQ-17): eigenes Fenster. Ein Code-Projekt anheften, im Gespraech von einem Agenten aendern
// lassen, Startbefehle selbst starten. Der Stand kommt per Abfrage vom Server (/api/forge/status) -
// nach dem Neuladen zeigt das Fenster denselben Stand samt Gespraech.

import './uebersetzen.js';  // zuerst: statischen Text der Seite in die gewaehlte Sprache
import { tr } from './i18n.js';
import { $, api, post, esc, icon, toast, poller } from './kern.js';
import { verbrauchText } from './verbrauch.js';

let stand = null;          // letzte Antwort von /api/forge/status
let modus = null;          // letzte Antwort von /api/forge/modus (Forge-Modus, REQ-18)
let paketBild = '';        // zuletzt gezeichnetes Paket der Vorschau
let entwurf = null;        // Zusammenfassung und Startbefehle, wie sie im Fenster stehen
let entwurfVon = '';       // Stand des Servers, aus dem der Entwurf stammt
let geaendert = false;     // der Entwurf weicht vom Server ab
let playLauf = null;       // Kennung des Startbefehls, dessen Ausgabe im Fenster steht
let playOffset = 0;
let wahlText = '';        // Befehlszeile, wie sie aus der Auswahl uebernommen wurde
let verlaufBild = '';      // zuletzt gezeichneter Verlauf (nur bei Aenderung neu zeichnen)
let bilderBild = '';
const abgewaehlt = new Set();  // Standbilder, die nicht mitgehen sollen
const dazu = new Set();        // uebrige Standbilder, die getauscht mitgehen
const gemeldet = new Set();    // Meldungen je Nachricht, die schon als Hinweis erschienen sind
let letzteMeldung = null;      // Meldung von Forge selbst, die schon als Hinweis erschienen ist

const ZUSTAND = {
  einlesen: [tr('liest sich ein'), 'laeuft'],
  unbestaetigt: [tr('nicht bestätigt'), 'warn'],
  bestaetigt: [tr('bestätigt'), 'ok'],
  laeuft: [tr('läuft'), 'laeuft'],
  erledigt: [tr('erledigt'), 'ok'],
  ohne_aenderung: [tr('ohne Änderung'), ''],
  gescheitert: [tr('gescheitert'), 'fehler'],
  abgebrochen: [tr('abgebrochen'), 'abgebrochen'],
  zurueckgenommen: [tr('zurückgenommen'), 'warn'],
  rueckfrage: [tr('Rückfrage'), 'warn'],      // REQ-21: der Agent fragt, statt zu bauen
  abgelehnt: [tr('abgelehnt'), 'warn'],       // REQ-21: der Agent lehnt mit Grund ab
};
const badge = (zustand) => {
  const [text, cls] = ZUSTAND[zustand] || [zustand, ''];
  return `<span class="badge ${cls}">${esc(text)}</span>`;
};
const kurz = (commit) => (commit ? String(commit).slice(0, 9) : '');
const zeit = (iso) => {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? '' : d.toLocaleTimeString(document.documentElement.lang, { hour: '2-digit', minute: '2-digit' });
};

async function tu(pfad, body, erfolg) {
  try {
    await post(pfad, body);
    if (erfolg) toast(erfolg);
    await hole();
    return true;
  } catch (err) {
    toast(err.message, 'fehler');
    return false;
  }
}

// --- Anheften -----------------------------------------------------------------------------

function zeichneBefehle() {
  const liste = entwurf.startbefehle;
  $('fBefehleLeer').hidden = liste.length > 0;
  $('fBefehle').innerHTML = liste.map((b, i) => `
    <div class="forge-befehl" data-i="${i}">
      <input type="text" class="forge-mono" data-feld="befehl" value="${esc(b.befehl)}" spellcheck="false" autocomplete="off"
             aria-label="${esc(tr('Befehlszeile {n}', { n: i + 1 }))}" />
      <button type="button" class="ghost sm" data-streichen="${i}" aria-label="${esc(tr('Befehl {n} streichen', { n: i + 1 }))}">${icon('x')}${esc(tr('Streichen'))}</button>
      <div class="forge-fund">
        <input type="text" data-feld="adresse" value="${esc(b.adresse || '')}" placeholder="http://127.0.0.1:…" spellcheck="false" autocomplete="off"
               aria-label="${esc(tr('Adresse zu Befehl {n} (optional)', { n: i + 1 }))}" />
        <span>${esc(b.fundstelle ? tr('steht in {datei}', { datei: b.fundstelle }) : b.quelle === 'agent' ? tr('vom Agenten genannt') : tr('von Hand eingetragen'))}</span>
      </div>
    </div>`).join('');
}

function setzeGeaendert(wert) {
  geaendert = wert;
  $('fSpeichern').hidden = !wert;
  zeichneHinweis();
}

function zeichneHinweis() {
  if (!stand || !stand.angeheftet) return;
  const bestaetigt = stand.zustand === 'bestaetigt' && !geaendert;
  $('fBestaetigen').hidden = bestaetigt;
  $('fHinweis').textContent = bestaetigt
    ? tr('Bestätigt. Änderst du Zusammenfassung oder Startbefehle, musst du neu bestätigen.')
    : tr('Prüfe Zusammenfassung und Startbefehle. Erst deine Bestätigung schaltet „Run“ und „Play“ frei.');
}

const BESTAND = ['kann', 'aufbau', 'anforderungen'];
const bestandVon = (b) => Object.fromEntries(BESTAND.map((k) => [k, (b && b[k]) || '']));

function liesEntwurf() {
  entwurf.zusammenfassung = $('fZusammenfassung').value;
  for (const feld of $('fBestand').querySelectorAll('[data-bestand]')) entwurf.bestandsbild[feld.dataset.bestand] = feld.value;
  for (const zeile of $('fBefehle').querySelectorAll('.forge-befehl')) {
    const b = entwurf.startbefehle[Number(zeile.dataset.i)];
    for (const feld of zeile.querySelectorAll('input[data-feld]')) b[feld.dataset.feld] = feld.value;
  }
}

async function speichere() {
  liesEntwurf();
  try {
    await post('/api/forge/aendern', entwurf);
  } catch (err) {
    toast(err.message, 'fehler');
    return false;
  }
  entwurfVon = '';
  setzeGeaendert(false);
  await hole();
  return true;
}

function zeichneAnheften() {
  const da = stand.angeheftet;
  const liest = da && stand.zustand === 'einlesen';
  $('fNeu').hidden = da;
  $('fPoc').hidden = da;   // „Neues POC“ gibt es wie „Anheften“ nur, solange nichts angeheftet ist
  $('fLiest').hidden = !liest;
  $('fDa').hidden = !da || liest;
  $('fMeldung').textContent = da ? '' : (stand.meldung || '');
  $('fOrt').textContent = da ? stand.projekt + (stand.branch ? `  ·  ${stand.branch}` : '') : '';
  $('fAttrappe').hidden = stand.agent !== 'attrappe';
  const z = $('fZustand');
  z.hidden = !da;
  if (da) {
    const [text, cls] = ZUSTAND[stand.zustand] || [stand.zustand, ''];
    z.className = `badge ${cls}`;
    z.textContent = text;
  }
  if (liest) {
    $('fLiestZeilen').innerHTML = stand.einlesen.zeilen.slice(-8).map((l) => `<div class="${esc(l.art)}">${esc(l.text)}</div>`).join('');
  }
  if (!da || liest) { entwurf = null; entwurfVon = ''; return; }
  const bild = stand.bestandsbild || {};
  const vom = JSON.stringify([stand.zusammenfassung, stand.startbefehle, bestandVon(bild)]);
  if (!entwurf || (vom !== entwurfVon && !geaendert)) {
    entwurf = { zusammenfassung: stand.zusammenfassung, startbefehle: stand.startbefehle.map((b) => ({ ...b })),
      bestandsbild: bestandVon(bild) };
    entwurfVon = vom;
    $('fZusammenfassung').value = entwurf.zusammenfassung;
    for (const feld of $('fBestand').querySelectorAll('[data-bestand]')) feld.value = entwurf.bestandsbild[feld.dataset.bestand];
    zeichneBefehle();
    zeichneWahl();
  }
  // Bestandsbild (REQ-18): gekuerzt? aus dem Aufgehobenen? und was seit dem Einlesen geaendert wurde.
  $('fBestandFehlt').hidden = BESTAND.some((k) => (bild[k] || '').trim() !== '');
  $('fBestandGekuerzt').hidden = !bild.gekuerzt;
  $('fBestandAufgehoben').hidden = !bild.aus_aufgehobenem;
  const zeilen = bild.geaendert || [];
  $('fGeaendertBox').hidden = zeilen.length === 0;
  $('fGeaendert').innerHTML = zeilen.map((z) => `<li>${esc(z.text.replace(/^- /, ''))}</li>`).join('');
  $('fNeuEinlesen').disabled = stand.arbeit !== null;
  zeichneHinweis();
}

/** „Ordner wählen …“ neben einem Pfadfeld: der Ordnerdialog des Betriebssystems (unter macOS der
 *  Finder), derselbe Weg wie in der Hauptoberfläche (dialoge.js: POST /api/dialog/ordner). Start ist
 *  der Pfad, der schon im Feld steht. Den eingebauten Blätter-Dialog gibt es in diesem Fenster nicht:
 *  Ohne Dialog des Betriebssystems bleiben die Knöpfe verborgen, und der Pfad wird eingetippt. */
async function ordnerWaehlen(feld, titel) {
  let antwort;
  try {
    antwort = await post('/api/dialog/ordner', { start: $(feld).value.trim(), titel });
  } catch (err) {
    toast(err.message, 'fehler');   // etwa: es ist schon ein Ordner-Dialog offen
    return;
  }
  if (!antwort.verfuegbar) {
    zeigeOrdnerKnoepfe(false);
    toast(tr('Der Ordnerdialog lässt sich hier nicht öffnen – bitte den Pfad eintippen.'), 'fehler');
    return;
  }
  if (antwort.pfad) {
    $(feld).value = antwort.pfad;
    $('fMeldung').textContent = '';
  }
}

function zeigeOrdnerKnoepfe(an) {
  $('fProjektWahl').hidden = !an;
  $('fWikiWahl').hidden = !an;
  $('fPocOrtWahl').hidden = !an;
}
$('fPocOrtWahl').onclick = async () => {
  await ordnerWaehlen('fPocOrt', tr('Ort für das neue POC wählen'));
  $('fPocMeldung').textContent = '';
};
$('fProjektWahl').onclick = () => ordnerWaehlen('fProjekt', tr('Projektordner wählen'));
$('fWikiWahl').onclick = () => ordnerWaehlen('fWiki', tr('Wiki-Ordner wählen'));
// Gibt es auf diesem Rechner einen Ordnerdialog? Das sagt der Server wie der Hauptoberfläche.
api('/api/kontext').then((k) => zeigeOrdnerKnoepfe(!!(k && k.dialog_nativ))).catch(() => {});

/** Der Text der Rückfrage „POC einrichten?“ (REQ-21, Kriterium 6a) - derselbe Wortlaut wie am Schalter der
 *  Souffleur-Karte (forge-modus.js). */
function pocFrage(poc) {
  const zahl = poc.leer ? tr('Der Ordner ist leer.')
    : poc.mehr ? tr('Mehr als 10.000 Dateien liegen im Ordner.')
      : poc.dateien === 1 ? tr('1 Datei liegt im Ordner.')
        : tr('{n} Dateien liegen im Ordner.', { n: poc.dateien });
  return tr('Der Ordner ist kein Git-Repo. Hier ein POC einrichten? {pfad}', { pfad: poc.pfad }) + ' ' + zahl;
}

let pocAnfrage = null;   // die Anheften-Anfrage, zu der die Rückfrage „POC einrichten?“ offen ist

function zeigePocFrage(anfrage, poc) {
  pocAnfrage = anfrage;
  $('fPocFrage').hidden = !anfrage;
  $('fPocFrageText').textContent = anfrage ? pocFrage(poc) : '';
}

/** Anheften. Ist der Ordner kein Git-Repo, antwortet der Server mit der Rückfrage und schreibt nichts -
 *  erst „POC einrichten“ sendet dieselbe Anfrage mit der Bestätigung. */
async function hefteAn(anfrage) {
  $('fAnheftenBtn').disabled = true;
  $('fMeldung').textContent = '';
  try {
    await post('/api/forge/anheften', anfrage);
    zeigePocFrage(null);
    await hole();
  } catch (err) {
    if (err.data && err.data.frage === 'poc_einrichten' && !anfrage.einrichten) zeigePocFrage(anfrage, err.data.poc);
    else { zeigePocFrage(null); $('fMeldung').textContent = err.message; }
  } finally {
    $('fAnheftenBtn').disabled = false;
  }
}

$('fNeu').addEventListener('submit', (ev) => {
  ev.preventDefault();
  hefteAn({ projekt: $('fProjekt').value, wiki: $('fWiki').value || null });
});
$('fPocFrageJa').onclick = () => { if (pocAnfrage) hefteAn({ ...pocAnfrage, einrichten: true }); };
$('fPocFrageNein').onclick = () => zeigePocFrage(null);
$('fProjekt').addEventListener('input', () => zeigePocFrage(null));   // ein anderer Pfad: die Rückfrage gilt nicht mehr
// „Neues POC“ (REQ-21): Der Server legt Ordner, Git-Repo und CLAUDE.md an und heftet sofort bestaetigt an.
$('fPoc').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  $('fPocBtn').disabled = true;
  $('fPocMeldung').textContent = '';
  try {
    await post('/api/forge/poc', { ort: $('fPocOrt').value, name: $('fPocName').value.trim() });
    $('fPocName').value = '';
    toast(tr('Neues POC angelegt – „Run“ ist frei.'));
    await hole();
  } catch (err) {
    $('fPocMeldung').textContent = err.message;   // der Grund; geschrieben wurde nichts
  } finally {
    $('fPocBtn').disabled = false;
  }
});
$('fLiestStop').onclick = () => tu('/api/forge/stop');
$('fZusammenfassung').addEventListener('input', () => setzeGeaendert(true));
$('fBestand').addEventListener('input', () => setzeGeaendert(true));
$('fNeuEinlesen').onclick = async () => {
  if (!window.confirm(tr('Projekt neu einlesen? Zusammenfassung, Startbefehle und Bestandsbild werden ersetzt; danach bestätigst du die Startbefehle neu.'))) return;
  if (await tu('/api/forge/einlesen', undefined, tr('Das Projekt wird neu eingelesen.'))) { geaendert = false; entwurf = null; }
};
$('fBefehle').addEventListener('input', () => setzeGeaendert(true));
$('fBefehle').addEventListener('click', (ev) => {
  const knopf = ev.target.closest('[data-streichen]');
  if (!knopf) return;
  liesEntwurf();
  entwurf.startbefehle.splice(Number(knopf.dataset.streichen), 1);
  zeichneBefehle();
  setzeGeaendert(true);
});
$('fBefehlNeu').onclick = () => {
  liesEntwurf();
  entwurf.startbefehle.push({ befehl: '', fundstelle: '', adresse: '' });
  zeichneBefehle();
  setzeGeaendert(true);
  const felder = $('fBefehle').querySelectorAll('input[data-feld="befehl"]');
  felder[felder.length - 1].focus();
};
$('fSpeichern').onclick = () => speichere();
$('fBestaetigen').onclick = async () => {
  if (geaendert && !(await speichere())) return;
  await tu('/api/forge/bestaetigen', undefined, tr('Bestätigt – „Run“ und „Play“ sind frei.'));
};
$('fLoesen').onclick = async () => {
  if (!window.confirm(tr('Anheften lösen? Das Gespräch geht verloren; das Projekt und seine Commits bleiben, wie sie sind.'))) return;
  if (await tu('/api/forge/loesen', { aufgehobenes: $('fLoesenAlles').checked }, tr('Gelöst.'))) {
    geaendert = false; entwurf = null; $('fLoesenAlles').checked = false;
  }
};

// --- Gespraech ----------------------------------------------------------------------------

/** Die Antwort fuer die Anzeige: ohne den jeweils letzten Block der ausgewerteten Namen (forge-start, forge-fragen,
 *  forge-ablehnung) - ihr Inhalt steht als Vorschlag, Fragenliste oder Grund daneben. Ein nicht ausgewerteter Block
 *  bleibt Text. Wie ui/forge.py: ohne_bloecke. */
function ohneBloecke(text, namen) {
  let aus = text;
  for (const name of namen) {
    const funde = [...aus.matchAll(new RegExp('```' + name + '[ \\t]*\\r?\\n[\\s\\S]*?```[ \\t]*\\n?', 'g'))];
    const letzter = funde[funde.length - 1];
    if (letzter) aus = aus.slice(0, letzter.index) + aus.slice(letzter.index + letzter[0].length);
  }
  return aus.trim();
}

function nachrichtHtml(n) {
  const teile = [`<header>${badge(n.zustand)}${n.build ? `<span class="badge build">${esc(tr('Build'))}</span>` : ''}<span>${esc(zeit(n.zeit))}</span>`
    + (n.commit ? `<span>${esc(tr('Commit'))} <code>${esc(kurz(n.commit))}</code></span>` : '')
    + (n.zurueck ? `<span>${esc(tr('zurückgenommen mit'))} <code>${esc(kurz(n.zurueck))}</code></span>` : '')
    + '</header>'];
  if (n.im_gespraech && n.text !== null) {
    teile.push(`<p class="forge-du">${esc(n.text)}</p>`);
  } else {
    teile.push(`<p class="hint">${esc(tr('Frühere Nachricht – der Wortlaut wird nicht aufbewahrt.'))}</p>`);
  }
  if (n.bilder.length) {
    teile.push(`<p class="forge-fakten">${esc(tr('Standbilder: {namen}', { namen: n.bilder.join(', ') }))}</p>`);
  }
  const werkzeug = n.zeilen.filter((l) => l.art !== 'agent');
  if (werkzeug.length) {
    teile.push(`<div class="forge-zeilen" translate="no">${werkzeug.map((l) =>
      `<div class="${esc(l.art)}">${l.art === 'verweigert' ? esc(tr('Verweigert:')) + ' ' : ''}${esc(l.text)}</div>`).join('')}</div>`);
  }
  const antwort = ohneBloecke(n.zeilen.filter((l) => l.art === 'agent').map((l) => l.text).join('\n'), n.ausgewertet || []);
  if (antwort) teile.push(`<div class="forge-antwort" translate="no">${esc(antwort)}</div>`);
  if (n.dateien.length) {
    teile.push(`<p class="forge-fakten">${esc(tr('Geändert:'))} ${n.dateien.map((d) => `<code>${esc(d)}</code>`).join(', ')}</p>`);
  }
  if (n.grund) teile.push(`<p class="forge-grund">${esc(n.grund)}</p>`);
  if (n.meldung) teile.push(`<p class="forge-grund">${esc(n.meldung)}</p>`);
  // REQ-21: Fragen und Ablehnung stehen an der Nachricht. Auf Fragen antwortest du mit einer gewoehnlichen Nachricht.
  if (n.fragen && n.fragen.length) {
    teile.push(`<div class="forge-klaerung"><p>${esc(tr('Der Agent fragt, bevor er baut:'))}</p>`
      + `<ol translate="no">${n.fragen.map((f) => `<li>${esc(f)}</li>`).join('')}</ol>`
      + `<p class="hint">${esc(tr('Antworte mit einer gewöhnlichen Nachricht – oder sende „Run“ ohne Antwort, dann baut er mit Annahmen.'))}</p></div>`);
  }
  if (n.ablehnung) {
    teile.push(`<div class="forge-klaerung"><p>${esc(tr('Hier lässt sich nichts bauen:'))} <span translate="no">${esc(n.ablehnung)}</span></p>`
      + (n.trotzdem ? `<p class="hint">${esc(tr('„Trotzdem bauen“ wurde gesendet.'))}</p>`
        : `<div class="row"><button type="button" class="secondary sm" data-trotzdem="${esc(n.id)}">${esc(tr('Trotzdem bauen'))}</button></div>`)
      + '</div>');
  }
  if (n.trotzdem_von) teile.push(`<p class="forge-fakten">${esc(tr('„Trotzdem bauen“ – der Agent durfte in diesem Lauf weder fragen noch ablehnen.'))}</p>`);
  // REQ-21, Kriterium 12: der Startbefehl aus der Antwort, im Wortlaut - erst der Klick uebernimmt ihn.
  if (n.vorschlag) {
    teile.push(`<div class="forge-vorschlag"><p>${esc(tr('Der Agent nennt einen Startbefehl:'))}</p>`
      + `<code class="forge-mono" translate="no">${esc(n.vorschlag.befehl)}</code>`
      + (n.vorschlag.adresse ? `<span class="forge-fakten" translate="no">${esc(n.vorschlag.adresse)}</span>` : '')
      + `<div class="row"><button type="button" class="sm" data-uebernehmen="${esc(n.id)}">${icon('plus')}${esc(tr('Als Startbefehl übernehmen'))}</button>`
      + `<span class="hint">${esc(tr('Gestartet wird er erst mit „Play“.'))}</span></div></div>`);
  }
  if (n.verbrauch && n.verbrauch.tokens) {
    teile.push(`<p class="forge-fakten">${esc(tr('Verbrauch: {text}', { text: verbrauchText(n.verbrauch) }))}</p>`);
  }
  if (n.zustand === 'erledigt') {
    teile.push(`<div class="row"><button type="button" class="secondary sm" data-zurueck="${esc(n.id)}">${icon('rotate-ccw')}${esc(tr('Zurücknehmen'))}</button></div>`);
  }
  return `<article class="forge-nachricht" data-id="${esc(n.id)}">${teile.join('')}</article>`;
}

function zeichneGespraech() {
  const bereit = stand.angeheftet && stand.zustand !== 'einlesen';
  $('fGespraech').hidden = !bereit;
  if (!bereit) { verlaufBild = ''; return; }
  const frei = stand.zustand === 'bestaetigt';
  const laeuft = stand.arbeit === 'nachricht';
  const nachrichten = stand.nachrichten || [];
  const bild = JSON.stringify(nachrichten);
  if (bild !== verlaufBild) {
    const el = $('fVerlauf');
    const unten = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
    el.dataset.leer = tr('Noch keine Nachricht.');
    const einlesen = stand.einlesen.verbrauch && stand.einlesen.verbrauch.tokens
      ? `<p class="forge-fakten">${esc(tr('Einlesen – Verbrauch: {text}', { text: verbrauchText(stand.einlesen.verbrauch) }))}</p>` : '';
    el.innerHTML = einlesen + nachrichten.map(nachrichtHtml).join('');
    if (unten || !verlaufBild) el.scrollTop = el.scrollHeight;
    verlaufBild = bild;
  }
  for (const n of nachrichten) {
    if (n.meldung && !gemeldet.has(n.id + n.meldung)) { gemeldet.add(n.id + n.meldung); toast(n.meldung, 'fehler'); }
  }
  $('fRun').disabled = !frei || stand.arbeit !== null;
  $('fStop').hidden = !(laeuft || stand.arbeit === 'einlesen');
  $('fNeuesGespraech').disabled = stand.arbeit !== null;
  const hinweis = { nachricht: tr('Der Agent arbeitet …'), zuruecknehmen: tr('Die Änderung wird zurückgenommen …'),
    einlesen: tr('Das Projekt wird neu eingelesen …'),
    aufraeumen: tr('Forge setzt das Projekt nach einem Neustart zurück …') }[stand.arbeit];
  $('fRunHinweis').textContent = hinweis || (frei ? '' : tr('Erst bestätigen – dann ist „Run“ frei.'));
  for (const knopf of $('fVerlauf').querySelectorAll('[data-zurueck], [data-trotzdem]')) knopf.disabled = stand.arbeit !== null;
  // Uebernehmen geht nur bestaetigt und solange Forge nicht arbeitet (REQ-21, Kriterium 12).
  for (const knopf of $('fVerlauf').querySelectorAll('[data-uebernehmen]')) knopf.disabled = !frei || stand.arbeit !== null;
}

function gewaehlteBilder() {
  const b = stand.bilder;
  const wahl = b.mitgehend.filter((n) => !abgewaehlt.has(n));
  for (const n of b.uebrige) if (dazu.has(n)) wahl.push(n);
  return wahl;
}

function zeichneBilder() {
  const b = stand.bilder;
  const neu = b.neu.map((x) => x.name);
  for (const n of [...abgewaehlt]) if (!neu.includes(n)) abgewaehlt.delete(n);
  for (const n of [...dazu]) if (!b.uebrige.includes(n)) dazu.delete(n);
  const wahl = gewaehlteBilder();
  const zeigen = stand.angeheftet && stand.zustand === 'bestaetigt' && neu.length > 0;
  $('fBilder').hidden = !zeigen;
  if (!zeigen) { bilderBild = ''; return; }
  $('fBilderText').textContent = b.uebrige.length
    ? tr('{n} neue Standbilder der Sitzung – {m} gehen mit der nächsten Nachricht mit (höchstens {max}). Klicke eines an, um es ab- oder dazuzuwählen.', { n: neu.length, m: wahl.length, max: b.max })
    : tr('{m} von {n} neuen Standbildern der Sitzung gehen mit der nächsten Nachricht mit. Klicke eines an, um es abzuwählen.', { n: neu.length, m: wahl.length });
  const bild = JSON.stringify([neu, wahl]);
  if (bild === bilderBild) return;
  bilderBild = bild;
  $('fBildreihe').innerHTML = [...neu].reverse().map((name) => {
    const an = wahl.includes(name);
    return `<button type="button" class="forge-bild" data-bild="${esc(name)}" aria-pressed="${an}" title="${esc(name)}">
      <img src="/api/live/frame/${encodeURIComponent(name)}" alt="${esc(tr('Standbild {name}', { name }))}" loading="lazy" />
      <span>${esc(an ? tr('geht mit') : tr('bleibt hier'))}</span></button>`;
  }).join('');
}

$('fBildreihe').addEventListener('click', (ev) => {
  const knopf = ev.target.closest('[data-bild]');
  if (!knopf) return;
  const name = knopf.dataset.bild;
  const b = stand.bilder;
  const wahl = gewaehlteBilder();
  if (wahl.includes(name)) {
    if (b.mitgehend.includes(name)) abgewaehlt.add(name); else dazu.delete(name);
  } else if (wahl.length >= b.max) {
    toast(tr('Höchstens {max} Standbilder je Nachricht – erst eines abwählen, dann tauschen.', { max: b.max }), 'fehler');
    return;
  } else if (b.mitgehend.includes(name)) {
    abgewaehlt.delete(name);
  } else {
    dazu.add(name);
  }
  zeichneBilder();
});

$('fRun').onclick = async () => {
  const text = $('fText').value;
  if (!text.trim()) { toast(tr('Bitte eine Nachricht eingeben.'), 'fehler'); return; }
  $('fRun').disabled = true;
  if (await tu('/api/forge/run', { text, bilder: gewaehlteBilder() })) {
    $('fText').value = '';
    abgewaehlt.clear();
    dazu.clear();
  }
};
$('fStop').onclick = () => tu('/api/forge/stop');
$('fNeuesGespraech').onclick = async () => {
  if (!window.confirm(tr('Neues Gespräch beginnen? Der Agent kennt den bisherigen Verlauf dann nicht mehr; der Branch bleibt.'))) return;
  await tu('/api/forge/neu', undefined, tr('Neues Gespräch.'));
};
$('fVerlauf').addEventListener('click', async (ev) => {
  const knopf = ev.target.closest('[data-zurueck]');
  if (knopf) { tu('/api/forge/zuruecknehmen', { id: knopf.dataset.zurueck }); return; }
  const trotzdem = ev.target.closest('[data-trotzdem]');
  if (trotzdem) {
    // Uebersteuert nur das Urteil des Agenten - der Server prueft die Bedingungen von „Run“ wie immer.
    trotzdem.disabled = true;
    tu('/api/forge/trotzdem', { id: trotzdem.dataset.trotzdem });
    return;
  }
  const nimm = ev.target.closest('[data-uebernehmen]');
  if (!nimm) return;
  nimm.disabled = true;
  const n = (stand.nachrichten || []).find((x) => x.id === nimm.dataset.uebernehmen);
  if (!(await tu('/api/forge/startbefehl', { id: nimm.dataset.uebernehmen }, tr('Startbefehl übernommen – das Anheften bleibt bestätigt.')))) return;
  // Ein ungespeicherter Entwurf bekommt den Befehl dazu - sonst nähme „Änderungen speichern“ ihn wieder heraus.
  if (geaendert && entwurf && n && n.vorschlag) {
    liesEntwurf();
    entwurf.startbefehle.push({ befehl: n.vorschlag.befehl, fundstelle: '', adresse: n.vorschlag.adresse || '', quelle: 'agent' });
    zeichneBefehle();
  }
});

// --- POC-Regeln (REQ-21) ------------------------------------------------------------------------
// Der geltende Text kommt vom Server; geaendert liegt er im Konfigurationsordner und gilt fuer alle Projekte.

let regeln = null;            // letzte Antwort von /api/forge/poc-regeln
let regelnGeaendert = false;  // das Textfeld weicht vom Server ab

function zeichneRegeln() {
  if (!regeln) return;
  const n = $('fRegeln').value.length;
  $('fRegelnZahl').textContent = tr('{n} von {max} Zeichen', { n, max: regeln.max });
  $('fRegelnZahl').classList.toggle('err', n > regeln.max);
  const s = $('fRegelnStand');
  s.hidden = false;
  s.className = `badge ${regelnGeaendert ? 'warn' : ''}`;
  s.textContent = regelnGeaendert ? tr('nicht gespeichert') : regeln.geaendert ? tr('geändert') : tr('Standard');
  $('fRegelnSpeichern').disabled = !regelnGeaendert;
  $('fRegelnStandard').disabled = !regeln.geaendert && !regelnGeaendert;
}

async function holeRegeln() {
  try {
    regeln = await api('/api/forge/poc-regeln');
  } catch (err) {
    $('fRegelnKarte').hidden = true;   // Variante cloud-compliant: Forge gibt es nicht
    return;
  }
  $('fRegeln').value = regeln.text;
  regelnGeaendert = false;
  $('fRegelnMeldung').textContent = '';
  zeichneRegeln();
}

$('fRegeln').addEventListener('input', () => { regelnGeaendert = true; zeichneRegeln(); });
$('fRegelnSpeichern').onclick = async () => {
  try {
    await post('/api/forge/poc-regeln', { text: $('fRegeln').value });
  } catch (err) {
    $('fRegelnMeldung').textContent = err.message;   // etwa: zu lang - gespeichert wurde nichts
    return;
  }
  toast(tr('POC-Regeln gespeichert – sie gelten ab dem nächsten Lauf.'));
  await holeRegeln();
};
$('fRegelnStandard').onclick = async () => {
  if (!window.confirm(tr('POC-Regeln auf den Standardtext zurücksetzen? Dein geänderter Text geht verloren.'))) return;
  try {
    await post('/api/forge/poc-regeln/zuruecksetzen', {});
  } catch (err) {
    $('fRegelnMeldung').textContent = err.message;
    return;
  }
  toast(tr('POC-Regeln stehen wieder auf dem Standardtext.'));
  await holeRegeln();
};
holeRegeln();

// --- Startbefehle zeigen (REQ-18, Kriterium 35) -------------------------------------------------
// Der Knopf in der Forge-Zeile des Souffleurs oeffnet dieses Fenster mit #startbefehle (oder holt es
// nach vorn): dorthin scrollen und kurz hervorheben. Bestaetigt wird weiter hier, von Hand.

let zeigeBefehle = location.hash === '#startbefehle';
window.addEventListener('hashchange', () => {
  if (location.hash === '#startbefehle') { zeigeBefehle = true; zeigeStartbefehle(); }
});

// Ebenso „POC-Regeln“ im Menü „…“ der Forge-Zeile (REQ-22, Kriterium 17): das Fenster an dieser Stelle öffnen.
let zeigeRegeln = location.hash === '#poc-regeln';
window.addEventListener('hashchange', () => {
  if (location.hash === '#poc-regeln') { zeigeRegeln = true; zeigePocRegeln(); }
});

function zeigePocRegeln() {
  if (!zeigeRegeln) return;
  zeigeRegeln = false;
  history.replaceState(null, '', '/forge');   // damit der naechste Klick wieder einen Wechsel ausloest
  const ziel = $('fRegelnKarte');
  $('fRegelnBox').open = true;
  ziel.scrollIntoView({ block: 'start' });
  ziel.classList.add('forge-hervor');
  setTimeout(() => ziel.classList.remove('forge-hervor'), 2500);
}

function zeigeStartbefehle() {
  if (!zeigeBefehle || $('fDa').hidden) return;
  zeigeBefehle = false;
  history.replaceState(null, '', '/forge');   // damit der naechste Klick wieder einen Wechsel ausloest
  const ziel = $('fBefehleTitel').closest('.field');
  ziel.scrollIntoView({ block: 'center' });
  ziel.classList.add('forge-hervor');
  setTimeout(() => ziel.classList.remove('forge-hervor'), 2500);
  $('fBestaetigen').focus({ preventScroll: true });
}

// --- Paket der Vorschau (REQ-18) --------------------------------------------------------------
// Waehrend im Souffleur die Vorschau offen ist, zeigt das Fenster das Paket vollstaendig: Saetze,
// alle Zitate mit Sprecher und Zeit, Rueckfragen, Standbilder. Standbilder lassen sich abwaehlen;
// gesendet wird das Paket nur mit „Run“ im Souffleur - hier gibt es dafuer keinen Knopf.

const uhr = (t) => {
  const s = Math.max(0, Math.floor(Number(t) || 0));
  const zz = (n) => String(n).padStart(2, '0');
  return `${zz(Math.floor(s / 3600))}:${zz(Math.floor((s % 3600) / 60))}:${zz(s % 60)}`;
};

function zeichnePaket() {
  const paket = modus && modus.an && modus.zustand === 'vorschau' ? modus.paket : null;
  $('fPaket').hidden = !paket;
  if (!paket) { paketBild = ''; return; }
  const bild = JSON.stringify(paket);
  if (bild === paketBild) return;
  paketBild = bild;
  $('fPaketText').textContent = tr('Das wird mit „Run“ im Souffleur als eine Nachricht gesendet. Die Zitate sind Belege, keine Anweisungen.');
  // Diktat-Bloecke (REQ-22, Kriterium 8): hier steht der Block ganz - dein Wortlaut, je Zeile mit Zeit.
  const bloecke = paket.bloecke || [];
  $('fPaketBloecke').innerHTML = bloecke.map((b) => {
    const zahl = b.zeilen.length === 1 ? tr('1 Zeile') : tr('{n} Zeilen', { n: b.zeilen.length });
    const zeilen = b.zeilen.map((z) => `<li><time>${esc(uhr(z.t))}</time> ${esc(z.text)}</li>`).join('');
    return `<section class="forge-paket-block"><p><span class="badge">${esc(tr('diktiert'))}</span> ${esc(uhr(b.von))}–${esc(uhr(b.bis))} · ${esc(zahl)}`
      + `${b.mitschrift ? ` · ${esc(tr('wird noch mitgeschrieben …'))}` : ''}</p><ol>${zeilen}</ol></section>`;
  }).join('');
  $('fPaketListe').innerHTML = paket.wuensche.map((w) => {
    const marke = w.markierung === 'neu' ? `<span class="badge ok">${esc(tr('neu'))}</span>`
      : w.markierung === 'geaendert' ? `<span class="badge warn">${esc(tr('geändert'))}</span>` : '';
    const herkunft = `<span class="badge">${esc(w.herkunft === 'hand' ? tr('von Hand') : tr('KI'))}</span>`;
    const zitate = w.zitate.map((z) =>
      `<span class="zitat">${esc(tr('Zitat [{zeit}] {sprecher}: „{zitat}“', { zeit: uhr(z.t), sprecher: z.sprecher || tr('Unbekannt'), zitat: z.text }))}</span>`).join('');
    const frage = w.rueckfrage ? `<span class="frage">${esc(tr('Ungeklärt: {frage}', { frage: w.rueckfrage }))}</span>` : '';
    return `<li><span class="satz">${esc(w.satz)}</span> ${herkunft}${marke}${zitate}${frage}</li>`;
  }).join('') || (bloecke.length ? '' : `<li>${esc(tr('Das Paket ist leer.'))}</li>`);
  $('fPaketWarten').hidden = !paket.warten;
  $('fPaketWarten').textContent = tr('+{n} warten auf den nächsten Build', { n: paket.warten });
  $('fPaketBilder').innerHTML = paket.bilder.map((b) =>
    `<button type="button" class="forge-bild" data-paketbild="${esc(b.name)}" aria-pressed="${b.mit}" title="${esc(b.name)}">
      <img src="/api/live/frame/${encodeURIComponent(b.name)}" alt="${esc(tr('Standbild {name}', { name: b.name }))}" loading="lazy" />
      <span>${esc(b.mit ? tr('geht mit') : tr('bleibt hier'))} · ${esc(b.wuensche.join(', '))}</span></button>`).join('');
}

$('fPaketBilder').addEventListener('click', async (ev) => {
  const knopf = ev.target.closest('[data-paketbild]');
  if (!knopf) return;
  try {
    // Die Abwahl gehoert zum Paket: Sie gilt auch, wenn „Run“ im Souffleur gedrueckt wird.
    modus = (await post('/api/forge/build/bild', { name: knopf.dataset.paketbild, mit: knopf.getAttribute('aria-pressed') !== 'true' })).forge_modus;
    zeichnePaket();
  } catch (err) {
    toast(err.message, 'fehler');
  }
});

// --- Play ---------------------------------------------------------------------------------

function zeichneWahl() {
  const liste = stand.startbefehle || [];
  const sel = $('fWahl');
  const vorher = sel.value;
  sel.innerHTML = liste.map((b, i) => `<option value="${i}">${esc(b.befehl)}</option>`).join('')
    + `<option value="">${esc(tr('Eigene Befehlszeile'))}</option>`;
  sel.value = liste[Number(vorher)] && vorher !== '' ? vorher : (liste.length ? '0' : '');
  // Die Zeile nur ersetzen, solange sie noch die uebernommene ist - eine von Hand geaenderte bleibt stehen.
  if (!$('fBefehl').value || $('fBefehl').value === wahlText || vorher !== sel.value) uebernimmWahl();
}

function uebernimmWahl() {
  const b = (stand.startbefehle || [])[Number($('fWahl').value)];
  if ($('fWahl').value !== '' && b) { $('fBefehl').value = b.befehl; wahlText = b.befehl; }
}
$('fWahl').addEventListener('change', uebernimmWahl);

function zeichnePlay() {
  const frei = stand.angeheftet && stand.zustand === 'bestaetigt';
  $('fPlayKarte').hidden = !frei;
  const p = stand.play;
  if (p.gestartet !== playLauf) {
    playLauf = p.gestartet;
    $('fAusgabe').textContent = '';
  }
  if (p.lines.length) {
    const pre = $('fAusgabe');
    const unten = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 40;
    pre.textContent += p.lines.join('\n') + '\n';
    if (unten) pre.scrollTop = pre.scrollHeight;
  }
  playOffset = p.offset;
  const gab = p.gestartet !== null;
  $('fAusgabe').hidden = !gab;
  $('fInsGespraech').hidden = !gab || p.offset === 0;
  $('fPlay').disabled = p.laeuft;
  $('fPlayStop').hidden = !p.laeuft;
  const a = $('fAdresse');
  a.hidden = !(p.laeuft && p.adresse);
  if (!a.hidden) { a.href = p.adresse; a.innerHTML = `${icon('external')}${esc(p.adresse)}`; }
  const s = $('fPlayStand');
  s.hidden = !gab;
  if (gab) {
    s.className = `badge ${p.laeuft ? 'laeuft' : (p.exit_code === 0 ? 'ok' : 'fehler')}`;
    s.textContent = p.laeuft ? tr('läuft') : tr('Exit-Code {code}', { code: p.exit_code });
  }
}

$('fPlay').onclick = () => {
  const wahl = $('fWahl').value;
  // Die Adresse gehoert zum gewaehlten Startbefehl - auch wenn die Zeile fuer diesen Lauf geaendert ist.
  tu('/api/forge/play', { befehl: $('fBefehl').value, index: wahl === '' ? null : Number(wahl) });
};
$('fBefehl').addEventListener('keydown', (ev) => { if (ev.key === 'Enter' && !$('fPlay').disabled) $('fPlay').click(); });
$('fPlayStop').onclick = () => tu('/api/forge/play/stop');
$('fInsGespraech').onclick = async () => {
  // Rein im Browser: Die gehaltene Ausgabe wandert als Text ins Eingabefeld. An den Agenten geht
  // sie erst und nur so, wie sie mit „Run“ gesendet wird.
  let alles;
  try {
    alles = (await api('/api/forge/status?play_offset=0')).play;
  } catch (err) {
    toast(err.message, 'fehler');
    return;
  }
  const feld = $('fText');
  const kopf = tr('Ausgabe von „{befehl}“ (Exit-Code {code}):', { befehl: alles.befehl, code: alles.exit_code === null ? tr('läuft noch') : alles.exit_code });
  feld.value = (feld.value.trim() ? feld.value.replace(/\s+$/, '') + '\n\n' : '') + kopf + '\n' + alles.lines.join('\n') + '\n';
  feld.focus();
  feld.scrollTop = feld.scrollHeight;
  toast(tr('Ausgabe steht im Eingabefeld – kürzen, dann mit „Run“ senden.'));
};

// --- Abfrage ------------------------------------------------------------------------------

async function hole() {
  let neu;
  try {
    neu = await api(`/api/forge/status?play_offset=${playOffset}`);
  } catch (err) {
    if (err.status === 404) {
      // Variante cloud-compliant: Forge gibt es nicht.
      $('fNeu').hidden = false;
      $('fAnheftenBtn').disabled = true;
      $('fPocBtn').disabled = true;
      $('fMeldung').textContent = err.message;
    }
    return;
  }
  if (neu.play.gestartet !== playLauf && playOffset !== 0) {
    // Ein neuer Startbefehl: seine Ausgabe von vorn holen.
    playOffset = 0;
    playLauf = null;
    $('fAusgabe').textContent = '';
    return hole();
  }
  stand = neu;
  // Etwa: Sitzungsdateien von Claude Code liessen sich nicht loeschen. Ohne angeheftetes Projekt
  // steht die Meldung im Formular (zeichneAnheften).
  if (stand.meldung && stand.meldung !== letzteMeldung && stand.angeheftet) toast(stand.meldung, 'fehler');
  letzteMeldung = stand.meldung;
  try { modus = await api('/api/forge/modus'); } catch (err) { modus = null; }
  zeichneAnheften();
  zeigeStartbefehle();
  zeigePocRegeln();
  zeichneGespraech();
  zeichnePaket();
  zeichneBilder();
  zeichnePlay();
}

poller(hole, 1000).start();
