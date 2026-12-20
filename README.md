# Ski-Radar & Pisten-Logbuch

## Datenpipeline

```text
Ski-Planner/
├── index.html                 # Liest ski_data.json automatisch im Browser
├── resorts.json               # Zentrale SKIGEBIETE-Liste samt Koordinaten und Quellen
├── update_ski_data.py         # Holt Wetter- und offizielle Statusdaten nach ski_data.json
├── test_update_ski_data.py    # Tests ohne Netzwerkzugriff
└── ski_data.json              # Gemeinsame Ausgabe für Web-App und Datenabruf
```

Die `SKIGEBIETE`-Liste in `resorts.json` ist die zentrale Konfiguration. Um ein
Gebiet wie Tauplitz, Riesneralm, Hinterstoder oder Wurzeralm hinzuzufügen,
ergänze dort einen Eintrag mit eindeutiger `id`, `name`, Orts-/Regionsangabe,
`country`, `latitude` und `longitude`. Für offizielle HTML-Statusseiten ergänze
`status_url` und den Namen eines unterstützten `scraper`. Zusätzliche offizielle
Teilseiten können über `summary_url` bzw. `pistes_status_url` angegeben werden.
`website_url` ist der
allgemeine Link zur Skigebiets-/Infoseite und wird nicht automatisch ausgelesen;
JSON-Statusfeeds können weiterhin über `feed_url` und `field_map` eingebunden
werden.

Aktuell unterstützte HTML-Parser:

| `scraper` | Gebiete | Was die Quelle liefert |
| --- | --- | --- |
| `parse_tauplitz_page` | Tauplitz | Lift- und Pistenanzahlen, veröffentlichter Schneehöhenbereich |
| `parse_hiwu_status_page` | Hinterstoder, Wurzeralm, Hochficht | offene/gesamte Lifte und Pistenanzahlen aus offiziellen Statusfragmenten |
| `parse_schladming_dachstein_page` | Planai/Hochwurzen, Riesneralm | Lift- und Pistenanzahlen |
| `parse_dachstein_west_page` | Dachstein West | offene Lift- und Pistenanzahl; Gesamtzahlen fehlen |
| `parse_bergbericht_page` | Hauser Kaibling, Reiteralm, Galsterberg, Rittisberg | offene/gesamte Lift- und Pistenanzahlen aus gebietsspezifischen Bergberichten |
| `parse_nassfeld_page` | Nassfeld | offener Liftzähler und offene Pisteneinträge |
| `parse_dachstein_salzkammergut_page` | Feuerkogel, Dachstein Krippenstein | offener Zähler; keine Gesamtzahlen |
| `parse_turracher_page` | Turracher Höhe | explizit markierte Lift- und Pistenstatuszeilen |
| `parse_bad_kleinkirchheim_page` | Bad Kleinkirchheim | Lift-/Pistenanzahlen und Tal-/Berg-Schneehöhen |
| `parse_stubaier_page` | Stubaier Gletscher | Lift- und Abfahrtsanzahlen |
| `parse_skijuwel_page` | Ski Juwel | Lift- und Pistenanzahlen |
| `parse_zillertal_arena_page` | Zillertal Arena | Liftanzahlen |
| `parse_hochkar_page` | Hochkar | Liftanzahlen |
| `parse_bergfex_status_page` | Ötscher, Annaberg, Mönichkirchen | explizit beschriftete offene/gesamte Liftanzahlen aus eingebetteten Statusübersichten |
| `parse_berwang_page` | Berwang | Lift- und Pistenanzahlen |
| `parse_mski_widget_page` | Filzmoos | explizite Lift-/Pistenzustände aus eingebettetem Widget-JSON |
| `parse_hochkoenig_page` | Hochkönig | offene Lift-/Pistenzähler und beschriftete Tal-/Berg-Schneehöhen; keine Totale |
| `parse_hochzillertal_page` | Hochzillertal / Hochfügen | Lift- und Pistenanzahlen |
| `parse_nordkette_page` | Nordkette | Statuszeilen für Lifte und Pisten; Skirouten werden ausgeschlossen |
| `parse_skigastein_page` | Schlossalm/Angertal/Stubnerkogel, Sportgastein, Graukogel, Dorfgastein/Großarltal | gebietsgetrennte Liftstatuszeilen aus einer gemeinsamen Statusseite |
| `parse_ski_arlberg_page` | St. Anton am Arlberg | Liftanzahlen und Bergschnee |
| `parse_nauders_page` | Nauders / Bergkastel | geöffnete/gesamte Bahnanlagen aus dem Winter-Panorama |
| `parse_generic_status_page` | generische HTML-Statusseiten | Nur explizit beschriftete offene/gesamte Lift- und Pistenanzahlen |
| `parse_wordpress_status_page` | WordPress-Quellen | Konservative Zählerauswertung; keine Werte aus statischen Beschreibungen |
| `parse_typo3_status_page` | TYPO3-Quellen | Konservative Zählerauswertung; keine Werte aus statischen Beschreibungen |
| `parse_js_widget_status_page` | JavaScript-/Widget-Quellen | Werte nur, wenn beschriftete Zähler im HTML vorliegen |
| `parse_regional_directory_page` | regionale Tourismusverzeichnisse | Fallback ohne gebietsspezifische Live-Werte |

Für eine weitere Anlage, deren HTML dieselbe Struktur wie eine dieser Quellen
verwendet, füge die offizielle HTTPS-Adresse bei `status_url` und den passenden
Parsernamen bei `scraper` ein. Hat die Seite ein anderes Format, braucht sie
zuerst eine eigene Parserfunktion in `update_ski_data.py` und muss in
`VALID_SCRAPERS`/`STATUS_PARSERS` registriert werden. Nicht veröffentlichte
Felder bleiben `null`; Pistenanzahlen werden ausschließlich als Anzahlen geführt.

`active` ist standardmäßig `true`. Bei `active: false` müssen `status_url` und
`scraper` `null` sein. Das Skript ruft für diese Gebiete keine Wetter- oder
Betriebsdaten ab, verwirft veraltete Kennzahlen und gibt `status: null` aus.
Die Seite kennzeichnet sie ausdrücklich als inaktiv und kann den `website_url`
als Archiv-/Infoseite verlinken.

Die spezialisierten Parser nutzen bestätigte offizielle Statusquellen: Dachstein Wests
offene Zähler, den Schladming-Dachstein-Bergbericht für Hauser Kaibling und
Reiteralm sowie Nassfelds Anlagen-/Pistenstatus und die offizielle Übersicht.
Der Bergbericht für die bestehende Resort-ID `reiteralm-fageralm` zählt nur die
Reiteralm, nicht die Fageralm. Alle aktiven Gebiete haben einen Parser registriert.
Bei technischen Blockaden, JavaScript-only Widgets und nicht gebietsspezifischen
Informationsseiten bleiben nicht abrufbare Werte `null`; der Datensatz enthält
dazu eine konkrete Warnung.

`update_ski_data.py` erzeugt für jedes konfigurierte Gebiet denselben flachen
Datensatz (`active`, `status`, Lifte, Pisten, Schnee, Wetter, `source_status` und `coverage_tier`) und
schreibt atomar nach `ski_data.json`. Der Export enthält außerdem `generated_at`,
`count_total` und `count_ok`. Bei einem Abruffehler bleiben vorhandene Werte
erhalten und werden als veraltet markiert; ohne vorherige Werte stehen dort
`null` und `source_status: "error"`.
`count_ok` zählt nur Datensätze ohne Warnungen; deshalb können trotz gültiger
Live-Zähler alle Datensätze `partial` sein, wenn optionale Werte nicht auf den
Quellseiten veröffentlicht werden.

`coverage_tier` wird unabhängig von `data_quality` anhand der tatsächlichen
Betriebsfelder und `stale_fields` bestimmt:

| Wert | Bedeutung |
| --- | --- |
| `live_full` | Frische offene und gesamte Lift- sowie Pistenanzahlen sind vorhanden |
| `live_partial` | Mindestens ein frischer Betriebswert ist vorhanden, aber nicht alle vier Zähler |
| `weather_only` | Keine frischen Betriebswerte; Wetter und/oder offizielle Infoseite bleiben nutzbar |
| `inactive` | Gebiet ist als inaktiv konfiguriert |

Die Standardsuche zeigt vollständige und teilweise Live-Abdeckung; der Filter
„Wetter & Info“ listet Gebiete ohne frische Betriebswerte separat. Teilwerte
werden als solche markiert. Veraltete Cache-Felder erhalten nur dann einen
dezenten Hinweis, wenn sie im Datensatz tatsächlich verwendet werden.

Gebietskarten ohne vollständige aktuelle Live-Werte zeigen statt einer
Detailaktion den Link „Zur offiziellen Webseite“ (zuerst `website_url`, dann
`status_url`). Lift-/Pistenzahlen aus solchen Datensätzen werden auf der Karte
nicht als live angezeigt. Eine Detailansicht lässt sich über
`?resort=<id>` oder `#resort=<id>` aufrufen: Gebiete mit aktuellem Status und
mindestens einem vollständigen, nicht veralteten Lift- oder Pisten-Zählerpaar
bleiben in der App; andere leiten zur offiziellen Quelle weiter. Fehlt eine
gültige Quelle, zeigt die Detailansicht einen Link zurück zur Übersicht.
`hasFullLiveData` prüft dafür Status, vollständige Zählerpaare und
`stale_fields`, nicht allein `data_quality`.

Manueller Testfall für `hasFullLiveData`: Ein Gebiet mit `status: "offen"`,
`lifts_open: 4`, `lifts_total: 6` und leerem `stale_fields` bleibt in der App.
Wird `lifts_total` in `stale_fields` aufgenommen und fehlen frische vollständige
Pistenzähler, wird stattdessen der offizielle Link angeboten. Ein Datensatz mit
`source_status: "error"` wird ebenfalls nicht als live behandelt.

Open-Meteo liefert Wetter und Neuschnee, aber keine verlässlichen Betriebs-,
Lift-, Pisten- oder Schneehöhenstände für Skigebiete. Diese Werte stammen aus
den konfigurierten offiziellen Seiten/Feeds. Manche Seiten veröffentlichen
keine Live-Anzahlen oder keine Schneehöhen; diese Werte bleiben `null`,
werden als nicht verfügbar markiert und in der Web-App mit dem Link zur
Statusseite versehen. Wo keine separate Statusseite bekannt ist, wird der
`website_url` mit einem konservativen Fallback-Parser geprüft; eine allgemeine
Infoseite wird dadurch nicht als Live-Datenquelle gewertet.
Tauplitz veröffentlicht nur einen Schneehöhenbereich,
dessen untere/obere Grenze im Datensatz als Tal/Berg angenähert ist und einen
entsprechenden Hinweis erhält.

Generische Parser übernehmen ausschließlich eindeutige, explizite Statuszähler.
Ein erreichbarer Website-Aufruf allein genügt nicht. Der Bergfex-Parser liest
nur den ausdrücklich beschrifteten Liftzähler; fehlende Pistenanzahlen und
fehlende Zeitstempel werden als Warnung festgehalten.

Der aktuelle Discovery-Lauf prüfte die 128 zuvor datenlosen aktiven Gebiete
mit 15 parallelen Arbeitern, sechs Sekunden Timeout und Host-Rate-Limit.
Er normalisiert HTML-/Unicode-Escapes und filtert generische Assets sowie
unpassende Endpunkte. Geprüft werden Status- und Teilseiten, bis zu sechs
relevante First-Party-JavaScript-Dateien und bis zu acht passende Endpunkte.
Fünf Gebiete liefern nun überprüfte Betriebszähler: Ötscher, Annaberg,
Mönichkirchen, Hochkar und Planneralm. Die vier ersten liefern Liftzähler aus
eingebetteten Bergfex-Statusübersichten; Planneralm liefert Lift- und
Pistenanzahlen samt Zeitstempel. Bei den Bergfex-Zählern ohne ausgewiesenen
Aktualisierungszeitpunkt und bei fehlenden Pistenanzahlen erscheinen Warnungen.

Die übrigen Prüfergebnisse: 72 ohne maschinenlesbare Quelle, 24 JS-only,
25 Regionsquellen und zwei Transportfehler (Kirchschlag TLS, Hohe Wand Wiese
Timeout). `discover_sources.py` speichert geprüfte URLs, HTTP-Status,
Content-Type, erkannte Felder, Skripte und Endpunktproben samt Fehlergrund in
`discovery_report.json`. Der Dachstein-Treffer auf einer allgemeinen
4-Berge-Seite und ein leerer 0/0-Zähler werden nicht als Live-Daten gewertet.
Die Konfiguration enthält je Gebiet `discovery_quality`; der Export schreibt
die Betriebsdatenqualität (`live`, `js_only`, `no_machine_source`,
`partial`, `region_only`, `blocked` oder `transport_error`) sowie getrennte
`status_error`- und `weather_error`-Felder. Vorübergehende Open-Meteo-HTTP-
Fehler werden mit begrenztem Backoff erneut versucht, ohne den Statusabruf
als fehlgeschlagen zu markieren.

## Lokal aktualisieren und testen

Voraussetzung ist Python 3.10 oder neuer; zusätzliche Pakete sind nicht nötig.
Im Verzeichnis `Ski-Planner` ausführen:

```powershell
python -m unittest -v
python update_ski_data.py
```

Prüfe danach `ski_data.json`: Die Datei muss `generated_at`, `count_total`,
`count_ok` und eine `resorts`-Liste enthalten. Betriebsdaten umfassen allgemeinen
Betriebsstatus, Liftanzahlen sowie offene/gesamte Pistenanzahlen. Das Aktualisierungsprogramm gibt
außerdem eine kurze Zusammenfassung im Terminal aus. Die optionale JSON-Feed-
Zuordnung akzeptiert Punktpfade und Array-Indizes, zum Beispiel
`"lifts_open": "status.lifts.open"` oder
`"pistes_open_count": "pistes[0].open"`. Nur HTTPS-Feeds werden akzeptiert.

## Im Browser öffnen

`fetch()` darf die JSON-Datei nicht zuverlässig von einer direkt geöffneten
`file://`-Seite lesen. Starte im Projektordner einen lokalen Webserver:

```powershell
python -m http.server 8000
```

Öffne anschließend `http://localhost:8000`. Die Seite lädt `ski_data.json`
automatisch und zeigt den globalen Erstellungszeitpunkt sowie den letzten
Gebietsabruf an.

Für GitHub Pages müssen `index.html` und `ski_data.json` im veröffentlichten
Verzeichnis liegen. Führe vor dem Commit/Deployment `python update_ski_data.py`
aus und veröffentliche beide Dateien. Nach dem Deployment die GitHub-Pages-URL
öffnen, in der Region filtern oder nach einem Gebiet suchen und die angezeigten
Daten samt Zeitstempeln prüfen. Eine spätere automatische Aktualisierung auf
GitHub Pages benötigt zusätzlich einen geplanten GitHub-Actions-Lauf, der das
Python-Skript ausführt und die aktualisierte JSON-Datei veröffentlicht.
