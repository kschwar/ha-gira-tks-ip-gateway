# Gira TKS-IP Gateway für Home Assistant

🇬🇧 [English version](README.md)

Benutzerdefinierte Integration für [Home Assistant](https://www.home-assistant.io/),
die direkt mit einem **Gira TKS-IP-Gateway** (Türkommunikation) spricht. Es wird
kein HomeServer, keine Bridge und kein Cloud-Dienst benötigt.

Kein offizielles Produkt von Gira und nicht von Gira unterstützt. Nutzung auf
eigene Verantwortung.

## Funktionen

- **Türrufe und Tastenereignisse**, die das Gateway per TCP meldet (die
  HomeServer-Schnittstelle, Standardport 50050): welche Station und welcher
  Taster geklingelt hat, Lichttaste, Türöffnertaste, Gespräch angenommen /
  beendet.
- **SIP-Teilnehmer** (optional): Klingelerkennung, Live-Video (H.264) der
  Türstation während eines Rufs, Buttons zum Annehmen und Ablehnen.
- **Kameravorschau ohne Klingeln**: die Kamera der Türstation bei Bedarf
  einschalten, wie mit der Kamerataste des TKS-Communicators.
- **Türöffner, Licht und Schalthandlung** (optional): aus Home Assistant
  auslösen, über den verschlüsselten SIP-Steuerkanal des Gateways. Die
  Schalthandlung ist die, die auf Funktionstaste 1 des SIP-Teilnehmers liegt,
  z. B. ein Schaltaktor für ein Garagentor. Der Button meldet nur dann Erfolg,
  wenn das Gateway den Befehl quittiert hat.

- **Ton und Gegensprechen** (optional, standardmäßig aus): die Türstation im
  Kamerastream hören und bei angenommenem Ruf mit ihr sprechen.

Rufe ohne Video werden als Klingeln gemeldet, können in Home Assistant aber
nicht angenommen werden.

Die Integration ist auf Deutsch und Englisch verfügbar; Home Assistant zeigt
Namen und Zustände in der eingestellten Sprache an.

## Installation

### HACS / Marketplace

[![In HACS oder Marketplace öffnen](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=kschwar&repository=ha-gira-tks-ip-gateway&category=integration)

Die Integration ist noch nicht im Standardkatalog enthalten. Über den Button
oben lässt sie sich als benutzerdefiniertes Repository in HACS oder Marketplace
hinzufügen.

Ab Home Assistant 2026.11 unter **Einstellungen → Marketplace**
`https://github.com/kschwar/ha-gira-tks-ip-gateway` als benutzerdefiniertes
Repository der Kategorie **Integration** hinzufügen. Anschließend installieren
und Home Assistant neu starten.

Für ältere Home-Assistant-Versionen mit HACS:

1. HACS → ⋮ → **Benutzerdefinierte Repositories** → URL dieses Repositorys
   hinzufügen, Typ **Integration**.
2. **Gira TKS-IP Gateway** installieren und Home Assistant neu starten.

### Manuell

`custom_components/gira_tks` nach `/config/custom_components/gira_tks`
kopieren und Home Assistant neu starten.

## Einrichtung

### 1. Gateway: HomeServer-Verbindung

Im **Gira TKS-Assistenten** unter **Anlage einrichten → HomeServer /
FacilityServer einrichten → HomeServer-Verbindungsdaten** eintragen:

- die IP-Adresse deines Home-Assistant-Systems,
- Port `50050`,
- einen frei gewählten Benutzernamen und ein Passwort.

Dann in Home Assistant die Integration hinzufügen (**Einstellungen → Geräte &
Dienste → Integration hinzufügen → Gira TKS-IP Gateway**) und die IPv4-Adresse
des Gateways, den Port sowie denselben Benutzernamen und dasselbe Passwort
eingeben.

**Automatische Erkennung:** Home Assistant erkennt das Gateway im Netzwerk an
seiner Gira-MAC-Adresse und zeigt es unter **Einstellungen → Geräte & Dienste →
Entdeckt** an. Die Integration bestätigt es mit der Suchanfrage des Gira
TKS-IP-Gateway-Finders (UDP-Broadcast an Port 31337, nur lesend) und trägt die
IP-Adresse ein. Beim manuellen Hinzufügen sucht die Integration ebenfalls und
schlägt das gefundene Gateway vor. Gefunden werden nur Gateways im selben
Netzwerksegment; Benutzername und Passwort werden immer von Hand eingegeben.
Bekommt das Gateway per DHCP eine neue IP-Adresse, passt die Erkennung den
eingerichteten Eintrag an.

### 2. Optional: SIP, Video und Schaltbuttons

Den Dialog **Konfigurieren** der Integration öffnen:

| Option | Bedeutung |
|---|---|
| SIP-Teilnehmer aktivieren | Meldet einen SIP-Teilnehmer am Gateway an (UDP 5060). |
| SIP-Benutzername / SIP-Passwort | Zugangsdaten eines TKS-Communicator-Teilnehmers, angelegt im Gira TKS-Assistenten unter **TKS-Communicator einrichten**. Nicht die HomeServer-Zugangsdaten aus Schritt 1. |
| Lokale IP-Adresse | Adresse, die dem Gateway mitgeteilt wird. Leer lassen für automatische Erkennung. |
| Lokaler SIP-Port / H.264-RTP-Port | Lokale UDP-Ports, Standard 5062 und 8282. Das Gateway muss sie erreichen können. |
| Gespräch automatisch annehmen | Videorufe automatisch annehmen (standardmäßig aus). |
| Ton der Türstation | Empfängt bei einem Türruf den Ton der Türstation und fügt ihn dem Kamerastream hinzu (standardmäßig aus). |
| Mit der Türstation sprechen | Schickt bei angenommenem Ruf Sprache an die Türstation; braucht die Option für den Ton und go2rtc auf demselben Host (standardmäßig aus). |
| Schaltbuttons anzeigen | Fügt die Buttons **Türöffner**, **Licht** und **Schalthandlung** hinzu (standardmäßig aus). |

Hinweise:

- Einen Teilnehmer verwenden, der nicht gleichzeitig woanders angemeldet ist
  (z. B. ein TKS-Communicator auf einem PC mit demselben Konto). Jede
  gleichzeitige Anmeldung zählt gegen die Teilnehmerlizenz des Gateways.
  Ist derselbe Teilnehmer zusätzlich im TKS-Communicator angemeldet, lehnt das
  Gateway Türöffner- und Lichtbefehle aus Home Assistant ab (Antwort `0402`).
- **Türöffner und Licht** funktionieren nur mit einem SIP-Konto, dem das
  Gateway das Schalten erlaubt. Antwortet das Gateway nicht oder passt das
  SIP-Passwort nicht, zeigt der Button eine Fehlermeldung mit dem Grund an.
- **Schalthandlung** löst die Schalthandlung aus, die im Gira TKS-Assistenten
  auf **Funktionstaste 1** dieses TKS-Communicator-Teilnehmers liegt (unter
  **Funktionstaste**; die Auswahl nur unter „Schalthandlungen“ reicht nicht).
  Ohne diese Zuordnung lehnt das Gateway den Befehl ab. Welche Geräte
  reagieren, z. B. ein oder mehrere Schaltaktoren, legt der Assistent fest.
  Weitere Funktionstasten werden noch nicht unterstützt.
- **Ton** gibt es erst, wenn Home Assistant den Ruf angenommen hat, während des
  Klingelns noch nicht. Die Kameravorschau ist immer ohne Ton. Ohne die Option
  zum Sprechen bekommt die Türstation nur Stille; es verlässt kein Mikrofonton
  Home Assistant.
- **Nebenwirkung des Annehmens:** Wie bei jedem anderen Teilnehmer kann der Ruf
  an den Innenstationen enden, wenn Home Assistant ihn annimmt. Das ist nicht
  getestet.
- **Sprechen** braucht einen Player, der das Mikrofon über WebRTC schickt
  (go2rtc, Teil von Home Assistant). Browser geben das Mikrofon nur auf Seiten
  frei, die über HTTPS geöffnet sind. Sprache wird nur bei angenommenem Ruf
  weitergegeben und sonst verworfen; es kann immer nur ein Betrachter sprechen.
  Die Sprechtaste in der Kameraansicht von Home Assistant ist eine Labs-Funktion
  (ab Home Assistant 2026.11) und muss dort eingeschaltet werden.
- **go2rtc auf einem anderen Host oder in einem eigenen Container-Netz** erreicht
  den lokalen RTSP-Server nicht, die Türkamera hätte dann per WebRTC kein Bild.
  In diesem Fall die Option zum Sprechen ausgeschaltet lassen.
- Speichern der Optionen lädt die Integration neu.

## Entitäten

Die Entitäts-IDs hängen vom Namen des Eintrags und der Sprache bei der
Einrichtung ab; die genaue ID steht in den Einstellungen der jeweiligen
Entität.

| Entität | Typ | Beschreibung |
|---|---|---|
| Ruf aktiv | Binärsensor | An, solange ein eingehender SIP-Ruf klingelt. |
| Türruf | Ereignis | Ereignistypen `ring` (Türruf), `internal_call` (Internruf), `floor_call` (Etagenruf); Station und Taster als Attribute. |
| Lichttaste, Türöffnertaste, Gespräch angenommen, Gespräch beendet | Ereignis | Tastenereignisse, die das Gateway meldet. |
| Letzte Taste | Sensor | Letztes Tastenereignis als Text. |
| Letztes Tastenereignis, Letzter Türruf | Sensor | Zeitstempel, Details als Attribute. |
| TKS-Ruf | Sensor | Zustand des SIP-Rufs. |
| TCP-Listener, SIP-Registrierung, Letzter Datensatz, Letzte SIP-Nachricht | Sensor | Diagnose. |
| Audio-RTP-Pakete | Sensor | Ton-Diagnose für Hören und Sprechen; standardmäßig deaktiviert. |
| Video RTP-Pakete | Sensor | Video-Diagnose; standardmäßig deaktiviert, bei Bedarf in den Entitätseinstellungen aktivieren. |
| Türstation | Kamera | Video des aktuellen Rufs. |
| Türstation (Kameravorschau) | Kamera | Kameravorschau auf Knopfdruck. |
| Anruf annehmen, Anruf ablehnen / beenden | Button | Rufsteuerung. |
| Kameravorschau starten / beenden | Button | Kameravorschau (endet nach 30 s von selbst). |
| SIP-Verbindung neu starten | Button | SIP-Teilnehmer neu anmelden. |
| Türöffner, Licht, Schalthandlung | Button | Nur mit eingeschalteter Option für die Schaltbuttons. |

## Ereignisse (Event-Bus)

| Ereignis | Daten |
|---|---|
| `gira_tks_door_call` | `call_type` (`door_call`, `internal_call`, `floor_call`), `bus_address`, `aufsatz`, `tastennummer`, `sender_type`, `received_at` |
| `gira_tks_key_event` | `key_event` (`light`, `door_opener`, `call_accepted`, `call_ended`), `communicator_number`, `bus_address`, `target_address` |
| `gira_tks_ringing` | `call_state`, `signal`, `video_available` (SIP-Ruf beginnt zu klingeln) |
| `gira_tks_frame_received` | Jeder gültige Datensatz vom Gateway (Diagnose) |

Alle Ereignisse enthalten `entry_id`.

### Beispiel: Benachrichtigung bei Türruf

```yaml
triggers:
  - trigger: event
    event_type: gira_tks_door_call
    event_data:
      call_type: door_call
actions:
  - action: notify.mobile_app_dein_handy
    data:
      message: "Es klingelt an der Tür."
```

### Beispiel: Tür öffnen

```yaml
actions:
  - action: button.press
    target:
      entity_id: button.DEIN_TUEROEFFNER_BUTTON  # ID aus den Entitätseinstellungen
```

## Netzwerk

| Richtung | Port | Zweck |
|---|---|---|
| Gateway → Home Assistant | TCP 50050 | Türrufe und Tastenereignisse |
| Home Assistant ↔ Gateway | UDP 5060 (Gateway) / 5062 (HA) | SIP |
| Gateway → Home Assistant | UDP 8282 | H.264-Video (RTP) |
| Home Assistant ↔ Gateway | UDP 8284 (Video-Port + 2) | Ton (RTP), nur mit der Option für den Ton |
| Home Assistant ↔ Gateway | UDP 31337 | Gateway-Suche (Broadcast, nur bei Erkennung und Einrichtung) |

## Grenzen

- Der Ton hat Telefonqualität (G.711, 8 kHz). Er braucht PyAV und numpy, die mit
  der Stream-Integration von Home Assistant kommen; ohne sie gibt es nur Video.
- Das Gateway begrenzt, wie lange die Kamera laufen darf; danach zeigt es für
  eine Weile eine Sperre (`0x03`).
- Die Kameravorschau startet nur auf ausdrücklichen Knopfdruck, nicht schon
  beim Öffnen der Kamera-Entität.
- Video und Ton werden an die Stream-Integration von Home Assistant durchgereicht
  und von dieser Integration nicht aufgezeichnet.

## Sicherheit

- Die Gateway-Protokolle laufen unverschlüsselt per UDP/TCP im lokalen Netz.
  Eingehende SIP-Nachrichten werden nur von der IP-Adresse des Gateways
  angenommen; wer diese Adresse im LAN fälschen kann, könnte aber ein Klingeln
  vortäuschen. Schaltbefehle (Türöffner, Licht, Schalthandlung) sind verschlüsselt und ohne
  das SIP-Passwort nicht fälschbar.
- HomeServer- und SIP-Passwort liegen im Konfigurationseintrag von Home
  Assistant und werden nie ins Log geschrieben.
- Die Video-Endpunkte erfordern Home-Assistant-Authentifizierung. Die interne
  Stream-URL für den Stream-Worker von Home Assistant und go2rtc trägt
  stattdessen ein zufälliges Token; es gilt bis zum Neustart von Home Assistant
  oder bis zum Neuladen der Integration und wird nur mit der internen URL von
  Home Assistant (oder 127.0.0.1) gebildet, nie mit der externen oder
  Cloud-URL. Die Stream-Logs von Home Assistant blenden es aus, die
  Stream-Liste von go2rtc zeigt aber die vollständige URL; daher vertraulich
  behandeln. Ungültige Tokens bekommen 403 und zählen nicht als
  fehlgeschlagener Login.
- Mit der Option zum Sprechen liest go2rtc die Türkamera über einen kleinen
  RTSP-Server. Er lauscht nur auf 127.0.0.1, verlangt ein eigenes Token und liefert
  nur, solange ein Ruf oder die Vorschau läuft. go2rtc und Home Assistant
  schwärzen dieses Token in ihren Logs (geprüft mit Home Assistant 2026.12.3).

## Lizenz

MIT License, siehe [LICENSE](LICENSE).
