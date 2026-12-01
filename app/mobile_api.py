"""Film-Db-mobile: server.py im Browser (Pyodide, im Web Worker).

server.py bleibt unveraendert. Dieses Modul ersetzt nur, was es im Browser nicht gibt:
- Netzwerk: urlopen laeuft ueber synchrones XMLHttpRequest (im Worker erlaubt). Wikipedia/Wikidata
  brauchen dafuer den Parameter origin=* und statt User-Agent den Kopf Api-User-Agent.
- Warten: time.sleep wartet aktiv (im Browser gibt es kein blockierendes Schlafen).
- Datenbank: eine gemeinsame Verbindung; an ihrem Aenderungszaehler sieht die Seite, ob gespeichert werden muss.
- Anfragen: handle() verteilt sie wie Handler in server.py auf dieselben Funktionen.
"""
import email.message
import json
import re
import sqlite3
import sys
import time
import types
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

import js

# Module, die server.py importiert, die es im Browser aber nicht (sinnvoll) gibt
for _name in ("webbrowser",):
    try:
        __import__(_name)
    except ImportError:
        sys.modules[_name] = types.ModuleType(_name)

import server   # noqa: E402

AGENT = "Film-Db-mobile/1.0 (privates Tool; https://github.com/svenhebding/Film-Db-mobile)"
WIKIMEDIA = re.compile(r"^https://([a-z-]+\.)?(wikipedia|wikidata)\.org/w/api\.php")


# ---------- Netzwerk ----------

class Antwort:
    def __init__(self, text, status, headers):
        self._data, self.status, self.headers = text.encode("utf-8"), status, headers

    def read(self, *args):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def kopfzeilen(xhr):
    msg = email.message.Message()
    for line in (xhr.getAllResponseHeaders() or "").split("\r\n"):
        if ":" in line:
            key, value = line.split(":", 1)
            msg[key.strip()] = value.strip()
    return msg


def urlopen(req, timeout=None):
    url = req.full_url if hasattr(req, "full_url") else str(req)
    xhr = js.XMLHttpRequest.new()
    if WIKIMEDIA.match(url):
        url += ("&" if "?" in url else "?") + "origin=*"
        xhr.open("GET", url, False)
        xhr.setRequestHeader("Api-User-Agent", AGENT)
    else:
        xhr.open("GET", url, False)
    if "query.wikidata.org" in url:
        xhr.setRequestHeader("Accept", "application/sparql-results+json")
    try:
        xhr.send()
    except Exception as err:   # Netzwerkfehler oder CORS-Sperre (z. B. YouTube)
        raise URLError(f"nicht erreichbar: {urlparse(url).netloc}") from err
    if xhr.status == 0:
        raise URLError(f"nicht erreichbar: {urlparse(url).netloc}")
    headers = kopfzeilen(xhr)
    if xhr.status >= 400:
        raise HTTPError(url, xhr.status, xhr.statusText, headers, None)
    return Antwort(xhr.responseText or "", xhr.status, headers)


def sleep(seconds):
    ende = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < ende:
        pass


server.urlopen = urlopen
server.time = types.SimpleNamespace(**{k: getattr(time, k) for k in dir(time) if not k.startswith("_")})
server.time.sleep = sleep


# ---------- Datenbank ----------

verbindung = None


def db():
    global verbindung
    if verbindung is None:
        verbindung = sqlite3.connect(server.DB)
        verbindung.row_factory = sqlite3.Row
        verbindung.execute("PRAGMA foreign_keys = ON")
    return verbindung


server.db = db


def oeffnen():
    """Nach dem Schreiben von filme.db durch die Seite: Schema pruefen bzw. anlegen. True = neu angelegt."""
    global verbindung
    if verbindung is not None:
        verbindung.close()
        verbindung = None
    neu = not server.DB.exists() or server.DB.stat().st_size == 0
    server.init_db()
    return neu


def schliessen():
    """Vor dem Auslesen der Datei: alles festschreiben."""
    global verbindung
    if verbindung is not None:
        verbindung.commit()
        verbindung.close()
        verbindung = None


# ---------- Anfragen ----------

class NichtGefunden(Exception):
    pass


def _get(url):
    query = parse_qs(url.query)
    q = lambda key, default="": query.get(key, [default])[0]   # noqa: E731
    path = url.path
    if path == "/api/titel":
        return server.all_titles(db())
    if path == "/api/einstellungen":
        return server.rating_settings(db())
    if path == "/api/suche":
        return server.search(q("q").strip())
    if path == "/api/cover":
        item = q("id", "0")
        return {"cover": server.find_cover(int(item)) if item.isdigit() else ""}
    if path == "/api/trailer":
        item = q("id", "0")
        return {"trailer": server.find_trailer(int(item)) if item.isdigit() else ""}
    if path == "/api/person":
        name = q("name").strip()
        return {"projekte": server.filmography(name) if name else "", "synchron": server.dubbing_roles(name) if name else ""}
    if path == "/api/franchise":
        return {"mitglieder": server.franchise_members(q("name"))}
    if path == "/api/details":
        page, part = q("seite"), q("teil")
        return server.details_part(page, part) if part else {"handlung": server.plot(page), **server.people(page)}
    raise NichtGefunden


def _write(method, url, body):
    con = db()
    item = re.fullmatch(r"/api/titel/(\d+)", url.path)
    if method == "POST" and url.path == "/api/titel":
        data = server.clean(body)
        with con:
            new_id = server.save_title(con, None, data)
        return 201, {"id": new_id, **data}
    if method == "PUT" and url.path == "/api/einstellungen":
        with con:
            return 200, server.save_rating_settings(con, body)
    if method == "PUT" and item:
        item = int(item.group(1))
        data = server.clean(body)
        with con:
            if not con.execute("SELECT 1 FROM titel WHERE id = ?", (item,)).fetchone():
                raise ValueError("Eintrag nicht gefunden")
            con.execute("UPDATE titel SET cover = NULL WHERE id = ? AND coalesce(quelle, '') <> ?", (item, data["quelle"]))
            server.save_title(con, item, data)
        return 200, {"id": item, **data}
    if method == "DELETE" and item:
        with con:
            con.execute("DELETE FROM titel WHERE id = ?", [int(item.group(1))])
            server.remove_orphans(con)
        return 200, {"ok": True}
    raise NichtGefunden


def handle(method, path, body_json):
    """Liefert JSON-Text: [Status, Antwort, geaendert]."""
    url = urlparse(path)
    con = db()
    vorher = con.total_changes
    try:
        if method == "GET":
            status, result = 200, _get(url)
        else:
            status, result = _write(method, url, json.loads(body_json or "{}"))
    except NichtGefunden:
        status, result = 404, {"fehler": "Nicht gefunden"}
    except ValueError as err:
        status, result = 400, {"fehler": str(err)}
    except Exception as err:   # Netzwerkfehler u.ae. als lesbare Meldung, wie in server.py
        status, result = 502, {"fehler": f"{type(err).__name__}: {err}"}
    if con.in_transaction:
        con.commit()
    return json.dumps([status, result, db().total_changes != vorher], ensure_ascii=False)
