"""Filmdatenbank - kleiner lokaler Server (nur Python-Standardbibliothek).

Start:  python server.py
Daten:  filme.db (SQLite, relationales Schema) im selben Ordner
Suche:  Wikipedia (Handlung) + Wikidata (Laufzeit, FSK, Jahr), kein API-Schluessel noetig
"""
import html
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from urllib.error import HTTPError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlparse
from urllib.request import Request, urlopen

try:
    import cloud      # gemeinsame Sammlung mit der Web-App (fehlt in der Web-App selbst)
except ImportError:
    cloud = None

BASE = Path(__file__).parent
DB = BASE / "filme.db"
BACKUP = BASE / "filme_vor_normalisierung.db"   # Sicherung der alten, flachen Datenbank
PORT = 8765
HOST = "0.0.0.0"   # auf allen Netzwerkkarten lauschen: auch von anderen Geraeten im Heimnetz erreichbar
USER_AGENT = "Filmdatenbank/1.0 (privates lokales Tool)"

WIKIPEDIA = "https://de.wikipedia.org/w/api.php"
WIKIPEDIA_EN = "https://en.wikipedia.org/w/api.php"
WIKIDATA = "https://www.wikidata.org/w/api.php"

FIELDS = ("typ", "titel", "laufzeit", "fsk", "jahr", "handlung", "quelle", "besetzung", "bewertung", "stab", "staffeln",
          "reihe", "franchise", "trailer", "rollenlinks", "staffelbewertungen", "genre", "merkliste", "synchro", "wertung")

# Wikidata: "ist ein(e)"-Werte, die eine Serie kennzeichnen
SERIES_TYPES = {"Q5398426", "Q1259759", "Q581714", "Q63952888", "Q117467246", "Q15416"}
PLOT_HEADINGS = ("handlung", "inhalt", "plot", "prämisse", "konzept")
CAST_MAX = 12
# Stab: Bezeichnung -> Wikidata-Eigenschaft, hoechstens CREW_MAX Namen je Zeile
CREW = (("Regie", "P57"), ("Drehbuch", "P58"), ("Idee", "P170"), ("Produktion", "P162"),
        ("Musik", "P86"), ("Kamera", "P344"), ("Schnitt", "P1040"))
CREW_MAX = 4
SERIES_MAX = 30   # mehr Titel gelten nicht mehr als Filmreihe
# Wikidata-Typen: Medien-Franchise, gemeinsames Universum, Film-Franchise, fiktives Universum
FRANCHISE_TYPES = {"Q196600", "Q3275581", "Q130371093", "Q559618"}
LIST_TYPES = {"Q13406463"}   # Wikimedia-Listenartikel (Bestenlisten u.ae.)
NOT_A_TITLE = {"Q7889", "Q21191270", "Q1983062"}   # Videospiel, Serienfolge, Episode
FRANCHISE_MAX = 200

TVMAZE = "https://api.tvmaze.com/singlesearch/shows"
YOUTUBE_SEARCH = "https://www.youtube.com/results"
BROWSER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"
SPARQL = "https://query.wikidata.org/sparql"
# Wikidata-Eigenschaft -> Funktion einer Person an einem Titel
PERSON_JOBS = (("P161", "Darsteller"), ("P725", "Sprecher"), ("P57", "Regie"), ("P58", "Drehbuch"), ("P170", "Idee"),
               ("P162", "Produktion"), ("P86", "Musik"), ("P344", "Kamera"), ("P1040", "Schnitt"))
# Ohne einzelne Serienfolgen (Q21191270) und Videospiele (Q7889)
PERSON_QUERY = """
SELECT ?person ?film ?label_de ?label_en ?titel (MIN(YEAR(COALESCE(?date, ?start))) AS ?jahr)
       (GROUP_CONCAT(DISTINCT ?prop; separator=",") AS ?props)
       (GROUP_CONCAT(DISTINCT ?role_de; separator=" / ") AS ?rolle_de)
       (GROUP_CONCAT(DISTINCT ?role_en; separator=" / ") AS ?rolle_en)
       (GROUP_CONCAT(DISTINCT ?role_name; separator=" / ") AS ?rolle_text) WHERE {
  hint:Query hint:optimizer "None" .
  VALUES ?name { "NAME"@de "NAME"@en "NAME"@mul }
  ?person rdfs:label ?name ; wdt:P31 wd:Q5 .
  VALUES ?p { %s }
  ?film ?p ?person ; wdt:P345 ?imdb .
  FILTER(STRSTARTS(?imdb, "tt"))
  FILTER NOT EXISTS { ?film wdt:P31 wd:Q21191270 }
  FILTER NOT EXISTS { ?film wdt:P31 wd:Q7889 }
  BIND(STRAFTER(STR(?p), "direct/") AS ?prop)
  OPTIONAL { ?film wdt:P577 ?date }
  OPTIONAL { ?film wdt:P580 ?start }
  # Rollenname: als eigenes Objekt (P453) oder als Text (P4633) an der Besetzungsangabe
  OPTIONAL {
    ?film p:P161 ?cast . ?cast ps:P161 ?person .
    OPTIONAL { ?cast pq:P453 ?role . ?role rdfs:label ?role_de FILTER(LANG(?role_de) IN ("de", "mul")) }
    OPTIONAL { ?cast pq:P453 ?role2 . ?role2 rdfs:label ?role_en FILTER(LANG(?role_en) = "en") }
    OPTIONAL { ?cast pq:P4633 ?role_name }
  }
  OPTIONAL { ?film rdfs:label ?label_de FILTER(LANG(?label_de) IN ("de", "mul")) }
  OPTIONAL { ?film rdfs:label ?label_en FILTER(LANG(?label_en) = "en") }
  OPTIONAL { ?link schema:about ?film ; schema:isPartOf <https://de.wikipedia.org/> ; schema:name ?titel }
} GROUP BY ?person ?film ?label_de ?label_en ?titel
""" % " ".join("wdt:" + prop for prop, _ in PERSON_JOBS)
franchise_lock = threading.Lock()
PEOPLE_CACHE = {}   # Wikipedia-Seite -> Personen-Objekte aus der letzten Suche
IMAGE_TYPES = {".svg": "image/svg+xml", ".ico": "image/x-icon", ".png": "image/png", ".jpg": "image/jpeg", ".webp": "image/webp"}
# Feste Genre-Liste: Genre -> Wortteile, an denen es in Wikidata-Namen und Wikipedia-Kategorien erkannt wird
GENRES = (
    ("Action", ("action", "martial-arts", "martial arts")),
    ("Abenteuer", ("abenteuer", "adventure")),
    ("Animation", ("animation", "zeichentrick", "anime", "animated")),
    ("Biografie", ("biogra", "biopic")),
    ("Dokumentation", ("dokumentar", "documentary")),
    ("Drama", ("drama",)),
    ("Familie", ("familienfilm", "kinderfilm", "family film", "children's")),
    ("Fantasy", ("fantasy",)),
    ("Historie", ("historienfilm", "historien", "historical", "monumentalfilm", "sandalenfilm", "period")),
    ("Horror", ("horror", "slasher", "splatter", "zombie", "vampirfilm")),
    ("Katastrophe", ("katastrophenfilm", "disaster")),
    ("Komödie", ("komödie", "comedy", "satire", "parodie", "sitcom")),
    ("Krieg", ("kriegsfilm", "krieg im film", "antikriegs", "war film", "war drama", "anti-war")),
    ("Krimi", ("kriminal", "krimiserie", "gangsterfilm", "mafiafilm", "heist", "film noir", "neo-noir", "crime")),
    ("Musik", ("musikfilm", "musical", "tanzfilm", "music film")),
    ("Mystery", ("mystery",)),
    ("Romanze", ("liebesfilm", "romanz", "romance", "romantic")),
    ("Science-Fiction", ("science-fiction", "science fiction", "sci-fi", "cyberpunk", "dystopie")),
    ("Sport", ("sportfilm", "boxerfilm", "sports film")),
    ("Superhelden", ("superheld", "superhero")),
    ("Thriller", ("thriller",)),
    ("Western", ("western",)),
)
# Hauptgenre: Allgemeine Angaben weichen einer praegenden, wenn beide genannt sind
GENRE_WEAK = ("Drama", "Biografie", "Historie")
GENRE_STRONG = ("Krieg", "Western", "Horror", "Science-Fiction", "Fantasy", "Komödie")
WIKITEXT_CACHE = {}
VOICE_CACHE = {}      # Name -> Synchronrollen der Person (bis zum Beenden des Servers)
FSK_CACHE = {}   # Wikidata-Objekt -> Altersfreigabe, spart wiederholte Abfragen

IDLE_SECONDS = 60
open_tabs = 0
last_tab_seen = time.monotonic()
tabs_lock = threading.Lock()


# ---------- Datenbank ----------

# Schema-Version 2: relationale Datenbank. Jede Angabe steht einmal; Tabellen verweisen ueber Nummern aufeinander.
# Schema-Version 3: zusaetzlich die Tabelle titel_genre fuer weitere (sekundaere) Genres.
# Schema-Version 4: Spalte mitwirkung.synchronsprecher fuer die deutsche Stimme einer Rolle.
# Schema-Version 5: Tabellen teilwertung (Einzelpunkte einer Bewertung) und einstellung (Gewichtung, Retrobonus).
SCHEMA_VERSION = 5
SCHEMA = """
CREATE TABLE IF NOT EXISTS genre (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS titel (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    typ TEXT NOT NULL DEFAULT 'film' CHECK (typ IN ('film', 'serie')),
    titel TEXT NOT NULL,
    jahr INTEGER,
    fsk INTEGER CHECK (fsk IS NULL OR fsk IN (0, 6, 12, 16, 18)),
    laufzeit INTEGER,
    bewertung INTEGER CHECK (bewertung IS NULL OR bewertung BETWEEN 0 AND 100),
    genre_id INTEGER REFERENCES genre(id) ON DELETE SET NULL,
    merkliste INTEGER NOT NULL DEFAULT 0 CHECK (merkliste IN (0, 1)),
    handlung TEXT,
    quelle TEXT,
    trailer TEXT,
    cover TEXT
);
CREATE TABLE IF NOT EXISTS staffel (
    titel_id INTEGER NOT NULL REFERENCES titel(id) ON DELETE CASCADE,
    nummer INTEGER NOT NULL CHECK (nummer >= 1),
    bewertung INTEGER CHECK (bewertung IS NULL OR bewertung BETWEEN 0 AND 100),
    PRIMARY KEY (titel_id, nummer)
);
CREATE TABLE IF NOT EXISTS person (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    filmografie_geladen INTEGER NOT NULL DEFAULT 0 CHECK (filmografie_geladen IN (0, 1))
);
CREATE TABLE IF NOT EXISTS mitwirkung (
    id INTEGER PRIMARY KEY,
    titel_id INTEGER NOT NULL REFERENCES titel(id) ON DELETE CASCADE,
    person_id INTEGER NOT NULL REFERENCES person(id),
    funktion TEXT NOT NULL,
    rollenname TEXT,
    rolle_wikipedia TEXT,
    position INTEGER NOT NULL,
    synchronsprecher TEXT
);
CREATE INDEX IF NOT EXISTS mitwirkung_titel ON mitwirkung(titel_id);
CREATE INDEX IF NOT EXISTS mitwirkung_person ON mitwirkung(person_id);
CREATE TABLE IF NOT EXISTS filmografie (
    person_id INTEGER NOT NULL REFERENCES person(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    werkname TEXT NOT NULL,
    jahr INTEGER,
    angabe TEXT,
    PRIMARY KEY (person_id, position)
);
CREATE TABLE IF NOT EXISTS franchise (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    wikidata_id TEXT,
    geladen INTEGER NOT NULL DEFAULT 0 CHECK (geladen IN (0, 1))
);
CREATE TABLE IF NOT EXISTS titel_franchise (
    titel_id INTEGER NOT NULL REFERENCES titel(id) ON DELETE CASCADE,
    franchise_id INTEGER NOT NULL REFERENCES franchise(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    PRIMARY KEY (titel_id, franchise_id)
);
CREATE TABLE IF NOT EXISTS franchise_werk (
    franchise_id INTEGER NOT NULL REFERENCES franchise(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    werkname TEXT NOT NULL,
    jahr INTEGER,
    PRIMARY KEY (franchise_id, position)
);
CREATE TABLE IF NOT EXISTS reihe_werk (
    titel_id INTEGER NOT NULL REFERENCES titel(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    werkname TEXT NOT NULL,
    jahr INTEGER,
    PRIMARY KEY (titel_id, position)
);
CREATE TABLE IF NOT EXISTS titel_genre (
    titel_id INTEGER NOT NULL REFERENCES titel(id) ON DELETE CASCADE,
    genre_id INTEGER NOT NULL REFERENCES genre(id) ON DELETE CASCADE,
    position INTEGER NOT NULL,
    PRIMARY KEY (titel_id, genre_id)
);
CREATE TABLE IF NOT EXISTS teilwertung (
    titel_id INTEGER NOT NULL REFERENCES titel(id) ON DELETE CASCADE,
    staffel INTEGER NOT NULL DEFAULT 0,
    kriterium TEXT NOT NULL,
    punkte INTEGER NOT NULL,
    PRIMARY KEY (titel_id, staffel, kriterium)
);
CREATE TABLE IF NOT EXISTS einstellung (
    name TEXT PRIMARY KEY,
    wert TEXT NOT NULL
);
CREATE VIEW IF NOT EXISTS titel_gesamt AS
SELECT t.*, g.name AS genre,
       (SELECT COUNT(*) FROM staffel s WHERE s.titel_id = t.id) AS staffeln,
       COALESCE((SELECT ROUND(AVG(s.bewertung)) FROM staffel s WHERE s.titel_id = t.id AND s.bewertung IS NOT NULL),
                t.bewertung) AS gesamtbewertung
FROM titel t LEFT JOIN genre g ON g.id = t.genre_id
"""
CAST = "Darsteller"   # Funktion, unter der die Besetzung in "mitwirkung" steht


# Bewertung nach Einzelpunkten: Jedes Kriterium bekommt 0-100 Punkte; die Gesamtwertung ist ihr gewichtetes Mittel.
# Gewichte und Retrobonus sind einstellbar (Tabelle einstellung); das hier sind die Vorgaben.
CRITERIA = (("schauspiel", "Schauspiel"), ("ausstattung", "Ausstattung"), ("handlung", "Handlung"),
            ("unterhaltung", "Unterhaltungswert"), ("spannung", "Spannungskurve"))
DEFAULT_WEIGHT = 20       # Prozent je Kriterium
DEFAULT_RETRO = 3         # Prozent Aufschlag auf die Gesamtwertung


def db():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")   # ohne diese Zeile prueft SQLite Fremdschluessel nicht
    return con


def init_db():
    """Legt die Tabellen an; eine aeltere, flache Datenbank wird einmalig gesichert und umgebaut."""
    con = sqlite3.connect(DB, isolation_level=None)   # Transaktion von Hand, damit der Umbau ganz oder gar nicht geschieht
    con.row_factory = sqlite3.Row
    try:
        columns = {row["name"] for row in con.execute("PRAGMA table_info(titel)")}
        if "besetzung" in columns:
            if not BACKUP.exists():
                shutil.copyfile(DB, BACKUP)
            migrate_flat(con)
        else:
            con.executescript(SCHEMA)
            # Spalten, die spaeter dazukamen, in einer bestehenden Datenbank nachtragen
            if "synchronsprecher" not in {row["name"] for row in con.execute("PRAGMA table_info(mitwirkung)")}:
                con.execute("ALTER TABLE mitwirkung ADD COLUMN synchronsprecher TEXT")
            # nur bei Bedarf schreiben: sonst aendert sich die Datei bei jedem Start (wichtig fuer den Abgleich)
            if con.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
                con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    finally:
        con.close()


def migrate_flat(con):
    """Zerlegt die alte Tabelle "titel" (Listen in Textfeldern) in die relationalen Tabellen."""
    old_version = con.execute("PRAGMA user_version").fetchone()[0]
    con.execute("PRAGMA foreign_keys = OFF")
    con.execute("BEGIN")
    try:
        tables = {row["name"] for row in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        for name in ("titel", "franchise", "person"):
            if name in tables:
                con.execute(f"ALTER TABLE {name} RENAME TO {name}_alt")
        for statement in SCHEMA.split(";"):
            if statement.strip():
                con.execute(statement)
        for row in con.execute("SELECT * FROM titel_alt ORDER BY id").fetchall():
            old = dict(row)
            data = {field: old.get(field) for field in FIELDS}
            if old_version < 1 and data["bewertung"] is not None and 1 <= data["bewertung"] <= 5:
                data["bewertung"] *= 20          # fruehere Sterne auf die Skala 0-100
            save_title(con, None, data, keep_id=old["id"])
            con.execute("UPDATE titel SET cover = ? WHERE id = ?", (old.get("cover"), old["id"]))
        if "franchise" in tables:
            for row in con.execute("SELECT * FROM franchise_alt").fetchall():
                owner = franchise_id(con, row["name"], row["qid"])
                if row["mitglieder"] is not None:
                    store_works(con, "franchise_werk", "franchise_id", owner, row["mitglieder"])
                    con.execute("UPDATE franchise SET geladen = 1 WHERE id = ?", (owner,))
        if "person" in tables:
            for row in con.execute("SELECT * FROM person_alt").fetchall():
                store_filmography(con, person_id(con, row["name"]), row["projekte"])
        for name in ("titel", "franchise", "person"):
            con.execute(f"DROP TABLE IF EXISTS {name}_alt")
        con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    con.execute("PRAGMA foreign_keys = ON")
    con.execute("VACUUM")   # den Platz der entfernten alten Tabellen freigeben


# ---------- Zeilen zerlegen und wieder zusammensetzen ----------

def parse_work(line):
    """"Titel (1999)" -> ("Titel", 1999); ohne Jahr -> ("Titel", None)."""
    match = re.match(r"^(.*?)(?:\s*\((\d{4})\))?$", line.strip())
    return match.group(1).strip(), int(match.group(2)) if match.group(2) else None


def work_line(name, year):
    return f"{name} ({year})" if year else name


def text_lines(text):
    return [line for line in (text or "").split("\n") if line.strip()]


def store_works(con, table, key, owner, text):
    """Ersetzt die Werkliste (Reihe oder Franchise) eines Besitzers durch die Zeilen des Texts."""
    con.execute(f"DELETE FROM {table} WHERE {key} = ?", (owner,))
    for position, line in enumerate(text_lines(text), 1):
        name, year = parse_work(line)
        if name:
            con.execute(f"INSERT INTO {table} ({key}, position, werkname, jahr) VALUES (?, ?, ?, ?)", (owner, position, name, year))


def works_text(con, table, key, owner):
    rows = con.execute(f"SELECT werkname, jahr FROM {table} WHERE {key} = ? ORDER BY position", (owner,))
    return "\n".join(work_line(row["werkname"], row["jahr"]) for row in rows)


def person_id(con, name):
    con.execute("INSERT OR IGNORE INTO person (name) VALUES (?)", (name,))
    return con.execute("SELECT id FROM person WHERE name = ?", (name,)).fetchone()["id"]


def franchise_id(con, name, wikidata_id=None):
    """Nummer des Franchise; legt es bei Bedarf an und ergaenzt eine noch fehlende Wikidata-Kennung."""
    con.execute("INSERT INTO franchise (name, wikidata_id) VALUES (?, ?) "
                "ON CONFLICT(name) DO UPDATE SET wikidata_id = COALESCE(franchise.wikidata_id, excluded.wikidata_id)",
                (name, wikidata_id))
    return con.execute("SELECT id FROM franchise WHERE name = ?", (name,)).fetchone()["id"]


def store_filmography(con, owner, text):
    """Zeilen "Titel (Jahr) | Funktion" als Filmografie der Person ablegen."""
    con.execute("DELETE FROM filmografie WHERE person_id = ?", (owner,))
    for position, line in enumerate(text_lines(text), 1):
        entry, _, note = line.partition(" | ")
        name, year = parse_work(entry)
        if name:
            con.execute("INSERT INTO filmografie (person_id, position, werkname, jahr, angabe) VALUES (?, ?, ?, ?, ?)",
                        (owner, position, name, year, note.strip()))
    con.execute("UPDATE person SET filmografie_geladen = 1 WHERE id = ?", (owner,))


def filmography_text(con, owner):
    rows = con.execute("SELECT werkname, jahr, angabe FROM filmografie WHERE person_id = ? ORDER BY position", (owner,))
    return "\n".join(f"{work_line(row['werkname'], row['jahr'])} | {row['angabe'] or ''}" for row in rows)


def save_title(con, item, data, keep_id=None):
    """Schreibt einen Eintrag in die relationalen Tabellen: die Zeile in "titel" und alles, was daran haengt.

    data hat die flache Form, in der die Oberflaeche Eintraege schickt (Besetzung, Stab usw. als Text).
    item ist die Nummer eines vorhandenen Eintrags oder None fuer einen neuen."""
    typ = "serie" if data.get("typ") == "serie" else "film"
    fsk = data.get("fsk") if data.get("fsk") in (0, 6, 12, 16, 18) else None
    try:
        seasons = json.loads(data.get("staffelbewertungen") or "{}")
    except (TypeError, ValueError):
        seasons = {}
    seasons = {int(n): v for n, v in seasons.items() if str(n).isdigit()} if isinstance(seasons, dict) else {}
    count = (data.get("staffeln") or 0) if typ == "serie" else 0
    seasons = {n: v for n, v in seasons.items() if 1 <= n <= count}
    # Einzelpunkte: Bei Filmen gilt Staffel 0 (der ganze Titel), bei Serien die einzelnen Staffeln.
    # Wo Einzelpunkte vorliegen, ergibt sich die Wertung aus ihnen und den eingestellten Gewichten.
    scores = part_scores(data.get("wertung"))
    scores = {n: s for n, s in scores.items() if (1 <= n <= count if typ == "serie" else n == 0)}
    cfg = rating_settings(con)
    for number, values in scores.items():
        if number:
            seasons[number] = total_score(values, cfg)
    # Gibt es Staffelbewertungen, ist die Gesamtbewertung deren Mittelwert (Sicht titel_gesamt) und wird nicht gespeichert
    rating = None if seasons else total_score(scores[0], cfg) if 0 in scores else data.get("bewertung")
    # Das erste Genre ist das Hauptgenre (titel.genre_id), alle weiteren stehen in titel_genre
    genre_refs = []
    for genre in dict.fromkeys(g.strip() for g in (data.get("genre") or "").split(",") if g.strip()):
        con.execute("INSERT OR IGNORE INTO genre (name) VALUES (?)", (genre,))
        genre_refs.append(con.execute("SELECT id FROM genre WHERE name = ?", (genre,)).fetchone()["id"])
    genre_ref = genre_refs[0] if genre_refs else None
    values = (typ, data["titel"], data.get("jahr"), fsk, data.get("laufzeit") if typ == "film" else None, rating, genre_ref,
              1 if data.get("merkliste") else 0, data.get("handlung") or "", data.get("quelle") or "", data.get("trailer") or "")
    if item is None:
        cur = con.execute("INSERT INTO titel (id, typ, titel, jahr, fsk, laufzeit, bewertung, genre_id, merkliste, handlung, quelle, trailer) "
                          "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (keep_id,) + values)
        item = cur.lastrowid
    else:
        con.execute("UPDATE titel SET typ = ?, titel = ?, jahr = ?, fsk = ?, laufzeit = ?, bewertung = ?, genre_id = ?, merkliste = ?, "
                    "handlung = ?, quelle = ?, trailer = ? WHERE id = ?", values + (item,))

    con.execute("DELETE FROM titel_genre WHERE titel_id = ?", (item,))
    for position, ref in enumerate(genre_refs[1:], 1):
        con.execute("INSERT INTO titel_genre (titel_id, genre_id, position) VALUES (?, ?, ?)", (item, ref, position))

    con.execute("DELETE FROM teilwertung WHERE titel_id = ?", (item,))
    for number, values in scores.items():
        for key, points in values.items():
            if key != "retro" or points:
                con.execute("INSERT INTO teilwertung (titel_id, staffel, kriterium, punkte) VALUES (?, ?, ?, ?)", (item, number, key, points))
    con.execute("DELETE FROM staffel WHERE titel_id = ?", (item,))
    for number in range(1, count + 1):
        con.execute("INSERT INTO staffel (titel_id, nummer, bewertung) VALUES (?, ?, ?)", (item, number, seasons.get(number)))

    # Besetzung "Name (Rolle), ..." und Stab "Funktion: Name, Name" als je eine Zeile Mitwirkung
    try:
        wiki = json.loads(data.get("rollenlinks") or "{}")
    except (TypeError, ValueError):
        wiki = {}
    voices = dict(voice_lines(data.get("synchro")))   # Darsteller -> deutsche Stimme
    con.execute("DELETE FROM mitwirkung WHERE titel_id = ?", (item,))
    position = 0
    for entry in (data.get("besetzung") or "").split(","):
        name, role = re.match(r"^(.*?)(?:\s*\((.*)\))?$", entry.strip()).groups()
        if name.strip():
            position += 1
            con.execute("INSERT INTO mitwirkung (titel_id, person_id, funktion, rollenname, rolle_wikipedia, position, synchronsprecher) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (item, person_id(con, name.strip()), CAST, role or None, wiki.get(role) if role and isinstance(wiki, dict) else None,
                         position, voices.get(name.strip())))
    for line in text_lines(data.get("stab")):
        job, colon, names = line.partition(":")
        if not colon:
            job, names = "", line
        for name in names.split(","):
            if name.strip():
                position += 1
                con.execute("INSERT INTO mitwirkung (titel_id, person_id, funktion, position) VALUES (?, ?, ?, ?)",
                            (item, person_id(con, name.strip()), job.strip(), position))

    store_works(con, "reihe_werk", "titel_id", item, data.get("reihe"))
    con.execute("DELETE FROM titel_franchise WHERE titel_id = ?", (item,))
    for position, name in enumerate(dict.fromkeys(n.strip() for n in (data.get("franchise") or "").split(",") if n.strip()), 1):
        con.execute("INSERT INTO titel_franchise (titel_id, franchise_id, position) VALUES (?, ?, ?)", (item, franchise_id(con, name), position))
    remove_orphans(con)
    return item


def voice_lines(text):
    """Zeilen "Darsteller: Sprecher" als Paare; Zeilen ohne Doppelpunkt oder ohne Namen fallen weg."""
    pairs = []
    for line in text_lines(text):
        actor, colon, voice = line.partition(":")
        if colon and actor.strip() and voice.strip():
            pairs.append((actor.strip(), voice.strip()))
    return pairs


def rating_settings(con):
    """Gewichte der Kriterien und Retrobonus - gespeicherte Einstellung, sonst die Vorgaben."""
    stored = {row["name"]: row["wert"] for row in con.execute("SELECT name, wert FROM einstellung")}
    try:
        weights = json.loads(stored.get("gewichte") or "{}")
    except ValueError:
        weights = {}
    try:
        bonus = float(stored.get("retrobonus", DEFAULT_RETRO))
    except ValueError:
        bonus = DEFAULT_RETRO
    return {
        "kriterien": [list(pair) for pair in CRITERIA],
        "gewichte": {key: weights.get(key, DEFAULT_WEIGHT) if isinstance(weights.get(key, 0), (int, float)) else DEFAULT_WEIGHT for key, _ in CRITERIA},
        "retrobonus": bonus,
    }


def total_score(scores, cfg):
    """Gesamtwertung aus den Einzelpunkten: gewichtetes Mittel, mit Retrobonus um dessen Prozentsatz erhoeht, hoechstens 100."""
    weight_sum = sum(cfg["gewichte"].values())
    if weight_sum <= 0:   # alle Gewichte 0: einfaches Mittel
        mean = sum(scores[key] for key, _ in CRITERIA) / len(CRITERIA)
    else:
        mean = sum(scores[key] * cfg["gewichte"][key] for key, _ in CRITERIA) / weight_sum
    if scores.get("retro"):
        mean *= 1 + cfg["retrobonus"] / 100
    return min(100, max(0, round(mean)))


def part_scores(raw):
    """Einzelpunkte aus dem Feld "wertung": {Staffel: {Kriterium: Punkte, "retro": 0/1}}; Staffel 0 = der ganze Titel.

    Uebernommen werden nur vollstaendige Wertungen (alle Kriterien mit Zahlen von 0 bis 100)."""
    try:
        data = json.loads(raw or "{}") if isinstance(raw, str) else raw
    except ValueError:
        data = {}
    out = {}
    for season, scores in (data.items() if isinstance(data, dict) else []):
        if str(season).isdigit() and isinstance(scores, dict) and all(isinstance(scores.get(key), (int, float)) for key, _ in CRITERIA):
            out[int(season)] = {**{key: min(100, max(0, round(scores[key]))) for key, _ in CRITERIA}, "retro": 1 if scores.get("retro") else 0}
    return out


def save_rating_settings(con, data):
    """Speichert Gewichte und Retrobonus und rechnet alle nach Einzelpunkten vergebenen Wertungen neu aus."""
    weights = data.get("gewichte") if isinstance(data.get("gewichte"), dict) else {}
    clean_weights = {}
    for key, label in CRITERIA:
        value = weights.get(key, DEFAULT_WEIGHT)
        if not isinstance(value, (int, float)) or not 0 <= value <= 1000:
            raise ValueError(f"Das Gewicht für „{label}“ muss eine Zahl von 0 bis 1000 sein.")
        clean_weights[key] = value
    if not any(clean_weights.values()):
        raise ValueError("Mindestens ein Kriterium braucht ein Gewicht über 0.")
    bonus = data.get("retrobonus", DEFAULT_RETRO)
    if not isinstance(bonus, (int, float)) or not 0 <= bonus <= 100:
        raise ValueError("Der Retrobonus muss eine Zahl von 0 bis 100 sein.")
    for name, value in (("gewichte", json.dumps(clean_weights)), ("retrobonus", str(bonus))):
        con.execute("INSERT INTO einstellung (name, wert) VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET wert = excluded.wert", (name, value))
    cfg = rating_settings(con)
    groups = {}
    for row in con.execute("SELECT titel_id, staffel, kriterium, punkte FROM teilwertung"):
        groups.setdefault((row["titel_id"], row["staffel"]), {})[row["kriterium"]] = row["punkte"]
    for (title, season), scores in groups.items():
        if all(key in scores for key, _ in CRITERIA):
            if season:
                con.execute("UPDATE staffel SET bewertung = ? WHERE titel_id = ? AND nummer = ?", (total_score(scores, cfg), title, season))
            else:
                con.execute("UPDATE titel SET bewertung = ? WHERE id = ?", (total_score(scores, cfg), title))
    return cfg


def remove_orphans(con):
    """Personen ohne Mitwirkung und ohne gespeicherte Filmografie werden nicht mehr gebraucht."""
    con.execute("DELETE FROM person WHERE filmografie_geladen = 0 AND id NOT IN (SELECT person_id FROM mitwirkung)")


def all_titles(con):
    """Alle Eintraege in der flachen Form, die die Oberflaeche erwartet - zusammengesetzt aus den Tabellen."""
    def grouped(query):
        groups = {}
        for row in con.execute(query):
            groups.setdefault(row["titel_id"], []).append(row)
        return groups

    credits = grouped("SELECT m.titel_id, m.funktion, m.rollenname, m.rolle_wikipedia, m.synchronsprecher, p.name FROM mitwirkung m "
                      "JOIN person p ON p.id = m.person_id ORDER BY m.titel_id, m.position")
    seasons = grouped("SELECT titel_id, nummer, bewertung FROM staffel WHERE bewertung IS NOT NULL ORDER BY nummer")
    series = grouped("SELECT titel_id, werkname, jahr FROM reihe_werk ORDER BY titel_id, position")
    franchises = grouped("SELECT tf.titel_id, f.name FROM titel_franchise tf JOIN franchise f ON f.id = tf.franchise_id "
                         "ORDER BY tf.titel_id, tf.position")
    more_genres = grouped("SELECT tg.titel_id, g.name FROM titel_genre tg JOIN genre g ON g.id = tg.genre_id "
                          "ORDER BY tg.titel_id, tg.position")
    parts = {}
    for row in con.execute("SELECT titel_id, staffel, kriterium, punkte FROM teilwertung"):
        parts.setdefault(row["titel_id"], {}).setdefault(str(row["staffel"]), {})[row["kriterium"]] = row["punkte"]
    out = []
    for row in con.execute("SELECT * FROM titel_gesamt ORDER BY titel COLLATE NOCASE").fetchall():
        people = credits.get(row["id"], [])
        cast = [p for p in people if p["funktion"] == CAST]
        crew = {}
        for p in people:
            if p["funktion"] != CAST:
                crew.setdefault(p["funktion"], []).append(p["name"])
        links = {p["rollenname"]: p["rolle_wikipedia"] for p in cast if p["rollenname"] and p["rolle_wikipedia"]}
        rated = {str(s["nummer"]): s["bewertung"] for s in seasons.get(row["id"], [])}
        total = row["gesamtbewertung"]
        out.append({
            "id": row["id"], "typ": row["typ"], "titel": row["titel"], "laufzeit": row["laufzeit"], "fsk": row["fsk"],
            "jahr": row["jahr"], "handlung": row["handlung"], "quelle": row["quelle"],
            "besetzung": ", ".join(f"{p['name']} ({p['rollenname']})" if p["rollenname"] else p["name"] for p in cast),
            "bewertung": None if total is None else int(total),
            "stab": "\n".join((f"{job}: " if job else "") + ", ".join(names) for job, names in crew.items()),
            "staffeln": row["staffeln"] or None,
            "reihe": "\n".join(work_line(w["werkname"], w["jahr"]) for w in series.get(row["id"], [])),
            "franchise": ", ".join(f["name"] for f in franchises.get(row["id"], [])),
            "trailer": row["trailer"], "cover": row["cover"],
            "rollenlinks": json.dumps(links, ensure_ascii=False) if links else "",
            "staffelbewertungen": json.dumps(rated, sort_keys=True) if rated else "",
            # Hauptgenre zuerst, danach die weiteren Genres
            "genre": ", ".join(([row["genre"]] if row["genre"] else []) + [g["name"] for g in more_genres.get(row["id"], [])]),
            "merkliste": row["merkliste"],
            "synchro": "\n".join(f"{p['name']}: {p['synchronsprecher']}" for p in cast if p["synchronsprecher"]),
            "wertung": json.dumps(parts[row["id"]], sort_keys=True) if row["id"] in parts else "",
        })
    return out


def clean(data):
    """Eingabe aus dem Browser auf die bekannten Felder und Typen reduzieren."""
    def num(key):
        value = data.get(key)
        try:
            return int(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None

    titel = str(data.get("titel") or "").strip()
    if not titel:
        raise ValueError("Titel fehlt")
    typ = "serie" if data.get("typ") == "serie" else "film"
    rating = None if num("bewertung") is None else min(max(num("bewertung"), 0), 100)   # 0-100

    # Serien: Bewertung je Staffel; die Gesamtbewertung ist deren Mittelwert
    seasons = {}
    try:
        raw = json.loads(data.get("staffelbewertungen") or "{}")
    except (TypeError, ValueError):
        raw = {}
    if typ == "serie" and isinstance(raw, dict):
        for number, value in raw.items():
            if str(number).isdigit() and isinstance(value, (int, float)) and 1 <= int(number) <= (num("staffeln") or 999):
                seasons[str(int(number))] = min(max(round(value), 0), 100)
    if seasons:
        rating = round(sum(seasons.values()) / len(seasons))
    return {
        "typ": typ,
        "staffelbewertungen": json.dumps(seasons, sort_keys=True) if seasons else "",
        "wertung": json.dumps({str(n): v for n, v in part_scores(data.get("wertung")).items()}, sort_keys=True),
        # das erste Genre ist das Hauptgenre, weitere sind sekundaer; jedes hoechstens einmal
        "genre": ", ".join(dict.fromkeys(g.strip() for g in str(data.get("genre") or "").split(",") if g.strip())),
        # Ankreuzfeld: der Browser schickt "on", gespeicherte Eintraege tragen 1
        "merkliste": 1 if str(data.get("merkliste") or "").lower() in ("1", "on", "true") else 0,
        "titel": titel,
        "laufzeit": num("laufzeit"),
        "staffeln": num("staffeln"),
        "reihe": str(data.get("reihe") or "").strip(),
        "franchise": str(data.get("franchise") or "").strip(),
        "trailer": youtube_id(str(data.get("trailer") or "")),
        "rollenlinks": str(data.get("rollenlinks") or "").strip(),
        "synchro": "\n".join(f"{actor}: {voice}" for actor, voice in voice_lines(str(data.get("synchro") or ""))),
        "fsk": num("fsk"),
        "jahr": num("jahr"),
        "handlung": str(data.get("handlung") or "").strip(),
        "quelle": str(data.get("quelle") or "").strip(),
        "besetzung": str(data.get("besetzung") or "").strip(),
        "stab": str(data.get("stab") or "").strip(),
        "bewertung": rating,
    }


# ---------- Internetsuche ----------

REQUEST_GAP = 0.2            # Sekunden zwischen zwei Anfragen an Wikipedia/Wikidata
request_lock = threading.Lock()
next_request = 0.0


def pace():
    """Staffelt die Anfragen: Jede bekommt einen eigenen Zeitpunkt im Abstand von REQUEST_GAP.

    Ein Schwall gleichzeitiger Anfragen loest bei Wikipedia die Drosselung aus (Fehler 429) - und die kostet
    dann mehrere Sekunden Wartezeit. Der kleine feste Abstand ist deshalb unterm Strich schneller."""
    global next_request
    with request_lock:
        now = time.monotonic()
        slot = max(now, next_request)
        next_request = slot + REQUEST_GAP
    if slot > now:
        time.sleep(slot - now)


def fetch_json(url, params):
    req = Request(url + "?" + urlencode(params), headers={"User-Agent": USER_AGENT})
    for attempt in range(2):
        pace()
        try:
            with urlopen(req, timeout=12) as res:
                return json.load(res)
        except HTTPError as err:
            # Wikipedia drosselt bei vielen Anfragen kurz hintereinander: einmal abwarten
            wait = int(err.headers.get("Retry-After") or 5)
            if err.code != 429 or attempt or wait > 20:
                if err.code == 429:
                    raise ValueError("Wikipedia ist gerade überlastet – bitte kurz warten und erneut suchen.")
                raise
            time.sleep(wait + 1)


def claim_values(entity, prop):
    out = []
    for claim in entity.get("claims", {}).get(prop, []):
        snak = claim.get("mainsnak", {})
        if snak.get("snaktype") == "value":
            out.append(snak["datavalue"]["value"])
    return out


def first_year(entity, *props):
    for prop in props:
        years = []
        for value in claim_values(entity, prop):
            match = re.match(r"[+-](\d{4})", value.get("time", ""))
            if match:
                years.append(int(match.group(1)))
        if years:
            return min(years)
    return None


def runtime_minutes(entity):
    for value in claim_values(entity, "P2047"):
        try:
            amount = float(value["amount"])
        except (KeyError, ValueError):
            continue
        unit = value.get("unit", "")
        if unit.endswith("Q11574"):      # Sekunden
            amount /= 60
        elif unit.endswith("Q25235"):    # Stunden
            amount *= 60
        return round(amount)
    return None


def season_count(entity):
    for value in claim_values(entity, "P2437"):
        try:
            return round(float(value["amount"]))
        except (KeyError, ValueError):
            continue
    return None


SEARCH_CACHE = {}   # Suchtext -> Treffer; beim Tippen und Korrigieren kommt dieselbe Suche oft mehrmals


def search(query):
    """Wie find_titles, aber eine schon gestellte Suche wird aus dem Speicher beantwortet."""
    key = query.strip().lower()
    if key not in SEARCH_CACHE:
        if len(SEARCH_CACHE) > 200:
            SEARCH_CACHE.clear()
        SEARCH_CACHE[key] = find_titles(query)
    return SEARCH_CACHE[key]


def find_titles(query):
    """Sucht in der deutschen Wikipedia und liefert nur Filme/Serien mit ihren Eckdaten."""
    data = fetch_json(WIKIPEDIA, {
        "action": "query", "format": "json", "generator": "search",
        "gsrsearch": query, "gsrlimit": 15,
        "prop": "pageprops", "ppprop": "wikibase_item",
    })
    pages = sorted(data.get("query", {}).get("pages", {}).values(), key=lambda p: p.get("index", 0))
    page_by_qid = {}
    for page in pages:
        qid = page.get("pageprops", {}).get("wikibase_item")
        if qid:
            page_by_qid[qid] = page["title"]
    if not page_by_qid:
        return []

    entities = fetch_json(WIKIDATA, {
        "action": "wbgetentities", "format": "json", "ids": "|".join(page_by_qid),
        "props": "claims|descriptions", "languages": "de",
    }).get("entities", {})

    results, fsk_ids = [], set()
    for qid, page in page_by_qid.items():
        entity = entities.get(qid, {})
        # Filme und Serien haben eine IMDb-Kennung der Form "tt..." (Personen: "nm...")
        if not any(str(v).startswith("tt") for v in claim_values(entity, "P345")):
            continue
        kinds = {v.get("id") for v in claim_values(entity, "P31")}
        is_series = bool(kinds & SERIES_TYPES) or bool(claim_values(entity, "P2437"))
        fsk_id = next((v.get("id") for v in claim_values(entity, "P1981")), None)
        person_ids = lambda prop, limit: [v.get("id") for v in claim_values(entity, prop)][:limit]
        PEOPLE_CACHE[page] = {
            "besetzung": person_ids("P161", CAST_MAX),
            "stab": {label: person_ids(prop, CREW_MAX) for label, prop in CREW},
            "qid": qid,
            "reihe": person_ids("P179", 5),                                # "Teil der Reihe"
            "franchise": person_ids("P8345", 2) + person_ids("P1434", 2),  # Franchise / fiktives Universum
            "nachbarn": person_ids("P155", 2) + person_ids("P156", 2),     # "folgt auf" / "gefolgt von"
            "genre": person_ids("P136", 8),
        }
        if fsk_id:
            fsk_ids.add(fsk_id)
        results.append({
            "seite": page,
            "titel": re.sub(r"\s*\([^)]*\)$", "", page),
            "typ": "serie" if is_series else "film",
            "jahr": first_year(entity, "P580", "P577") if is_series else first_year(entity, "P577", "P580"),
            "laufzeit": runtime_minutes(entity),
            "staffeln": season_count(entity),
            "fsk": fsk_id,
            "beschreibung": entity.get("descriptions", {}).get("de", {}).get("value", ""),
            "quelle": "https://de.wikipedia.org/wiki/" + page.replace(" ", "_"),
        })

    # FSK ist in Wikidata ein eigenes Objekt ("FSK 12") - Zahl aus dem Namen lesen
    unknown = fsk_ids - FSK_CACHE.keys()
    if unknown:
        labels = fetch_json(WIKIDATA, {
            "action": "wbgetentities", "format": "json", "ids": "|".join(unknown),
            "props": "labels", "languages": "de|mul|en",
        }).get("entities", {})
        for fid, ent in labels.items():
            FSK_CACHE[fid] = None
            for lang in ("de", "mul", "en"):
                match = re.search(r"\d+", ent.get("labels", {}).get(lang, {}).get("value", ""))
                if match:
                    FSK_CACHE[fid] = int(match.group())
                    break
    for result in results:
        result["fsk"] = FSK_CACHE.get(result["fsk"])
    return results


def franchise_and_series(found):
    """Franchise-Namen (z. B. "Marvel Cinematic Universe") und die weiteren Titel der Reihe.

    Wikidata fuehrt Franchises teils als eigene Angabe, teils unter "Teil der Reihe";
    deshalb entscheidet der Typ des Ziels, was Franchise und was Filmreihe ist."""
    targets = list(dict.fromkeys(found["franchise"] + found["reihe"]))
    if not targets:
        return {"franchise": "", "reihe": series(found, [])}
    try:
        entities = fetch_json(WIKIDATA, {
            "action": "wbgetentities", "format": "json", "ids": "|".join(targets),
            "props": "labels|claims", "languages": "de|mul|en",
        }).get("entities", {})
    except ValueError:
        return {"franchise": "", "reihe": ""}
    kinds = {qid: {v.get("id") for v in claim_values(entities.get(qid, {}), "P31")} for qid in targets}
    # Reihen, die in der Sammlung schon als Franchise gefuehrt werden (etwa von Hand eingetragen: James Bond), bleiben Franchise
    with db() as con:
        known = {row["wikidata_id"] for row in con.execute("SELECT wikidata_id FROM franchise WHERE wikidata_id IS NOT NULL")}
    names = []
    for qid in targets:
        if qid in found["franchise"] or kinds[qid] & FRANCHISE_TYPES or qid in known:
            labels = entities.get(qid, {}).get("labels", {})
            name = (labels.get("de") or labels.get("mul") or labels.get("en") or {}).get("value")
            if name and name.replace(",", "") not in names:
                names.append(name.replace(",", ""))
                with db() as con:
                    franchise_id(con, names[-1], qid)
    # Eigentliche Filmreihen zuerst, reine Franchises zuletzt; Listenartikel gar nicht
    candidates = [q for q in found["reihe"] if not kinds[q] & LIST_TYPES]
    candidates.sort(key=lambda q: bool(kinds[q] & FRANCHISE_TYPES))
    return {"franchise": ", ".join(names), "reihe": series(found, candidates)}


def franchise_members(name):
    """Alle Filme und Serien eines Franchise, chronologisch, eine Zeile "Titel (Jahr)" je Titel.

    Wird beim ersten Aufruf bei Wikidata geholt und danach aus der Tabelle franchise_werk geliefert."""
    with franchise_lock:
        with db() as con:
            row = con.execute("SELECT id, wikidata_id, geladen FROM franchise WHERE name = ?", (name,)).fetchone()
            if not row or not row["wikidata_id"] or row["geladen"]:
                return works_text(con, "franchise_werk", "franchise_id", row["id"]) if row else ""
        qid, ids = row["wikidata_id"], []
        for offset in range(0, FRANCHISE_MAX, 50):
            result = fetch_json(WIKIDATA, {
                "action": "query", "format": "json", "list": "search", "srlimit": 50, "sroffset": offset,
                "srsearch": f"haswbstatement:P179={qid}|P8345={qid}|P1434={qid}",
            }).get("query", {})
            ids += [hit["title"] for hit in result.get("search", [])]
            if len(ids) >= result.get("searchinfo", {}).get("totalhits", 0):
                break
            time.sleep(1.5)
        rows = set()
        for start in range(0, len(ids), 50):
            time.sleep(1.5)
            entities = fetch_json(WIKIDATA, {
                "action": "wbgetentities", "format": "json", "ids": "|".join(ids[start:start + 50]),
                "props": "labels|claims|sitelinks", "sitefilter": "dewiki", "languages": "de|mul|en",
            }).get("entities", {})
            for entity in entities.values():
                kinds = {v.get("id") for v in claim_values(entity, "P31")}
                if kinds & NOT_A_TITLE or not any(str(v).startswith("tt") for v in claim_values(entity, "P345")):
                    continue
                labels = entity.get("labels", {})
                title = entity.get("sitelinks", {}).get("dewiki", {}).get("title") \
                    or (labels.get("de") or labels.get("mul") or labels.get("en") or {}).get("value")
                if title:
                    rows.add((first_year(entity, "P577", "P580") or 9999, re.sub(r"\s*\([^)]*\)$", "", title)))
        text = "\n".join(f"{title} ({year})" if year != 9999 else title for year, title in sorted(rows))
        with db() as con:
            store_works(con, "franchise_werk", "franchise_id", row["id"], text)
            con.execute("UPDATE franchise SET geladen = 1 WHERE id = ?", (row["id"],))
        return text


def youtube_id(value):
    """Video-ID aus einem YouTube-Link (oder die ID selbst); sonst leer."""
    match = re.search(r"(?:v=|youtu\.be/|embed/|shorts/)([\w-]{11})", value) or re.fullmatch(r"\s*([\w-]{11})\s*", value)
    return match.group(1) if match else ""


def tvmaze_cover(names, year):
    """Serienplakat von TVmaze; das Startjahr muss passen, damit keine gleichnamige Serie erwischt wird."""
    for name in dict.fromkeys(n for n in names if n):
        try:
            show = fetch_json(TVMAZE, {"q": name})
        except HTTPError:      # 404: nichts gefunden
            continue
        premiered = int((show.get("premiered") or "0")[:4] or 0)
        if year and premiered and abs(premiered - year) > 1:
            continue
        image = (show.get("image") or {}).get("medium", "")
        if image:
            return image.replace("http://", "https://")
    return ""


def find_cover(item):
    """Adresse des Plakats: Serien von TVmaze, sonst aus dem englischen bzw. deutschen Wikipedia-Artikel."""
    with db() as con:
        row = con.execute("SELECT typ, titel, jahr, quelle, cover FROM titel WHERE id = ?", (item,)).fetchone()
    if not row:
        raise ValueError("Eintrag nicht gefunden")
    if row["cover"]:
        return "" if row["cover"] == "-" else row["cover"]
    page = unquote(row["quelle"].rsplit("/wiki/", 1)[1]).replace("_", " ") if "/wiki/" in (row["quelle"] or "") else ""

    def image(api, title):
        pages = fetch_json(api, {
            "action": "query", "format": "json", "titles": title, "redirects": 1,
            "prop": "pageimages", "piprop": "thumbnail", "pithumbsize": 400, "pilicense": "any",
        }).get("query", {}).get("pages", {})
        return next(iter(pages.values()), {}).get("thumbnail", {}).get("source", "")

    english = ""
    if page:
        links = fetch_json(WIKIPEDIA, {
            "action": "query", "format": "json", "titles": page, "redirects": 1,
            "prop": "langlinks", "lllang": "en",
        }).get("query", {}).get("pages", {})
        english = next(iter(links.values()), {}).get("langlinks", [{}])[0].get("*", "")
    cover = ""
    if row["typ"] == "serie":
        # Originaltitel zuerst, dann der deutsche Titel mit und ohne Untertitel
        original = re.sub(r"\s*\([^)]*\)$", "", english)
        cover = tvmaze_cover([original, row["titel"], row["titel"].split(" – ")[0]], row["jahr"])
    if not cover and page:
        cover = (image(WIKIPEDIA_EN, english) if english else "") or image(WIKIPEDIA, page)
    with db() as con:
        con.execute("UPDATE titel SET cover = ? WHERE id = ?", (cover or "-", item))
    return cover


def find_trailer(item):
    """YouTube-Trailer zu einem Eintrag: gespeicherte ID oder erster passender Suchtreffer."""
    with db() as con:
        row = con.execute("SELECT typ, titel, jahr, trailer FROM titel WHERE id = ?", (item,)).fetchone()
    if not row:
        raise ValueError("Eintrag nicht gefunden")
    if row["trailer"]:
        return row["trailer"]
    words = [row["titel"], str(row["jahr"] or ""), "Serie" if row["typ"] == "serie" else "", "Trailer deutsch"]
    req = Request(YOUTUBE_SEARCH + "?" + urlencode({"hl": "de", "gl": "DE", "search_query": " ".join(w for w in words if w)}),
                  headers={"User-Agent": BROWSER_AGENT, "Accept-Language": "de-DE,de;q=0.9", "Cookie": "SOCS=CAI"})
    try:
        with urlopen(req, timeout=15) as res:
            page = res.read().decode("utf-8", "replace")
    except OSError as err:
        raise ValueError(f"YouTube-Suche fehlgeschlagen: {err}")
    hits = re.findall(r'"videoRenderer":\{"videoId":"([\w-]{11})".*?"title":\{"runs":\[\{"text":"(.*?)"\}', page)
    video = next((vid for vid, title in hits[:8] if "trailer" in title.lower()), hits[0][0] if hits else "")
    if video:
        with db() as con:
            con.execute("UPDATE titel SET trailer = ? WHERE id = ?", (video, item))
    return video


def filmography(name):
    """Alle Filme und Serien einer Person, chronologisch: "Titel (Jahr) | Darsteller, Regie".

    Eine einzige Abfrage beim Wikidata-Abfragedienst; das Ergebnis wird in der Datenbank behalten."""
    with db() as con:
        row = con.execute("SELECT id, filmografie_geladen FROM person WHERE name = ?", (name,)).fetchone()
        if row and row["filmografie_geladen"]:
            return filmography_text(con, row["id"])
    quoted = name.replace("\\", "").replace('"', "")
    data = fetch_json(SPARQL, {"format": "json", "query": PERSON_QUERY.replace("NAME", quoted)})
    by_person = {}
    for binding in data.get("results", {}).get("bindings", []):
        value = lambda key: binding.get(key, {}).get("value", "")
        title = re.sub(r"\s*\([^)]*\)$", "", value("titel") or value("label_de") or value("label_en"))
        jobs = [label for prop, label in PERSON_JOBS if prop in value("props").split(",")]
        role = value("rolle_de") or value("rolle_text") or value("rolle_en")
        if role and "Darsteller" in jobs:
            jobs[jobs.index("Darsteller")] = "als " + role.replace("|", "/")
        year = int(value("jahr")) if value("jahr") else 9999
        if title:
            by_person.setdefault(value("person"), set()).add((year, title, ", ".join(jobs)))
    # Bei Namensvettern die Person mit den meisten Titeln nehmen
    rows = sorted(max(by_person.values(), key=len)) if by_person else []
    text = "\n".join(f"{title} ({year}) | {jobs}" if year != 9999 else f"{title} | {jobs}"
                     for year, title, jobs in rows)
    if text:   # leere Ergebnisse nicht festschreiben, beim naechsten Mal neu versuchen
        with db() as con:
            store_filmography(con, person_id(con, name), text)
    return text


def dubbing_roles(name):
    """Synchronrollen einer Person aus ihrem Wikipedia-Artikel: Zeilen "Titel (Jahr) | fuer Darsteller als Rolle".

    Sprecherinnen und Sprecher fuehren dort einen Abschnitt "Synchronrollen", gegliedert nach Darstellern
    (fett gesetzte Zwischenzeile) oder als einfache Liste "Jahr: Titel - Darsteller als Rolle"."""
    if name in VOICE_CACHE:
        return VOICE_CACHE[name]
    try:
        text = article_wikitext(name)
        if "{{Begriffsklärung" in text:   # Namensvettern: den Artikel der Sprecherin oder des Schauspielers nehmen
            other = re.search(r"\[\[(%s \([^\]|]*(?:sprecher|Schauspieler)[^\]|]*\))" % re.escape(name), text)
            text = article_wikitext(other.group(1)) if other else ""
    except ValueError:
        return ""   # gedrosselt: nicht merken, beim naechsten Mal neu versuchen
    section = re.search(r"^==[^=\n]*(?:Synchron|Sprechrollen)[^=\n]*==\s*$(.*?)(?=^==[^=]|\Z)", text, flags=re.S | re.M)
    rows, actor, skip = [], None, False
    other = re.compile(r"^(?:Sonstige|Weitere|Andere|Diverse|Filme|Serien)\b", re.I)
    for raw in section.group(1).splitlines() if section else []:
        line = re.sub(r"^\s*\|\s*liste\s*=\s*|^\{\{Mehrspaltige Liste\s*\|\s*liste\s*=\s*", "", raw).strip()
        head = re.match(r"^=+\s*(.*?)\s*=+$", line) or re.match(r"^(?:'{3}(.+)'{3}|;(.+))$", line)
        if head:
            # Zwischenzeile: Ueberschrift oder fett gesetzter Name - die folgenden Zeilen gehoeren zu diesem Darsteller
            label = re.sub(r"^Für\s+", "", plain(next(g for g in head.groups() if g))).strip(" :")
            skip = bool(re.search(r"Videospiel|Hörspiel|Hörbuch|Computerspiel", label))
            actor = None if other.match(label) or not label else label
            continue
        item = re.match(r"^\*+\s*(\d{4})[^:]{0,12}:\s*(.+)$", line)
        if skip or not item:
            continue
        year, rest = item.group(1), item.group(2)
        text = plain(rest)
        role_first = re.match(r"^(.*?)\s*\bals (.+?) in (.+)$", text)
        if role_first and (not role_first.group(1) or re.search(r"\bin\s+(?:''|\[\[)", rest)):
            # "Darsteller als Rolle in Titel" bzw. unter einem Darstellernamen "als Rolle in Titel"
            who, role, title = role_first.groups()
            note = f"für {who or actor} als {role}" if who or actor else f"als {role}"
        else:
            # "Titel - Darsteller als Rolle" bzw. unter einem Darstellernamen "Titel als Rolle"
            link = re.match(r"^(?:'')?\[\[(?:[^\]|]*\|)?([^\]]*)\]\](.*)$", rest)
            if link:
                title, tail = link.group(1), plain(link.group(2))
            elif " – " in text and " als " in text.rpartition(" – ")[2]:
                title, _, tail = text.rpartition(" – ")
            else:
                title, found, tail = text.partition(" als ")
                tail = found + tail
            # Zusaetze wie "(1969)" oder "(Fernsehserie)" und den Gedankenstrich vor dem Darsteller weglassen
            tail = re.sub(r"^\s*(?:\([^)]*\))?\s*[–-]?\s*", "", tail).strip(" .")
            if actor:
                note = f"für {actor} {tail if not tail or tail.startswith('als ') else 'als ' + tail}".strip() if not tail.startswith("für ") else tail
            else:
                note = tail if not tail or tail.startswith(("als ", "für ")) else "für " + tail
        title = re.sub(r"^für\s+|\s*[(\[][^)\]]*[)\]]\s*$", "", plain(title)).replace("|", "/").strip()
        entry = f"{title} ({year}) | {note}"
        if title and all(entry != known for _, _, known in rows):   # doppelt genannte Rollen nur einmal
            rows.append((int(year), len(rows), entry))
    VOICE_CACHE[name] = "\n".join(line for _, _, line in sorted(rows))
    return VOICE_CACHE[name]


def series(found, candidates):
    """Weitere Titel derselben Reihe, chronologisch, eine Zeile "Titel (Jahr)" je Titel."""
    def load(ids):
        return fetch_json(WIKIDATA, {
            "action": "wbgetentities", "format": "json", "ids": "|".join(ids[:50]),
            "props": "labels|claims|sitelinks", "sitefilter": "dewiki", "languages": "de|mul|en",
        }).get("entities", {})

    try:
        members = {}
        for series_id in candidates:
            result = fetch_json(WIKIDATA, {
                "action": "query", "format": "json", "list": "search", "srlimit": 50,
                "srsearch": "haswbstatement:P179=" + series_id,
            }).get("query", {})
            # Sehr grosse "Reihen" sind Bestenlisten o.ae., keine Filmreihe
            if result.get("searchinfo", {}).get("totalhits", 0) > SERIES_MAX:
                continue
            ids = [hit["title"] for hit in result.get("search", []) if hit["title"] != found["qid"]]
            if ids:
                members = load(ids)
                break
        if not members:
            # Keine Reihe hinterlegt: der Kette Vorgaenger/Nachfolger folgen
            seen, frontier = {found["qid"]}, list(found["nachbarn"])
            for _ in range(5):
                frontier = [i for i in dict.fromkeys(frontier) if i not in seen]
                if not frontier:
                    break
                seen.update(frontier)
                loaded = load(frontier)
                members.update(loaded)
                frontier = [v.get("id") for ent in loaded.values()
                            for prop in ("P155", "P156") for v in claim_values(ent, prop)]
    except ValueError:
        return ""   # gedrosselt: Reihe bleibt leer, der Rest wird trotzdem geliefert

    rows = []
    for entity in members.values():
        if not any(str(v).startswith("tt") for v in claim_values(entity, "P345")):
            continue
        labels = entity.get("labels", {})
        name = entity.get("sitelinks", {}).get("dewiki", {}).get("title") \
            or (labels.get("de") or labels.get("mul") or labels.get("en") or {}).get("value")
        if name:
            year = first_year(entity, "P577", "P580")
            rows.append((year or 9999, re.sub(r"\s*\([^)]*\)$", "", name)))
    return "\n".join(f"{name} ({year})" if year != 9999 else name for year, name in sorted(set(rows)))


def plain(wikitext):
    """Wiki-Auszeichnung entfernen: Links, Vorlagen, Einzelnachweise, Kursivschrift."""
    text = re.sub(r"<ref[^>]*/>|<ref.*?</ref>|<!--.*?-->", "", wikitext, flags=re.S)
    text = re.sub(r"\{\{PersonZelle\|([^|{}]*)\|([^|{}]*)[^{}]*\}\}", r"\1 \2", text)   # Vorname|Nachname
    text = re.sub(r"\{\{[^{}]*\}\}", "", text)
    text = re.sub(r"\[\[(?:[^\]|]*\|)?([^\]]*)\]\]", r"\1", text)
    text = re.sub(r"<br\s*/?>", " / ", text)   # mehrere Angaben in einer Tabellenzelle
    text = re.sub(r"<[^>]+>|'{2,}", "", text)
    text = html.unescape(text).replace("­", "")   # &shy; u.ae.
    return re.sub(r"\s+", " ", text).strip()


def cast_entry(name, role):
    """Ein Eintrag "Name (Rolle)"; Kommas und Klammern wuerden die Liste zerlegen."""
    name = re.sub(r"\s*\([^)]*\)", "", name).strip().replace(",", "")   # Zusaetze wie "(jung)" weglassen
    role = role.strip().replace(",", " /").replace("(", "[").replace(")", "]")
    return (f"{name} ({role})" if role else name) if name else None


def wiki_tables(wikitext):
    """Alle Tabellen eines Artikels als Listen von Zeilen; jede Zeile ist eine Liste von Zellentexten."""
    for table in re.finditer(r"\{\|(.*?)\n\|\}", wikitext, flags=re.S):
        rows, carry = [], {}   # carry: Spalte -> (restliche Zeilen, Text) fuer rowspan-Zellen
        # Einzelnachweise vorab entfernen: ihr name="..." saehe sonst wie ein Zellenattribut aus
        body = re.sub(r"<ref[^>]*/>|<ref.*?</ref>|<!--.*?-->", "", table.group(1), flags=re.S)
        for raw in re.split(r"\n\|-[^\n]*", body):
            cells = []
            for line in raw.splitlines():
                if line[:1] in ("|", "!") and not line.startswith("|+"):
                    for cell in re.split(r"\|\||!!", line[1:]):
                        # Attribute wie "rowspan=2 |" vor dem eigentlichen Inhalt abtrennen
                        attrs, bar, rest = cell.partition("|")
                        has_attrs = bar and "=" in attrs and "[[" not in attrs
                        span = re.search(r'rowspan\s*=\s*"?(\d+)', attrs) if has_attrs else None
                        cells.append((plain(rest if has_attrs else cell), int(span.group(1)) if span else 1))
            if not cells:
                continue
            row = []
            for text, span in cells:
                while carry.get(len(row), (0,))[0] > 0:
                    left, kept = carry[len(row)]
                    carry[len(row)] = (left - 1, kept)
                    row.append(kept)
                if span > 1:
                    carry[len(row)] = (span - 1, text)
                row.append(text)
            while carry.get(len(row), (0,))[0] > 0:
                left, kept = carry[len(row)]
                carry[len(row)] = (left - 1, kept)
                row.append(kept)
            rows.append(row)
        if rows:
            yield rows


def tables_cast(wikitext):
    """Erste Tabelle mit den Spalten Rolle und Darsteller als Liste "Name (Rolle)"."""
    for rows in wiki_tables(wikitext):
        head = [cell.lower() for cell in rows[0]]
        role_col = next((i for i, c in enumerate(head) if c.startswith("rolle")), None)
        actor_col = next((i for i, c in enumerate(head) if c.startswith(("darsteller", "schauspieler"))), None)
        if role_col is None or actor_col is None:
            continue
        cast = [cast_entry(row[actor_col], row[role_col]) for row in rows[1:] if len(row) > max(role_col, actor_col)]
        cast = [entry for entry in cast if entry]
        if cast:
            return cast
    return []


def table_cast(wikitext):
    """Rolle/Darsteller aus dem Abschnitt "Besetzung ..." (ueblich bei Serien).

    Grosse Serien lagern die Tabelle in einen eigenen Artikel "Liste der Darsteller ..." aus."""
    section = re.search(r"^==+[^\n]*Besetzung[^\n]*==+\s*$(.*?)(?=^==[^=]|\Z)", wikitext, flags=re.S | re.M)
    if not section:
        return []
    cast = tables_cast(section.group(1))
    link = CAST_LIST.search(section.group(1))
    if not cast and link:
        try:
            cast = tables_cast(article_wikitext(link.group(1).strip()))
        except ValueError:
            return []
    return cast


# Verweis auf einen ausgelagerten Artikel "Liste der Darsteller ..."
CAST_LIST = re.compile(r"\{\{(?:Hauptartikel\|\s*|:)(Liste der Darsteller[^}|]*)")


def dubbing(page, cast):
    """Deutsche Synchronsprecher der Besetzung: Zeilen "Darsteller: Sprecher".

    Wikipedia fuehrt sie als Tabelle mit den Spalten Rolle, Darsteller und Synchronsprecher - im Abschnitt
    "Synchronisation" oder gleich in der Besetzungstabelle. Fehlt eine solche Tabelle, bleibt das Ergebnis leer."""
    norm = lambda text: " ".join(re.sub(r"\s*\([^)]*\)|[^\w\s]", " ", text.lower()).split())
    try:
        texts = [article_wikitext(page)]
        link = CAST_LIST.search(texts[0])
        if link:
            texts.append(article_wikitext(link.group(1).strip()))
    except ValueError:
        return ""
    by_actor, by_role = {}, {}
    for text in texts:
        for rows in wiki_tables(text):
            head = [cell.lower() for cell in rows[0]]
            voice_col = next((i for i, c in enumerate(head) if "synchron" in c or c.startswith("sprecher")
                              or (c.startswith("deutsch") and ("sprecher" in c or "stimme" in c))), None)
            actor_col = next((i for i, c in enumerate(head) if c.startswith(("darsteller", "schauspieler", "original"))), None)
            role_col = next((i for i, c in enumerate(head) if c.startswith(("rolle", "figur"))), None)
            if voice_col is None or voice_col in (actor_col, role_col) or (actor_col is None and role_col is None):
                continue
            for row in rows[1:]:
                voice = re.sub(r"\s*\([^)]*\)", "", row[voice_col]).strip(" /") if len(row) > voice_col else ""
                if not voice or len(voice) > 80 or voice in ("–", "-", "—"):
                    continue
                if actor_col is not None and len(row) > actor_col:
                    by_actor.setdefault(norm(row[actor_col]), voice)
                if role_col is not None and len(row) > role_col:
                    by_role.setdefault(norm(row[role_col]), voice)
    lines = []
    for entry in cast.split(","):
        name, role = re.match(r"^(.*?)(?:\s*\((.*)\))?$", entry.strip()).groups()
        voice = by_actor.get(norm(name)) or (by_role.get(norm(role)) if role else None)
        if name.strip() and voice and norm(voice) != norm(name):
            lines.append(f"{name.strip()}: {voice}")
    return "\n".join(lines)


def article_wikitext(page):
    """Quelltext eines Wikipedia-Artikels; die zuletzt geholten bleiben kurz im Speicher."""
    if page not in WIKITEXT_CACHE:
        if len(WIKITEXT_CACHE) > 20:
            WIKITEXT_CACHE.clear()
        data = fetch_json(WIKIPEDIA, {
            "action": "parse", "format": "json", "page": page, "prop": "wikitext", "redirects": 1,
        })
        WIKITEXT_CACHE[page] = data.get("parse", {}).get("wikitext", {}).get("*", "")
    return WIKITEXT_CACHE[page]


def find_role_links(page, cast):
    """Rollen, die reale Personen sind: JSON {Rollenname: Wikipedia-Artikel}.

    Eine Rolle zaehlt, wenn der Filmartikel auf einen Artikel dieses Namens verlinkt
    und dieser Artikel laut Wikidata einen Menschen beschreibt."""
    norm = lambda text: " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())
    wikitext = article_wikitext(page)
    linked = {}
    for target, label in re.findall(r"\[\[([^\]|#]+)(?:#[^\]|]*)?(?:\|([^\]]*))?\]\]", wikitext):
        for name in (label or target, re.sub(r"\s*\([^)]*\)$", "", target)):
            if len(norm(name).split()) >= 2:      # nur volle Namen, keine einzelnen Vornamen
                linked.setdefault(norm(name), target.strip())
    roles, actors = [], set()
    for entry in cast.split(","):
        match = re.match(r"^(.*?)\s*\((.*)\)$", entry.strip())
        if match:
            actors.add(norm(match.group(1)))
            roles.append(match.group(2))
    candidates = {}
    for role in roles:
        hits = [key for key in linked if key not in actors and f" {key} " in f" {norm(role)} "]
        if hits:
            candidates[role] = linked[max(hits, key=len)]
    if not candidates:
        return ""
    result = fetch_json(WIKIPEDIA, {
        "action": "query", "format": "json", "titles": "|".join(list(dict.fromkeys(candidates.values()))[:50]),
        "redirects": 1, "prop": "pageprops", "ppprop": "wikibase_item",
    }).get("query", {})
    moved = {step["from"]: step["to"] for key in ("normalized", "redirects") for step in result.get(key, [])}
    qid_of = {p["title"]: p.get("pageprops", {}).get("wikibase_item") for p in result.get("pages", {}).values()}

    def final(title):
        for _ in range(3):
            title = moved.get(title, title)
        return title

    qids = [q for q in qid_of.values() if q]
    entities = fetch_json(WIKIDATA, {
        "action": "wbgetentities", "format": "json", "ids": "|".join(qids), "props": "claims",
    }).get("entities", {}) if qids else {}
    human = {q for q, ent in entities.items() if any(v.get("id") == "Q5" for v in claim_values(ent, "P31"))}
    links = {role: final(target) for role, target in candidates.items() if qid_of.get(final(target)) in human}
    return json.dumps(links, ensure_ascii=False) if links else ""


def role_links(page, cast):
    """Wie find_role_links, aber bei gedrosseltem Abruf einfach ohne Verlinkung."""
    try:
        return find_role_links(page, cast)
    except ValueError:
        return ""


def infobox_cast(page):
    """Besetzung mit Rollennamen aus dem Wikipedia-Artikel: "Name (Rolle), ...".

    Filme fuehren sie in der Infobox, Serien meist als Tabelle im Artikel."""
    try:
        wikitext = article_wikitext(page)
    except ValueError:
        return ""
    cast = []
    block = re.search(r"\|\s*Besetzung\s*=(.*?)(?=\n\s*\|\s*[\wÄÖÜäöü-]+\s*=|\n\}\})", wikitext, flags=re.S)
    for line in block.group(1).splitlines() if block else []:
        if line.lstrip().startswith("*"):
            name, _, role = plain(line.lstrip("* ")).partition(":")
            cast.append(cast_entry(name, role))
    cast = [entry for entry in cast if entry] or table_cast(wikitext)
    return ", ".join(cast[:CAST_MAX])


def genre_names(labels):
    """Genre-Bezeichnungen aus Wikidata und Wikipedia-Kategorien auf die feste Genre-Liste abbilden."""
    found = []
    for label in labels:
        text = label.lower()
        for genre, words in GENRES:
            if genre not in found and any(word in text for word in words):
                found.append(genre)
    return [main_genre(found)] if found else []


def main_genre(found):
    """Das eine Hauptgenre aus den erkannten Genres (in der Reihenfolge ihrer Nennung)."""
    if "Superhelden" in found:
        return "Superhelden"
    first = found[0]
    if first in GENRE_WEAK:
        strong = next((genre for genre in found if genre in GENRE_STRONG), None)
        if strong:
            return strong
        if first != "Drama" and "Krimi" in found:
            return "Krimi"
    return first


def article_categories(page):
    """Kategorien des deutschen Wikipedia-Artikels (z. B. "Actionfilm", "Thriller")."""
    try:
        return re.findall(r"\[\[Kategorie:([^\]|]+)", article_wikitext(page))
    except ValueError:
        return []


def entity_names(ids):
    """Namen zu Wikidata-Kennungen - deutsch, ersatzweise englisch: {Kennung: Name}."""
    if not ids:
        return {}
    entities = fetch_json(WIKIDATA, {
        "action": "wbgetentities", "format": "json", "ids": "|".join(list(dict.fromkeys(ids))[:50]),
        "props": "labels", "languages": "de|mul|en",
    }).get("entities", {})
    names = {}
    for qid, entity in entities.items():
        labels = entity.get("labels", {})
        name = (labels.get("de") or labels.get("mul") or labels.get("en") or {}).get("value")
        if name:
            names[qid] = name
    return names


# Die Angaben zu einem Suchtreffer kommen in Teilen, damit die Maske sich Stueck fuer Stueck fuellt.
DETAIL_PARTS = ("handlung", "besetzung", "stab", "reihe")


def details_part(page, part):
    """Ein Teil der Angaben zu einem Suchtreffer: Handlung | Besetzung mit Synchronsprechern | Stab und Genre | Reihe."""
    if part == "handlung":
        return {"handlung": plot(page)}
    found = PEOPLE_CACHE.get(page)   # was search zu dieser Seite abgelegt hat; fehlt nach einem Neustart
    if part == "besetzung":
        cast = infobox_cast(page)
        if not cast and found:
            names = entity_names(found["besetzung"])
            cast = ", ".join(names[qid] for qid in found["besetzung"] if qid in names)
        return {"besetzung": cast, "rollenlinks": role_links(page, cast), "synchro": dubbing(page, cast)}
    if part == "stab":
        if not found:
            return {"stab": "", "genre": ""}
        names = entity_names(found["genre"] + [qid for group in found["stab"].values() for qid in group])
        crew = [(label, ", ".join(names[qid] for qid in group if qid in names)) for label, group in found["stab"].items()]
        return {
            "stab": "\n".join(f"{label}: {value}" for label, value in crew if value),
            "genre": ", ".join(genre_names([names[qid] for qid in found["genre"] if qid in names] + article_categories(page))),
        }
    if part == "reihe":
        return franchise_and_series(found) if found else {"reihe": "", "franchise": ""}
    raise ValueError("Unbekannter Teil.")


def people(page):
    """Besetzung, Stab, Genre und Reihe eines Suchtreffers in einem Stueck (alle Teile ausser der Handlung)."""
    out = {}
    for part in DETAIL_PARTS[1:]:
        out.update(details_part(page, part))
    return out


def plot(page):
    """Abschnitt "Handlung" des Wikipedia-Artikels, ersatzweise die Einleitung."""
    data = fetch_json(WIKIPEDIA, {
        "action": "query", "format": "json", "prop": "extracts", "explaintext": 1,
        "exsectionformat": "wiki", "redirects": 1, "titles": page,
    })
    text = next(iter(data.get("query", {}).get("pages", {}).values()), {}).get("extract", "")
    parts = re.split(r"^==([^=].*?)==\s*$", text, flags=re.M)
    chosen = parts[0]
    for heading, body in zip(parts[1::2], parts[2::2]):
        if heading.strip().lower().startswith(PLOT_HEADINGS) and body.strip():
            chosen = body
            break
    chosen = re.sub(r"^=+.*?=+\s*$", "", chosen, flags=re.M)   # Unterueberschriften entfernen
    chosen = re.sub(r"\n{2,}", "\n\n", chosen).strip()
    return chosen


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, status, body, content_type="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        length = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(length) or b"{}")

    def item_id(self):
        match = re.fullmatch(r"/api/titel/(\d+)", urlparse(self.path).path)
        return int(match.group(1)) if match else None

    def keep_alive(self):
        """Dauerverbindung zum offenen Tab; reisst sie ab, gilt der Tab als geschlossen."""
        global open_tabs, last_tab_seen
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        with tabs_lock:
            open_tabs += 1
        try:
            while True:
                self.wfile.write(b": ping\n\n")
                self.wfile.flush()
                time.sleep(2)
        except OSError:
            pass
        finally:
            with tabs_lock:
                open_tabs -= 1
                last_tab_seen = time.monotonic()

    def handle_api(self, action):
        try:
            action()
        except ValueError as err:
            self.send(400, {"fehler": str(err)})
        except Exception as err:  # Netzwerkfehler u.ae. als lesbare Meldung an den Browser
            self.send(502, {"fehler": f"{type(err).__name__}: {err}"})

    def do_GET(self):
        url = urlparse(self.path)
        query = parse_qs(url.query)
        if url.path in ("/", "/index.html"):
            self.send(200, (BASE / "index.html").read_bytes(), "text/html; charset=utf-8")
        elif url.path.startswith("/images/"):
            # Bilder und Icons: nur Dateien direkt aus dem Ordner images
            image = BASE / "images" / Path(unquote(url.path)).name
            kind = IMAGE_TYPES.get(image.suffix.lower())
            if kind and image.is_file():
                self.send(200, image.read_bytes(), kind)
            else:
                self.send(404, {"fehler": "Nicht gefunden"})
        elif url.path == "/api/titel":
            if cloud:
                cloud.pruefen_wenn_faellig()   # neuer Stand aus der Web-App?
            with db() as con:
                self.send(200, all_titles(con))
        elif url.path == "/api/einstellungen":
            with db() as con:
                self.send(200, rating_settings(con))
        elif url.path == "/api/verbindung":
            self.keep_alive()
        elif url.path == "/api/suche":
            self.handle_api(lambda: self.send(200, search(query.get("q", [""])[0].strip())))
        elif url.path == "/api/cover":
            cover_item = query.get("id", ["0"])[0]
            self.handle_api(lambda: self.send(200, {"cover": find_cover(int(cover_item)) if cover_item.isdigit() else ""}))
        elif url.path == "/api/trailer":
            item = query.get("id", ["0"])[0]
            self.handle_api(lambda: self.send(200, {"trailer": find_trailer(int(item)) if item.isdigit() else ""}))
        elif url.path == "/api/person":
            person = query.get("name", [""])[0].strip()
            self.handle_api(lambda: self.send(200, {"projekte": filmography(person) if person else "",
                                                    "synchron": dubbing_roles(person) if person else ""}))
        elif url.path == "/api/franchise":
            name = query.get("name", [""])[0]
            self.handle_api(lambda: self.send(200, {"mitglieder": franchise_members(name)}))
        elif url.path == "/api/details":
            page, part = query.get("seite", [""])[0], query.get("teil", [""])[0]
            # mit "teil" nur dieser Teil (die Maske holt sie nacheinander), ohne alles auf einmal
            self.handle_api(lambda: self.send(200, details_part(page, part) if part else {"handlung": plot(page), **people(page)}))
        else:
            self.send(404, {"fehler": "Nicht gefunden"})

    def do_POST(self):
        if urlparse(self.path).path != "/api/titel":
            return self.send(404, {"fehler": "Nicht gefunden"})

        def create():
            data = clean(self.body())
            with db() as con:
                item = save_title(con, None, data)
            self.send(201, {"id": item, **data})
            list_pdf_later()
        self.handle_api(create)

    def do_PUT(self):
        if urlparse(self.path).path == "/api/einstellungen":
            def settings():
                with db() as con:
                    cfg = save_rating_settings(con, self.body())
                self.send(200, cfg)
                list_pdf_later()   # die Wertungen koennen sich geaendert haben
            return self.handle_api(settings)
        item = self.item_id()
        if item is None:
            return self.send(404, {"fehler": "Nicht gefunden"})

        def update():
            data = clean(self.body())
            with db() as con:
                if not con.execute("SELECT 1 FROM titel WHERE id = ?", (item,)).fetchone():
                    raise ValueError("Eintrag nicht gefunden")
                # Anderer Wikipedia-Artikel: das Plakat beim naechsten Mal neu suchen
                con.execute("UPDATE titel SET cover = NULL WHERE id = ? AND coalesce(quelle, '') <> ?", (item, data["quelle"]))
                save_title(con, item, data)
            self.send(200, {"id": item, **data})
            list_pdf_later()
        self.handle_api(update)

    def do_DELETE(self):
        item = self.item_id()
        if item is None:
            return self.send(404, {"fehler": "Nicht gefunden"})
        with db() as con:
            con.execute("DELETE FROM titel WHERE id = ?", [item])   # Staffeln, Mitwirkungen usw. gehen per CASCADE mit
            remove_orphans(con)
        self.send(200, {"ok": True})
        list_pdf_later()


LIST_SCRIPT = BASE / "dokumentation_erzeugen" / "sendungsliste_erzeugen.py"
LIST_PDF = BASE / "dokumentation" / "Sendungsliste" / "Alle_Sendungen.pdf"
list_timer = None


def list_pdf_later(delay=8):
    """Laesst die Sendungsliste (PDF) neu erzeugen - kurz nach der letzten Aenderung, damit mehrere
    Aenderungen hintereinander nur einen Druck ausloesen. Fehlt das Skript, geschieht nichts."""
    global list_timer
    if cloud:
        cloud.spaeter_hochladen()   # Aenderung auch in die Web-App

    def run():
        try:
            subprocess.run([sys.executable, str(LIST_SCRIPT)], cwd=str(LIST_SCRIPT.parent), timeout=180,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.SubprocessError):
            pass   # die Liste ist ein Zusatz; ein fehlgeschlagener Druck darf den Server nicht stoeren

    if not LIST_SCRIPT.exists():
        return
    if list_timer:
        list_timer.cancel()
    list_timer = threading.Timer(delay, run)
    list_timer.daemon = True
    list_timer.start()


def trailer_nachholen():
    """Fehlende Trailer im Hintergrund suchen - etwa fuer Eintraege aus der Web-App, die YouTube nicht durchsuchen kann."""
    with db() as con:
        offen = [row["id"] for row in con.execute("SELECT id FROM titel WHERE coalesce(trailer, '') = '' ORDER BY id DESC")]
    gefunden = 0
    for item in offen:
        try:
            gefunden += bool(find_trailer(item))
        except Exception:
            pass
        time.sleep(1)
    if gefunden and cloud:
        cloud.log(f"{gefunden} Trailer nachgetragen")
        cloud.spaeter_hochladen()


def watchdog():
    """Beendet den Server, wenn IDLE_SECONDS lang kein Tab mehr offen war."""
    while True:
        time.sleep(5)
        with tabs_lock:
            idle = open_tabs == 0 and time.monotonic() - last_tab_seen > IDLE_SECONDS
        if idle:
            if cloud and cloud.eingerichtet():
                cloud.sicher_abgleichen("Beenden")
            os._exit(0)


def lan_address():
    """IP-Adresse dieses Rechners im Heimnetz (ohne dass dabei etwas gesendet wird)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
        try:
            probe.connect(("192.168.0.1", 9))
            return probe.getsockname()[0]
        except OSError:
            return None


if __name__ == "__main__":
    address = f"http://127.0.0.1:{PORT}"   # der eigene Browser geht immer ueber diesen Rechner selbst
    # Unter Windows liesse sich der Port sonst von einem zweiten Start doppelt belegen
    ThreadingHTTPServer.allow_reuse_address = False
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError:
        # Laeuft bereits: nur den Browser oeffnen
        if "--no-browser" not in sys.argv:
            webbrowser.open(address)
        sys.exit(0)
    init_db()
    if cloud and cloud.eingerichtet():
        cloud.nach_dem_holen = list_pdf_later
        cloud.sicher_abgleichen("Start")
        threading.Thread(target=trailer_nachholen, daemon=True).start()
    lan = lan_address()
    print(f"Filmdatenbank laeuft auf {address}" + (f", im Heimnetz unter http://{lan}:{PORT}" if lan else "")
          + "  (Beenden mit Strg+C)")
    threading.Thread(target=watchdog, daemon=True).start()
    # Sendungsliste nachziehen, falls die Datenbank neuer ist als das PDF (etwa nach einem Absturz oder einer Sicherung)
    if not LIST_PDF.exists() or LIST_PDF.stat().st_mtime < DB.stat().st_mtime:
        list_pdf_later(2)
    if "--no-browser" not in sys.argv:
        threading.Timer(0.5, webbrowser.open, [address]).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if cloud and cloud.eingerichtet():
            cloud.sicher_abgleichen("Beenden")
