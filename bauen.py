"""Baut Film-Db-mobile aus der Desktop-Filmdatenbank (Nachbarordner ../filmdatenbank).

- index.html: die Oberflaeche der Desktop-Version mit wenigen Eingriffen (Anmeldung vor dem Laden,
  Anfragen an den Python-Worker statt an den Server, keine Dauerverbindung).
- app/server.py: unveraendert kopiert; im Browser angepasst durch app/mobile_api.py.
- images/: Icons.

Nach Aenderungen an der Desktop-Version:  python bauen.py  und dann committen und pushen.
"""
import hashlib
import shutil
import sys
from pathlib import Path

HIER = Path(__file__).parent
QUELLE = HIER.parent / "filmdatenbank"

EINGRIFFE = (   # (gesucht, ersetzt) - jede Stelle muss genau einmal vorkommen
    ('<meta name="viewport" content="width=device-width, initial-scale=1">',
     '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'
     '<link rel="manifest" href="manifest.webmanifest">\n'
     '<meta name="apple-mobile-web-app-capable" content="yes">\n'
     '<meta name="mobile-web-app-capable" content="yes">\n'
     '<meta name="apple-mobile-web-app-status-bar-style" content="black">\n'
     '<meta name="apple-mobile-web-app-title" content="Filme">'),
    ('<link rel="icon" type="image/svg+xml" href="images/favicon.svg">',
     '<link rel="icon" type="image/svg+xml" href="images/favicon.svg">\n'
     '<link rel="apple-touch-icon" href="images/filmdatenbank.png">\n'
     '<meta name="theme-color" content="#0c0c0c">'),
    ("<title>Filmdatenbank (lokal)</title>", "<title>Filmdatenbank (mobil)</title>"),
    ("</style>\n</head>", '</style>\n<link rel="stylesheet" href="mobile.css?{stand}">\n</head>'),
    ('<main id="app"></main>\n\n<script>', '<main id="app"></main>\n\n<script src="mobile.js?{stand}"></script>\n<script>'),
    ("const res = await fetch(path, options);", "const res = await mobileFetch(path, options);   // Film-Db-mobile: server.py im Worker"),
    ("// Dauerverbindung: solange sie steht, weiss der Server, dass der Tab offen ist\nnew EventSource('/api/verbindung');\n", ""),
    ("load().then(route).catch(err => { app.innerHTML = `<p class=\"danger\">Server nicht erreichbar: ${esc(err.message)}</p>`; });",
     "anmelden().then(load).then(route).catch(err => { app.innerHTML = `<p class=\"danger\">Sammlung nicht ladbar: ${esc(err.message)}</p>`; });"),
)


def main():
    html = (QUELLE / "index.html").read_text(encoding="utf-8")
    server = (QUELLE / "server.py").read_bytes()
    eigene = b"".join((HIER / p).read_bytes() for p in ("mobile.js", "mobile.css", "worker.js", "app/mobile_api.py"))
    stand = "v=" + hashlib.sha1(html.encode() + server + eigene).hexdigest()[:10]
    for alt, neu in EINGRIFFE:
        if html.count(alt) != 1:
            sys.exit(f"index.html hat sich geaendert, Stelle nicht (eindeutig) gefunden:\n{alt[:120]}")
        html = html.replace(alt, neu.replace("{stand}", stand))
    (HIER / "index.html").write_text(html, encoding="utf-8")
    (HIER / "app").mkdir(exist_ok=True)
    (HIER / "app" / "server.py").write_bytes(server)
    (HIER / "images").mkdir(exist_ok=True)
    for bild in (QUELLE / "images").iterdir():
        if bild.is_file():
            shutil.copy2(bild, HIER / "images" / bild.name)
    (HIER / ".nojekyll").touch()
    print("gebaut,", stand)


if __name__ == "__main__":
    main()
