# Smart Fades Remote

Eigenständiges Ersatz-Plugin für Music Assistant 2.11.1 mit einem externen Analyse-Worker.
Keine Serverquellen, kein Rebase, kein eigener Image-Build. Der Worker benutzt das
offizielle 2.11.1-Image als Python-Laufzeit mit dem Originalanalysator. Sein eigener
Entrypoint startet ausschließlich den Worker. Er braucht weder die Musikfreigabe noch
das Datenverzeichnis des Servers.

## Einbauprinzip

Music Assistant 2.11.1 verlangt für den Smart-Fades-Mixer die Domain `smart_fades`.
Ein zweiter Community-Provider kann diese Domain nicht registrieren. Deshalb wird der
Ordner `smart_fades/` schreibgeschützt genau über den eingebauten Provider gemountet.
Das ist ein Docker-Plugin-Ersatz, keine Installation per Community-Katalog. Das
offizielle Server-Image und die restlichen Provider bleiben unverändert. Im laufenden
Container ist nur die Remote-Variante des Providers sichtbar.

## Installation auswählen

| Rechner | Worker | Ergänzung für den laufenden Server |
|---|---|---|
| Beide im selben Docker Swarm | [Portainer-Stack](portainer-worker.yaml) | [Swarm-Ausschnitt](server-swarm-snippet.yaml) |
| Worker als eigenständiger Docker-Host im LAN | [Docker Compose](compose.worker.yaml) | [LAN-Ausschnitt](server-snippet.yaml) |

Nutze genau eine Variante. Die beiden Server-Ausschnitte sind zum Einfügen in den
vorhandenen Dienst gedacht. Der Worker benötigt keinerlei Zugriff auf das NAS.

## Variante A – Portainer im selben Swarm

1. Ermittele auf einem Manager mit `sudo docker node ls` den Hostnamen des
   leistungsstarken Knotens. Er muss beim ersten Start online sein und auf x86
   AVX2 unterstützen. Plane mindestens zwei CPU-Kerne und 4 GB RAM ein.
2. Erzeuge einmalig ein gemeinsames Overlay-Netz und ein zufälliges Docker Secret
   auf dem Manager. Die Vorlage veröffentlicht keinen Host-Port.

```sh
sudo docker network create --driver overlay sf-analysis
openssl rand -hex 32 | sudo docker secret create sf_token -
```

3. Lege in Portainer im Swarm einen neuen Stack `smart-fades-worker` aus einem
   Git-Repository an. Verwende `https://github.com/StefanWokusch/smart-fades-remote.git`,
   Branch `refs/heads/main`, Compose-Pfad `portainer-worker.yaml`. Setze
   `SF_WORKER_NODE` auf den exakten Hostnamen aus Schritt 1. Portainer benötigt
   auch die Datei `worker.py` aus dem Repository für die Docker Config.
4. Kopiere den Wert hinter `SF_WORKER_SHA256=` aus dem Worker-Log. Der Worker
   lädt beim ersten Start das Modell aus dem Internet. Er behält das TLS-Zertifikat
   und die Modelle im lokalen Volume auf diesem Knoten.
5. Klone dieses Repository auf dem NAS nach `/opt/smart-fades-remote` oder
   passe den Quellpfad an. Prüfe im Projektordner mit `sudo sh check-image.sh IMAGE`
   das tatsächlich eingesetzte Server-Image. Vergleiche den ausgegebenen
   Plugin-Pfad mit dem Mount-Ziel.
6. Übernimm [server-swarm-snippet.yaml](server-swarm-snippet.yaml) in den
   **bestehenden** Stack. Ergänze das Netzwerk und das Secret jeweils im Dienst
   und auf oberster Ebene. Behalte alle bisherigen Netzwerke bei. War bislang kein
   Netzwerk angegeben, behalte zusätzlich `default` am Dienst und definiere
   `default: {}` unter `networks`. Setze den Fingerabdruck aus Schritt 4 ein.
   Behalte Image, Dienstname, Daten, Musik und Ports bei und aktualisiere den
   bestehenden Dienst mit einer Replik. Fahre mit „Wiedergabe prüfen“ fort.

Bei Änderungen an `worker.py` muss auch die unveränderliche Docker Config
einen neuen Namen bekommen, etwa `worker_v2` an beiden Stellen. Updates des
normalen Music-Assistant-Servers erfordern keine neue Worker-Config.

## Variante B – eigenständiger Worker im LAN

1. Kopiere `worker.py` und `compose.worker.yaml` in einen eigenen Ordner.
   Erzeuge in diesem Ordner einmalig eine Datei `sf_token` mit einem zufälligen
   Schlüssel. Kopiere sie über eine geschützte Verbindung auch zum NAS. Niemals
   in Git einchecken oder als Klartext in den Stack schreiben.
2. Setze die lokale IPv4-Adresse des Workers. Erlaube TCP 8943 nur vom NAS.
   Der erste Start benötigt Internet für den Modelldownload. Der Worker benötigt
   AVX2 auf x86, mindestens zwei CPU-Kerne und 4 GB RAM.
3. Starte im Worker-Ordner unter Linux mit diesen Befehlen. Erzeuge das Token nur
   bei der ersten Einrichtung und behalte es bei Updates.

```sh
(umask 077 && set -C && openssl rand -hex 32 > sf_token)
sudo env SF_WORKER_LAN_IP=192.168.0.X docker compose -f compose.worker.yaml up -d
sudo env SF_WORKER_LAN_IP=192.168.0.X docker compose -f compose.worker.yaml logs --tail 30
```

Ersetze `192.168.0.X` durch die echte LAN-IP des Workers. Übernimm den Wert hinter
`SF_WORKER_SHA256=` aus dem lokalen Worker-Log. Der Fingerabdruck gehört zum
TLS-Zertifikat im Docker-Volume `sf_models`. Behalte das Volume. Bei einem neuen
Zertifikat muss der Fingerabdruck am Server erneut gesetzt werden.

### Bestehenden Music-Assistant-Dienst für den LAN-Worker ergänzen

1. Kopiere den Ordner `smart_fades` inklusive aller drei Dateien und die identische
   Token-Datei so auf den NAS-Host, wie es `server-snippet.yaml` vorgibt. Pfad bei
   Bedarf anpassen. Beide Container müssen die jeweilige Token-Datei lesen können.
2. Prüfe mit `sudo sh check-image.sh ghcr.io/music-assistant/server:2.11.1` auf einem
   Docker-Host im Plugin-Projekt den Mount-Pfad für dieses Image.
3. Ergänze im vorhandenen Stack beim bestehenden Dienst
   `music-assistant` nur die zwei Umgebungsvariablen und die zwei Mounts aus
   `server-snippet.yaml`. Setze die HTTPS-Adresse mit der LAN-IP und den
   Fingerabdruck. Behalte Image, Dienstname, /data, Musik, Netzwerk und Ports bei.
   Das Snippet ist kein eigener Stack. Betreibe weiterhin nur eine Server-Instanz.
4. Aktualisiere diesen Dienst.

## Wiedergabe prüfen

Aktiviere in Music Assistant unter Audioanalyse **Smart Fades Remote**, falls
der Provider noch nicht aktiv ist. Wähle für den Wiedergabetest mindestens die
mittlere Puffergröße und Smart Fades als Überblendmodus. Wähle zwei bereits
analysierte Titel.

## Betrieb und Grenzen

* Der Server fragt den Worker ab und sendet einzelne lokale Musiktitel als
  Mono-PCM mit 44,1 kHz und 16 Bit über HTTPS. Das sind rund 21 MB pro vier Minuten.
  Die Decodierung sowie der Echtzeit-Mix bleiben auf dem NAS.
* Der Worker liefert Beatpositionen, Tonart, Energie- und Gesangsverlauf zurück.
  Music Assistant speichert die Ergebnisse über seine eigene Analyse-Schnittstelle.
  Es gibt keinen zweiten Datenbankschreiber. Eine unterbrochene Analyse beginnt beim
  nächsten Versuch wieder am Anfang des betroffenen Titels.
* Bei einem unerreichbaren Worker versucht das Plugin nach 60 Sekunden erneut, ihn
  zu erreichen. Nach dem ersten Durchlauf prüft es nach einer Minute erneut, danach
  alle 15 Minuten. Der Worker kann ausgeschaltet werden. Fehlende Analysen können
  zu normalem Crossfade führen.
* Version 1 unterstützt einen Worker und lokale Musiktitel mit bekannter Dauer von
  1 bis 1800 Sekunden. Längere DJ-Mixe, Radio, Hörbücher und externe Streamingdienste
  werden nicht vorgerechnet. Solche Einträge können als ausstehend sichtbar bleiben.
  Die erste Ausführung verarbeitet die geeignete Bibliothek automatisch.
* Für normale Serverupdates bleibt der Mount erhalten. Die Worker-Version ist
  unabhängig festgelegt. Bei einem Python-Wechsel kann sich der Pfad ändern, bei
  internen API-Änderungen kann das Plugin ein Update brauchen. Prüfe dafür das neue
  Image vor dem Wechsel mit `sudo sh check-image.sh IMAGE`. Der Test prüft Importe
  und Schnittstellen. Er ersetzt keinen Wiedergabetest.
* Zur Rückkehr zum Original deaktiviere den Remote-Provider, entferne nur die
  Ergänzungen aus dem gewählten Ausschnitt und aktualisiere denselben Dienst. Auf CPUs
  ohne AVX2 kann das Original weiterhin keine lokale ML-Analyse durchführen.

## Reproduzierbarer Test

Führe unter Linux im Projektordner `sudo sh tests/run.sh` aus. Das Skript lädt das
Originalmodell und verwendet zwei kurzlebige Testcontainer in einem internen Netz,
eine temporäre Datenbank und zwei erzeugte FLAC-Dateien. Die Testkonfiguration
enthält ausschließlich ein Dummy-Token. Keine produktiven Daten oder Geräte werden
eingebunden. Der Test prüft Authentifizierung, Protokollversion, Zertifikat,
Analyse, Speicherung und den echten SmartCrossFade-Mixer nach einem Plugin-Reload
mit unerreichbarer Worker-Adresse. Keine akustische Prüfung am Yamaha.

## Bezug zum Original

* [Smart-Fades-Erkennung](https://github.com/music-assistant/server/blob/2.11.1/music_assistant/controllers/streams/audio_analysis.py#L479-L481)
* [Registrierung von Community-Providern](https://github.com/music-assistant/server/blob/2.11.1/music_assistant/mass.py#L1927-L1937)
* [Originalanalysator im Worker-Image](https://github.com/music-assistant/server/tree/2.11.1/music_assistant/providers/smart_fades)
