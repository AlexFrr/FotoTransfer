# FotoTransfer

Fotos und Videos vom iPhone per WLAN auf einen Windows-PC – über einen iOS-Kurzbefehl.

## Auto-Update

Installierte Programme prüfen alle 6 Stunden (und per Knopf im Programmfenster) `version.json` in diesem Repo.
Ist die Version höher, wird `FotoTransfer.pyw` geladen, die SHA-256-Prüfsumme kontrolliert und das Update
still installiert – nie während einer Übertragung. Startet die neue Version nicht, wird automatisch die alte
wiederhergestellt und diese Version nicht noch einmal versucht.

## Neue Version veröffentlichen

1. `FotoTransfer.pyw` ändern und `VERSION = "…"` erhöhen.
2. `FT_SCHLUESSEL=<standard-schlüssel> python3 bauen.py` → aktualisiert `version.json`, baut `build/FotoTransfer.bat`.
3. `FotoTransfer.pyw` und `version.json` committen und pushen.

Der Standard-Schlüssel des Kurzbefehls steht nur in der `.bat` (für Neuinstallationen) und nie in diesem Repo.
