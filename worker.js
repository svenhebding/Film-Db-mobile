// Film-Db-mobile: führt server.py mit Pyodide (Python im Browser) aus.
// Die Seite schickt Nachrichten { id, typ, ... } und bekommt { id, ok, wert | fehler } zurück.
importScripts('https://cdn.jsdelivr.net/pyodide/v0.26.4/full/pyodide.js');

const DB = '/app/filme.db';
let py = null;
let api = null;

const bereit = (async () => {
  py = await loadPyodide();
  await py.loadPackage('sqlite3');
  py.FS.mkdirTree('/app');
  const stand = self.location.search;   // Version der Seite, damit nach einem Update nichts Altes aus dem Cache kommt
  for (const datei of ['server.py', 'mobile_api.py']) {
    const res = await fetch('app/' + datei + stand, { cache: 'no-cache' });
    if (!res.ok) throw new Error(`app/${datei} nicht ladbar (${res.status})`);
    py.FS.writeFile('/app/' + datei, await res.text());
  }
  py.runPython("import sys\nsys.path.insert(0, '/app')");
  api = py.pyimport('mobile_api');
})();

const aufgaben = {
  // Datenbank des angemeldeten Nutzers übernehmen; ohne Daten wird sie neu angelegt
  async oeffnen({ daten }) {
    api.schliessen();
    if (daten) py.FS.writeFile(DB, daten);
    else if (py.FS.analyzePath(DB).exists) py.FS.unlink(DB);
    return api.oeffnen();
  },
  async api({ methode, pfad, inhalt }) {
    const [status, wert, geaendert] = JSON.parse(api.handle(methode, pfad, inhalt || ''));
    return { status, wert, geaendert };
  },
  // Datei zum Speichern auslesen
  async exportieren() {
    api.schliessen();
    return py.FS.readFile(DB);
  },
  async schliessen() {
    api.schliessen();
    if (py.FS.analyzePath(DB).exists) py.FS.unlink(DB);
    return true;
  },
};

// Nacheinander abarbeiten: Python läuft hier in einem einzigen Thread
let kette = Promise.resolve();
self.onmessage = ({ data }) => {
  kette = kette.then(async () => {
    try {
      await bereit;
      const wert = await aufgaben[data.typ](data);
      const transfer = wert instanceof Uint8Array ? [wert.buffer] : [];
      self.postMessage({ id: data.id, ok: true, wert }, transfer);
    } catch (err) {
      self.postMessage({ id: data.id, ok: false, fehler: String(err && err.message || err) });
    }
  });
};
