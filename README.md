# Smart Fades Remote

Ein Swarm-Stack für Music Assistant und zwei Analyse-Worker. Das offizielle
Server-Image bleibt updatefähig. Der Server lädt den Ordner `smart_fades/`
über einen schreibgeschützten Bind-Mount anstelle des eingebauten Providers.
Der Mount und die internen Schnittstellen sind auf Music Assistant 2.11.1
mit Python 3.14 ausgelegt. Prüfe beides bei größeren Updates.

## In Portainer einrichten

1. Warte auf den erfolgreichen [Worker-Build](https://github.com/StefanWokusch/smart-fades-remote/actions/workflows/build-worker.yml).
   Gib bei einem privaten Paket den Swarm-Knoten über Portainer Lesezugriff auf GHCR.
2. Kopiere `smart_fades/` auf den NAS-Knoten nach `/opt/smart-fades-remote/smart_fades/`.
   Dort müssen direkt `__init__.py`, `manifest.json`, `dispatch.py`, `remote.py` und `transport.py` liegen.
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

Das Plugin prüft beide Dienstnamen im Standardnetz des Stacks über `GET /ready`.
Es liest lokale Musiktitel auf dem Server, dekodiert sie und schickt je einen Titel
pro verfügbarem Worker per `POST /analyze` über TLS 1.3 mit gemeinsamem Schlüssel.
Die Übertragung nutzt Mono-PCM mit 44,1 kHz und 16 Bit, rund 21 MB pro vier Minuten.
Der Server speichert die zurückgegebenen Analysedaten und mischt die Übergänge selbst.
Gespeicherte Analysen bleiben nutzbar, wenn beide Worker aus sind. Ein abgeschalteter
Knoten bleibt bei 0/1. Der andere übernimmt die Warteschlange. Die Hintergrundanalyse
umfasst lokale Musiktitel von 1 bis 1800 Sekunden. Radio und Hörbücher sind ausgenommen.

Die Worker verwenden das offizielle Image 2.11.1 als Basis für Python, die
Abhängigkeiten und den originalen Analysator. Tini startet ausschließlich
`worker.py`. Jeder Worker benötigt AVX2 auf x86, zwei CPU-Kerne, 4 GB RAM und
beim ersten Start Internetzugriff für den Modelldownload. Das Modell liegt im
lokalen Volume des jeweiligen Knotens. Die Worker brauchen weder NAS-Zugriff
noch veröffentlichte Ports oder Traefik.

## Wartung

Music Assistant erwartet die [Domain smart_fades](https://github.com/music-assistant/server/blob/2.11.1/music_assistant/controllers/streams/audio_analysis.py#L479-L481)
und [lehnt doppelte Domains ab](https://github.com/music-assistant/server/blob/2.11.1/music_assistant/mass.py#L1927-L1937).
Prüfe bei Serverupdates den Python-Pfad und die Schnittstellen mit
`sudo sh check-image.sh IMAGE`. Zum Rückbau deaktiviere das Plugin und entferne
die Worker, den Plugin-Mount und die SF-Variablen aus demselben Stack.

GitHub Actions prüft die Swarm-Datei, die Auftragsverteilung, TLS und den
Ablauf mit zwei synthetischen FLAC-Dateien einschließlich einer Überblendung
bei unerreichbaren Workern. Der Workflow veröffentlicht nur das Worker-Image
in GHCR. Das Deployment erfolgt separat in Portainer.
