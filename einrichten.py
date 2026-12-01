"""Einmalig: uebernimmt die Eintraege der Desktop-Filmdatenbank als Sammlung des Admins senv.

Legt data/nutzer.json (nur senv, noch ohne Passwort) und data/senv.db (verschluesselt) an und gibt einen
Einrichtungscode aus. Mit diesem Code legt senv beim ersten Oeffnen der App sein Passwort fest und hinterlegt
das GitHub-Token. Der Code steht nirgends im Repo - gut aufheben, bis die Einrichtung erledigt ist.

Verschluesselung wie in mobile.js: PBKDF2-SHA256 (300000 Runden) und AES-256-GCM; die Datenbank vorher gzip.
Aufruf:  python einrichten.py            (bricht ab, wenn data/nutzer.json schon existiert)
         python einrichten.py --neu      (ueberschreibt - alle bisherigen Konten sind dann weg!)
"""
import base64
import datetime
import gzip
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

HIER = Path(__file__).parent
QUELLE = HIER.parent / "filmdatenbank" / "filme.db"
ADMIN = "senv"
ITER = 300000
ZEICHEN = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def zu(schluessel, daten):
    iv = os.urandom(12)
    return iv + AESGCM(schluessel).encrypt(iv, daten, None)


def b64(daten):
    return base64.b64encode(daten).decode("ascii")


def main():
    nutzer_datei = HIER / "data" / "nutzer.json"
    if nutzer_datei.exists() and "--neu" not in sys.argv:
        sys.exit("data/nutzer.json gibt es schon. Mit --neu wird alles neu angelegt (bisherige Konten gehen verloren).")
    roh = os.urandom(32)                                   # Datenschluessel von senv
    code = "".join(secrets.choice(ZEICHEN) for _ in range(20))
    salz = os.urandom(16)
    code_schluessel = hashlib.pbkdf2_hmac("sha256", code.encode(), salz, ITER, 32)
    eintrag = {"admin": True, "gesperrt": False, "neu": False,
               "einrichtung": {"salz": b64(salz), "wert": b64(zu(code_schluessel, roh))},
               "angelegt": datetime.date.today().isoformat()}
    (HIER / "data").mkdir(exist_ok=True)
    nutzer_datei.write_text(json.dumps({"version": 1, "iter": ITER, "nutzer": {ADMIN: eintrag}}, indent=1) + "\n", encoding="utf-8")
    (HIER / "data" / f"{ADMIN}.db").write_bytes(zu(roh, gzip.compress(QUELLE.read_bytes(), 9)))
    print("Einrichtungscode:", "-".join(code[i:i + 4] for i in range(0, 20, 4)))


if __name__ == "__main__":
    main()
