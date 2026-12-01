# Film-Db-mobile

Die Filmdatenbank als Webanwendung, die überall im Browser läuft: **https://svenhebding.github.io/Film-Db-mobile/**

- Ohne Anmeldung geht es nicht weiter. Jeder Nutzer hat seine eigene Sammlung.
- Die Sammlungen liegen **verschlüsselt** in `data/` (AES-256-GCM, Schlüssel aus Passwort bzw. Wiederherstellungscode
  per PBKDF2). Ohne Passwort ist nichts davon lesbar, obwohl das Repo öffentlich ist.
- Gespeichert wird als Commit in dieses Repo, über ein GitHub-Token, das ebenfalls verschlüsselt in `data/nutzer.json` liegt.
- Suche, Details, Besetzung usw. kommen wie in der Desktop-Version von Wikipedia/Wikidata: `app/server.py` läuft
  unverändert im Browser (Pyodide im Web Worker), `app/mobile_api.py` ersetzt Netzwerk und Datenbankzugriff.

## Gemeinsam mit der PC-Version

Die Desktop-Filmdatenbank (`../filmdatenbank`) kann dieselbe Sammlung nutzen: einmalig dort `python cloud.py`
ausführen (Nutzer und Passwort der Web-App). Danach holt sie beim Start den Web-Stand, lädt eigene Änderungen
hoch und trägt fehlende Trailer nach (die Web-App kann YouTube nicht durchsuchen).

## Konten

- **senv** ist Admin. Nur der Admin kommt in die Verwaltung (Anmeldeseite → „Admin“ oder Konto-Menü → „Verwaltung“).
- Der Admin legt Nutzer mit einem Startpasswort an. Bei der ersten Anmeldung legt der Nutzer sein eigenes Passwort fest
  und bekommt einen **Wiederherstellungscode**. Mit dem setzt er bei „Passwort vergessen?“ selbst ein neues Passwort.
- Der Admin kann Passwörter zurücksetzen, Konten sperren und löschen und das GitHub-Token ersetzen.

## Grenzen

- Es gibt keinen Server: Sperre und Admin-Recht werden in der App durchgesetzt. Wer angemeldet ist, kennt das
  Schreib-Token und könnte das Repo auch an der App vorbei ändern. Fremde Sammlungen lesen kann er nicht.
- Jede Speicherung ist ein Commit mit der ganzen (verschlüsselten) Sammlung; das Repo wächst damit langsam.
- Trailer-Suche über YouTube ist im Browser gesperrt (CORS); die PC-Version trägt fehlende Trailer nach.

## Entwicklung

- `python bauen.py` übernimmt `index.html`, `server.py` und die Icons aus `../filmdatenbank` und setzt die
  mobilen Eingriffe ein. Danach committen und pushen; GitHub Pages veröffentlicht automatisch.
- `einrichten.py` war die einmalige Übernahme der Desktop-Einträge für senv.
