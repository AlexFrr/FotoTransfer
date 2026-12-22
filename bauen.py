"""Baut FotoTransfer: Update-Dateien (öffentlich, ohne Schlüssel) und die Installations-.bat (mit Schlüssel).

    FT_SCHLUESSEL=xxxxxxxx python3 bauen.py

Quelle ist FotoTransfer.pyw. Ergebnis: version.json (daneben) und build/FotoTransfer.bat.
Nach dem Bauen FotoTransfer.pyw + version.json committen und pushen – dann holen sich alle PCs das Update.
Die .bat enthält den Schlüssel und gehört NICHT ins Repo (build/ ist in .gitignore).
"""
import hashlib
import json
import os
import re
import sys
from pathlib import Path

HIER = Path(__file__).parent
SCHLUESSEL = os.environ.get("FT_SCHLUESSEL", "").strip()
if not re.fullmatch(r"[a-z0-9]{8}", SCHLUESSEL):
    sys.exit("Bitte den Standard-Schlüssel angeben: FT_SCHLUESSEL=xxxxxxxx python3 bauen.py")
quelle = (HIER / "FotoTransfer.pyw").read_text(encoding="utf-8").replace("\r\n", "\n")
LEER = 'STANDARD_SCHLUESSEL = ""'
assert quelle.count(LEER) == 1, "Platzhalter für den Schlüssel fehlt"
assert SCHLUESSEL not in quelle, "Schlüssel darf nicht im Quellcode stehen"
compile(quelle, "FotoTransfer.pyw", "exec")
version = re.search(r'^VERSION = "([0-9.]+)"', quelle, re.M).group(1)

# 1) Öffentliches Update: ohne Schlüssel
oeffentlich = quelle.encode("utf-8")
(HIER / "FotoTransfer.pyw").write_bytes(oeffentlich)
(HIER / "version.json").write_text(json.dumps({
    "version": version, "datei": "FotoTransfer.pyw",
    "sha256": hashlib.sha256(oeffentlich).hexdigest()}, indent=2) + "\n", encoding="utf-8")
print(f"Update-Dateien für Version {version}: FotoTransfer.pyw + version.json")

# 2) Installations-.bat: mit Schlüssel
py = quelle.replace(LEER, f'STANDARD_SCHLUESSEL = "{SCHLUESSEL}"')

BATCH = r"""
:bat
setlocal
title FotoTransfer
cd /d "%~dp0"
call :finde
if defined PY goto :los
echo.
echo   Einmalig wird jetzt Python installiert (dauert 1-3 Minuten) ...
echo.
where winget >nul 2>nul
if errorlevel 1 goto :store
winget install -e --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements
call :finde
if defined PY goto :los
winget install -e --id Python.Python.3.12 --silent --accept-package-agreements --accept-source-agreements
call :finde
if defined PY goto :los
:store
echo.
echo   Python konnte nicht automatisch installiert werden.
echo   Gleich oeffnet sich der Microsoft Store: dort "Python" von
echo   "Python Software Foundation" installieren und danach
echo   FotoTransfer.bat nochmal doppelklicken.
echo.
pause
start "" "ms-windows-store://search/?query=Python"
exit /b 1
:los
%PY% -x "%~f0" --einrichten
if errorlevel 1 pause
exit /b
:finde
set "PY="
py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul
if not errorlevel 1 (set "PY=py -3" & exit /b 0)
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 8) else 1)" >nul 2>nul
if not errorlevel 1 (set "PY=python" & exit /b 0)
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*" "%ProgramFiles%\Python3*") do if exist "%%~D\python.exe" set PY="%%~D\python.exe"
exit /b 0
"""

# Sicherheitsprüfungen, damit beide "Sprachen" sich nicht in die Quere kommen
assert "'''" not in py and "'''" not in BATCH, "Dreifach-Anführungszeichen würden den Batch-Teil zerstören"
assert not re.search(r"^[ \t]*:", py, re.M), "Python-Zeile beginnt mit ':' – cmd würde sie als Sprungmarke sehen"
assert all(ord(c) < 128 for c in BATCH), "Batch-Teil muss reines ASCII sein"
assert py.count("\n:bat") == 0

gesamt = "@echo off & goto :bat\n" + py.rstrip("\n") + "\n\n\nr'''" + BATCH + "'''\n"
gesamt = gesamt.replace("\r\n", "\n").replace("\n", "\r\n")      # Windows-Zeilenenden (wichtig für cmd)
(HIER / "build").mkdir(exist_ok=True)
(HIER / "build" / "FotoTransfer.bat").write_bytes(gesamt.encode("utf-8"))
print("FotoTransfer.bat gebaut:", len(gesamt.encode()), "Bytes")
