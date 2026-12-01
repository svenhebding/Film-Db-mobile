// Film-Db-mobile: Anmeldung, Verschlüsselung, Speichern auf GitHub und Brücke zum Python-Worker.
//
// Daten im Repo (öffentlich, aber verschlüsselt):
//   data/nutzer.json   Konten. Je Nutzer ein zufälliger Datenschlüssel, verschlüsselt mit seinem Passwort,
//                      seinem Wiederherstellungscode und (außer beim Admin) dem Datenschlüssel des Admins.
//                      Dazu das GitHub-Token, verschlüsselt mit dem Datenschlüssel.
//   data/<name>.db     Die Sammlung des Nutzers: SQLite-Datei, gzip, AES-GCM mit dem Datenschlüssel.
// Ohne Passwort oder Wiederherstellungscode lässt sich nichts davon lesen.
(() => {
  'use strict';
  const REPO = 'svenhebding/Film-Db-mobile';
  const ZWEIG = 'main';
  const NUTZER = 'data/nutzer.json';
  const ITER = 300000;            // PBKDF2-Runden
  const MIN_PW = 8;
  const NAME_OK = /^[a-z0-9][a-z0-9._-]{1,29}$/;
  const GAST = /^gast/;           // Gastzugänge lassen sich in der Verwaltung gemeinsam an- und abschalten
  const SITZUNG = 'filmdb-sitzung';
  const STAND = document.currentScript.src.split('?')[1] || '';

  const h = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const text = new TextEncoder(), lesen = new TextDecoder();

  // ---------- Python-Worker ----------
  const worker = new Worker('worker.js' + (STAND ? '?' + STAND : ''));
  let nr = 0;
  const offen = new Map();
  worker.onmessage = ({ data }) => {
    const [ok, fail] = offen.get(data.id);
    offen.delete(data.id);
    data.ok ? ok(data.wert) : fail(new Error(data.fehler));
  };
  worker.onerror = e => offen.forEach(([, fail]) => fail(new Error('Python konnte nicht starten: ' + (e.message || 'unbekannt'))));
  const py = (typ, nutzlast = {}, transfer = []) => new Promise((ok, fail) => {
    const id = ++nr;
    offen.set(id, [ok, fail]);
    worker.postMessage({ id, typ, ...nutzlast }, transfer);
  });

  // ---------- Hilfen: Base64, gzip, Verschlüsselung ----------
  const zuB64 = bytes => {
    let s = '';
    for (let i = 0; i < bytes.length; i += 0x8000) s += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
    return btoa(s);
  };
  const ausB64 = b64 => Uint8Array.from(atob(b64.replace(/\s/g, '')), c => c.charCodeAt(0));
  const zufall = n => crypto.getRandomValues(new Uint8Array(n));
  const verbinden = (a, b) => { const out = new Uint8Array(a.length + b.length); out.set(a); out.set(b, a.length); return out; };
  const strom = async (bytes, art) => new Uint8Array(await new Response(new Blob([bytes]).stream().pipeThrough(art)).arrayBuffer());
  const packen = bytes => strom(bytes, new CompressionStream('gzip'));
  const entpacken = bytes => strom(bytes, new DecompressionStream('gzip'));

  async function ableiten(geheim, salz) {
    const basis = await crypto.subtle.importKey('raw', text.encode(geheim.normalize('NFC')), 'PBKDF2', false, ['deriveKey']);
    return crypto.subtle.deriveKey({ name: 'PBKDF2', hash: 'SHA-256', salt: salz, iterations: ITER }, basis,
      { name: 'AES-GCM', length: 256 }, false, ['encrypt', 'decrypt']);
  }
  const alsSchluessel = roh => crypto.subtle.importKey('raw', roh, 'AES-GCM', false, ['encrypt', 'decrypt']);
  async function zu(schluessel, bytes) {
    const iv = zufall(12);
    return verbinden(iv, new Uint8Array(await crypto.subtle.encrypt({ name: 'AES-GCM', iv }, schluessel, bytes)));
  }
  async function auf(schluessel, bytes) {
    return new Uint8Array(await crypto.subtle.decrypt({ name: 'AES-GCM', iv: bytes.subarray(0, 12) }, schluessel, bytes.subarray(12)));
  }
  // Datenschlüssel mit einem Passwort bzw. Code ein- und auspacken
  async function einpacken(geheim, roh) {
    const salz = zufall(16);
    return { salz: zuB64(salz), wert: zuB64(await zu(await ableiten(geheim, salz), roh)) };
  }
  async function auspacken(geheim, salz, wert) {
    try { return await auf(await ableiten(geheim, ausB64(salz)), ausB64(wert)); } catch { return null; }
  }
  // Wiederherstellungscode: 20 Zeichen ohne verwechselbare Zeichen, in Vierergruppen
  const CODEZEICHEN = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789';
  const neuerCode = () => [...zufall(20)].map(b => CODEZEICHEN[b % 32]).join('').match(/.{4}/g).join('-');
  const codeNorm = c => String(c || '').toUpperCase().replace(/[^A-Z0-9]/g, '');

  // ---------- GitHub ----------
  const API = window.FILMDB_API || `https://api.github.com/repos/${REPO}`;   // FILMDB_API: nur für lokale Tests
  const kopf = token => ({ Accept: 'application/vnd.github+json', ...(token ? { Authorization: 'Bearer ' + token } : {}) });
  class Konflikt extends Error {}

  async function ghFehler(res, was) {
    let msg = '';
    try { msg = (await res.json()).message || ''; } catch { /* keine Details */ }
    if (res.status === 401) return new Error('Das GitHub-Token ist ungültig oder abgelaufen. Der Admin kann es in der Verwaltung ersetzen.');
    if (res.status === 403 && /rate limit/i.test(msg)) return new Error('GitHub begrenzt gerade die Anfragen ohne Anmeldung. Bitte in einigen Minuten erneut versuchen.');
    if (res.status === 403) return new Error('Das GitHub-Token darf in Film-Db-mobile nicht schreiben (Berechtigung „Contents: Read and write“ fehlt).');
    return new Error(`GitHub: ${was} fehlgeschlagen (${res.status}${msg ? ': ' + msg : ''})`);
  }
  async function ghLesen(pfad, token) {
    const res = await fetch(`${API}/contents/${pfad}?ref=${ZWEIG}`, { headers: kopf(token), cache: 'no-store' });
    if (res.status === 404) return null;
    if (!res.ok) throw await ghFehler(res, 'Lesen');
    const meta = await res.json();
    if (meta.content || !meta.size) return { sha: meta.sha, daten: ausB64(meta.content || '') };
    // über 1 MB liefert die Contents-API keinen Inhalt mit: dann über das Git-Objekt
    const blob = await fetch(`${API}/git/blobs/${meta.sha}`, { headers: kopf(token), cache: 'no-store' });
    if (!blob.ok) throw await ghFehler(blob, 'Lesen');
    return { sha: meta.sha, daten: ausB64((await blob.json()).content) };
  }
  async function ghSchreiben(pfad, bytes, sha, nachricht, token) {
    const res = await fetch(`${API}/contents/${pfad}`, {
      method: 'PUT', headers: kopf(token),
      body: JSON.stringify({ message: nachricht, content: zuB64(bytes), branch: ZWEIG, ...(sha ? { sha } : {}) }),
    });
    if (res.status === 409 || (res.status === 422 && !sha)) throw new Konflikt('Die Datei wurde inzwischen geändert.');
    if (!res.ok) throw await ghFehler(res, 'Speichern');
    return (await res.json()).content.sha;
  }
  async function ghLoeschen(pfad, sha, nachricht, token) {
    const res = await fetch(`${API}/contents/${pfad}`, {
      method: 'DELETE', headers: kopf(token), body: JSON.stringify({ message: nachricht, sha, branch: ZWEIG }),
    });
    if (!res.ok && res.status !== 404) throw await ghFehler(res, 'Löschen');
  }

  // Nutzerliste lesen und ändern (bei gleichzeitiger Änderung: neu lesen und noch einmal)
  async function nutzerLesen(token) {
    const datei = await ghLesen(NUTZER, token);
    if (!datei) throw new Error('Die Nutzerliste fehlt im Repo (data/nutzer.json).');
    return { sha: datei.sha, liste: JSON.parse(lesen.decode(datei.daten)) };
  }
  async function nutzerAendern(token, nachricht, aenderung) {
    for (let versuch = 0; ; versuch++) {
      const { sha, liste } = await nutzerLesen(token);
      await aenderung(liste);
      try {
        await ghSchreiben(NUTZER, text.encode(JSON.stringify(liste, null, 1) + '\n'), sha, nachricht, token);
        return liste;
      } catch (err) {
        if (!(err instanceof Konflikt) || versuch >= 3) throw err;
      }
    }
  }

  // ---------- Sitzung ----------
  // { name, admin, roh (Datenschlüssel), schluessel (CryptoKey), token }
  let sitzung = null;
  let dbSha = null;

  async function entsperren(name, eintrag, roh) {
    const schluessel = await alsSchluessel(roh);
    const token = lesen.decode(await auf(schluessel, ausB64(eintrag.token)));
    return { name, admin: !!eintrag.admin, roh, schluessel, token };
  }
  function merken(dauerhaft) {
    const wert = JSON.stringify({ name: sitzung.name, roh: zuB64(sitzung.roh) });
    try {
      (dauerhaft ? localStorage : sessionStorage).setItem(SITZUNG, wert);
      (dauerhaft ? sessionStorage : localStorage).removeItem(SITZUNG);
    } catch { /* privater Modus: dann eben ohne */ }
  }
  function vergessen() {
    try { localStorage.removeItem(SITZUNG); sessionStorage.removeItem(SITZUNG); } catch { /* egal */ }
  }
  function gemerkt() {
    try { return JSON.parse(sessionStorage.getItem(SITZUNG) || localStorage.getItem(SITZUNG) || 'null'); } catch { return null; }
  }

  // ---------- Sammlung laden und speichern ----------
  async function sammlungLaden() {
    const datei = await ghLesen(`data/${sitzung.name}.db`, sitzung.token);
    dbSha = datei ? datei.sha : null;
    const daten = datei ? await entpacken(await auf(sitzung.schluessel, datei.daten)) : null;
    const neu = await py('oeffnen', { daten }, daten ? [daten.buffer] : []);
    if (neu) speichernBald(true);
  }

  let aenderungen = 0, gespeichert = 0, timer = null, laeuft = null;
  function anzeigen(zustand, info = '') {
    const punkt = document.getElementById('kontoPunkt');
    if (!punkt) return;
    punkt.dataset.zustand = zustand;
    punkt.title = { ok: 'Alles gespeichert', offen: 'Änderungen werden gleich gespeichert', laeuft: 'Speichert …',
      fehler: 'Speichern fehlgeschlagen: ' + info + ' (Klick: erneut versuchen)' }[zustand];
  }
  // wichtig: vom Nutzer geändert (bald speichern); sonst nur nachgeladene Plakate u. ä. (gesammelt speichern)
  function speichernBald(wichtig) {
    aenderungen++;
    anzeigen('offen');
    clearTimeout(timer);
    timer = setTimeout(speichern, wichtig ? 1500 : 30000);
  }
  function speichern() {
    clearTimeout(timer);
    if (!sitzung || aenderungen === gespeichert) return laeuft || Promise.resolve();
    if (laeuft) return laeuft.then(speichern);
    const stand = aenderungen;
    anzeigen('laeuft');
    laeuft = (async () => {
      const roh = await py('exportieren');
      const inhalt = await zu(sitzung.schluessel, await packen(roh));
      dbSha = await ghSchreiben(`data/${sitzung.name}.db`, inhalt, dbSha, `${sitzung.name}: Sammlung gespeichert`, sitzung.token);
      gespeichert = stand;
      anzeigen(aenderungen === gespeichert ? 'ok' : 'offen');
    })().catch(err => {
      if (err instanceof Konflikt) return konflikt();
      anzeigen('fehler', err.message);
    }).finally(() => { laeuft = null; });
    return laeuft;
  }
  addEventListener('visibilitychange', () => { if (document.visibilityState === 'hidden') speichern(); });
  addEventListener('beforeunload', e => { if (sitzung && aenderungen !== gespeichert) { speichern(); e.preventDefault(); } });

  // Auf einem anderen Gerät wurde inzwischen gespeichert
  function konflikt() {
    anzeigen('fehler', 'auf einem anderen Gerät geändert');
    karte(`<div class="zeile">Achtung</div><h2>Zwei Fassungen</h2>
      <p>Die Sammlung wurde inzwischen auf einem anderen Gerät gespeichert. Welche Fassung soll gelten?</p>
      <div class="knoepfe senk"><button type="button" class="primary" id="kfMeine">Diese hier behalten</button>
      <button type="button" id="kfAndere">Andere laden (Änderungen hier verwerfen)</button></div>`);
    document.getElementById('kfMeine').onclick = async () => {
      const datei = await ghLesen(`data/${sitzung.name}.db`, sitzung.token);
      dbSha = datei && datei.sha;
      ebene(false);
      speichern();
    };
    document.getElementById('kfAndere').onclick = () => { gespeichert = aenderungen; location.reload(); };
  }

  // ---------- Oberfläche: Ebene über allem, im Stil der Titelkarte ----------
  let ebeneEl = null;
  function ebene(an) {
    if (!ebeneEl) {
      ebeneEl = document.createElement('div');
      ebeneEl.id = 'konto';
      ebeneEl.innerHTML = '<div class="kkarte" role="dialog" aria-modal="true"></div>';
      document.body.append(ebeneEl);
    }
    ebeneEl.hidden = !an;
    document.documentElement.classList.toggle('konto-offen', an);
    return ebeneEl.firstChild;
  }
  function karte(html, breit = false) {
    const el = ebene(true);
    el.classList.toggle('breit', breit);
    el.innerHTML = html;
    augen(el);
    const erstes = el.querySelector('input:not([type=checkbox]), button.primary');
    if (erstes) setTimeout(() => erstes.focus(), 30);
    return el;
  }
  // Auge in jedem Passwortfeld: Eingabe anzeigen bzw. wieder verbergen
  const AUGE_AUF = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z"/><circle cx="12" cy="12" r="3"/></svg>';
  const AUGE_ZU = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 12s3.6-7 10-7c2 0 3.7.7 5.1 1.6M22 12s-3.6 7-10 7c-2 0-3.7-.7-5.1-1.6"/><path d="M9.9 14.1a3 3 0 0 1 4.2-4.2"/><path d="M3 21 21 3"/></svg>';
  function augen(el) {
    el.querySelectorAll('input[type=password]').forEach(input => {
      const huelle = document.createElement('span');
      huelle.className = 'pwfeld';
      input.replaceWith(huelle);
      const knopf = document.createElement('button');
      knopf.type = 'button';
      knopf.className = 'auge';
      const zeigen = an => {
        input.type = an ? 'text' : 'password';
        knopf.innerHTML = an ? AUGE_ZU : AUGE_AUF;
        knopf.setAttribute('aria-label', an ? 'Passwort verbergen' : 'Passwort anzeigen');
        knopf.title = knopf.getAttribute('aria-label');
        knopf.setAttribute('aria-pressed', an);
      };
      knopf.onclick = () => { zeigen(input.type === 'password'); input.focus(); };
      zeigen(false);
      huelle.append(input, knopf);
    });
  }
  const meldung = (el, msg, gut = false) => { const m = el.querySelector('.meldung'); m.textContent = msg; m.classList.toggle('gut', gut); };
  // Formular abschicken: Knopf sperren, Fehler anzeigen
  function absenden(el, handler) {
    el.querySelector('form').onsubmit = async e => {
      e.preventDefault();
      const knopf = el.querySelector('button.primary');
      knopf.disabled = true;
      meldung(el, '');
      try { await handler(new FormData(e.target)); } catch (err) { meldung(el, err.message); } finally { knopf.disabled = false; }
    };
  }
  const feld = (name, label, art = 'text', extra = '') =>
    `<label class="kfeld"><span>${label}</span><input name="${name}" type="${art}" ${extra}></label>`;
  const pwPruefen = (a, b) => {
    if (a.length < MIN_PW) throw new Error(`Das Passwort braucht mindestens ${MIN_PW} Zeichen.`);
    if (a !== b) throw new Error('Die beiden Passwörter stimmen nicht überein.');
  };

  // ---------- Anmeldung ----------
  let fertig;   // auflösen, sobald die Sammlung geladen ist
  function anmeldeKarte(ziel = 'app', hinweis = '') {
    const verwaltung = ziel === 'verwaltung';
    const el = karte(`<div class="zeile">${verwaltung ? 'Verwaltung' : 'Anmeldung'}</div>
      <h2>Filmdatenbank</h2>
      <form autocomplete="on">
        ${feld('name', 'Nutzer', 'text', 'autocomplete="username" autocapitalize="none" spellcheck="false" required')}
        ${feld('pw', 'Passwort', 'password', 'autocomplete="current-password" required')}
        ${verwaltung ? '' : '<label class="kbleiben"><input type="checkbox" name="bleiben"> Auf diesem Gerät angemeldet bleiben</label>'}
        <p class="meldung" role="alert">${h(hinweis)}</p>
        <div class="knoepfe"><button class="primary">${verwaltung ? 'Verwaltung öffnen' : 'Anmelden'}</button></div>
      </form>
      <div class="klinks">
        <button type="button" class="link" id="kVergessen">Passwort vergessen?</button>
        <button type="button" class="link" id="kWechsel">${verwaltung ? '← Zur Anmeldung' : 'Admin'}</button>
      </div>`);
    el.querySelector('#kVergessen').onclick = vergessenKarte;
    el.querySelector('#kWechsel').onclick = () => anmeldeKarte(verwaltung ? 'app' : 'verwaltung');
    absenden(el, async form => {
      const name = String(form.get('name')).trim().toLowerCase(), pw = String(form.get('pw'));
      meldung(el, 'Prüfe …', true);
      const { liste } = await nutzerLesen();
      const eintrag = liste.nutzer[name];
      const roh = eintrag && eintrag.passwort && await auspacken(pw, eintrag.salz, eintrag.passwort);
      if (!roh) throw new Error('Nutzer oder Passwort ist falsch.');
      if (eintrag.gesperrt) throw new Error('Dieses Konto ist gesperrt. Bitte wende dich an den Admin.');
      if (verwaltung && !eintrag.admin) throw new Error('Die Verwaltung ist nur für den Admin freigegeben.');
      sitzung = await entsperren(name, eintrag, roh);
      merken(form.get('bleiben') === 'on');
      if (eintrag.neu) return neuesPasswortKarte(true, ziel);
      weiter(ziel);
    });
  }

  // Nach erfolgreicher Anmeldung
  async function weiter(ziel) {
    if (ziel === 'verwaltung') return verwaltungKarte();
    const el = karte(`<div class="zeile">Einen Moment</div><h2>Sammlung wird geladen</h2>
      <p class="muted">Beim ersten Start auf diesem Gerät dauert es einige Sekunden.</p><p class="meldung" role="alert"></p>
      <div class="knoepfe"><button type="button" class="primary" id="kNochmal" hidden>Erneut versuchen</button></div>`);
    try {
      await sammlungLaden();
      kontoKnopf();
      ebene(false);
      fertig();
    } catch (err) {
      meldung(el, err.message);
      const knopf = el.querySelector('#kNochmal');
      knopf.hidden = false;
      knopf.onclick = () => weiter(ziel);
    }
  }

  // Erste Anmeldung mit Startpasswort bzw. „Passwort ändern“: neues Passwort und neuer Wiederherstellungscode
  function neuesPasswortKarte(pflicht, ziel = 'app') {
    const el = karte(`<div class="zeile">${pflicht ? 'Erste Anmeldung' : 'Konto'}</div><h2>Neues Passwort</h2>
      ${pflicht ? '<p class="muted">Bitte lege dein eigenes Passwort fest.</p>' : ''}
      <form>
        ${feld('pw', 'Neues Passwort', 'password', 'autocomplete="new-password" required')}
        ${feld('pw2', 'Wiederholen', 'password', 'autocomplete="new-password" required')}
        <p class="meldung" role="alert"></p>
        <div class="knoepfe"><button class="primary">Speichern</button>${pflicht ? '' : '<button type="button" id="kZurueck">Abbrechen</button>'}</div>
      </form>`);
    if (!pflicht) el.querySelector('#kZurueck').onclick = () => ebene(false);
    absenden(el, async form => {
      const pw = String(form.get('pw'));
      pwPruefen(pw, String(form.get('pw2')));
      meldung(el, 'Speichert …', true);
      const code = neuerCode();
      const p = await einpacken(pw, sitzung.roh), r = await einpacken(codeNorm(code), sitzung.roh);
      await nutzerAendern(sitzung.token, `${sitzung.name}: Passwort geändert`, liste => {
        Object.assign(liste.nutzer[sitzung.name], { salz: p.salz, passwort: p.wert, rcSalz: r.salz, wiederherstellung: r.wert, neu: false });
      });
      codeKarte(code, () => (pflicht ? weiter(ziel) : ebene(false)));
    });
  }

  function codeKarte(code, danach) {
    const el = karte(`<div class="zeile">Wichtig</div><h2>Dein Wiederherstellungscode</h2>
      <p>Damit kannst du selbst ein neues Passwort setzen, falls du deins vergisst. Schreib ihn auf oder speichere ihn
      an einem sicheren Ort – er wird nur jetzt angezeigt.</p>
      <p class="code">${h(code)}</p>
      <label class="kbleiben"><input type="checkbox" id="kNotiert"> Ich habe den Code notiert</label>
      <div class="knoepfe"><button type="button" class="primary" id="kWeiter" disabled>Weiter</button></div>`);
    el.querySelector('#kNotiert').onchange = e => { el.querySelector('#kWeiter').disabled = !e.target.checked; };
    el.querySelector('#kWeiter').onclick = danach;
  }

  function vergessenKarte() {
    const el = karte(`<div class="zeile">Passwort vergessen</div><h2>Neues Passwort setzen</h2>
      <p class="muted">Mit deinem Wiederherstellungscode. Hast du ihn nicht mehr, kann der Admin dein Passwort zurücksetzen.</p>
      <form>
        ${feld('name', 'Nutzer', 'text', 'autocomplete="username" autocapitalize="none" spellcheck="false" required')}
        ${feld('code', 'Wiederherstellungscode', 'text', 'autocapitalize="characters" spellcheck="false" placeholder="XXXX-XXXX-XXXX-XXXX-XXXX" required')}
        ${feld('pw', 'Neues Passwort', 'password', 'autocomplete="new-password" required')}
        ${feld('pw2', 'Wiederholen', 'password', 'autocomplete="new-password" required')}
        <p class="meldung" role="alert"></p>
        <div class="knoepfe"><button class="primary">Passwort setzen</button><button type="button" id="kZurueck">Zurück</button></div>
      </form>`);
    el.querySelector('#kZurueck').onclick = () => anmeldeKarte();
    absenden(el, async form => {
      const name = String(form.get('name')).trim().toLowerCase(), pw = String(form.get('pw'));
      pwPruefen(pw, String(form.get('pw2')));
      meldung(el, 'Prüfe …', true);
      const { liste } = await nutzerLesen();
      const eintrag = liste.nutzer[name];
      const roh = eintrag && eintrag.wiederherstellung && await auspacken(codeNorm(form.get('code')), eintrag.rcSalz, eintrag.wiederherstellung);
      if (!roh) throw new Error('Nutzer oder Wiederherstellungscode ist falsch.');
      if (eintrag.gesperrt) throw new Error('Dieses Konto ist gesperrt. Bitte wende dich an den Admin.');
      sitzung = await entsperren(name, eintrag, roh);
      const code = neuerCode();
      const p = await einpacken(pw, roh), r = await einpacken(codeNorm(code), roh);
      await nutzerAendern(sitzung.token, `${name}: Passwort über Wiederherstellungscode neu gesetzt`, l => {
        Object.assign(l.nutzer[name], { salz: p.salz, passwort: p.wert, rcSalz: r.salz, wiederherstellung: r.wert, neu: false });
      });
      merken(false);
      codeKarte(code, () => weiter('app'));
    });
  }

  // Ersteinrichtung: Einrichtungscode (von der Datenübernahme), eigenes Passwort, GitHub-Token
  function einrichtungKarte(name) {
    const el = karte(`<div class="zeile">Ersteinrichtung</div><h2>Willkommen, ${h(name)}</h2>
      <p class="muted">Einmalig: Einrichtungscode eingeben, dein Passwort festlegen und das GitHub-Token hinterlegen,
      mit dem die App Änderungen im Repo speichert.</p>
      <form>
        ${feld('code', 'Einrichtungscode', 'text', 'autocapitalize="characters" spellcheck="false" required')}
        ${feld('pw', 'Passwort', 'password', 'autocomplete="new-password" required')}
        ${feld('pw2', 'Wiederholen', 'password', 'autocomplete="new-password" required')}
        ${feld('token', 'GitHub-Token', 'password', 'spellcheck="false" placeholder="github_pat_…" required')}
        <details class="hilfe"><summary>So bekommst du das Token</summary>${tokenHilfe}</details>
        <p class="meldung" role="alert"></p>
        <div class="knoepfe"><button class="primary">Einrichten</button></div>
      </form>`);
    absenden(el, async form => {
      const pw = String(form.get('pw')), token = String(form.get('token')).trim();
      pwPruefen(pw, String(form.get('pw2')));
      meldung(el, 'Prüfe …', true);
      const { liste } = await nutzerLesen();
      const e = liste.nutzer[name];
      const roh = await auspacken(codeNorm(form.get('code')), e.einrichtung.salz, e.einrichtung.wert);
      if (!roh) throw new Error('Der Einrichtungscode ist falsch.');
      await ghLesen(NUTZER, token);   // Token gültig?
      const schluessel = await alsSchluessel(roh);
      const code = neuerCode();
      const p = await einpacken(pw, roh), r = await einpacken(codeNorm(code), roh);
      const tok = zuB64(await zu(schluessel, text.encode(token)));
      meldung(el, 'Speichert …', true);
      await nutzerAendern(token, `${name}: Ersteinrichtung`, l => {
        const n = l.nutzer[name];
        Object.assign(n, { salz: p.salz, passwort: p.wert, rcSalz: r.salz, wiederherstellung: r.wert, token: tok, neu: false });
        delete n.einrichtung;
      });
      sitzung = { name, admin: !!e.admin, roh, schluessel, token };
      merken(false);
      codeKarte(code, () => weiter('app'));
    });
  }
  const tokenHilfe = `<ol>
    <li>Auf GitHub anmelden und <a href="https://github.com/settings/personal-access-tokens/new" target="_blank" rel="noopener">ein neues Fine-grained Token</a> anlegen.</li>
    <li>Name z. B. „Film-Db-mobile“, Ablauf so lang wie möglich.</li>
    <li>Repository access: <b>Only select repositories</b> → <b>Film-Db-mobile</b>.</li>
    <li>Permissions → Repository permissions → <b>Contents: Read and write</b>.</li>
    <li>Token erzeugen, kopieren und hier einfügen.</li></ol>`;

  // ---------- Verwaltung (nur Admin) ----------
  async function adminSchluessel() { return sitzung.schluessel; }
  async function datenSchluesselVon(eintrag) {
    if (!eintrag.admin_kopie) return null;
    try { return await auf(await adminSchluessel(), ausB64(eintrag.admin_kopie)); } catch { return null; }
  }

  async function verwaltungKarte(hinweis = '', gut = true) {
    const el = karte(`<div class="zeile">Verwaltung</div><h2>Nutzer</h2><p class="muted">Lade …</p>`, true);
    let liste;
    try { ({ liste } = await nutzerLesen(sitzung.token)); } catch (err) { el.querySelector('p').textContent = err.message; return; }
    const zeilen = Object.entries(liste.nutzer).sort(([a], [b]) => a.localeCompare(b)).map(([name, n]) => {
      const ich = name === sitzung.name;
      const zustand = n.einrichtung ? 'Einrichtung offen' : n.gesperrt ? 'gesperrt' : n.neu ? 'Startpasswort' : 'aktiv';
      return `<tr data-name="${h(name)}"><td><b>${h(name)}</b>${n.admin ? ' <span class="muted">· Admin</span>' : ''}</td>
        <td class="${n.gesperrt ? 'danger' : 'muted'}">${zustand}</td>
        <td class="aktionen">${ich ? '<button type="button" data-tun="eigenes">Passwort ändern</button>' : `
          <button type="button" data-tun="reset">Passwort zurücksetzen</button>
          <button type="button" data-tun="sperren">${n.gesperrt ? 'Entsperren' : 'Sperren'}</button>
          <button type="button" data-tun="loeschen" class="danger">Löschen</button>`}</td></tr>`;
    }).join('');
    // Gastzugänge: alle Konten, deren Name mit „gast“ beginnt – gemeinsam an- und abschalten
    const gaeste = Object.entries(liste.nutzer).filter(([name, n]) => GAST.test(name) && !n.admin);
    const aktiv = gaeste.filter(([, n]) => !n.gesperrt).length;
    const gastBlock = gaeste.length ? `<h3>Gastzugänge</h3>
      <div class="kgast"><span class="muted">${aktiv} von ${gaeste.length} aktiv</span>
        <button type="button" data-gaeste="an"${aktiv === gaeste.length ? ' disabled' : ''}>Alle aktivieren</button>
        <button type="button" data-gaeste="aus"${aktiv === 0 ? ' disabled' : ''}>Alle deaktivieren</button></div>` : '';
    el.innerHTML = `<div class="zeile">Verwaltung</div><h2>Nutzer</h2>
      <div class="ktabelle"><table><tbody>${zeilen}</tbody></table></div>
      ${gastBlock}
      <h3>Neuer Nutzer</h3>
      <form id="kNeu" class="kreihe">
        <input name="name" placeholder="Name" autocapitalize="none" spellcheck="false" required>
        <input name="pw" type="password" placeholder="Startpasswort" autocomplete="new-password" required>
        <button class="primary">Anlegen</button>
      </form>
      <p class="muted klein">Der neue Nutzer meldet sich mit dem Startpasswort an, legt dann sein eigenes fest und bekommt
      einen Wiederherstellungscode. Jeder Nutzer hat seine eigene, leere Sammlung.</p>
      <details class="hilfe"><summary>GitHub-Token ersetzen</summary>
        <form id="kToken" class="kreihe"><input name="token" type="password" placeholder="github_pat_…" spellcheck="false" required>
        <button class="primary">Ersetzen</button></form>${tokenHilfe}</details>
      <p class="meldung${gut ? ' gut' : ''}" role="alert">${h(hinweis)}</p>
      <div class="knoepfe"><button type="button" class="primary" id="kApp">Zur Filmdatenbank</button><button type="button" id="kAbmelden">Abmelden</button></div>`;
    augen(el);
    el.querySelector('#kApp').onclick = () => (fertigGeladen ? ebene(false) : weiter('app'));
    el.querySelector('#kAbmelden').onclick = abmelden;
    const fehler = err => { meldung(el, err.message); el.querySelector('.meldung').classList.remove('gut'); };

    el.querySelectorAll('[data-gaeste]').forEach(knopf => {
      knopf.onclick = async () => {
        const an = knopf.dataset.gaeste === 'an';
        try {
          meldung(el, 'Speichert …', true);
          let anzahl = 0;
          await nutzerAendern(sitzung.token, `Verwaltung: Gastzugänge ${an ? 'aktiviert' : 'deaktiviert'}`, l => {
            for (const [name, n] of Object.entries(l.nutzer)) {
              if (GAST.test(name) && !n.admin && n.gesperrt === an) { n.gesperrt = !an; anzahl++; }
            }
          });
          verwaltungKarte(`${anzahl} Gastzugänge ${an ? 'aktiviert' : 'deaktiviert'}.`);
        } catch (err) { fehler(err); }
      };
    });

    el.querySelector('#kNeu').onsubmit = async e => {
      e.preventDefault();
      const f = new FormData(e.target);
      const name = String(f.get('name')).trim().toLowerCase(), pw = String(f.get('pw'));
      try {
        if (!NAME_OK.test(name)) throw new Error('Name: 2–30 Zeichen, nur a–z, 0–9, Punkt, Strich, Unterstrich.');
        if (pw.length < MIN_PW) throw new Error(`Das Startpasswort braucht mindestens ${MIN_PW} Zeichen.`);
        meldung(el, 'Legt an …', true);
        const roh = zufall(32), schluessel = await alsSchluessel(roh);
        const p = await einpacken(pw, roh);
        const eintrag = { admin: false, gesperrt: false, neu: true, salz: p.salz, passwort: p.wert,
          token: zuB64(await zu(schluessel, text.encode(sitzung.token))),
          admin_kopie: zuB64(await zu(await adminSchluessel(), roh)), angelegt: new Date().toISOString().slice(0, 10) };
        await nutzerAendern(sitzung.token, `Verwaltung: Nutzer ${name} angelegt`, l => {
          if (l.nutzer[name]) throw new Error(`Den Nutzer „${name}“ gibt es schon.`);
          l.nutzer[name] = eintrag;
        });
        verwaltungKarte(`Nutzer „${name}“ angelegt. Startpasswort weitergeben.`);
      } catch (err) { fehler(err); }
    };
    el.querySelector('#kToken').onsubmit = async e => {
      e.preventDefault();
      const token = String(new FormData(e.target).get('token')).trim();
      try {
        meldung(el, 'Prüfe Token …', true);
        await ghLesen(NUTZER, token);
        await nutzerAendern(token, 'Verwaltung: GitHub-Token ersetzt', async l => {
          for (const [name, n] of Object.entries(l.nutzer)) {
            const roh = name === sitzung.name ? sitzung.roh : await datenSchluesselVon(n);
            if (roh && n.token) n.token = zuB64(await zu(await alsSchluessel(roh), text.encode(token)));
          }
        });
        sitzung.token = token;
        verwaltungKarte('Token ersetzt.');
      } catch (err) { fehler(err); }
    };
    el.querySelectorAll('[data-tun]').forEach(knopf => {
      knopf.onclick = async () => {
        const name = knopf.closest('tr').dataset.name, tun = knopf.dataset.tun;
        try {
          if (tun === 'eigenes') return neuesPasswortKarte(false);
          if (tun === 'reset') {
            const pw = prompt(`Neues Startpasswort für „${name}“ (mindestens ${MIN_PW} Zeichen):`);
            if (pw === null) return;
            if (pw.length < MIN_PW) throw new Error(`Das Startpasswort braucht mindestens ${MIN_PW} Zeichen.`);
            meldung(el, 'Speichert …', true);
            await nutzerAendern(sitzung.token, `Verwaltung: Passwort von ${name} zurückgesetzt`, async l => {
              const roh = await datenSchluesselVon(l.nutzer[name]);
              if (!roh) throw new Error('Für dieses Konto liegt kein Admin-Schlüssel vor.');
              const p = await einpacken(pw, roh);
              Object.assign(l.nutzer[name], { salz: p.salz, passwort: p.wert, neu: true });
            });
            return verwaltungKarte(`Passwort von „${name}“ zurückgesetzt. Beim nächsten Anmelden legt ${name} ein eigenes fest.`);
          }
          if (tun === 'sperren') {
            let jetzt;
            await nutzerAendern(sitzung.token, `Verwaltung: ${name} gesperrt/entsperrt`, l => {
              jetzt = !l.nutzer[name].gesperrt;
              l.nutzer[name].gesperrt = jetzt;
            });
            return verwaltungKarte(`„${name}“ ist jetzt ${jetzt ? 'gesperrt' : 'entsperrt'}.`);
          }
          if (tun === 'loeschen') {
            if (!confirm(`Nutzer „${name}“ und seine ganze Sammlung endgültig löschen?`)) return;
            meldung(el, 'Löscht …', true);
            const datei = await ghLesen(`data/${name}.db`, sitzung.token);
            if (datei) await ghLoeschen(`data/${name}.db`, datei.sha, `Verwaltung: Sammlung von ${name} gelöscht`, sitzung.token);
            await nutzerAendern(sitzung.token, `Verwaltung: Nutzer ${name} gelöscht`, l => { delete l.nutzer[name]; });
            return verwaltungKarte(`„${name}“ gelöscht.`);
          }
        } catch (err) { fehler(err); }
      };
    });
  }

  // ---------- Konto-Knopf im Header ----------
  function kontoKnopf() {
    if (document.getElementById('kontoKnopf')) return;
    const kopfzeile = document.querySelector('header > div');
    const wrap = document.createElement('span');
    wrap.className = 'kontowahl';
    wrap.innerHTML = `<button type="button" id="kontoKnopf" aria-haspopup="true" aria-expanded="false" title="Konto: ${h(sitzung.name)}">
        <span class="kname">${h(sitzung.name)}</span><span id="kontoPunkt" data-zustand="ok"></span></button>
      <div class="kmenue" hidden>
        <div class="kwer">Angemeldet als <b>${h(sitzung.name)}</b></div>
        <button type="button" data-k="speichern">Jetzt speichern</button>
        <button type="button" data-k="passwort">Passwort ändern</button>
        ${sitzung.admin ? '<button type="button" data-k="verwaltung">Verwaltung</button>' : ''}
        <button type="button" data-k="abmelden">Abmelden</button>
      </div>`;
    const nav = kopfzeile.querySelector('nav');
    kopfzeile.insertBefore(wrap, nav);
    const knopf = wrap.querySelector('#kontoKnopf'), menue = wrap.querySelector('.kmenue');
    const zeigen = an => { menue.hidden = !an; knopf.setAttribute('aria-expanded', an); };
    knopf.onclick = e => {
      e.stopPropagation();
      if (knopf.querySelector('#kontoPunkt').dataset.zustand === 'fehler') return speichern();
      zeigen(menue.hidden);
    };
    document.addEventListener('click', e => { if (!wrap.contains(e.target)) zeigen(false); });
    menue.onclick = e => {
      const k = e.target.dataset.k;
      if (!k) return;
      zeigen(false);
      if (k === 'speichern') { if (aenderungen === gespeichert) aenderungen++; speichern(); }
      if (k === 'passwort') neuesPasswortKarte(false);
      if (k === 'verwaltung') verwaltungKarte();
      if (k === 'abmelden') abmelden();
    };
    anzeigen(aenderungen === gespeichert ? 'ok' : 'offen');
  }

  async function abmelden() {
    if (sitzung && aenderungen !== gespeichert) {
      karte('<div class="zeile">Abmelden</div><h2>Speichert …</h2>');
      try { await speichern(); } catch { /* Meldung steht am Konto-Knopf */ }
      if (aenderungen !== gespeichert && !confirm('Nicht alles konnte gespeichert werden. Trotzdem abmelden?')) return ebene(false);
    }
    vergessen();
    sitzung = null;
    location.hash = '';
    location.reload();
  }

  // ---------- Start ----------
  let fertigGeladen = false;
  async function start() {
    karte('<div class="zeile">Filmdatenbank</div><h2>Einen Moment …</h2>');
    let liste;
    try { ({ liste } = await nutzerLesen()); } catch (err) {
      return karte(`<div class="zeile">Fehler</div><h2>Nicht erreichbar</h2><p>${h(err.message)}</p>
        <div class="knoepfe"><button type="button" class="primary" onclick="location.reload()">Erneut versuchen</button></div>`);
    }
    const offenEinrichten = Object.entries(liste.nutzer).find(([, n]) => n.einrichtung && !n.passwort);
    if (offenEinrichten) return einrichtungKarte(offenEinrichten[0]);
    // Gemerkte Anmeldung (nur Name und Datenschlüssel; das Token wird frisch entschlüsselt)
    const alt = gemerkt();
    const eintrag = alt && liste.nutzer[alt.name];
    if (eintrag && !eintrag.gesperrt && !eintrag.neu) {
      try {
        sitzung = await entsperren(alt.name, eintrag, ausB64(alt.roh));
        return weiter('app');
      } catch { vergessen(); }
    }
    anmeldeKarte();
  }

  // Ersatz für fetch() in index.html: die Anfragen beantwortet server.py im Worker
  window.mobileFetch = async (pfad, optionen = {}) => {
    const methode = (optionen.method || 'GET').toUpperCase();
    const r = await py('api', { methode, pfad, inhalt: optionen.body || '' });
    if (r.geaendert) speichernBald(methode !== 'GET');
    return { ok: r.status < 400, status: r.status, json: async () => r.wert };
  };
  // index.html wartet hierauf, bevor es die Sammlung lädt
  window.anmelden = () => new Promise(ok => {
    fertig = () => { fertigGeladen = true; ok(); };
    start();
  });
})();
