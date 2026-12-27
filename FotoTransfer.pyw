"""
FotoTransfer – Fotos und Videos vom iPhone per WLAN auf den Laptop.

Installieren: Doppelklick auf "FotoTransfer.bat" (einmalig).
Danach ist FotoTransfer ein normales Windows-Programm (Startmenü, Desktop, "Apps" zum Deinstallieren).
Der Empfang läuft unsichtbar im Hintergrund und startet automatisch mit Windows.
Fotos landen im Ordner "Handy-Fotos" (Verknüpfung auf dem Desktop).
Das iPhone findet den Laptop immer unter "fototransfer.local" – auch wenn sich die IP ändert.
"""

import collections
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

PORT = 8765
NAME = "FotoTransfer"
VERSION = "2.6"
WINDOWS = sys.platform == "win32"

# pythonw.exe hat keine Konsole – Ausgaben dürfen dann nicht abstürzen
for _s in ("stdout", "stderr"):
    if getattr(sys, _s) is None:
        setattr(sys, _s, open(os.devnull, "w", encoding="utf-8"))
    else:
        try:
            getattr(sys, _s).reconfigure(errors="replace")
        except Exception:
            pass

APP = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".local")) / NAME
STANDARD_FOTOS = Path.home() / "Handy-Fotos"   # bewusst nicht in "Bilder"/OneDrive (sonst läuft OneDrive voll)
FOTOS = STANDARD_FOTOS                           # kann im Programm geändert werden (z. B. andere Festplatte)
APP.mkdir(parents=True, exist_ok=True)
INDEX_DATEI = APP / "index.txt"
KEY_DATEI = APP / "schluessel.txt"
LOG_DATEI = APP / "log.txt"
EINST_DATEI = APP / "einstellungen.json"
PROGRAMM = APP / "FotoTransfer.pyw"
ICON_DATEI = APP / "FotoTransfer.ico"

LOCK = threading.Lock()
INDEX = {}                 # sha256 -> Dateiname
STATUS = {"heute": 0, "letztes": 0.0}
LETZTE = collections.deque(maxlen=12)      # zuletzt empfangen (für das Programmfenster)
MEDIEN = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".mov", ".mp4", ".m4v", ".dng"}
EINST = {"duplikate_ueberspringen": True, "ordner": ""}


def einstellungen_laden():
    global FOTOS
    try:
        d = json.loads(EINST_DATEI.read_text(encoding="utf-8"))
        if isinstance(d.get("duplikate_ueberspringen"), bool):
            EINST["duplikate_ueberspringen"] = d["duplikate_ueberspringen"]
        if isinstance(d.get("ordner"), str):
            EINST["ordner"] = d["ordner"]
    except (OSError, ValueError, AttributeError):
        pass
    FOTOS = Path(EINST["ordner"]) if EINST["ordner"] else STANDARD_FOTOS
    try:
        FOTOS.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        log(f"Speicherort nicht erreichbar: {FOTOS} ({e!r})")


def ordner_ok(pfad):
    """Prüft, ob in diesen Ordner geschrieben werden kann. Gibt None oder eine Fehlermeldung zurück."""
    try:
        pfad.mkdir(parents=True, exist_ok=True)
        probe = pfad / f".fototransfer-probe-{secrets.token_hex(4)}"
        probe.write_bytes(b"ok")
        probe.unlink()
        return None
    except OSError as e:
        return f"In diesen Ordner kann nicht gespeichert werden ({e.strerror or e})."


def ablage(eintrag):
    """Index-Eintrag -> Datei. Alte Einträge sind relativ zum aktuellen Ordner, nach einem Ordnerwechsel absolut."""
    p = Path(eintrag)
    return p if p.is_absolute() else FOTOS / p


def ordner_wechseln(neu):
    """Speicherort ändern. Bisherige Fotos bleiben, wo sie sind, und werden weiter als 'schon da' erkannt."""
    global FOTOS
    neu = Path(neu).expanduser()
    if not neu.is_absolute():
        return "Bitte einen vollständigen Ordner wählen."
    fehler = ordner_ok(neu)
    if fehler:
        return fehler
    with LOCK:
        alt = FOTOS
        if neu.resolve() == alt.resolve():
            return None
        # Index auf absolute Pfade umstellen, damit Duplikate aus dem alten Ordner erkannt bleiben
        for digest, eintrag in list(INDEX.items()):
            if not Path(eintrag).is_absolute():
                INDEX[digest] = str(alt / eintrag)
        tmp = INDEX_DATEI.with_suffix(".neu")
        tmp.write_text("".join(f"{d}\t{e}\n" for d, e in INDEX.items()), encoding="utf-8")
        os.replace(tmp, INDEX_DATEI)
        EINST["ordner"] = "" if neu.resolve() == STANDARD_FOTOS.resolve() else str(neu)
        einstellungen_speichern()
        FOTOS = neu
        _zaehler["zeit"] = 0.0
    log(f"Speicherort geändert: {alt} -> {neu}")
    link = desktop_ordner() / "Handy-Fotos.lnk"
    if WINDOWS and link.is_file():
        verknuepfung(link, neu, beschreibung="Fotos vom iPhone")
    return None


def einstellungen_speichern():
    tmp = EINST_DATEI.with_suffix(".neu")
    tmp.write_text(json.dumps(EINST), encoding="utf-8")
    os.replace(tmp, EINST_DATEI)


_zaehler = {"wert": 0, "zeit": 0.0}


def anzahl_dateien():
    """Fotos/Videos im Ordner zählen (kurz zwischengespeichert)."""
    if time.time() - _zaehler["zeit"] > 3:
        n = 0
        try:
            with os.scandir(FOTOS) as it:
                for e in it:
                    if e.is_file() and os.path.splitext(e.name)[1].lower() in MEDIEN:
                        n += 1
        except OSError:
            pass
        _zaehler.update(wert=n, zeit=time.time())
    return _zaehler["wert"]


def log(text):
    zeile = time.strftime("%Y-%m-%d %H:%M:%S ") + text
    print(zeile)
    try:
        with open(LOG_DATEI, "a", encoding="utf-8") as f:
            f.write(zeile + "\n")
    except OSError:
        pass


STANDARD_SCHLUESSEL = ""     # wird beim Bauen der .bat eingesetzt (steht nicht im öffentlichen Update-Code)
STANDARD_DATEI = APP / "standard-schluessel.txt"


def standard_schluessel():
    """Der Schlüssel, der im fertigen Kurzbefehl steht – oder "", wenn keiner bekannt ist."""
    if STANDARD_SCHLUESSEL:
        return STANDARD_SCHLUESSEL
    try:
        k = STANDARD_DATEI.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[a-z0-9]{8}", k):
            return k
    except OSError:
        pass
    return ""


def zufalls_schluessel():
    return "".join(secrets.choice("abcdefghjkmnpqrstuvwxyz23456789") for _ in range(8))


def schluessel_laden():
    try:
        k = KEY_DATEI.read_text(encoding="utf-8").strip()
        if re.fullmatch(r"[a-z0-9]{8}", k):
            return k
    except OSError:
        pass
    k = standard_schluessel() or zufalls_schluessel()
    KEY_DATEI.write_text(k, encoding="utf-8")
    return k


def schluessel_setzen(neu):
    """Schlüssel ändern (gilt sofort). neu=None erzeugt einen zufälligen."""
    global KEY
    if neu is None:
        while True:
            neu = zufalls_schluessel()
            if neu != standard_schluessel():
                break
    tmp = KEY_DATEI.with_suffix(".neu")
    tmp.write_text(neu, encoding="utf-8")
    os.replace(tmp, KEY_DATEI)
    KEY = neu
    log(f"Schlüssel geändert ({'Standard' if neu == standard_schluessel() else 'neu erstellt'})")
    return neu


def index_laden():
    INDEX.clear()
    try:
        for zeile in INDEX_DATEI.read_text(encoding="utf-8").splitlines():
            teile = zeile.split("\t")
            if len(teile) == 2:
                INDEX[teile[0]] = teile[1]
    except OSError:
        pass


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except Exception:
        return "127.0.0.1"
    finally:
        s.close()


_ip_cache = {"ip": "127.0.0.1", "zeit": 0.0}


def aktuelle_ip():
    if time.time() - _ip_cache["zeit"] > 10:
        _ip_cache.update(ip=lan_ip(), zeit=time.time())
    return _ip_cache["ip"]


# ---------- Fester Name im WLAN (mDNS / Bonjour) ----------
# Das iPhone findet den Laptop unter "fototransfer.local" – egal welche IP er gerade hat.

MDNS_NAME = "fototransfer.local"
MDNS_GRUPPE = "224.0.0.251"
MDNS_PORT = 5353


def _dns_name(name):
    return b"".join(bytes([len(t)]) + t.encode("ascii") for t in name.split(".")) + b"\x00"


def _name_lesen(daten, pos):
    teile, sprung, ende, runden = [], False, pos, 0
    while True:
        runden += 1
        if runden > 64 or pos >= len(daten):
            raise ValueError("kaputter Name")
        laenge = daten[pos]
        if laenge == 0:
            pos += 1
            break
        if laenge & 0xC0 == 0xC0:                    # Kompression
            ziel = ((laenge & 0x3F) << 8) | daten[pos + 1]
            if not sprung:
                ende = pos + 2
            sprung, pos = True, ziel
            continue
        teile.append(daten[pos + 1:pos + 1 + laenge].decode("ascii", "replace"))
        pos += 1 + laenge
    return ".".join(teile).lower(), (ende if sprung else pos)


def mdns_fragen(daten):
    """Liefert (id, [(name, typ, klasse, roh_frage)]) für eine mDNS-Anfrage, sonst None."""
    if len(daten) < 12:
        return None
    ident, flags, anzahl = int.from_bytes(daten[0:2], "big"), int.from_bytes(daten[2:4], "big"), \
        int.from_bytes(daten[4:6], "big")
    if flags & 0x8000:                               # ist eine Antwort, keine Frage
        return None
    pos, fragen = 12, []
    for _ in range(anzahl):
        start = pos
        name, pos = _name_lesen(daten, pos)
        typ, klasse = int.from_bytes(daten[pos:pos + 2], "big"), int.from_bytes(daten[pos + 2:pos + 4], "big")
        pos += 4
        fragen.append((name, typ, klasse, daten[start:pos]))
    return ident, fragen


def mdns_antwort(ip, ident=0, frage=None, ttl=120, cache_flush=True):
    rr = (_dns_name(MDNS_NAME) + (1).to_bytes(2, "big") + ((0x8001 if cache_flush else 0x0001)).to_bytes(2, "big")
          + ttl.to_bytes(4, "big") + (4).to_bytes(2, "big") + socket.inet_aton(ip))
    kopf = (ident.to_bytes(2, "big") + (0x8400).to_bytes(2, "big") + (1 if frage else 0).to_bytes(2, "big")
            + (1).to_bytes(2, "big") + b"\x00\x00\x00\x00")
    if frage:                                        # "legacy unicast": Frage wiederholen
        frage = _dns_name(MDNS_NAME) + frage[-4:-2] + b"\x00\x01"
    return kopf + (frage or b"") + rr


def mdns_dienst():
    """Läuft dauerhaft. Fehler hier dürfen das Programm nie stoppen."""
    while True:
        try:
            _mdns_schleife()
        except Exception as e:
            log(f"mDNS neu gestartet nach Fehler: {e!r}")
            time.sleep(15)


def _mdns_schleife():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if hasattr(socket, "SO_REUSEPORT"):
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
            except OSError:
                pass
        s.bind(("", MDNS_PORT))
        s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
        s.settimeout(5)
        beigetreten = None
        letzte_ansage = 0.0
        while True:
            ip = aktuelle_ip()
            if ip != beigetreten:                    # neues WLAN / neue IP: Gruppe neu beitreten
                if beigetreten:
                    try:
                        s.setsockopt(socket.IPPROTO_IP, socket.IP_DROP_MEMBERSHIP,
                                     socket.inet_aton(MDNS_GRUPPE) + socket.inet_aton(beigetreten))
                    except OSError:
                        pass
                try:
                    s.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                                 socket.inet_aton(MDNS_GRUPPE) + socket.inet_aton(ip))
                    s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                    beigetreten = ip
                    letzte_ansage = 0.0
                    if ip != "127.0.0.1":
                        log(f"im WLAN erreichbar als {MDNS_NAME} ({ip})")
                except OSError:
                    beigetreten = None               # z. B. noch kein WLAN – gleich nochmal
            if beigetreten and beigetreten != "127.0.0.1" and time.time() - letzte_ansage > 60:
                try:                                 # sich regelmäßig selbst ankündigen
                    s.sendto(mdns_antwort(beigetreten), (MDNS_GRUPPE, MDNS_PORT))
                except OSError:
                    pass
                letzte_ansage = time.time()
            try:
                daten, absender = s.recvfrom(9000)
            except socket.timeout:
                continue
            except OSError:
                time.sleep(1)
                continue
            try:
                geparst = mdns_fragen(daten)
            except Exception:
                continue
            if not geparst:
                continue
            ident, fragen = geparst
            for name, typ, klasse, roh in fragen:
                if name != MDNS_NAME or typ not in (1, 255):
                    continue
                antwort_ip = aktuelle_ip()
                if antwort_ip == "127.0.0.1":
                    continue
                try:
                    if absender[1] != MDNS_PORT:     # einfache Anfrage (z. B. Tests, ältere Geräte)
                        s.sendto(mdns_antwort(antwort_ip, ident, roh, ttl=10, cache_flush=False), absender)
                    else:
                        s.sendto(mdns_antwort(antwort_ip), (MDNS_GRUPPE, MDNS_PORT))
                        if klasse & 0x8000:          # Frage wünscht direkte Antwort
                            s.sendto(mdns_antwort(antwort_ip), absender)
                except OSError:
                    pass
    finally:
        s.close()


# ---------- Dateinamen ----------

def endung(kopf):
    if kopf[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if kopf[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if kopf[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if kopf[:4] == b"RIFF" and kopf[8:12] == b"WEBP":
        return ".webp"
    if kopf[4:8] == b"ftyp":
        marke = kopf[8:12]
        if marke in (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"):
            return ".heic"
        if marke == b"qt  ":
            return ".mov"
        return ".mp4"
    if kopf[:4] in (b"II*\x00", b"MM\x00*"):
        return ".dng"
    return ".jpg"


DATUM = re.compile(rb"((?:19|20)\d\d):([01]\d):([0-3]\d) ([0-2]\d):([0-5]\d):([0-5]\d)")


def datum_finden(puffer):
    """Aufnahmedatum (EXIF-Format 2025:07:14 18:30:05) im Datenblock suchen."""
    for m in DATUM.finditer(puffer):
        if 1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31:
            j, mo, t, h, mi, s = (g.decode() for g in m.groups())
            return f"{j}-{mo}-{t} {h}.{mi}.{s}"
    return None


_naechste_nummer = {}


def freier_pfad(stamm, end):
    """Freien Dateinamen finden – schnell, egal wie viele Fotos schon im Ordner liegen."""
    schluessel = stamm + end
    n = _naechste_nummer.get(schluessel, 0)
    for _ in range(20):
        p = FOTOS / (stamm + (f" ({n})" if n else "") + end)
        if not p.exists():
            _naechste_nummer[schluessel] = n + 1
            return p
        n += 1
    while True:                       # viele gleiche Namen: Zufallsnummer statt alle durchzuprobieren
        p = FOTOS / f"{stamm} ({secrets.token_hex(3)}){end}"
        if not p.exists():
            return p


# ---------- QR-Code (ohne Internet, nach ISO 18004; Byte-Modus, Fehlerkorrektur M) ----------

_QR_EC_M = [10, 16, 26, 18, 24, 16, 18, 22, 22, 26, 30, 22, 22, 24, 24, 28, 28, 26, 26, 26]
_QR_BLOECKE_M = [1, 1, 1, 2, 2, 4, 4, 4, 5, 5, 5, 8, 9, 9, 10, 10, 11, 13, 14, 16]


def _qr_rohmodule(ver):
    n = (16 * ver + 128) * ver + 64
    if ver >= 2:
        anz = ver // 7 + 2
        n -= (25 * anz - 10) * anz - 55
        if ver >= 7:
            n -= 36
    return n


def _qr_datenbytes(ver):
    return _qr_rohmodule(ver) // 8 - _QR_EC_M[ver - 1] * _QR_BLOECKE_M[ver - 1]


def _gf_mal(x, y):
    z = 0
    for i in reversed(range(8)):
        z = (z << 1) ^ ((z >> 7) * 0x11D)
        z ^= ((y >> i) & 1) * x
    return z


def _rs_teiler(grad):
    erg = [0] * (grad - 1) + [1]
    wurzel = 1
    for _ in range(grad):
        for j in range(grad):
            erg[j] = _gf_mal(erg[j], wurzel)
            if j + 1 < grad:
                erg[j] ^= erg[j + 1]
        wurzel = _gf_mal(wurzel, 0x02)
    return erg


def _rs_rest(daten, teiler):
    erg = [0] * len(teiler)
    for b in daten:
        faktor = b ^ erg.pop(0)
        erg.append(0)
        for i, coef in enumerate(teiler):
            erg[i] ^= _gf_mal(coef, faktor)
    return erg


def _qr_ausrichtung(ver):
    if ver == 1:
        return []
    anz = ver // 7 + 2
    schritt = (ver * 8 + anz * 3 + 5) // (anz * 4 - 4) * 2
    erg = [ver * 4 + 10 - i * schritt for i in range(anz - 1)] + [6]
    return list(reversed(erg))


def qr_matrix(text):
    daten = text.encode("utf-8")
    for ver in range(1, 21):
        laengenbits = 8 if ver <= 9 else 16
        if 4 + laengenbits + len(daten) * 8 <= _qr_datenbytes(ver) * 8:
            break
    else:
        raise ValueError("Text zu lang für QR-Code")
    groesse = ver * 4 + 17
    kap = _qr_datenbytes(ver) * 8
    bits = []

    def anhaengen(wert, n):
        bits.extend((wert >> i) & 1 for i in reversed(range(n)))

    anhaengen(0b0100, 4)
    anhaengen(len(daten), laengenbits)
    for b in daten:
        anhaengen(b, 8)
    anhaengen(0, min(4, kap - len(bits)))
    anhaengen(0, (-len(bits)) % 8)
    fuell = 0xEC
    while len(bits) < kap:
        anhaengen(fuell, 8)
        fuell ^= 0xEC ^ 0x11
    datenwoerter = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]

    # Blöcke + Fehlerkorrektur, dann verschränken
    bloecke_n = _QR_BLOECKE_M[ver - 1]
    ec_len = _QR_EC_M[ver - 1]
    roh = _qr_rohmodule(ver) // 8
    kurze = bloecke_n - roh % bloecke_n
    kurz_len = roh // bloecke_n
    teiler = _rs_teiler(ec_len)
    bloecke = []
    k = 0
    for i in range(bloecke_n):
        dat = datenwoerter[k:k + kurz_len - ec_len + (0 if i < kurze else 1)]
        k += len(dat)
        ecc = _rs_rest(dat, teiler)
        if i < kurze:
            dat = dat + [None]
        bloecke.append(dat + ecc)
    alle = []
    for i in range(len(bloecke[0])):
        for j, blk in enumerate(bloecke):
            if blk[i] is not None:
                alle.append(blk[i])

    mod = [[False] * groesse for _ in range(groesse)]
    fest = [[False] * groesse for _ in range(groesse)]

    def setze(x, y, dunkel):
        mod[y][x] = dunkel
        fest[y][x] = True

    for i in range(groesse):                       # Taktlinien
        setze(6, i, i % 2 == 0)
        setze(i, 6, i % 2 == 0)
    for cx, cy in ((3, 3), (groesse - 4, 3), (3, groesse - 4)):   # Positionsmuster
        for dy in range(-4, 5):
            for dx in range(-4, 5):
                x, y = cx + dx, cy + dy
                if 0 <= x < groesse and 0 <= y < groesse:
                    d = max(abs(dx), abs(dy))
                    setze(x, y, d not in (2, 4))
    pos = _qr_ausrichtung(ver)
    for i, a in enumerate(pos):                    # Ausrichtungsmuster
        for j, b in enumerate(pos):
            if (i == 0 and j == 0) or (i == 0 and j == len(pos) - 1) or (i == len(pos) - 1 and j == 0):
                continue
            for dy in range(-2, 3):
                for dx in range(-2, 3):
                    setze(a + dx, b + dy, max(abs(dx), abs(dy)) != 1)

    def format_bits(maske):
        d = (0 << 3) | maske                        # Fehlerkorrektur M = 00
        r = d
        for _ in range(10):
            r = (r << 1) ^ ((r >> 9) * 0x537)
        return ((d << 10) | r) ^ 0x5412

    def zeichne_format(maske):
        b = format_bits(maske)
        for i in range(0, 6):
            setze(8, i, (b >> i) & 1 == 1)
        setze(8, 7, (b >> 6) & 1 == 1)
        setze(8, 8, (b >> 7) & 1 == 1)
        setze(7, 8, (b >> 8) & 1 == 1)
        for i in range(9, 15):
            setze(14 - i, 8, (b >> i) & 1 == 1)
        for i in range(0, 8):
            setze(groesse - 1 - i, 8, (b >> i) & 1 == 1)
        for i in range(8, 15):
            setze(8, groesse - 15 + i, (b >> i) & 1 == 1)
        setze(8, groesse - 8, True)                 # dunkles Modul

    zeichne_format(0)                               # Platz reservieren
    if ver >= 7:                                    # Versionsinformation
        r = ver
        for _ in range(12):
            r = (r << 1) ^ ((r >> 11) * 0x1F25)
        b = (ver << 12) | r
        for i in range(18):
            dunkel = (b >> i) & 1 == 1
            a, c = groesse - 11 + i % 3, i // 3
            setze(a, c, dunkel)
            setze(c, a, dunkel)

    # Daten im Zickzack platzieren
    i = 0
    alle_bits = [(byte >> (7 - n)) & 1 for byte in alle for n in range(8)]
    rechts = groesse - 1
    while rechts >= 1:
        if rechts == 6:
            rechts = 5
        for vert in range(groesse):
            for j in range(2):
                x = rechts - j
                hoch = ((rechts + 1) & 2) == 0
                y = groesse - 1 - vert if hoch else vert
                if not fest[y][x] and i < len(alle_bits):
                    mod[y][x] = alle_bits[i] == 1
                    i += 1
        rechts -= 2

    masken = [
        lambda x, y: (x + y) % 2 == 0, lambda x, y: y % 2 == 0, lambda x, y: x % 3 == 0,
        lambda x, y: (x + y) % 3 == 0, lambda x, y: (x // 3 + y // 2) % 2 == 0,
        lambda x, y: x * y % 2 + x * y % 3 == 0, lambda x, y: (x * y % 2 + x * y % 3) % 2 == 0,
        lambda x, y: ((x + y) % 2 + x * y % 3) % 2 == 0,
    ]

    def maskieren(m):
        f = masken[m]
        for y in range(groesse):
            for x in range(groesse):
                if not fest[y][x] and f(x, y):
                    mod[y][x] = not mod[y][x]

    def strafe():
        s = 0
        for zeilen in (mod, [list(c) for c in zip(*mod)]):
            for z in zeilen:
                lauf, farbe = 0, None
                for v in z:
                    if v == farbe:
                        lauf += 1
                    else:
                        if lauf >= 5:
                            s += lauf - 2
                        farbe, lauf = v, 1
                if lauf >= 5:
                    s += lauf - 2
                txt = "".join("1" if v else "0" for v in z)
                for muster in ("10111010000", "00001011101"):
                    s += 40 * txt.count(muster)
        for y in range(groesse - 1):
            for x in range(groesse - 1):
                if mod[y][x] == mod[y][x + 1] == mod[y + 1][x] == mod[y + 1][x + 1]:
                    s += 3
        dunkel = sum(v for z in mod for v in z)
        s += abs(dunkel * 20 - groesse * groesse * 10) // (groesse * groesse) * 10
        return s

    beste, beste_s = 0, None
    for m in range(8):
        maskieren(m)
        zeichne_format(m)
        s = strafe()
        if beste_s is None or s < beste_s:
            beste, beste_s = m, s
        maskieren(m)                                # wieder rückgängig
    maskieren(beste)
    zeichne_format(beste)
    return mod


def qr_svg(text, modul=8, rand=4):
    m = qr_matrix(text)
    n = len(m)
    pfad = "".join(f"M{x + rand},{y + rand}h1v1h-1z" for y in range(n) for x in range(n) if m[y][x])
    g = n + 2 * rand
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {g} {g}" width="{g * modul}" '
            f'height="{g * modul}" shape-rendering="crispEdges"><rect width="{g}" height="{g}" fill="#fff"/>'
            f'<path d="{pfad}" fill="#000"/></svg>')

# ---------- Programmsymbol (wird selbst gezeichnet, keine Datei nötig) ----------

def _png(breite, hoehe, rgba):
    import struct
    import zlib

    def chunk(art, daten):
        return struct.pack(">I", len(daten)) + art + daten + struct.pack(">I", zlib.crc32(art + daten) & 0xFFFFFFFF)
    roh = b"".join(b"\x00" + bytes(rgba[y * breite * 4:(y + 1) * breite * 4]) for y in range(hoehe))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", breite, hoehe, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(roh, 9)) + chunk(b"IEND", b""))


def _symbol_innen(u, v):
    """Weißes Symbol (Pfeil nach unten in eine Schale) im Einheitsquadrat."""
    if 0.44 <= u <= 0.56 and 0.18 <= v <= 0.50:
        return True
    if 0.44 <= v <= 0.66:                               # Pfeilspitze
        halb = 0.22 * (0.66 - v) / 0.22
        if abs(u - 0.5) <= halb:
            return True
    if 0.72 <= v <= 0.80 and 0.22 <= u <= 0.78:         # Schale unten
        return True
    if 0.58 <= v <= 0.80 and (0.22 <= u <= 0.30 or 0.70 <= u <= 0.78):
        return True
    return False


def symbol_png(n):
    return _png(n, n, symbol_rgba(n))


def symbol_rgba(n):
    rgba = bytearray(n * n * 4)
    ss = 4 if n <= 64 else 2
    r = 0.22
    for y in range(n):
        for x in range(n):
            hinter = weiss = 0
            for sy in range(ss):
                for sx in range(ss):
                    u, v = (x + (sx + 0.5) / ss) / n, (y + (sy + 0.5) / ss) / n
                    dx, dy = max(r - u, 0, u - (1 - r)), max(r - v, 0, v - (1 - r))
                    if dx * dx + dy * dy <= r * r:
                        hinter += 1
                        if _symbol_innen(u, v):
                            weiss += 1
            a = hinter / (ss * ss)
            if a == 0:
                continue
            w = weiss / max(hinter, 1)
            t = y / max(n - 1, 1)
            br, bg, bb = 47 + (10 - 47) * t, 140 + (95 - 140) * t, 255 + (209 - 255) * t
            i = (y * n + x) * 4
            rgba[i:i + 4] = bytes((round(br + (255 - br) * w), round(bg + (255 - bg) * w),
                                   round(bb + (255 - bb) * w), round(255 * a)))
    return rgba


def _ico_bitmap(n):
    """Klassisches Windows-Icon-Bild (32 Bit BGRA + Maske) – das lesen alle Teile von Windows, auch die Taskleiste."""
    import struct
    rgba = symbol_rgba(n)
    kopf = struct.pack("<IiiHHIIiiII", 40, n, 2 * n, 1, 32, 0, 0, 0, 0, 0, 0)
    pixel = bytearray()
    for y in range(n - 1, -1, -1):                       # von unten nach oben
        for x in range(n):
            i = (y * n + x) * 4
            pixel += bytes((rgba[i + 2], rgba[i + 1], rgba[i], rgba[i + 3]))
    zeile = ((n + 31) // 32) * 4
    maske = bytearray()
    for y in range(n - 1, -1, -1):
        bits = bytearray(zeile)
        for x in range(n):
            if rgba[(y * n + x) * 4 + 3] == 0:             # durchsichtig
                bits[x // 8] |= 0x80 >> (x % 8)
        maske += bits
    return kopf + bytes(pixel) + bytes(maske)


def symbol_ico(groessen=(16, 20, 24, 32, 40, 48, 64, 256)):
    import struct
    bilder = [symbol_png(g) if g >= 256 else _ico_bitmap(g) for g in groessen]
    kopf = struct.pack("<HHH", 0, 1, len(bilder))
    eintraege, daten = b"", b""
    versatz = 6 + 16 * len(bilder)
    for g, b in zip(groessen, bilder):
        eintraege += struct.pack("<BBBBHHII", g % 256, g % 256, 0, 0, 1, 32, len(b), versatz + len(daten))
        daten += b
    return kopf + eintraege + daten


_symbol_cache = {}


def symbol_cache(art):
    if art not in _symbol_cache:
        if art == "ico":
            try:
                _symbol_cache[art] = ICON_DATEI.read_bytes()
            except OSError:
                _symbol_cache[art] = symbol_ico((16, 32, 48))
        else:
            _symbol_cache[art] = symbol_png(64)
    return _symbol_cache[art]


# ---------- Laptop während der Übertragung wach halten ----------

def wachhalter():
    if not WINDOWS:
        return
    import ctypes
    ES_CONTINUOUS, ES_SYSTEM_REQUIRED, ES_DISPLAY_REQUIRED = 0x80000000, 0x00000001, 0x00000002
    wach = False
    while True:
        # 10 Minuten nach dem letzten Foto wach bleiben – das iPhone macht Pausen, während es Originale
        # aus der iCloud lädt. Auch der Bildschirm bleibt an: Bei vielen Laptops schläft sonst das WLAN ein,
        # und das iPhone bekommt einen Timeout.
        aktiv = time.time() - STATUS["letztes"] < 600
        if aktiv != wach:
            ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | ((ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED) if aktiv else 0))
            wach = aktiv
            log("Laptop bleibt wach (Übertragung läuft)" if aktiv else "Wachhalten beendet")
        time.sleep(10)


# ---------- Automatische Updates ----------
# Prüft regelmäßig, ob auf GitHub eine neuere Version liegt, und installiert sie still im Hintergrund.
# Sicherungen: Prüfsumme muss stimmen, der Code muss gültiges Python sein, Version muss höher sein,
# nie während einer Übertragung, und startet die neue Version nicht, kommt automatisch die alte zurück.

UPDATE_BASIS = os.environ.get("FOTOTRANSFER_UPDATE_URL",
                              "https://raw.githubusercontent.com/AlexFrr/FotoTransfer/main/")
UPDATE_ALLE_STUNDEN = 6
UPDATE_RUHE = int(os.environ.get("FOTOTRANSFER_UPDATE_RUHE", "120"))   # Sekunden ohne Übertragung vorm Update
UPDATE = {"text": "Noch nicht geprüft", "neustart": False, "neu": None, "verfuegbar": None,
          "lock": threading.Lock()}
FEHL_DATEI = APP / "update-fehlgeschlagen.txt"


def version_tupel(v):
    return tuple(int(x) for x in re.findall(r"\d+", str(v))[:4])


def update_laden(datei, max_bytes):
    url = UPDATE_BASIS.rstrip("/") + "/" + datei + f"?t={int(time.time())}"
    req = urllib.request.Request(url, headers={"User-Agent": f"FotoTransfer/{VERSION}", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=30) as r:
        daten = r.read(max_bytes + 1)
    if len(daten) > max_bytes:
        raise ValueError("Datei zu groß")
    return daten


def update_pruefen():
    """Gibt (neue_version, code) zurück, wenn es ein gültiges Update gibt, sonst None."""
    info = json.loads(update_laden("version.json", 20000))
    neu = str(info["version"])
    if version_tupel(neu) <= version_tupel(VERSION):
        return None
    try:
        if FEHL_DATEI.read_text(encoding="utf-8").strip() == neu:
            return None                             # diese Version ist hier schon einmal gescheitert
    except OSError:
        pass
    datei = str(info.get("datei") or "FotoTransfer.pyw")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", datei):
        raise ValueError("ungültiger Dateiname")
    code = update_laden(datei, 5_000_000)
    if hashlib.sha256(code).hexdigest() != str(info["sha256"]).lower():
        raise ValueError("Prüfsumme stimmt nicht")
    text = code.decode("utf-8")
    compile(text, "FotoTransfer.pyw", "exec")
    if f'VERSION = "{neu}"' not in text or 'NAME = "FotoTransfer"' not in text:
        raise ValueError("unerwarteter Inhalt")
    return neu, code


def update_installieren(neu, code):
    """Neue Version an die Stelle des Programms legen (alte als Sicherung) und Neustart anstoßen."""
    if Path(__file__).resolve() != PROGRAMM.resolve():
        log(f"Update {neu} gefunden, aber das Programm läuft nicht aus der Installation – übersprungen")
        return False
    while time.time() - STATUS["letztes"] < UPDATE_RUHE:   # nie mitten in einer Übertragung
        time.sleep(15)
    sicherung = PROGRAMM.with_suffix(".alt")
    tmp = PROGRAMM.with_suffix(".neu")
    shutil.copyfile(PROGRAMM, sicherung)
    tmp.write_bytes(code)
    os.replace(tmp, PROGRAMM)
    log(f"Update auf Version {neu} installiert – starte neu")
    UPDATE["neu"] = neu
    UPDATE["neustart"] = True
    if SERVER["server"] is not None:
        threading.Thread(target=SERVER["server"].shutdown, daemon=True).start()
    return True


def update_lauf(installieren=True):
    """Einmal prüfen (und ggf. installieren). Gibt einen Text für die Anzeige zurück."""
    if not UPDATE["lock"].acquire(blocking=False):
        return UPDATE["text"]
    try:
        ergebnis = update_pruefen()
        jetzt = time.strftime("%d.%m. %H:%M")
        if ergebnis is None:
            UPDATE["text"] = f"Aktuell (geprüft {jetzt})"
            UPDATE["verfuegbar"] = None
        else:
            neu, code = ergebnis
            UPDATE["verfuegbar"] = neu
            if not installieren or Path(__file__).resolve() != PROGRAMM.resolve():
                UPDATE["text"] = f"Update {neu} verfügbar"
            else:
                UPDATE["text"] = f"Update auf {neu} wird installiert …"
                threading.Thread(target=update_installieren, args=(neu, code), daemon=True).start()
    except Exception as e:
        UPDATE["text"] = "Prüfung fehlgeschlagen (kein Internet?)"
        log(f"Update-Prüfung fehlgeschlagen: {e!r}")
    finally:
        UPDATE["lock"].release()
    return UPDATE["text"]


def update_schleife():
    time.sleep(30)                                   # kurz nach dem Start einmal prüfen, dann alle 6 Stunden
    while not UPDATE["neustart"]:
        update_lauf()
        for _ in range(UPDATE_ALLE_STUNDEN * 360):
            if UPDATE["neustart"]:
                return
            time.sleep(10)


def nach_update_neu_starten():
    """Läuft im alten Prozess, nachdem der Empfang beendet ist: neue Version starten, sonst zurückrollen."""
    programm_starten([])
    if warten_bis(laeuft_schon, 45):
        log(f"Version {UPDATE['neu']} läuft")
        return
    log(f"Version {UPDATE['neu']} startet nicht – stelle die alte Version wieder her")
    try:
        FEHL_DATEI.write_text(str(UPDATE["neu"]), encoding="utf-8")
        os.replace(PROGRAMM.with_suffix(".alt"), PROGRAMM)
    except OSError as e:
        log(f"Zurückrollen fehlgeschlagen: {e!r}")
    programm_starten([])


SERVER = {"server": None}


# ---------- Webseiten ----------

STIL = """
html{color-scheme:light dark;--bg:#f2f2f7;--card:#fff;--txt:#111;--sub:#5f5f64;--acc:#0a66d6;--ok:#1f7a35;--err:#c4001a}
@media(prefers-color-scheme:dark){html{--bg:#000;--card:#1c1c1e;--txt:#f5f5f7;--sub:#a1a1a6;--acc:#409cff;--ok:#30d158;--err:#ff453a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--txt);font-family:-apple-system,"Segoe UI",system-ui,sans-serif;padding:24px 16px 48px;line-height:1.45}
.w{max-width:720px;margin:auto}.card{background:var(--card);border-radius:18px;padding:20px;margin-bottom:16px}
h1{font-size:28px;margin:0 0 6px}h2{font-size:19px;margin:0 0 10px}.sub{color:var(--sub);font-size:15px}
.ok{color:var(--ok)}.err{color:var(--err)}
button,.btn{background:var(--acc);color:#fff;border:0;border-radius:12px;padding:12px 16px;font:600 16px inherit;font-family:inherit;cursor:pointer;display:inline-block;text-decoration:none}
code{font-size:14px;word-break:break-all;-webkit-user-select:all;user-select:all}
.kopie{display:flex;gap:10px;align-items:center;background:rgba(127,127,127,.12);border-radius:12px;padding:10px;margin:10px 0}
.kopie code{flex:1}
ol{padding-left:22px;margin:8px 0}li{margin-bottom:12px}b{font-weight:650}
.gross{font-size:44px;font-weight:700;margin:4px 0}
"""

PC_SEITE = """<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>FotoTransfer</title>
<link rel="icon" href="/favicon.ico">
<style>
html{color-scheme:light dark;--bg:#f3f3f3;--card:#fff;--rand:#e5e5e5;--txt:#1b1b1b;--sub:#5c5c5c;--acc:#0a66d6;--acc-t:#fff;--ok:#0f7b0f;--okbg:#dff6dd;--warn:#9d5d00;--err:#c42b1c;--errbg:#fde7e9;--live:#0a66d6;--livebg:#e3eefc}
@media(prefers-color-scheme:dark){html{--bg:#202020;--card:#2b2b2b;--rand:#3a3a3a;--txt:#f3f3f3;--sub:#b8b8b8;--acc:#4ca0ff;--acc-t:#000;--ok:#6ccb5f;--okbg:#1e3a1e;--err:#ff99a4;--errbg:#442726;--live:#6cb4ff;--livebg:#1d3049}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--txt);font-family:"Segoe UI Variable Text","Segoe UI",system-ui,sans-serif;font-size:15px;line-height:1.45}
.kopf{display:flex;align-items:center;gap:12px;padding:18px 24px 6px}
.kopf img{width:36px;height:36px}.kopf h1{font-size:22px;font-weight:600;margin:0;flex:1}
.pille{display:inline-flex;align-items:center;gap:8px;border-radius:999px;padding:6px 14px;font-weight:600;font-size:14px}
.pille i{width:9px;height:9px;border-radius:50%;background:currentColor;display:block}
.p-ok{background:var(--okbg);color:var(--ok)}.p-live{background:var(--livebg);color:var(--live)}.p-live i{animation:puls 1s infinite}
.p-err{background:var(--errbg);color:var(--err)}
@keyframes puls{50%{opacity:.25}}
.raster{display:grid;grid-template-columns:minmax(0,1.35fr) minmax(0,1fr);gap:16px;padding:12px 24px 8px;max-width:1100px}
@media(max-width:760px){.raster{grid-template-columns:1fr}}
.karte{background:var(--card);border:1px solid var(--rand);border-radius:10px;padding:18px 20px}
.karte+.karte{margin-top:16px}
h2{font-size:15px;font-weight:600;margin:0 0 10px}
.zahl{font-size:46px;font-weight:600;line-height:1.1;font-variant-numeric:tabular-nums}
.sub{color:var(--sub)}.klein{font-size:13px}
button{font:inherit;font-weight:600;border-radius:6px;padding:8px 16px;cursor:pointer;border:1px solid var(--rand);background:var(--card);color:var(--txt)}
button.haupt{background:var(--acc);border-color:var(--acc);color:var(--acc-t)}
button:hover{filter:brightness(.96)}button:focus-visible{outline:2px solid var(--acc);outline-offset:2px}
.zeile{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
ul{list-style:none;margin:0;padding:0}
li{display:flex;justify-content:space-between;gap:12px;padding:7px 0;border-top:1px solid var(--rand);font-size:14px}
li:first-child{border-top:0}
li span:first-child{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
li span:last-child{color:var(--sub);white-space:nowrap;font-variant-numeric:tabular-nums}
.leer{color:var(--sub);font-size:14px;padding:6px 0}
label.haken{display:flex;gap:12px;align-items:flex-start;cursor:pointer}
label.haken input{width:20px;height:20px;margin:1px 0 0;accent-color:var(--acc);flex-shrink:0}
#qr{background:#fff;border-radius:8px;padding:6px;width:220px;height:220px;display:block;margin:6px 0 10px}
code{font-family:Consolas,monospace;font-size:13px;word-break:break-all;color:var(--sub)}
.fuss{padding:4px 24px 20px;max-width:1100px;display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;align-items:center}
.link{background:none;border:0;padding:4px 0;color:var(--sub);font-weight:400;text-decoration:underline;cursor:pointer}
#weg{display:none;margin:0 24px 12px;max-width:1052px}
</style></head><body>
<div class="kopf"><img src="/icon.png" alt=""><h1>FotoTransfer</h1><span class="pille p-ok" id="pille"><i></i><span id="pilletext">Bereit</span></span></div>
<div id="weg" class="karte p-err"><b>Der Empfang läuft gerade nicht.</b> Bitte dieses Fenster schließen und FotoTransfer neu öffnen.</div>
<div class="raster">
 <div>
  <div class="karte">
   <div class="zeile"><div><h2>Fotos und Videos auf dem Laptop</h2><div class="zahl" id="anz">%ANZ%</div>
   <div class="sub" id="heute">&nbsp;</div></div>
   <button class="haupt" id="ordner">Ordner öffnen</button></div>
  </div>
  <div class="karte"><h2>Zuletzt empfangen</h2><ul id="liste"><li class="leer">Noch nichts empfangen.</li></ul></div>
  <div class="karte"><h2>Einstellungen</h2>
   <label class="haken"><input type="checkbox" id="dup" %DUP%>
   <span><b>Doppelte Fotos überspringen</b><br><span class="sub klein">Wird ein Foto geschickt, das schon auf dem Laptop ist, wird es nicht noch einmal gespeichert. Ohne Haken wird jedes Foto gespeichert – auch doppelt.</span></span></label>
   <div class="sub klein" id="gespeichert" style="min-height:20px;margin-top:6px"></div>
  </div>
 </div>
 <div>
  <div class="karte"><h2>iPhone einrichten</h2>
   <div class="sub">Mit der iPhone-<b>Kamera</b> scannen und den Link öffnen. Dort steht, wie der Kurzbefehl gebaut wird.</div>
   <img id="qr" src="/qr.svg" alt="QR-Code">
   <code id="url">%HANDYURL%</code>
  </div>
  <div class="karte"><h2>Verbindung</h2><div class="sub klein">
   Das iPhone findet diesen Laptop im WLAN unter <b>fototransfer.local</b> – auch wenn sich die Adresse ändert (gerade: <span id="ip">%IP%</span>).<br><br>
   Ordner: <code>%ORDNER%</code></div></div>
 </div>
</div>
<div class="fuss"><span class="sub klein">Fenster schließen? Kein Problem – der Empfang läuft im Hintergrund weiter und startet automatisch mit Windows.</span>
<button class="link" id="deinst">FotoTransfer deinstallieren …</button></div>
<script>
const $=id=>document.getElementById(id);
const zeit=t=>{const d=new Date(t*1000),h=new Date();const hm=d.toLocaleTimeString('de-DE',{hour:'2-digit',minute:'2-digit'});
 return d.toDateString()===h.toDateString()?hm:d.toLocaleDateString('de-DE',{day:'2-digit',month:'2-digit'})+' '+hm};
let ipAlt=$('ip').textContent, fehler=0;
async function abfragen(){
 try{
  const r=await(await fetch('/status',{cache:'no-store'})).json(); fehler=0; $('weg').style.display='none';
  $('anz').textContent=r.gesamt.toLocaleString('de-DE');
  $('heute').textContent=r.heute?(r.heute===1?'1 neu seit dem Start':r.heute+' neu seit dem Start'):' ';
  const p=$('pille'); p.className='pille '+(r.aktiv?'p-live':'p-ok'); $('pilletext').textContent=r.aktiv?'Empfange …':'Bereit';
  const l=$('liste'); l.textContent='';
  if(!r.letzte.length){const e=document.createElement('li');e.className='leer';e.textContent='Noch nichts empfangen.';l.appendChild(e)}
  for(const x of r.letzte){const e=document.createElement('li'),a=document.createElement('span'),b=document.createElement('span');
   a.textContent=x.name;b.textContent=(x.art==='doppelt'?'schon da · ':'')+zeit(x.zeit);e.append(a,b);l.appendChild(e)}
  if(r.ip!==ipAlt){ipAlt=r.ip;$('ip').textContent=r.ip;$('url').textContent=r.handy_url;$('qr').src='/qr.svg?'+Date.now()}
  if(document.activeElement!==$('dup'))$('dup').checked=r.duplikate_ueberspringen;
 }catch(e){ if(++fehler>=3){$('weg').style.display='block';const p=$('pille');p.className='pille p-err';$('pilletext').textContent='Aus'} }
 setTimeout(abfragen,1000);
}
abfragen();
$('ordner').onclick=()=>fetch('/ordner',{method:'POST'});
$('dup').onchange=async e=>{
 const g=$('gespeichert');
 try{const r=await fetch('/einstellung',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({duplikate_ueberspringen:e.target.checked})});
  if(!r.ok)throw 0; g.textContent='✓ Gespeichert'; setTimeout(()=>g.textContent='',2000)}
 catch(x){e.target.checked=!e.target.checked; g.textContent='Konnte nicht gespeichert werden.'}
};
$('deinst').onclick=()=>{ if(confirm('FotoTransfer wirklich deinstallieren?\\n\\nDie Fotos im Ordner „Handy-Fotos“ bleiben erhalten.')) fetch('/deinstallieren',{method:'POST'}) };
</script></body></html>"""

HANDY_SEITE = """<!doctype html><html lang="de"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>FotoTransfer einrichten</title>
<style>%STIL%</style></head><body><div class="w">
<div class="card"><h1>iPhone einrichten</h1><div class="sub">Einmalig, dauert ca. 10 Minuten. Danach muss am iPhone nur noch ein Symbol angetippt werden.</div>
<p id="testerg" class="sub">Prüfe Verbindung …</p></div>

<div class="card"><h2>Diese Adresse brauchst du gleich</h2>
<div class="kopie"><code id="url"></code><button id="kopieren">Kopieren</button></div>
<div class="sub" id="urlhinweis"></div></div>

<div class="card"><h2>1. Album anlegen</h2>
<div class="sub">App <b>Fotos</b> → <b>Alben</b> → <b>+</b> → <b>Neues Album</b> → Name genau <b>Zum Laptop</b>.
Übertragen werden nur Fotos und Videos aus diesem Album.</div></div>

<div class="card"><h2>2. Kurzbefehl bauen</h2>
<div class="sub">App <b>Kurzbefehle</b> → oben rechts <b>+</b>. Aktionen jeweils unten über <b>Suchen</b> finden und in dieser Reihenfolge einfügen:</div>
<ol>
<li><b>Fotos suchen</b><br><span class="sub"><b>Filter hinzufügen</b> → <b>Album</b> · <b>ist</b> · <b>Zum Laptop</b></span></li>
<li><b>Wiederholen mit jedem</b><br><span class="sub">Zeigt dann „Mit jedem Objekt aus Fotos wiederholen“.</span></li>
<li><b>Wenn</b> – direkt darunter.<br><span class="sub">Blaues Feld antippen → <b>Objekt wiederholen</b> → nochmal antippen → <b>Medienart</b>. Bedingung <b>ist</b>, Wert <b>Video</b>.</span></li>
<li><b>Medien codieren</b> (Suche: „codieren“) – zwischen <b>Wenn</b> und <b>Sonst</b>.<br><span class="sub">Zeigt „Objekt wiederholen codieren“.</span></li>
<li><b>Inhalte von URL abrufen</b> – direkt darunter, noch vor <b>Sonst</b>.<br>
<span class="sub">URL-Feld antippen → <b>Einsetzen</b> (Adresse von oben). Die Adresse muss als normaler Text dastehen, <u>ohne</u> grünes Symbol.<br>
Pfeil <b>&gt;</b> antippen: Methode <b>POST</b> · Haupttext anfordern <b>Datei</b> · Datei <b>Codierte Medien</b></span></li>
<li>Noch einmal <b>Inhalte von URL abrufen</b> – zwischen <b>Sonst</b> und <b>Ende von „Wenn“</b>.<br>
<span class="sub">Gleiche Adresse einsetzen. Pfeil <b>&gt;</b>: Methode <b>POST</b> · Haupttext anfordern <b>Datei</b> · Datei <b>Objekt wiederholen</b></span></li>
<li><b>Mitteilung anzeigen</b> – ganz unten, nach <b>Wiederholung beenden</b>.<br><span class="sub">Text: <b>Fertig! Die Fotos sind auf dem Laptop.</b></span></li>
</ol>
<div class="sub">So sieht es fertig aus:</div>
<pre class="sub" style="font-size:13px;white-space:pre-wrap;margin:8px 0 0">Fotos suchen (Album ist Zum Laptop)
Mit jedem Objekt aus Fotos wiederholen
   Wenn Medienart Video ist
      Objekt wiederholen codieren
      Inhalte von URL abrufen (Datei: Codierte Medien)
   Sonst
      Inhalte von URL abrufen (Datei: Objekt wiederholen)
   Ende von „Wenn“
Wiederholung beenden
Mitteilung anzeigen</pre></div>

<div class="card"><h2>3. Zum Schluss</h2><ol>
<li>Oben auf den Namen tippen → <b>Umbenennen</b> → <b>Fotos zum Laptop</b>.</li>
<li>Mit einem Foto und einem Video im Album testen (▶). Alle Fragen mit <b>Erlauben</b> beantworten.</li>
<li>Für ein anderes iPhone: lange auf den Kurzbefehl drücken → <b>Teilen</b> → <b>iCloud-Link kopieren</b> und dort öffnen. Danach bei „Fotos suchen“ prüfen, dass <b>Zum Laptop</b> ausgewählt ist.</li>
</ol></div>

<div class="card"><h2>Danach Speicher freimachen</h2>
<div class="sub">Erst am Laptop im Ordner <b>Handy-Fotos</b> nachschauen. Dann am iPhone: Album <b>Zum Laptop</b> → <b>Auswählen</b> → alle markieren → Papierkorb → <b>Aus Mediathek löschen</b> (nicht „Aus Album entfernen“).<br><br>
Gelöschtes liegt noch 30 Tage unter <b>Zuletzt gelöscht</b>. Erst wenn man den Ordner dort leert, ist der Speicher sofort frei.</div></div>
</div><script>
const D=%DATEN%;
let U=D.name_url;
const $=id=>document.getElementById(id);
$('url').textContent=U;
async function erreichbar(url){
  const c=new AbortController();const t=setTimeout(()=>c.abort(),6000);
  try{const r=await fetch(url,{cache:'no-store',signal:c.signal});return r.ok&&(await r.text())==='ok'}
  catch(e){return false}finally{clearTimeout(t)}}
async function pruefen(){
  const e=$('testerg');e.className='sub';e.textContent='Prüfe Verbindung …';
  if(await erreichbar(D.name_ping)){
    U=D.name_url;$('url').textContent=U;
    e.className='ok';e.textContent='✓ Laptop gefunden – über den festen Namen. Die Adresse bleibt für immer gleich.';
    $('urlhinweis').textContent='';return}
  if(await erreichbar(D.ip_ping)){
    U=D.ip_url;$('url').textContent=U;
    e.className='err';e.textContent='Laptop erreichbar, aber der feste Name klappt in diesem WLAN nicht.';
    $('urlhinweis').innerHTML='Diese Adresse funktioniert jetzt, kann sich aber ändern, wenn der Router dem Laptop eine neue IP gibt. <button onclick="pruefen()">Nochmal prüfen</button>';return}
  e.className='err';e.innerHTML='Laptop nicht erreichbar. Ist er an und im selben WLAN? Am Laptop prüfen: Einstellungen → Netzwerk → WLAN → Netzwerkprofil auf <b>Privat</b>. <button onclick="pruefen()">Nochmal prüfen</button>';
}
pruefen();
$('kopieren').onclick=function(){const b=this;
 const ok=()=>{b.textContent='Kopiert ✓';setTimeout(()=>b.textContent='Kopieren',2000)};
 const t=document.createElement('textarea');t.value=U;t.setAttribute('readonly','');t.style.position='fixed';t.style.opacity='0';
 document.body.appendChild(t);t.focus();t.setSelectionRange(0,U.length);let g=false;try{g=document.execCommand('copy')}catch(e){}
 document.body.removeChild(t);if(g)ok();else b.textContent='Adresse lange drücken';};</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    server_version = NAME
    timeout = 180          # hängende Verbindung nach 3 Minuten aufgeben (sonst bleibt ein Thread ewig stehen)

    def log_message(self, *a):
        pass

    def lokal(self):
        """Nur vom Laptop selbst – und nicht von fremden Webseiten im Browser ausgelöst."""
        if self.client_address[0] not in ("127.0.0.1", "::1"):
            return False
        herkunft = self.headers.get("Sec-Fetch-Site")
        if herkunft and herkunft not in ("same-origin", "none"):
            return False
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].lower()
        return host in ("localhost", "127.0.0.1", "[::1]", "")

    def senden(self, code, body, typ="text/html; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if urlparse(self.path).path == "/ping":        # Test von der Einrichtungsseite über den Namen
            self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass

    def text(self, code, t):
        self.senden(code, t, "text/plain; charset=utf-8")

    def key_ok(self):
        return parse_qs(urlparse(self.path).query).get("k", [""])[0] == KEY

    def steuerung(self, pfad):
        """Knöpfe im Programmfenster (nur vom Laptop selbst)."""
        if not self.lokal():
            return self.text(403, "Kein Zugriff")
        laenge = min(int(self.headers.get("Content-Length") or 0), 10000)
        body = self.rfile.read(laenge) if laenge else b""
        if pfad == "/einstellung":
            try:
                d = json.loads(body)
                wert = d["duplikate_ueberspringen"]
                if not isinstance(wert, bool):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                return self.text(400, "ungültig")
            EINST["duplikate_ueberspringen"] = wert
            try:
                einstellungen_speichern()
            except OSError as e:
                log(f"Einstellung nicht gespeichert: {e!r}")
                return self.text(500, "Fehler")
            log(f"Einstellung: doppelte überspringen = {wert}")
            return self.text(200, "ok")
        if pfad == "/ordner":
            if WINDOWS:
                os.startfile(FOTOS)
            return self.text(200, "ok")
        if pfad == "/speicherort":
            try:
                neu = json.loads(body)["pfad"]
                if not isinstance(neu, str) or not neu.strip():
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                return self.text(400, "ungültig")
            try:
                fehler = ordner_wechseln(neu.strip())
            except OSError as e:
                log(f"Speicherort nicht geändert: {e!r}")
                fehler = "Der Speicherort konnte nicht geändert werden."
            if fehler:
                return self.senden(400, json.dumps({"fehler": fehler}), "application/json")
            return self.senden(200, json.dumps({"ordner": str(FOTOS)}), "application/json")
        if pfad == "/schluessel":
            try:
                aktion = json.loads(body)["aktion"]
                if aktion not in ("neu", "standard"):
                    raise ValueError
            except (ValueError, KeyError, TypeError):
                return self.text(400, "ungültig")
            if aktion == "standard" and not standard_schluessel():
                return self.text(409, "kein Standard bekannt")
            try:
                k = schluessel_setzen(None if aktion == "neu" else standard_schluessel())
            except OSError as e:
                log(f"Schlüssel nicht gespeichert: {e!r}")
                return self.text(500, "Fehler")
            return self.senden(200, json.dumps({"schluessel": k}), "application/json")
        if pfad == "/update":
            try:
                installieren = bool(json.loads(body or b"{}").get("installieren", True))
            except (ValueError, AttributeError):
                installieren = True
            text = update_lauf(installieren)
            return self.senden(200, json.dumps({"text": text, "neu": UPDATE["verfuegbar"]}), "application/json")
        if pfad == "/deinstallieren":
            self.text(200, "ok")
            programm_starten(["--deinstallieren"])
            return
        return self.text(404, "Nicht gefunden")

    def do_GET(self):
        pfad = urlparse(self.path).path
        if pfad == "/ping":
            return self.text(200, "ok") if self.key_ok() else self.text(403, "nein")
        if pfad == "/einrichten" and self.key_ok():
            ip_basis = f"http://{aktuelle_ip()}:{PORT}"
            daten = {"name_url": f"{NAME_BASIS}/foto?k={KEY}", "name_ping": f"{NAME_BASIS}/ping?k={KEY}",
                     "ip_url": f"{ip_basis}/foto?k={KEY}", "ip_ping": f"/ping?k={KEY}"}
            html = HANDY_SEITE.replace("%STIL%", STIL).replace("%DATEN%", json.dumps(daten))
            return self.senden(200, html)
        if not self.lokal():
            return self.text(403, "Kein Zugriff")
        if pfad == "/":
            ip = aktuelle_ip()
            html = (PC_SEITE.replace("%ANZ%", f"{anzahl_dateien():,}".replace(",", "."))
                    .replace("%ORDNER%", html_text(str(FOTOS))).replace("%IP%", html_text(ip))
                    .replace("%HANDYURL%", html_text(handy_url()))
                    .replace("%DUP%", "checked" if EINST["duplikate_ueberspringen"] else ""))
            return self.senden(200, html)
        if pfad == "/status":
            with LOCK:
                letzte = list(reversed(LETZTE))
                heute = STATUS["heute"]
            d = {"gesamt": anzahl_dateien(), "heute": heute, "letzte": letzte,
                 "aktiv": time.time() - STATUS["letztes"] < 4, "ip": aktuelle_ip(), "handy_url": handy_url(),
                 "duplikate_ueberspringen": EINST["duplikate_ueberspringen"],
                 "schluessel": KEY, "standard": KEY == standard_schluessel(),
                 "version": VERSION, "update": UPDATE["text"],
                 "ordner": str(FOTOS), "ordner_ok": FOTOS.is_dir()}
            return self.senden(200, json.dumps(d), "application/json")
        if pfad == "/qr.svg":
            return self.senden(200, qr_svg(handy_url()), "image/svg+xml")
        if pfad == "/favicon.ico":
            return self.senden(200, symbol_cache("ico"), "image/x-icon")
        if pfad == "/icon.png":
            return self.senden(200, symbol_cache("png"), "image/png")
        if pfad == "/beenden":
            self.text(200, "ok")
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        self.text(404, "Nicht gefunden")

    def bloecke(self):
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            while True:
                zeile = self.rfile.readline(1024)
                if not zeile:
                    raise IOError("abgebrochen")
                groesse = int(zeile.split(b";")[0].strip() or b"0", 16)
                if groesse == 0:
                    while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):
                        pass
                    return
                rest = groesse
                while rest > 0:
                    b = self.rfile.read(min(1 << 20, rest))
                    if not b:
                        raise IOError("abgebrochen")
                    rest -= len(b)
                    yield b
                self.rfile.readline(1024)
        else:
            rest = int(self.headers.get("Content-Length") or 0)
            while rest > 0:
                b = self.rfile.read(min(1 << 20, rest))
                if not b:
                    raise IOError("abgebrochen")
                rest -= len(b)
                yield b

    def abbrechen(self):
        """Verbindung ohne Antwort abbrechen. Der iPhone-Kurzbefehl stoppt dann mit einer Fehlermeldung,
        statt weiterzumachen – so wird ein nicht gespeichertes Foto nie als erledigt verschoben."""
        self.close_connection = True
        import struct
        try:          # sofort hart schließen (Windows: LINGER aus zwei 16-Bit-Werten, sonst zwei int)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                       struct.pack("HH" if WINDOWS else "ii", 1, 0))
        except OSError:
            pass
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def do_POST(self):
        pfad = urlparse(self.path).path
        if pfad in ("/einstellung", "/ordner", "/deinstallieren", "/schluessel", "/update", "/speicherort"):
            return self.steuerung(pfad)
        if pfad != "/foto":
            return self.text(403, "nein")
        if not self.key_ok():
            log("Foto mit falschem Schlüssel abgelehnt")
            return self.abbrechen()
        STATUS["letztes"] = time.time()
        angekuendigt = self.headers.get("Content-Length") or "chunked"
        log(f"Empfang beginnt von {self.client_address[0]} ({angekuendigt} Bytes angekündigt)")
        start = time.time()
        teil = APP / f"empfang-{threading.get_ident()}-{secrets.token_hex(4)}.teil"
        try:
            h = hashlib.sha256()
            kopf = b""
            datum = None
            rest = b""
            groesse = 0
            with open(teil, "wb") as f:
                for b in self.bloecke():
                    if len(kopf) < 64:
                        kopf += b[: 64 - len(kopf)]
                    if datum is None:
                        puffer = rest + b
                        datum = datum_finden(puffer)
                        rest = puffer[-24:]
                    h.update(b)
                    f.write(b)
                    groesse += len(b)
                    STATUS["letztes"] = time.time()
                f.flush()
                os.fsync(f.fileno())
            if groesse == 0:
                raise IOError("leer")
            digest = h.hexdigest()
            neu = False
            with LOCK:
                vorhanden = INDEX.get(digest)
                if (EINST["duplikate_ueberspringen"] and vorhanden and ablage(vorhanden).is_file()
                        and ablage(vorhanden).stat().st_size == groesse):
                    teil.unlink()                       # schon sicher auf dem Laptop
                    LETZTE.append({"name": Path(vorhanden).name, "zeit": time.time(), "art": "doppelt"})
                else:
                    if not FOTOS.is_dir():
                        FOTOS.mkdir(parents=True, exist_ok=True)   # wirft, wenn die Festplatte fehlt
                    stamm = datum or time.strftime("Foto %Y-%m-%d %H.%M.%S")
                    ziel = freier_pfad(stamm, endung(kopf))
                    shutil.move(str(teil), str(ziel))
                    if ziel.stat().st_size != groesse:
                        raise IOError("Größe stimmt nach dem Speichern nicht")
                    with open(INDEX_DATEI, "a", encoding="utf-8") as f:
                        f.write(f"{digest}\t{ziel.name}\n")
                        f.flush()
                        os.fsync(f.fileno())
                    INDEX[digest] = ziel.name
                    STATUS["heute"] += 1
                    LETZTE.append({"name": ziel.name, "zeit": time.time(), "art": "neu"})
                    _zaehler["zeit"] = 0.0              # Anzahl neu zählen
                    neu = True
            if neu:
                log(f"gespeichert: {ziel.name} ({groesse // 1024} KB, {time.time() - start:.1f} s)")
            return self.text(200, "ja")
        except Exception as e:
            log(f"Fehler beim Empfang: {e!r}")
            try:
                teil.unlink()
            except OSError:
                pass
            return self.abbrechen()


# ---------- Einrichtung (Windows) ----------

def html_text(t):
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def handy_url():
    return f"http://{aktuelle_ip()}:{PORT}/einrichten?k={KEY}"


def laeuft_schon():
    try:
        return urllib.request.urlopen(f"http://127.0.0.1:{PORT}/status", timeout=2).status == 200
    except Exception:
        return False


def warten_bis(bedingung, sekunden):
    ende = time.time() + sekunden
    while time.time() < ende:
        if bedingung():
            return True
        time.sleep(0.1)
    return bedingung()


def shell_ordner(name, ersatz):
    if WINDOWS:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders") as k:
                wert, _ = winreg.QueryValueEx(k, name)
            p = Path(os.path.expandvars(wert))
            if p.is_dir():
                return p
        except OSError:
            pass
    return ersatz


def desktop_ordner():
    return shell_ordner("Desktop", Path.home() / "Desktop")


def startmenue_ordner():
    ersatz = Path(os.environ.get("APPDATA") or Path.home()) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
    return shell_ordner("Programs", ersatz)


def pythonw_pfad():
    exe = Path(sys.executable)
    for kandidat in (exe.with_name("pythonw.exe"), shutil.which("pythonw"), shutil.which("pyw")):
        if kandidat and Path(kandidat).is_file():
            return str(kandidat)
    return str(exe)


def programm_starten(argumente):
    """Installiertes Programm unsichtbar im Hintergrund starten."""
    skript = PROGRAMM if PROGRAMM.is_file() else Path(__file__).resolve()
    flags = (0x00000008 | 0x00000200) if WINDOWS else 0   # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([pythonw_pfad(), str(skript)] + argumente, cwd=str(APP), creationflags=flags,
                     close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)


AUTOSTART = r"Software\Microsoft\Windows\CurrentVersion\Run"
DEINSTALL = r"Software\Microsoft\Windows\CurrentVersion\Uninstall\FotoTransfer"


def verknuepfung(link, ziel, argumente="", symbol=None, beschreibung=""):
    """Echte Windows-Verknüpfung (.lnk) anlegen."""
    if not WINDOWS:
        return False
    ps = ("$s = New-Object -ComObject WScript.Shell; "
          "$l = $s.CreateShortcut($env:FT_LINK); "
          "$l.TargetPath = $env:FT_ZIEL; "
          "if ($env:FT_ARGS) { $l.Arguments = $env:FT_ARGS }; "
          "if ($env:FT_ICON) { $l.IconLocation = $env:FT_ICON + ',0' }; "
          "if ($env:FT_TEXT) { $l.Description = $env:FT_TEXT }; "
          "$l.WorkingDirectory = $env:FT_WD; $l.Save()")
    env = dict(os.environ, FT_LINK=str(link), FT_ZIEL=str(ziel), FT_ARGS=argumente,
               FT_ICON=str(symbol or ""), FT_TEXT=beschreibung, FT_WD=str(APP))
    try:
        link.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                        "-Command", ps], env=env, timeout=60, capture_output=True,
                       creationflags=0x08000000)          # CREATE_NO_WINDOW
    except Exception as e:
        log(f"Verknüpfung fehlgeschlagen ({link.name}): {e!r}")
    return link.is_file()


# ---------- Taskleiste: Windows soll "FotoTransfer" anheften, nicht "Python" ----------

APP_ID = "FotoTransfer.Programm"


def _com_werkzeuge():
    import ctypes
    from ctypes import POINTER, Structure, byref, c_ubyte, c_ulong, c_ushort, c_void_p, c_wchar_p

    class GUID(Structure):
        _fields_ = [("d1", c_ulong), ("d2", c_ushort), ("d3", c_ushort), ("d4", c_ubyte * 8)]

    class PROPERTYKEY(Structure):
        _fields_ = [("fmtid", GUID), ("pid", c_ulong)]

    class PROPVARIANT(Structure):                    # 24 Bytes auf 64-Bit-Windows
        _fields_ = [("vt", c_ushort), ("r1", c_ushort), ("r2", c_ushort), ("r3", c_ushort),
                    ("p", c_void_p), ("p2", c_void_p)]

    ole32 = ctypes.OleDLL("ole32")

    def guid(text):
        g = GUID()
        ole32.CLSIDFromString(c_wchar_p(text), byref(g))
        return g

    def methode(obj, index, *argtypes):
        vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
        fn = ctypes.WINFUNCTYPE(ctypes.HRESULT, c_void_p, *argtypes)(vtbl[index])
        return lambda *a: fn(obj, *a)

    def freigeben(obj):
        if obj:
            vtbl = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
            ctypes.WINFUNCTYPE(c_ulong, c_void_p)(vtbl[2])(obj)

    fmt = "{9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3}"

    def schluessel(pid):
        return PROPERTYKEY(guid(fmt), pid)

    def wert(text):
        pv = PROPVARIANT()                                # leer = VT_EMPTY (entfernt den Wert)
        puffer = None
        if text is not None:
            puffer = ctypes.create_unicode_buffer(text)
            pv.vt = 31                                    # VT_LPWSTR
            pv.p = ctypes.cast(puffer, c_void_p)
        return pv, puffer

    def setzen(store, pid, text):
        pk = schluessel(pid)
        pv, puffer = wert(text)
        methode(store, 6, POINTER(PROPERTYKEY), POINTER(PROPVARIANT))(byref(pk), byref(pv))   # SetValue
        return puffer

    return ctypes, ole32, guid, methode, freigeben, setzen, byref, c_void_p, c_wchar_p


def verknuepfung_app_id(link):
    """Trägt die App-ID in eine .lnk-Datei ein. Dann heftet Windows diese Verknüpfung an, nicht python.exe."""
    if not WINDOWS:
        return True
    try:
        ctypes, ole32, guid, methode, freigeben, setzen, byref, c_void_p, c_wchar_p = _com_werkzeuge()
        try:
            ole32.CoInitialize(None)
        except OSError:
            pass                                          # schon initialisiert
        link_obj, datei, store = c_void_p(), c_void_p(), c_void_p()
        try:
            ole32.CoCreateInstance(byref(guid("{00021401-0000-0000-C000-000000000046}")), None, 1,
                                   byref(guid("{000214F9-0000-0000-C000-000000000046}")), byref(link_obj))
            methode(link_obj, 0, c_void_p, c_void_p)(byref(guid("{0000010B-0000-0000-C000-000000000046}")),
                                                      byref(datei))
            methode(datei, 5, c_wchar_p, ctypes.c_ulong)(str(link), 2)                 # Load, lesen+schreiben
            methode(link_obj, 0, c_void_p, c_void_p)(byref(guid("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")),
                                                      byref(store))
            halten = setzen(store, 5, APP_ID)                                         # System.AppUserModel.ID
            methode(store, 7)()                                                       # Commit
            methode(datei, 6, c_wchar_p, ctypes.c_int)(None, 1)                      # Save
            del halten
        finally:
            for obj in (store, datei, link_obj):
                freigeben(obj)
        return True
    except Exception as e:
        log(f"App-ID für {link.name} nicht gesetzt: {e!r}")
        return False


def fenster_app_id(hwnd, aktiv=True):
    """Setzt (oder entfernt) App-ID und Neustart-Befehl am Fenster, damit "Anheften" FotoTransfer anheftet."""
    if not WINDOWS:
        return
    try:
        ctypes, ole32, guid, methode, freigeben, setzen, byref, c_void_p, c_wchar_p = _com_werkzeuge()
        try:
            ole32.CoInitialize(None)
        except OSError:
            pass
        shell32 = ctypes.OleDLL("shell32")
        store = c_void_p()
        shell32.SHGetPropertyStoreForWindow(c_void_p(hwnd),
                                            byref(guid("{886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99}")), byref(store))
        try:
            befehl = f'"{pythonw_pfad()}" "{PROGRAMM}" --fenster'
            halten = [setzen(store, 5, APP_ID if aktiv else None),                    # App-ID
                      setzen(store, 2, befehl if aktiv else None),                    # RelaunchCommand
                      setzen(store, 3, f"{ICON_DATEI},0" if aktiv else None),         # RelaunchIconResource
                      setzen(store, 4, NAME if aktiv else None)]                      # RelaunchDisplayName
            del halten
        finally:
            freigeben(store)
    except Exception as e:
        log(f"Fenster-App-ID: {e!r}")


def edge_pfad():
    kandidaten = []
    for var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        basis = os.environ.get(var)
        if basis:
            kandidaten.append(Path(basis) / "Microsoft" / "Edge" / "Application" / "msedge.exe")
    if WINDOWS:
        import winreg
        for wurzel in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(wurzel, r"Software\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe") as k:
                    kandidaten.append(Path(winreg.QueryValueEx(k, "")[0]))
            except OSError:
                pass
    for k in kandidaten:
        if k.is_file():
            return str(k)
    return None


def fenster_oeffnen():
    """Programmfenster zeigen: echtes Windows-Fenster (Tkinter). Nur falls das fehlt: App-Fenster über Edge."""
    if not laeuft_schon():
        programm_starten([])
        if not warten_bis(laeuft_schon, 15):
            meldung("FotoTransfer konnte nicht gestartet werden.\n\nDetails: " + str(LOG_DATEI), fehler=True)
            return False
    if fenster_tk():
        return True
    log("Tkinter fehlt – Ersatzfenster über Edge/Browser")
    url = f"http://localhost:{PORT}/"
    edge = edge_pfad()
    if edge:
        subprocess.Popen([edge, f"--app={url}", "--window-size=1060,800"], close_fds=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        webbrowser.open(url)
    return True


# ---------- Programmfenster (Windows-Oberfläche) ----------

def server_anfrage(pfad, daten=None, zeit=3):
    """Spricht mit dem Empfangsdienst im Hintergrund. Gibt (Statuscode, Inhalt) zurück, bei Fehler (0, b"")."""
    try:
        if daten is None:
            req = urllib.request.Request(f"http://127.0.0.1:{PORT}{pfad}")
        else:
            req = urllib.request.Request(f"http://127.0.0.1:{PORT}{pfad}", data=daten, method="POST",
                                         headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=zeit) as r:
            return r.status, r.read()
    except Exception:
        return 0, b""


def zeit_text(t):
    jetzt = time.localtime()
    z = time.localtime(t)
    if (z.tm_year, z.tm_yday) == (jetzt.tm_year, jetzt.tm_yday):
        return time.strftime("%H:%M", z)
    return time.strftime("%d.%m. %H:%M", z)


def fenster_tk():
    """Öffnet das Programmfenster. False, wenn Tkinter nicht vorhanden ist."""
    try:
        import tkinter as tk
        from tkinter import messagebox, ttk
    except ImportError:
        return False
    # Nur ein Fenster gleichzeitig: ein zweiter Start holt das vorhandene Fenster nach vorn.
    sperre = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sperre.bind(("127.0.0.1", PORT + 1))
        sperre.listen(5)
    except OSError:
        sperre.close()
        try:
            with socket.create_connection(("127.0.0.1", PORT + 1), timeout=2) as c:
                c.sendall(b"zeigen")
        except OSError:
            pass
        return True
    if WINDOWS:
        import ctypes
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_ID)
        except Exception:
            pass
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    try:
        app = Programmfenster(tk, ttk, messagebox, sperre)
        app.root.mainloop()
    finally:
        try:
            sperre.close()
        except OSError:
            pass
    return True


class Programmfenster:
    GRUEN, BLAU, ROT = "#0f7b0f", "#0a66d6", "#c42b1c"

    def __init__(self, tk, ttk, messagebox, sperre):
        import queue
        self.tk, self.ttk, self.messagebox = tk, ttk, messagebox
        self.sperre = sperre
        self.queue = queue.Queue()
        self.ende = False
        self.fehler = 0
        self.haken_sperre = 0.0
        self.letzte_liste = None
        self.qr_text = None

        root = self.root = tk.Tk()
        root.title(f"FotoTransfer {VERSION}")
        root.geometry("660x640")
        root.minsize(600, 560)
        try:
            if WINDOWS and ICON_DATEI.is_file():
                root.iconbitmap(default=str(ICON_DATEI))
            else:
                import base64
                self._icon = tk.PhotoImage(data=base64.b64encode(symbol_cache("png")).decode("ascii"))
                root.iconphoto(True, self._icon)
        except Exception as e:
            log(f"Fenstersymbol: {e!r}")

        stil = ttk.Style(root)
        if "vista" in stil.theme_names():
            stil.theme_use("vista")
        schrift = "Segoe UI" if WINDOWS else "DejaVu Sans"
        stil.configure(".", font=(schrift, 10))
        stil.configure("Titel.TLabel", font=(schrift, 17, "bold"))
        stil.configure("Zahl.TLabel", font=(schrift, 30, "bold"))
        stil.configure("Klein.TLabel", font=(schrift, 9), foreground="#5c5c5c")
        stil.configure("Status.TLabel", font=(schrift, 11, "bold"))
        stil.configure("Schluessel.TLabel", font=("Consolas" if WINDOWS else "DejaVu Sans Mono", 13, "bold"))
        stil.configure("TLabelframe.Label", font=(schrift, 10, "bold"))
        stil.configure("Treeview", rowheight=26)
        hinter = stil.lookup("TFrame", "background") or "#f0f0f0"
        root.configure(background=hinter)

        aussen = ttk.Frame(root, padding=(18, 14, 18, 14))
        aussen.pack(fill="both", expand=True)
        aussen.columnconfigure(0, weight=1)
        aussen.rowconfigure(1, weight=1)

        # Kopfzeile
        kopf = ttk.Frame(aussen)
        kopf.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        try:
            import base64
            self._kopfbild = tk.PhotoImage(data=base64.b64encode(symbol_png(32)).decode("ascii"))
            ttk.Label(kopf, image=self._kopfbild).pack(side="left", padx=(0, 10))
        except Exception:
            pass
        ttk.Label(kopf, text="FotoTransfer", style="Titel.TLabel").pack(side="left")
        self.neustart_knopf = ttk.Button(kopf, text="Empfang neu starten", command=self.neu_starten)
        self.status = ttk.Label(kopf, text="●  Verbinde …", style="Status.TLabel", foreground="#5c5c5c")
        self.status.pack(side="right")

        # Linke Spalte
        links = ttk.Frame(aussen)
        links.grid(row=1, column=0, sticky="nsew")
        links.columnconfigure(0, weight=1)
        links.rowconfigure(1, weight=1)

        f1 = ttk.Labelframe(links, text=" Fotos und Videos im Speicherort ", padding=(14, 8, 14, 12))
        f1.grid(row=0, column=0, sticky="ew")
        f1.columnconfigure(0, weight=1)
        self.anzahl = ttk.Label(f1, text="–", style="Zahl.TLabel")
        self.anzahl.grid(row=0, column=0, sticky="w")
        self.heute = ttk.Label(f1, text=" ", style="Klein.TLabel")
        self.heute.grid(row=1, column=0, sticky="w")
        ttk.Button(f1, text="Ordner öffnen", command=self.ordner_oeffnen).grid(
            row=0, column=1, rowspan=2, sticky="e", ipadx=8, ipady=4)
        self.ordner = str(FOTOS)
        self.ordner_text = ttk.Label(f1, text="Speicherort: –", style="Klein.TLabel", wraplength=430, justify="left")
        self.ordner_text.grid(row=2, column=0, sticky="w", pady=(8, 0))
        ttk.Button(f1, text="Speicherort ändern …", command=self.speicherort_aendern).grid(
            row=2, column=1, sticky="e", pady=(8, 0))

        f2 = ttk.Labelframe(links, text=" Zuletzt empfangen ", padding=(10, 8, 10, 10))
        f2.grid(row=1, column=0, sticky="nsew", pady=12)
        f2.columnconfigure(0, weight=1)
        f2.rowconfigure(0, weight=1)
        self.liste = ttk.Treeview(f2, columns=("name", "zeit"), show="headings", height=7, selectmode="none")
        self.liste.heading("name", text="Datei", anchor="w")
        self.liste.heading("zeit", text="Zeit", anchor="w")
        self.liste.column("name", anchor="w", stretch=True, width=300)
        self.liste.column("zeit", anchor="w", stretch=False, width=150)
        self.liste.grid(row=0, column=0, sticky="nsew")

        f3 = ttk.Labelframe(links, text=" Einstellungen ", padding=(14, 8, 14, 12))
        f3.grid(row=2, column=0, sticky="ew")
        f3.columnconfigure(0, weight=1)
        self.dup = tk.BooleanVar(value=True)
        ttk.Checkbutton(f3, text="Doppelte Fotos überspringen", variable=self.dup,
                        command=self.haken_geaendert).grid(row=0, column=0, sticky="w")
        ttk.Label(f3, style="Klein.TLabel", wraplength=480, justify="left",
                  text="Wird ein Foto geschickt, das schon auf dem Laptop ist, wird es nicht noch einmal "
                       "gespeichert. Ohne Haken wird jedes Foto gespeichert – auch doppelt.").grid(
            row=1, column=0, sticky="w", padx=(22, 0), pady=(2, 0))
        self.haken_info = ttk.Label(f3, text=" ", style="Klein.TLabel")
        self.haken_info.grid(row=2, column=0, sticky="w", padx=(22, 0))

        # Ausklappbereich: Einrichtung & Verbindung (wird nur zum Einrichten gebraucht)
        self.klapp_knopf = ttk.Button(aussen, command=self.klappen,
                                      text="▸   iPhone einrichten  ·  Verbindung  (nur zum Einrichten nötig)")
        self.klapp_knopf.grid(row=2, column=0, sticky="ew", pady=(12, 0), ipady=4)
        self.klapp = ttk.Labelframe(aussen, text=" iPhone einrichten und Verbindung ", padding=(14, 8, 14, 12))
        self.klapp.columnconfigure(1, weight=1)
        self.qr = tk.Canvas(self.klapp, width=190, height=190, background="white", highlightthickness=0)
        self.qr.grid(row=0, column=0, rowspan=3, sticky="nw", padx=(0, 16))
        ttk.Label(self.klapp, wraplength=330, justify="left",
                  text="Den QR-Code mit der iPhone-Kamera scannen und den Link öffnen. Dort steht, wie der "
                       "Kurzbefehl gebaut wird, und es wird geprüft, ob das iPhone diesen Laptop erreicht.").grid(
            row=0, column=1, sticky="nw")
        self.url = tk.StringVar(value="")
        ttk.Entry(self.klapp, textvariable=self.url, state="readonly").grid(row=1, column=1, sticky="ew", pady=8)
        self.verbindung = ttk.Label(self.klapp, wraplength=330, justify="left", style="Klein.TLabel", text=" ")
        self.verbindung.grid(row=2, column=1, sticky="nw")
        sz = ttk.Frame(self.klapp)
        sz.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        ttk.Label(sz, text="Schlüssel:").pack(side="left")
        self.schluessel_text = ttk.Label(sz, text="–", style="Schluessel.TLabel")
        self.schluessel_text.pack(side="left", padx=(6, 6))
        self.schluessel_art = ttk.Label(sz, text="", style="Klein.TLabel")
        self.schluessel_art.pack(side="left")
        kn = ttk.Frame(self.klapp)
        kn.grid(row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Button(kn, text="Neuen Schlüssel erstellen …", command=lambda: self.schluessel_aendern("neu")).pack(
            side="left")
        ttk.Button(kn, text="Zurück zum Standard", command=lambda: self.schluessel_aendern("standard")).pack(
            side="left", padx=(6, 0))
        self.offen = False

        # Fußzeile
        fuss = ttk.Frame(aussen)
        fuss.grid(row=4, column=0, sticky="ew", pady=(12, 0))
        fuss.columnconfigure(0, weight=1)
        self.update_text = ttk.Label(fuss, text=f"Version {VERSION}", style="Klein.TLabel")
        self.update_text.grid(row=0, column=0, sticky="w")
        self.update_knopf = ttk.Button(fuss, text="Nach Updates suchen", command=self.update_suchen)
        self.update_knopf.grid(row=0, column=1, sticky="e")
        ttk.Label(fuss, style="Klein.TLabel", wraplength=440, justify="left",
                  text="Fenster schließen? Kein Problem – der Empfang läuft im Hintergrund weiter "
                       "und startet automatisch mit Windows.").grid(row=1, column=0, sticky="w", pady=(8, 0))
        ttk.Button(fuss, text="Deinstallieren …", command=self.deinstallieren).grid(row=1, column=1, sticky="e",
                                                                                    pady=(8, 0))

        root.protocol("WM_DELETE_WINDOW", self.schliessen)
        threading.Thread(target=self._abfrage_schleife, daemon=True).start()
        threading.Thread(target=self._sperre_schleife, daemon=True).start()
        root.after(150, self._queue_lesen)
        root.after(200, self.nach_vorn)
        root.after(1500, lambda: self.update_suchen(automatisch=True))   # beim Start gleich nach Updates sehen
        self.hwnd = None
        if WINDOWS:
            root.after(300, self._app_id_setzen)

    # --- Hintergrund-Threads (dürfen das Fenster nicht direkt anfassen) ---
    def _abfrage_schleife(self):
        while not self.ende:
            code, inhalt = server_anfrage("/status")
            try:
                d = json.loads(inhalt) if code == 200 else None
            except ValueError:
                d = None
            self.queue.put(("status", d))
            time.sleep(1)

    def _sperre_schleife(self):
        while not self.ende:
            try:
                verb, _ = self.sperre.accept()
            except OSError:
                return
            try:
                verb.settimeout(2)
                befehl = verb.recv(16)
                if befehl == b"zeigen":
                    self.queue.put(("zeigen", None))
                elif befehl == b"schliessen":
                    self.queue.put(("schliessen", None))
            except OSError:
                pass
            finally:
                verb.close()

    def _queue_lesen(self):
        if self.ende:
            return
        try:
            while True:
                art, wert = self.queue.get_nowait()
                if self.ende:
                    return
                if art == "status":
                    self.status_zeigen(wert)
                elif art == "zeigen":
                    self.nach_vorn()
                elif art == "haken":
                    self.haken_ergebnis(*wert)
                elif art == "update":
                    self.update_ergebnis(*wert)
                elif art == "schluessel":
                    self.schluessel_ergebnis(*wert)
                elif art == "speicherort":
                    self.speicherort_ergebnis(*wert)
                elif art == "schliessen":
                    self.schliessen()
                    return
        except Exception as e:
            if type(e).__name__ != "Empty":
                log(f"Fenster: {e!r}")
        if not self.ende:
            self.root.after(150, self._queue_lesen)

    # --- Anzeige ---
    def nach_vorn(self):
        r = self.root
        r.deiconify()
        r.lift()
        r.attributes("-topmost", True)
        r.after(300, lambda: r.attributes("-topmost", False))
        r.focus_force()

    def status_zeigen(self, d):
        if d is None:
            self.fehler += 1
            if self.fehler >= 3:
                self.status.configure(text="●  Empfang läuft nicht", foreground=self.ROT)
                if not self.neustart_knopf.winfo_ismapped():
                    self.neustart_knopf.pack(side="right", padx=(0, 12))
            return
        self.fehler = 0
        if self.neustart_knopf.winfo_ismapped():
            self.neustart_knopf.pack_forget()
        if d.get("aktiv"):
            self.status.configure(text="●  Empfange …", foreground=self.BLAU)
        else:
            self.status.configure(text="●  Bereit", foreground=self.GRUEN)
        self.anzahl.configure(text=f"{d['gesamt']:,}".replace(",", "."))
        if "ordner" in d:
            self.ordner = d["ordner"]
            if d.get("ordner_ok", True):
                self.ordner_text.configure(text=f"Speicherort: {self.ordner}", foreground="")
            else:
                self.ordner_text.configure(text=f"Speicherort nicht erreichbar: {self.ordner}\n"
                                                "Ist die Festplatte angeschlossen? Fotos werden so lange nicht "
                                                "gespeichert (sie bleiben auf dem iPhone).", foreground=self.ROT)
        h = d.get("heute", 0)
        self.heute.configure(text="1 neu seit dem Start" if h == 1 else (f"{h} neu seit dem Start" if h else " "))
        if d["letzte"] != self.letzte_liste:
            self.letzte_liste = d["letzte"]
            self.liste.delete(*self.liste.get_children())
            if not d["letzte"]:
                self.liste.insert("", "end", values=("Noch nichts empfangen.", ""))
            for x in d["letzte"]:
                zeit = ("schon da · " if x.get("art") == "doppelt" else "") + zeit_text(x["zeit"])
                self.liste.insert("", "end", values=(x["name"], zeit))
        if d["handy_url"] != self.qr_text:
            self.qr_text = d["handy_url"]
            self.url.set(self.qr_text)
            self.qr_zeichnen(self.qr_text)
            self.verbindung.configure(
                text=f"Das iPhone findet diesen Laptop im WLAN unter „fototransfer.local“ – auch wenn sich "
                     f"die Adresse ändert (gerade: {d['ip']}).")
        if "version" in d:
            if str(self.update_knopf.cget("state")) != "disabled":
                self.update_text.configure(text=f"Version {d['version']} · Updates: {d.get('update', '')}")
            if d["version"] != VERSION and not self.ende:
                log(f"Fenster: Empfang läuft jetzt mit Version {d['version']} – öffne Fenster neu")
                self.schliessen()
                programm_starten(["--fenster"])
                return
        if "schluessel" in d:
            self.schluessel_text.configure(text=d["schluessel"])
            self.schluessel_art.configure(text="(Standard – passt zum fertigen Kurzbefehl)" if d.get("standard")
                                          else "(eigener – im Kurzbefehl muss dieser stehen)")
        if time.time() > self.haken_sperre and bool(self.dup.get()) != d["duplikate_ueberspringen"]:
            self.dup.set(d["duplikate_ueberspringen"])

    def qr_zeichnen(self, text):
        c = self.qr
        c.delete("all")
        m = qr_matrix(text)
        n = len(m) + 8
        groesse = int(c.cget("width"))
        zelle = max(groesse // n, 1)
        rand = (groesse - zelle * n) // 2 + 4 * zelle
        for y, zeile in enumerate(m):
            for x, dunkel in enumerate(zeile):
                if dunkel:
                    x0, y0 = rand + x * zelle, rand + y * zelle
                    c.create_rectangle(x0, y0, x0 + zelle, y0 + zelle, fill="black", width=0)

    # --- Knöpfe ---
    def klappen(self):
        self.offen = not self.offen
        text = "iPhone einrichten  ·  Verbindung  (nur zum Einrichten nötig)"
        if self.offen:
            self.klapp.grid(row=3, column=0, sticky="ew", pady=(8, 0))
            self.klapp_knopf.configure(text="▾   " + text)
            r = self.root
            r.update_idletasks()
            noetig = r.winfo_reqheight()
            if r.winfo_height() < noetig:
                r.geometry(f"{r.winfo_width()}x{noetig}")
        else:
            self.klapp.grid_remove()
            self.klapp_knopf.configure(text="▸   " + text)

    def schluessel_aendern(self, aktion):
        if aktion == "neu":
            frage = ("Wirklich einen neuen Schlüssel erstellen?\n\n"
                     "Danach funktioniert der bisherige Kurzbefehl auf dem iPhone NICHT mehr, bis dort in "
                     "beiden Aktionen „Inhalte von URL abrufen“ der neue Schlüssel eingetragen ist.\n\n"
                     "Nur nötig, wenn ein zweiter PC im selben WLAN FotoTransfer nutzt oder der alte "
                     "Schlüssel nicht mehr sicher ist.")
        else:
            if not standard_schluessel():
                self.messagebox.showinfo("FotoTransfer", "Auf diesem PC ist kein Standard-Schlüssel hinterlegt.",
                                         parent=self.root)
                return
            frage = ("Zurück zum Standard-Schlüssel „" + standard_schluessel() + "“?\n\n"
                     "Das ist der Schlüssel, der im fertigen Kurzbefehl steht.")
        if not self.messagebox.askyesno("FotoTransfer", frage, parent=self.root):
            return

        def senden():
            code, inhalt = server_anfrage("/schluessel", json.dumps({"aktion": aktion}).encode(), zeit=5)
            self.queue.put(("schluessel", (code == 200, inhalt)))
        threading.Thread(target=senden, daemon=True).start()

    def schluessel_ergebnis(self, ok, inhalt):
        if not ok:
            self.messagebox.showerror("FotoTransfer", "Der Schlüssel konnte nicht geändert werden.\n"
                                      "Läuft der Empfang?", parent=self.root)
            return
        try:
            k = json.loads(inhalt)["schluessel"]
        except (ValueError, KeyError):
            return
        self.schluessel_text.configure(text=k)
        if k != standard_schluessel():
            self.messagebox.showinfo("FotoTransfer", f"Neuer Schlüssel: {k}\n\nIm Kurzbefehl auf dem iPhone in "
                                     f"beiden Aktionen „Inhalte von URL abrufen“ das Ende der Adresse auf\n\n"
                                     f"?k={k}\n\nändern.", parent=self.root)

    def update_suchen(self, automatisch=False):
        """Nach Updates sehen und, wenn es eins gibt, fragen. Beim Start automatisch, sonst per Knopf."""
        if str(self.update_knopf.cget("state")) == "disabled":
            return
        self.update_knopf.configure(state="disabled")
        self.update_text.configure(text=f"Version {VERSION} · Suche nach Updates …")

        def suchen():
            code, inhalt = server_anfrage("/update", json.dumps({"installieren": False}).encode(), zeit=90)
            try:
                d = json.loads(inhalt) if code == 200 else {"text": "Prüfung nicht möglich – läuft der Empfang?"}
            except ValueError:
                d = {"text": "Prüfung nicht möglich"}
            self.queue.put(("update", (d, automatisch)))
        threading.Thread(target=suchen, daemon=True).start()

    def update_ergebnis(self, d, automatisch):
        self.update_knopf.configure(state="normal")
        self.update_text.configure(text=f"Version {VERSION} · Updates: {d.get('text', '')}")
        neu = d.get("neu")
        if not neu:
            if not automatisch:
                self.messagebox.showinfo("FotoTransfer", f"Du hast die neueste Version ({VERSION}).\n\n"
                                         f"{d.get('text', '')}", parent=self.root)
            return
        if not self.messagebox.askyesno("FotoTransfer", f"Es gibt ein Update: Version {neu}\n"
                                        f"(installiert ist {VERSION}).\n\nJetzt aktualisieren? Das dauert nur "
                                        "ein paar Sekunden, Fotos und Einstellungen bleiben erhalten.",
                                        parent=self.root):
            return
        self.update_knopf.configure(state="disabled")
        self.update_text.configure(text=f"Version {VERSION} · Update auf {neu} wird installiert …")

        def installieren():
            code, inhalt = server_anfrage("/update", json.dumps({"installieren": True}).encode(), zeit=90)
            try:
                text = json.loads(inhalt)["text"] if code == 200 else "Update nicht möglich – läuft der Empfang?"
            except (ValueError, KeyError):
                text = "Update nicht möglich"
            self.queue.put(("update", ({"text": text}, True)))
        threading.Thread(target=installieren, daemon=True).start()

    def _app_id_setzen(self):
        try:
            self.hwnd = int(self.root.wm_frame(), 16)
            fenster_app_id(self.hwnd, True)
        except Exception as e:
            log(f"Fenster-ID: {e!r}")

    def ordner_oeffnen(self):
        try:
            Path(self.ordner).mkdir(parents=True, exist_ok=True)
            if WINDOWS:
                os.startfile(self.ordner)
        except OSError as e:
            self.messagebox.showerror("FotoTransfer", f"Ordner konnte nicht geöffnet werden:\n{e}")

    def speicherort_aendern(self):
        from tkinter import filedialog
        start = self.ordner if Path(self.ordner).is_dir() else str(Path.home())
        neu = filedialog.askdirectory(parent=self.root, initialdir=start, mustexist=False,
                                      title="Wo sollen die Fotos vom iPhone gespeichert werden?")
        if not neu:
            return
        neu = os.path.normpath(neu)
        if not self.messagebox.askyesno(
                "FotoTransfer", f"Neue Fotos ab jetzt hier speichern?\n\n{neu}\n\n"
                "Die bisherigen Fotos bleiben im alten Ordner und werden nicht verschoben.", parent=self.root):
            return

        def senden():
            code, inhalt = server_anfrage("/speicherort", json.dumps({"pfad": neu}).encode(), zeit=20)
            self.queue.put(("speicherort", (code, inhalt)))
        threading.Thread(target=senden, daemon=True).start()

    def speicherort_ergebnis(self, code, inhalt):
        try:
            d = json.loads(inhalt) if inhalt else {}
        except ValueError:
            d = {}
        if code == 200:
            self.ordner = d.get("ordner", self.ordner)
            self.ordner_text.configure(text=f"Speicherort: {self.ordner}", foreground="")
            self.messagebox.showinfo("FotoTransfer", f"Neue Fotos werden ab jetzt hier gespeichert:\n\n{self.ordner}",
                                     parent=self.root)
        else:
            self.messagebox.showerror("FotoTransfer", d.get("fehler") or "Der Speicherort konnte nicht geändert "
                                      "werden. Läuft der Empfang?", parent=self.root)

    def haken_geaendert(self):
        wert = bool(self.dup.get())
        self.haken_sperre = time.time() + 5
        self.haken_info.configure(text="Speichere …")
        threading.Thread(target=self._haken_senden, args=(wert,), daemon=True).start()

    def _haken_senden(self, wert):
        code, _ = server_anfrage("/einstellung", json.dumps({"duplikate_ueberspringen": wert}).encode(), zeit=5)
        self.queue.put(("haken", (code == 200, wert)))

    def haken_ergebnis(self, ok, wert):
        self.haken_sperre = time.time() + 1.5
        if ok:
            self.haken_info.configure(text="✓ Gespeichert")
        else:
            self.dup.set(not wert)
            self.haken_info.configure(text="Konnte nicht gespeichert werden – läuft der Empfang?")
        if getattr(self, "_info_timer", None):
            self.root.after_cancel(self._info_timer)
        self._info_timer = self.root.after(2500, lambda: self.haken_info.configure(text=" "))

    def neu_starten(self):
        programm_starten([])
        self.status.configure(text="●  Starte …", foreground="#5c5c5c")

    def deinstallieren(self):
        if not self.messagebox.askyesno("FotoTransfer", "FotoTransfer wirklich deinstallieren?\n\n"
                                        "Die Fotos im Ordner „Handy-Fotos“ bleiben erhalten.", parent=self.root):
            return
        self.ende = True
        self.root.withdraw()
        deinstallieren(nachfragen=False)
        self.root.destroy()

    def schliessen(self):
        self.ende = True
        if self.hwnd:
            fenster_app_id(self.hwnd, False)          # Windows verlangt das Entfernen vor dem Schließen
        try:
            self.sperre.close()
        except OSError:
            pass
        self.root.destroy()


def meldung(text, frage=False, fehler=False):
    """Windows-Meldungsfenster. Gibt bei Fragen True für "Ja" zurück."""
    if not WINDOWS:
        print(text)
        return True
    import ctypes
    art = (0x04 | 0x20) if frage else (0x10 if fehler else 0x40)     # Ja/Nein+Frage, Fehler, Info
    return ctypes.windll.user32.MessageBoxW(None, text, NAME, art | 0x10000) == 6   # MB_SETFOREGROUND


def server_stoppen():
    if laeuft_schon():
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{PORT}/beenden", timeout=3)
        except Exception:
            pass
        warten_bis(lambda: not laeuft_schon(), 5)


def fenster_schliessen():
    """Ein offenes Programmfenster (z. B. der alten Version) schließen."""
    try:
        with socket.create_connection(("127.0.0.1", PORT + 1), timeout=2) as c:
            c.sendall(b"schliessen")
    except OSError:
        return

    def frei():
        t = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            t.bind(("127.0.0.1", PORT + 1))
            return True
        except OSError:
            return False
        finally:
            t.close()
    if not warten_bis(frei, 5):
        print("  ! Bitte das offene FotoTransfer-Fenster schließen – die neue Version öffnet sich danach.")


INSTALL_DATEI = APP / "installierte-version.txt"


def pins_reparieren():
    """An die Taskleiste/Start angeheftete FotoTransfer-Verknüpfungen auf das richtige Symbol setzen
    und den Symbol-Zwischenspeicher von Windows auffrischen (sonst bleibt ein leeres Symbol stehen)."""
    if not WINDOWS:
        return
    basis = Path(os.environ.get("APPDATA") or "") / "Microsoft" / "Internet Explorer" / "Quick Launch" / "User Pinned"
    ps = ("$s = New-Object -ComObject WScript.Shell; "
          "Get-ChildItem -LiteralPath $env:FT_PINS -Filter *.lnk -Recurse -ErrorAction SilentlyContinue | "
          "ForEach-Object { $l = $s.CreateShortcut($_.FullName); "
          "if ($l.Arguments -like '*FotoTransfer*' -or $_.BaseName -eq 'FotoTransfer') { "
          "$l.IconLocation = $env:FT_ICON + ',0'; $l.Save(); Write-Output $_.FullName } }")
    gefunden = []
    if basis.is_dir():
        try:
            r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass",
                                "-Command", ps], env=dict(os.environ, FT_PINS=str(basis), FT_ICON=str(ICON_DATEI)),
                               timeout=60, capture_output=True, text=True, creationflags=0x08000000)
            gefunden = [Path(z.strip()) for z in r.stdout.splitlines() if z.strip()]
        except Exception as e:
            log(f"Angeheftete Symbole: {e!r}")
    for link in gefunden:
        verknuepfung_app_id(link)
    if gefunden:
        log(f"{len(gefunden)} angeheftete Verknüpfung(en) repariert")
    ie4 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "ie4uinit.exe"
    if ie4.is_file():
        try:
            subprocess.run([str(ie4), "-show"], timeout=60, capture_output=True, creationflags=0x08000000)
        except Exception as e:
            log(f"Symbol-Zwischenspeicher: {e!r}")


def installation_aktualisieren(neu=False):
    """Symbol, Registry und Verknüpfungen auf den Stand dieser Version bringen.
    Läuft bei der Installation und nach jedem Update einmal (so kommen auch solche Änderungen per Update an)."""
    alles_ok = True
    try:
        ICON_DATEI.write_bytes(symbol_ico())
    except OSError as e:
        log(f"Symbol nicht geschrieben: {e!r}")
    if STANDARD_SCHLUESSEL:
        try:
            STANDARD_DATEI.write_text(STANDARD_SCHLUESSEL, encoding="utf-8")
        except OSError:
            pass
    if not WINDOWS:
        INSTALL_DATEI.write_text(VERSION, encoding="utf-8")
        return True
    pyw = pythonw_pfad()
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, NAME, 0, winreg.REG_SZ, f'"{pyw}" "{PROGRAMM}"')
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, DEINSTALL) as k:
            for name, wert in (("DisplayName", NAME), ("DisplayVersion", VERSION), ("Publisher", NAME),
                               ("DisplayIcon", str(ICON_DATEI)), ("InstallLocation", str(APP)),
                               ("UninstallString", f'"{pyw}" "{PROGRAMM}" --deinstallieren')):
                winreg.SetValueEx(k, name, 0, winreg.REG_SZ, wert)
            for name, wert in (("NoModify", 1), ("NoRepair", 1), ("EstimatedSize", 100)):
                winreg.SetValueEx(k, name, 0, winreg.REG_DWORD, wert)
    except OSError as e:
        log(f"Registry: {e!r}")
        alles_ok = False
    args = f'"{PROGRAMM}" --fenster'
    text = "Fotos und Videos vom iPhone empfangen"
    links = [startmenue_ordner() / "FotoTransfer.lnk"]
    desk = desktop_ordner() / "FotoTransfer.lnk"
    if neu or desk.is_file():                      # vom Nutzer gelöschte Desktop-Symbole nicht zurückholen
        links.append(desk)
    for link in links:
        if verknuepfung(link, pyw, args, ICON_DATEI, text):
            if not verknuepfung_app_id(link):
                alles_ok = False
        else:
            alles_ok = False
    if neu and not verknuepfung(desktop_ordner() / "Handy-Fotos.lnk", FOTOS, beschreibung="Fotos vom iPhone"):
        alles_ok = False
    pins_reparieren()
    try:
        INSTALL_DATEI.write_text(VERSION, encoding="utf-8")
    except OSError:
        pass
    log(f"Installation auf Version {VERSION} aktualisiert ({'ok' if alles_ok else 'mit Fehlern'})")
    return alles_ok


def einrichten():
    print("\n  FotoTransfer wird installiert …\n")
    einstellungen_laden()                                  # gewählten Speicherort beibehalten
    fenster_schliessen()                                   # offenes Fenster schließen
    server_stoppen()                                       # alte Version beenden
    # Programm an festen Ort kopieren
    quelle = Path(__file__).resolve()
    if quelle != PROGRAMM.resolve():
        inhalt = quelle.read_bytes()
        if inhalt.startswith(b"@"):          # aus FotoTransfer.bat: erste (Batch-)Zeile zum Kommentar machen
            inhalt = b"# " + inhalt
        tmp = PROGRAMM.with_suffix(".neu")
        tmp.write_bytes(inhalt)
        os.replace(tmp, PROGRAMM)
    for alt in (APP / "FotoTransfer.py",):                 # Datei der Vorgängerversion
        try:
            alt.unlink()
        except OSError:
            pass
    print("  ✓ Programm installiert")
    ok = installation_aktualisieren(neu=True)
    if WINDOWS:
        print("  ✓ Empfang startet automatisch mit Windows")
        print("  ✓ In Windows unter „Apps“ eingetragen (dort auch deinstallierbar)")
        if ok:
            print("  ✓ Symbole im Startmenü und auf dem Desktop (lässt sich an die Taskleiste anheften)")
        else:
            print(f"  ! Nicht alle Symbole konnten angelegt werden. Fotos liegen in: {FOTOS}")
    programm_starten([])
    if not warten_bis(laeuft_schon, 15):
        print("\n  ✗ FotoTransfer konnte nicht gestartet werden.")
        print(f"    Details stehen in: {LOG_DATEI}")
        return False
    print("  ✓ Empfang läuft\n")
    print("  Falls Windows gleich fragt, ob Python ins Netzwerk darf: „Zulassen“ klicken.\n")
    programm_starten(["--fenster"])
    return True


def deinstallieren(nachfragen=True):
    if nachfragen and not meldung("FotoTransfer wirklich deinstallieren?\n\n"
                                  "Die Fotos im Ordner „Handy-Fotos“ bleiben erhalten.", frage=True):
        return
    server_stoppen()
    if WINDOWS:
        import winreg
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, NAME)
        except OSError:
            pass
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, DEINSTALL)
        except OSError:
            pass
    for link in (startmenue_ordner() / "FotoTransfer.lnk", desktop_ordner() / "FotoTransfer.lnk"):
        try:
            link.unlink()
        except OSError:
            pass
    # Schlüssel, Index und Einstellungen bleiben liegen: Nach einer Neuinstallation
    # funktioniert der Kurzbefehl auf dem iPhone dann sofort wieder.
    for datei in (PROGRAMM, ICON_DATEI, PROGRAMM.with_suffix(".alt"), PROGRAMM.with_suffix(".neu"), INSTALL_DATEI):
        try:
            datei.unlink()
        except OSError:
            pass
    log("deinstalliert")
    einstellungen_laden()
    meldung("FotoTransfer wurde deinstalliert.\n\nDie Fotos liegen weiterhin hier:\n" + str(FOTOS))


# ---------- Start ----------

KEY = schluessel_laden()
NAME_BASIS = f"http://{MDNS_NAME}:{PORT}"


def server_starten():
    try:
        if LOG_DATEI.exists() and LOG_DATEI.stat().st_size > 2_000_000:
            LOG_DATEI.unlink()
    except OSError:
        pass
    for p in APP.glob("*.teil"):     # Reste abgebrochener Übertragungen
        try:
            p.unlink()
        except OSError:
            pass
    index_laden()
    einstellungen_laden()
    ThreadingHTTPServer.daemon_threads = True
    ThreadingHTTPServer.allow_reuse_address = not WINDOWS   # unter Windows würde das Doppelstarts erlauben
    try:
        server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError:
        log("läuft schon (Port belegt) – beende mich")
        return
    SERVER["server"] = server
    threading.Thread(target=wachhalter, daemon=True).start()
    threading.Thread(target=mdns_dienst, daemon=True).start()
    threading.Thread(target=update_schleife, daemon=True).start()
    log(f"gestartet – Version {VERSION} – {NAME_BASIS} (gerade {aktuelle_ip()}) – Ordner {FOTOS} – "
        f"{len(INDEX)} Fotos bekannt")
    try:
        if Path(__file__).resolve() == PROGRAMM.resolve():
            fertig = INSTALL_DATEI.read_text(encoding="utf-8").strip() if INSTALL_DATEI.exists() else ""
            if fertig != VERSION:                       # erste Ausführung nach einem Update
                threading.Thread(target=installation_aktualisieren, daemon=True).start()
    except OSError:
        pass
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    server.server_close()
    log("beendet")
    if UPDATE["neustart"]:
        nach_update_neu_starten()


if __name__ == "__main__":
    if "--einrichten" in sys.argv:
        ok = einrichten()
        sys.exit(0 if ok else 1)
    elif "--deinstallieren" in sys.argv or "--entfernen" in sys.argv:
        deinstallieren(nachfragen="--ohne-frage" not in sys.argv)
    elif "--fenster" in sys.argv:
        fenster_oeffnen()
    else:
        server_starten()
