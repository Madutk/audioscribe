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
        <span>${esc(b.fundstelle ? tr('steht in {datei}', { datei: b.fundstelle }) : tr('von Hand eingetragen'))}</span>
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
}
$('fProjektWahl').onclick = () => ordnerWaehlen('fProjekt', tr('Projektordner wählen'));
$('fWikiWahl').onclick = () => ordnerWaehlen('fWiki', tr('Wiki-Ordner wählen'));
// Gibt es auf diesem Rechner einen Ordnerdialog? Das sagt der Server wie der Hauptoberfläche.
api('/api/kontext').then((k) => zeigeOrdnerKnoepfe(!!(k && k.dialog_nativ))).catch(() => {});

$('fNeu').addEventListener('submit', async (ev) => {
  ev.preventDefault();
  $('fAnheftenBtn').disabled = true;
  try {
    await post('/api/forge/anheften', { projekt: $('fProjekt').value, wiki: $('fWiki').value || null });
    await hole();
  } catch (err) {
    $('fMeldung').textContent = err.message;
  } finally {
    $('fAnheftenBtn').disabled = false;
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
  const antwort = n.zeilen.filter((l) => l.art === 'agent').map((l) => l.text).join('\n');
  if (antwort) teile.push(`<div class="forge-antwort" translate="no">${esc(antwort)}</div>`);
  if (n.dateien.length) {
    teile.push(`<p class="forge-fakten">${esc(tr('Geändert:'))} ${n.dateien.map((d) => `<code>${esc(d)}</code>`).join(', ')}</p>`);
  }
  if (n.grund) teile.push(`<p class="forge-grund">${esc(n.grund)}</p>`);
  if (n.meldung) teile.push(`<p class="forge-grund">${esc(n.meldung)}</p>`);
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
  for (const knopf of $('fVerlauf').querySelectorAll('[data-zurueck]')) knopf.disabled = stand.arbeit !== null;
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
$('fVerlauf').addEventListener('click', (ev) => {
  const knopf = ev.target.closest('[data-zurueck]');
  if (knopf) tu('/api/forge/zuruecknehmen', { id: knopf.dataset.zurueck });
});

// --- Startbefehle zeigen (REQ-18, Kriterium 35) -------------------------------------------------
// Der Knopf in der Forge-Zeile des Souffleurs oeffnet dieses Fenster mit #startbefehle (oder holt es
// nach vorn): dorthin scrollen und kurz hervorheben. Bestaetigt wird weiter hier, von Hand.

let zeigeBefehle = location.hash === '#startbefehle';
window.addEventListener('hashchange', () => {
  if (location.hash === '#startbefehle') { zeigeBefehle = true; zeigeStartbefehle(); }
});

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
  $('fPaketListe').innerHTML = paket.wuensche.map((w) => {
    const marke = w.markierung === 'neu' ? `<span class="badge ok">${esc(tr('neu'))}</span>`
      : w.markierung === 'geaendert' ? `<span class="badge warn">${esc(tr('geändert'))}</span>` : '';
    const herkunft = `<span class="badge">${esc(w.herkunft === 'hand' ? tr('von Hand') : tr('KI'))}</span>`;
    const zitate = w.zitate.map((z) =>
      `<span class="zitat">${esc(tr('Zitat [{zeit}] {sprecher}: „{zitat}“', { zeit: uhr(z.t), sprecher: z.sprecher || tr('Unbekannt'), zitat: z.text }))}</span>`).join('');
    const frage = w.rueckfrage ? `<span class="frage">${esc(tr('Ungeklärt: {frage}', { frage: w.rueckfrage }))}</span>` : '';
    return `<li><span class="satz">${esc(w.satz)}</span> ${herkunft}${marke}${zitate}${frage}</li>`;
  }).join('') || `<li>${esc(tr('Das Paket ist leer.'))}</li>`;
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
  zeichneGespraech();
  zeichnePaket();
  zeichneBilder();
  zeichnePlay();
}

poller(hole, 1000).start();
