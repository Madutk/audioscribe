// Forge-Modus (REQ-18): Schalter in der Sitzungsvorbereitung, die feste Zeile in der Souffleur-Karte
// (Zaehler, „Build“, Vorschau, „Run“, Ergebnis) und der Knopf „an Forge“ an der Transkript-Zeile.
// Der Stand kommt mit dem Live-Poll (s.forge_modus); die Aktionen gehen an /api/forge/… Die Zeile
// liegt in der Souffleur-Karte und wandert mit ihr ins ausgekoppelte Fenster - $() findet sie dort.

import { tr } from './i18n.js';
import { $, S, post, esc, icon, toast, cloudCompliant } from './kern.js';
import { askConfirm, pickFolder } from './dialoge.js';

let stand = null;          // letzter Block aus dem Live-Poll
let gezeigt = null;        // Fassung des Pakets, die gerade in der Zeile steht - nur sie wird gebaut
let schaltet = false;      // der Schalter wartet auf den Server
let arbeitet = false;      // ein Knopf der Zeile wartet auf den Server
let stopScharf = null;     // Timer der Rueckfrage „Wirklich stoppen?“
let listeBild = '';        // zuletzt gezeichnete Liste (nur bei Aenderung neu zeichnen)
const basisname = (pfad) => String(pfad || '').replace(/[\\/]+$/, '').split(/[\\/]/).pop();

/** Verlangt die naechste Sitzung den Forge-Modus? (startLive in live.js) */
export const forgeAn = () => !!(stand && stand.an);

// --- Schalter in der Sitzungsvorbereitung ---------------------------------------------------

function zeichneSchalter() {
  const box = $('liveForgeBox');
  if (!box) return;
  const an = forgeAn();
  if (!schaltet) $('liveForge').checked = an;
  // In einer Sitzung im Forge-Modus bleibt das Projekt, wie es ist (Kriterium 3).
  $('liveForge').disabled = schaltet || !!(an && stand.gesperrt);
  $('liveForgeProjekt').textContent = an ? stand.projekt : '';
  $('liveForgeProjekt').title = an ? stand.ordner || '' : '';
}

async function schalte() {
  const an = $('liveForge').checked;
  $('liveForgeErr').textContent = '';
  schaltet = true;
  $('liveForge').disabled = true;
  try {
    if (!an) {
      uebernimm((await post('/api/forge/modus', { an: false })).forge_modus);
      return;
    }
    // Start: das zuletzt gewaehlte Projekt, sonst der Benutzerordner.
    const start = (stand && stand.ordner) || (S.kontext && S.kontext.neu && S.kontext.neu.speicherort) || '';
    const ordner = await pickFolder({ title: tr('Code-Projekt für Forge wählen'), start });
    if (!ordner) return;   // abgebrochen: der Schalter bleibt aus
    let antwort;
    try {
      antwort = await post('/api/forge/modus', { an: true, projekt: ordner });
    } catch (err) {
      if (!(err.data && err.data.frage === 'loesen')) throw err;
      // Ein anderes Projekt ist angeheftet: erst nach Ja wird geloest und neu angeheftet (Kriterium 2).
      const ja = await askConfirm({
        title: tr('Projekt wechseln'),
        text: tr('„{alt}“ lösen und „{neu}“ anheften? Das Gespräch in Forge geht dabei verloren; die Projekte bleiben, wie sie sind.',
          { alt: basisname(err.data.angeheftet), neu: basisname(ordner) }),
        ok: tr('Lösen und anheften'),
      });
      if (!ja) return;
      antwort = await post('/api/forge/modus', { an: true, projekt: ordner, loesen: true });
    }
    uebernimm(antwort.forge_modus);
  } catch (err) {
    $('liveForgeErr').textContent = err.message;   // der Grund steht neben dem Schalter
  } finally {
    schaltet = false;
    zeichneSchalter();
  }
}

// --- Zeile in der Souffleur-Karte -----------------------------------------------------------

const ENDE = {
  erledigt: tr('erledigt'), ohne_aenderung: tr('ohne Änderung'), gescheitert: tr('gescheitert'), abgebrochen: tr('abgebrochen'),
};

function hinweisText(f) {
  if (f.sammeln && !f.sammeln.sammelt && f.sammeln.grund !== 'beendet') return f.sammeln.meldung;
  const forge = f.forge || {};
  if (!forge.angeheftet) return forge.meldung || tr('Das Projekt ist nicht mehr angeheftet – bitte im Forge-Fenster ansehen.');
  if (forge.zustand === 'einlesen') return tr('Forge liest sich noch ein – gesammelt wird schon.');
  if (forge.zustand === 'unbestaetigt') return tr('Vor dem ersten „Run“: im Forge-Fenster die Startbefehle bestätigen.');
  return '';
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
  const vorschau = f.zustand === 'vorschau' && !!f.paket;
  const baut = f.zustand === 'baut';
  $('sfForgeProjekt').textContent = f.projekt;
  $('sfForgeProjekt').title = f.ordner || '';
  $('sfForgeZahl').textContent = baut ? tr('baut … · {n} offen', { n: f.offen })
    : f.offen === 1 ? tr('1 Wunsch') : tr('{n} Wünsche', { n: f.offen });
  $('sfForgeZurueck').hidden = !vorschau;
  $('sfForgeStop').hidden = !baut;
  if (!baut) entschaerfe();
  const knopf = $('sfForgeBuild');
  knopf.hidden = baut;
  // Derselbe Knopf: erst „Build“ (Vorschau), in der Vorschau „Run“ (bauen) - nie von selbst.
  knopf.textContent = vorschau ? tr('Run') : tr('Build');
  knopf.className = vorschau ? 'sm' : 'secondary sm';
  knopf.disabled = arbeitet || (vorschau ? f.paket.wuensche.length === 0 : f.offen === 0);
  knopf.title = vorschau ? tr('Das gezeigte Paket an Forge übergeben') : tr('Zeigen, was gebaut würde – es wird noch nichts gebaut');

  const hinweis = hinweisText(f);
  $('sfForgeHinweis').hidden = !hinweis;
  $('sfForgeHinweis').textContent = hinweis;
  $('sfForgeErr').textContent = vorschau && f.grund ? f.grund : '';

  const liste = $('sfForgeListe');
  liste.hidden = !vorschau;
  $('sfForgeWarten').hidden = !(vorschau && f.paket.warten > 0);
  if (vorschau) {
    gezeigt = f.paket.fassung;
    const bild = JSON.stringify(f.paket.wuensche);
    if (bild !== listeBild) {
      listeBild = bild;
      liste.innerHTML = f.paket.wuensche.map(stichpunkt).join('')
        || `<li class="leer">${esc(tr('Das Paket ist leer.'))}</li>`;
    }
    $('sfForgeWarten').textContent = tr('+{n} warten auf den nächsten Build', { n: f.paket.warten });
  } else {
    gezeigt = null;
    listeBild = '';
    liste.innerHTML = '';
  }

  const e = f.ergebnis;
  const box = $('sfForgeErgebnis');
  box.hidden = !e || vorschau || baut;
  if (!box.hidden) {
    const dateien = e.dateien === 1 ? tr('1 Datei geändert') : tr('{n} Dateien geändert', { n: e.dateien });
    const text = e.antwort || e.grund || '';
    box.innerHTML = `<span class="tag forge" translate="no">Forge</span> <b>${esc(ENDE[e.zustand] || e.zustand || '')}</b> · ${esc(dateien)}`
      + (text ? ` · <span class="antwort">${esc(text)}</span>` : '');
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
  $('liveForge').addEventListener('change', schalte);
  $('sfForgeBuild').onclick = () => {
    if (stand && stand.zustand === 'vorschau') tu('/api/forge/build/run', { fassung: gezeigt });
    else tu('/api/forge/build/vorschau');
  };
  $('sfForgeZurueck').onclick = () => tu('/api/forge/build/zurueck');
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
