# Smart Fades Remote

Ein Swarm-Stack für Music Assistant und zwei Analyse-Worker. Das offizielle
Server-Image bleibt updatefähig. Beim Start lädt der Server die in der Stackdatei festgelegte Version von GitHub,
prüft sie und speichert das Archiv unter `/data/.smart-fades-<Commit>.zip`.
Er ersetzt nur den Provider `smart_fades` im Container und ruft anschließend den
originalen Startbefehl auf. Weitere Starts derselben Version verwenden die lokale
Kopie. Der Startbefehl und die internen Schnittstellen sind auf Music Assistant
2.11.1 mit Python 3.14 ausgelegt.

## In Portainer einrichten

1. Warte auf den erfolgreichen [Worker-Build](https://github.com/StefanWokusch/smart-fades-remote/actions/workflows/build-worker.yml).
   Gib bei einem privaten Paket den Swarm-Knoten über Portainer Lesezugriff auf GHCR.
2. Entferne beim Wechsel von der alten Vorlage nur den bisherigen Bind-Mount
   für `/opt/smart-fades-remote/smart_fades`. Für die erste Installation muss
   der Server `codeload.github.com` erreichen können.
3. Aktualisiere den bestehenden Stack **musicassistant** mit [docker-stack.yml](docker-stack.yml).
   Behalte seinen Dienstnamen, Datenordner, Musikordner, Streaming-Port, die Platzierung
   und die bisherigen Traefik-Einstellungen bei. Stelle sicher, dass nur eine Instanz
   auf die vorhandene Datenbank zugreift. Der Streaming-Port der Vorlage ist 18097.
4. Setze unter **Environment variables** einmal `SF_TOKEN` für alle drei Dienste.
   Erzeuge 64 zufällige Hex-Zeichen mit `openssl rand -hex 32`. Der Wert ist nur
   für die Verbindung zwischen Plugin und Workern bestimmt. Wer den Swarm-Dienst
   inspizieren darf, kann seine Umgebungsvariablen lesen.
   Die allgemeine Vorlage erwartet außerdem `MA_DATA_DIR`, `MA_MUSIC_DIR`,
   `MA_HOST` (Hostname ohne Schema), `SF_LAPTOP_NODE` und `SF_AI_NODE`.
   Bei einer bereits angepassten Datei mit eingetragenen Werten entfallen diese fünf Variablen.
5. Aktiviere **Smart Fades Remote** unter Audioanalyse und wähle Smart Fades
   als Überblendmodus. Wähle mindestens die mittlere Puffergröße.

## Ablauf

Music Assistant baut die Verbindungen zu den beiden Workern auf. Die internen
Adressen `SF_WORKER_URL` und `SF_WORKER_2_URL` stehen bereits im Stack.
Das Plugin prüft beide Dienstnamen im Standardnetz des Stacks über `GET /ready`.
Es liest lokale Musiktitel auf dem Server, dekodiert sie und schickt je einen Titel
pro verfügbarem Worker per `POST /analyze` über TLS 1.3 mit gemeinsamem Schlüssel.
Die Übertragung nutzt Mono-PCM mit 44,1 kHz und 16 Bit, rund 21 MB pro vier Minuten.
Der Server speichert die zurückgegebenen Analysedaten und mischt die Übergänge selbst.
Gespeicherte Analysen bleiben nutzbar, wenn beide Worker aus sind. Ein abgeschalteter
Knoten bleibt bei 0/1. Der andere übernimmt die Warteschlange. Die Hintergrundanalyse
umfasst lokale Musiktitel von 1 bis 1800 Sekunden. Radio und Hörbücher sind ausgenommen.

Bei einem lokalen Lesefehler während der Übertragung protokolliert Music Assistant
`Local audio failed for` mit Quelle und Titel-ID. Der Worker erhält den nächsten
Titel. Der fehlerhafte Titel bleibt offen und wird frühestens nach einer Stunde
erneut versucht. Ein Neustart des Plugins löscht diese Wartefrist.
Bei einem Verbindungsabbruch kann ein anderer Worker den Titel übernehmen.

Die Worker verwenden das offizielle Image 2.11.1 als Basis für Python, die
Abhängigkeiten und den originalen Analysator. Tini startet ausschließlich
`worker.py`. Jeder Worker benötigt AVX2 auf x86, zwei CPU-Kerne, 4 GB RAM und
beim ersten Start Internetzugriff für den Modelldownload. Das Modell liegt im
lokalen Volume des jeweiligen Knotens. Die Worker brauchen weder NAS-Zugriff
noch veröffentlichte Ports oder Traefik.

## Wartung

Music Assistant erwartet die [Domain smart_fades](https://github.com/music-assistant/server/blob/2.11.1/music_assistant/controllers/streams/audio_analysis.py#L479-L481)
und [lehnt doppelte Domains ab](https://github.com/music-assistant/server/blob/2.11.1/music_assistant/mass.py#L1927-L1937).
Die Vorgabe für `SF_PLUGIN_VERSION` enthält den Git-Commit und den SHA-256-Wert
des Installationsskripts. Ändere sie nur für einen gezielten Versionswechsel.
Der Installer prüft zusätzlich die fünf Providerdateien. Bei fehlgeschlagenem
Download oder ungültiger Prüfsumme startet ein frischer Container mit dem
mitgelieferten Provider. Die Logs melden `Smart Fades Remote unavailable`.
Ein beschädigtes Archiv muss aus dem Cache entfernt oder eine andere Version
eingestellt werden. Beim nächsten Start lädt der Dienst die fehlende Version.

Prüfe nach größeren Updates den Startbefehl und die Schnittstellen des offiziellen
Images. Zum Rückbau deaktiviere das Plugin und entferne `entrypoint`, `command`,
die Worker und die SF-Variablen aus demselben Stack.

Für eine neue Plugin-Version aktualisiere nach Änderungen an den Providerdateien
`EXPECTED` in `install.py` mit dem von `python install.py` gemeldeten Wert.
Committe die Änderung und führe `python install.py` erneut aus. Übernimm die
ausgegebene Kombination aus Commit und Prüfsumme als `SF_PLUGIN_VERSION`.
`python tests/test_install.py` prüft die Startlogik mit temporären Dateien.

GitHub Actions prüft die Swarm-Datei, die Auftragsverteilung, TLS und den
Ablauf mit zwei synthetischen FLAC-Dateien einschließlich einer Überblendung
bei unerreichbaren Workern. Der Workflow veröffentlicht nur das Worker-Image
in GHCR. Das Deployment erfolgt separat in Portainer.
