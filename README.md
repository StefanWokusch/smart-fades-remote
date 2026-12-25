# Smart Fades Remote, Beat Detection Remote und Sonic Analysis Remote

Ein Swarm-Stack für Music Assistant und zwei skalierbare Worker-Dienste. Das offizielle
Server-Image bleibt updatefähig. Beim Start liest der Server die Loader- und Plugin-Version
aus den öffentlichen Metadaten von `smart-fades-worker:file-v2`. Er lädt das
passende Archiv von GitHub, prüft es und speichert es unter
`/data/.smart-fades-<Commit>.zip`. Er ersetzt die Provider `smart_fades` und `sonic_analysis`
im Container, ergänzt `beat_detection` und ruft anschließend den originalen Startbefehl auf.
Der Startbefehl und die internen Schnittstellen sind auf Music Assistant
2.11.1 mit Python 3.14 ausgelegt. Smart Fades verwendet weiterhin Analyseversion 3,
Sonic Analysis verwendet Version 1.

## In Portainer einrichten

1. Warte auf den erfolgreichen [Worker-Build](https://github.com/StefanWokusch/smart-fades-remote/actions/workflows/build-worker.yml).
   Gib bei einem privaten Paket den Swarm-Knoten über Portainer Lesezugriff auf GHCR.
2. Entferne beim Wechsel von der alten Vorlage nur den bisherigen Bind-Mount
   für `/opt/smart-fades-remote/smart_fades`. Für die erste Installation muss
   der Server Zugriff auf die öffentliche GitHub Container Registry (inklusive Weiterleitungen),
   `raw.githubusercontent.com` und `codeload.github.com` haben.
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

## Ähnliche Titel mit Sonic finden (optional)

1. Aktualisiere die Worker und den Music-Assistant-Dienst wie unten beschrieben.
   Lasse **Smart Fades Remote** aktiviert. Es nimmt die Verbindung der Worker an.
2. Aktiviere unter **Audioanalyse** den Anbieter **Sonic Analysis Remote**.
   Eine vorhandene Konfiguration für `sonic_analysis` verwendet nach dem Update
   bereits den neuen Anbieter. Im Worker-Log erscheint `Starting job … (sonic_analysis)`.
3. Aktiviere unter **Plugins** den Anbieter **Sonic Similarity**. Beginne mit
   der Standardsuche nach Klangeigenschaften (Traits). Wenn der Index anfangs
   leer ist, lasse ihn nach der Analyse neu aufbauen. Der optionale Character-Index
   nutzt die ebenfalls gespeicherten CLAP-Daten. Lasse die KI-Textsuche auf
   dem NAS ausgeschaltet. Sie würde ihr eigenes Modell auf dem Server laden.

Für Sonic ist kein zusätzlicher Dienst, Port oder Schlüssel erforderlich.
Aktuelle Worker wechseln bei Bedarf zwischen beiden Warteschlangen. Frühere
`file-v2`-Worker bearbeiten weiterhin ausschließlich Smart Fades.
Jede Analyse liest die Datei separat. Bereits vorhandene Smart-Fades-Ergebnisse
bleiben erhalten. Die Ähnlichkeitssuche und ihr Index laufen auf dem Server.

Beim ersten Sonic-Auftrag lädt der Worker das CLAP-Modell von Hugging Face
und speichert es unter `/models/huggingface` im vorhandenen Volume. Jede Replik
benötigt zusätzlichen Arbeitsspeicher. Starte mit einer Replik je aktivem Rechner.
Falls der Modelldownload scheitert, pausiert die Replik Sonic für fünf Minuten
und nimmt weiter Smart-Fades-Aufträge an.

## Umstieg und Skalierung

Aktualisiere beim Umstieg Plugin und Worker im selben Stack. Entferne einen
alten Portainer-Wert für `SF_PLUGIN_VERSION`, damit die Vorgabe im YAML greift.
Behalte `SF_TOKEN` bei. Die alten `SF_WORKER_URL` und `SF_WORKER_2_URL` entfallen.
Lasse `SF_PLUGIN_VERSION` auf dem Standardwert `latest`. Die Worker verwenden
den beweglichen Tag `file-v2`. Dieser Kanal überträgt Originaldateien und ist mit dem früheren PCM-Protokoll
`pull-v1` inkompatibel. Alte Worker erhalten keine Aufträge von diesem Plugin.

Für spätere Updates lasse Portainer die Images neu abrufen und aktualisiere
den Stack. Falls der Dienst `music-assistant` unverändert weiterläuft, erzwinge
für diesen Dienst ein Update, damit er das Plugin beim Start neu prüft.
Ein laufender Container aktualisiert sich nicht selbst. Der alte Worker-Tag
`latest` bleibt für frühere Installationen reserviert.

Setze `deploy.replicas` im jeweiligen Worker-Dienst auf die gewünschte Anzahl,
zum Beispiel 2 bei `smart-fades-laptop` und 4 bei `smart-fades-ai`.
Beide beginnen mit je einer Replik. Setze 0 zum Pausieren eines Dienstes.
Zum kurzfristigen Ändern reicht „Scale“ in Portainer. Übernimm dauerhafte Werte
auch ins Stack-YAML, damit sie beim erneuten Deployment erhalten bleiben.
Lasse `music-assistant` bei genau einer Replik. Bei ausgeschaltetem Zielrechner
wartet dessen Dienst auf den Knoten, andere Worker arbeiten unabhängig weiter.

## Ablauf

Jede Replik meldet sich nach dem Laden der Modelle selbst beim Plugin an.
Sie verbindet sich über das Standardnetz des Stacks mit `SF_SERVER`
(Standardwert `music-assistant`) auf TCP-Port 8943. TLS 1.3 authentifiziert
beide Seiten mit dem gemeinsamen Schlüssel. Es wird kein Port für Worker auf
dem Host veröffentlicht. Das Plugin protokolliert die Anmeldung. Im Log des
Workers erscheinen `Registered with`, `Starting job` und `Sent analysis`.

Jede freie Replik fordert einen Titel an. Für beide Analysen liest Music Assistant
die Originaldatei über den lokalen Musikanbieter und sendet sie in Blöcken
von bis zu 256 KiB. Unterstützt sind lokale, einzelne Dateien mit 1 bis 1800
Sekunden Laufzeit und höchstens 2 GiB. Das Plugin kann alle Repliken gleichzeitig
beliefern. Die verfügbare Bandbreite und die Lesegeschwindigkeit des NAS begrenzen
den Durchsatz. Der Worker erhält keine Dateipfade.

Pro Replik wird Platz für eine temporäre Datei im Container benötigt. FFmpeg
liest sie direkt über den Dateideskriptor und erzeugt Mono-PCM mit 44,1 kHz
und 16 Bit für den Analysator. Die temporäre Kopie wird nach Abschluss oder
Abbruch geschlossen und gelöscht. Im Worker-Log bestätigt `original bytes`
den Empfang und `decoding locally` den Beginn der lokalen Verarbeitung.
Die separate Loudness-Analyse von Music Assistant bleibt unverändert.

Jede Verbindung hat höchstens einen Auftrag. Bei einem Abbruch gibt das
Plugin diesen zur erneuten Vergabe frei. Nach einem Neustart liest es die
offenen Titel aus der Mediathek. Der Server speichert die Ergebnisse und
mischt die Übergänge selbst. Gespeicherte Analysen bleiben nutzbar,
wenn alle Worker aus sind. Radio und Hörbücher sind ausgenommen.

Bei einem lokalen Lesefehler während der Übertragung protokolliert Music Assistant
`Local audio failed for` mit Quelle und Titel-ID. Der Worker erhält den nächsten
Titel. Der fehlerhafte Titel bleibt offen und wird frühestens nach einer Stunde
erneut versucht. Ein Neustart des Plugins löscht diese Wartefrist.
Einzelne fehlerhafte Audiopakete toleriert der Worker, wenn FFmpeg höchstens
ein Prozent der Frames als fehlerhaft meldet und die dekodierte Dauer bei
Fehlermeldungen um höchstens ein Prozent und maximal zwei Sekunden abweicht.
`Recovered audio` kennzeichnet einen erfolgreichen Dekodiervorgang mit Fehlern.
Bei `Decode or analysis failed` findest du die Job-ID im Music-Assistant-Log
unter `could not analyze` zusammen mit Quelle und Titel-ID. Nach wiederholten
Dekodierfehlern wartet das Plugin erst eine Stunde, dann sechs und danach
jeweils 24 Stunden. Ein Plugin-Neustart setzt diese Fristen zurück.
Analysefehler ohne Dekodierfehler werden nach einer Stunde erneut versucht.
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
Der Stack liest den Commit und die Prüfsummen aus derselben veröffentlichten
Version von `file-v2`. Das Image-Label `io.github.stefanwokusch.smart-fades.loader`
enthält den SHA-256-Wert von `bootstrap.py`. Der Server lädt den Loader aus dem
angegebenen Commit und prüft ihn vor der Ausführung. Der Stack bleibt beim
Loader-Update unverändert. Der Server vertraut dem Herausgeber des Worker-Images.
Das Image-Label `io.github.stefanwokusch.smart-fades.plugin` liefert
Git-Commit und SHA-256 des Installationsskripts. Der Updater prüft das Skript,
der Installer zusätzlich die neun Providerdateien. Der Server lädt keine
Image-Layer des Workers herunter.

Wenn der Abruf oder die Prüfung scheitert, verwendet der Updater das zuletzt
erfolgreich geladene Paar aus Loader und Plugin-Archiv unter `/data`. Bei der ersten Installation
ohne verwendbare Kopie bleibt der mitgelieferte Provider im frischen Container.
Schütze das beschreibbare Datenverzeichnis vor unbefugten Änderungen.
Für einen gezielten Rollback setze `SF_PLUGIN_VERSION` auf `<Commit>:<SHA-256>`
und beide Worker-Tags auf denselben Commit.

Prüfe nach größeren Updates den Startbefehl und die Schnittstellen des offiziellen
Images. Zum Rückbau deaktiviere beide Remote-Anbieter und entferne `entrypoint`, `command`,
die Worker und die SF-Variablen aus demselben Stack.

Für eine neue Plugin-Version aktualisiere nach Änderungen an den Providerdateien
`EXPECTED` in `install.py` mit dem von `python install.py` gemeldeten Wert.
GitHub Actions trägt den von `python install.py` ermittelten Wert beim Build
ins Image ein und aktualisiert nach den Tests den Tag `file-v2`.
`python tests/test_install.py` prüft die Startlogik mit temporären Dateien.

GitHub Actions prüft die Swarm-Datei, die Auftragsverteilung beim Skalieren und Trennen, TLS und den
Ablauf mit zwei synthetischen FLAC-Dateien einschließlich der Sonic-Ähnlichkeitssuche und einer Überblendung
bei unerreichbaren Workern. Der Workflow veröffentlicht nur das Worker-Image
in GHCR. Das Deployment erfolgt separat in Portainer.

## Beat Detection Remote (optional)

Aktualisiere den Server und die Worker über denselben Tag `file-v2`.
Lass Smart Fades Remote als gemeinsamen Listener aktiviert. Füge unter
**Audioanalyse** den Anbieter **Beat Detection Remote** hinzu. Er hat einen
eigenen Fortschritt, eigene Ergebnisse (Version 1) und einen eigenen Durchlauf
pro Datei. Ältere Worker erhalten weiterhin nur ihre bisherigen Aufgaben.
`SF_BEAT_HITS` wird ignoriert. Vorhandene Smart-Fades-Zeilen der Versionen
3 und 4 bleiben gültig. Neue Smart-Fades-Ergebnisse verwenden Version 3.

Die Worker nutzen die lokalen Maxima der Beat-This-Ausgabe vor der DBN-Nachbearbeitung.
Ein Treffer benötigt einen positiven Logit und einen gleichzeitigen Anstieg im
Log-Mel-Spektrum. Das ist eine Schätzung, keine Erkennung einzelner Instrumente.
`extra_data.beat_detection_v1.frames` und `downbeats` enthalten sortierte Frame-Indizes
mit 50 Hz. Taktanfänge sind eine Teilmenge der Treffer. Leere Listen sind gültig.
Die regulären Zeitstempel in `beats` und `downbeats` bleiben für Überblendungen erhalten.
Pro Treffer enthalten `strength`, `bass` und `high` die Stärke des spektralen
Anstiegs im gesamten Spektrum, im Bass und in den Höhen (0–100, relativ zum
Titel). Das Modell wird im Worker nur einmal geladen.

## TODO

- [ ] Umbenennung von `smart-fades-remote` in `music-assistant-remote-analysis` prüfen.
  Der neue Name würde Smart Fades, Sonic Analysis und Beat Detection gleichermaßen abdecken.
  Vor der Umstellung die Verweise im Build-Workflow, im Loader, im Stack und in den Tests prüfen
  und sicherstellen, dass bestehende Installationen weiterhin Updates erhalten.
