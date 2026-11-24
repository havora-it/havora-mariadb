# havora-mariadb

Repo `freehold-mariadb` (interner Codename, siehe `freehold-docs/architektur/repos.md`).

Gemeinsames MariaDB von Havora Workspace für Anwendungen, die kein PostgreSQL können (mailpiler in havora-archive, später EGroupware), Modul `mariadb` für `havora` (ADR 0030: Datenbanken als eigene Module). Image `havora-mariadb/mariadb` aus `freehold-images` (offizielles `mariadb`, Linie 11.8 LTS).

Stand 0.3.0:
- MariaDB 11.8 läuft rootless im Container `havora-mariadb` des Dienstnutzers `hv-mariadb`, nur auf `127.0.0.1:3306`, und nur, solange ein aktives Modul eine Datenbank mit `engine: mariadb` nennt.
- Jedes Modul bekommt seine eigene Datenbank mit eigenem Nutzer und eigenem Passwort; fremde Datenbanken sind ihm verschlossen.
- Aktiv, sobald das Paket installiert ist (Basismodul, Abhängigkeit des nutzenden Moduls); ohne Datenbanken kein Container.
- Auf Wunsch je Datenbank ein Laufzeitkonto ohne Rechte am Schema (Löschschutz per Trigger, z. B. Mailarchiv).

## Was `havora apply` einrichtet

| Was | Wo |
|---|---|
| Home von `hv-mariadb`: Umgebung, Liste der Datenbanken, Podman-Speicher | `<pool>/hv/mariadb` → `/srv/hv/mariadb` |
| Datenverzeichnis (`/var/lib/mysql` = `db/` im Dataset) | `<pool>/hv/mariadb/data` (recordsize 16K, ohne 5-Minuten-Snapshots) |
| Passwort von `root` (Secret `mariadb_root`) | `/srv/hv/mariadb/mariadb.env` (0600) |
| Datenbanken aller aktiven Module mit Passwort (`mariadb_databases`, havora-core ≥ 0.33.0) | `/srv/hv/mariadb/accounts/databases` (0600) |
| Quadlet | `/etc/containers/systemd/users/<UID>/havora-mariadb.container` |
| Dienst in `havora status`: „MariaDB“ (nur mit Datenbanken) | `module/bin/status` |

## Datenbanken der Module (Schnittstelle)

Ein Modul nennt seine Datenbanken in `module.yaml` mit `engine: mariadb` und hängt von `mariadb` ab (havora-core ≥ 0.33.0, README von havora-core); im Paket `Depends: havora-mariadb`:

```yaml
requires: [host, mariadb]
databases: [{name: piler, engine: mariadb}]
```

- Gleicher Vertrag wie beim gemeinsamen PostgreSQL (Modul `db`, havora-postgres): `havora apply` erzeugt je Datenbank das Passwort `db_<name>`; Namen gelten über beide Engines nur einmal. Im Modul liefert `database()` Name, Nutzer, Passwort, `engine` (`mariadb`), Host `127.0.0.1` und Port 3306. Container erreichen den Host über `Network=pasta:--map-host-loopback,169.254.1.3` unter `169.254.1.3:3306`.
- **Warum `databases` mit `engine` statt eines eigenen Schlüssels** (z. B. `mariadb_databases` in module.yaml): ein Vertrag für Namen, Secrets, `database()` und die Prüfungen (doppelte Namen, Secrets nicht in `secrets.yaml`), eine Stelle für spätere Erweiterungen (Dumps, Rechte). Die Templates sehen trotzdem getrennte Listen: `databases` nur PostgreSQL (so sehen ältere havora-db-Pakete nie MariaDB-Datenbanken), `mariadb_databases` nur MariaDB.
- Abgeglichen wird mit `scripts/accounts` per `podman exec -u 0` im Container: als `ExecStartPost` nach jedem Start (der Dienst gilt erst danach als bereit, Module starten also nie vor ihren Datenbanken) und als `ExecReload`, wenn sich die Liste ändert.
- Je Eintrag: Datenbank `<name>` (`utf8mb4`, `utf8mb4_unicode_ci`), Nutzer `<name>@%` mit Passwort, `GRANT ALL` nur auf `<name>.*` (also auch `TRIGGER`, Routinen, Indizes – mailpiler legt Trigger für den Schutz der Aufbewahrung an), keine globalen Rechte. Vermerkt in `havora.accounts`.
- **Laufzeitkonto** (ab 0.3.0, havora-core ≥ 0.51.0, optional): Mit `{name: piler, engine: mariadb, runtime_account: true}` in `module.yaml` kommt ein zweites Konto `piler_runtime@%` dazu (Passwort `db_piler_runtime`, von `havora apply` erzeugt). Rechte nur auf `piler.*`: `SELECT, INSERT, UPDATE, DELETE, CREATE TEMPORARY TABLES, LOCK TABLES, EXECUTE, SHOW VIEW`. Alle übrigen Rechte auf Datenbankebene werden dort nach dem `GRANT` ausdrücklich entzogen (`CREATE, DROP, REFERENCES, INDEX, ALTER, CREATE VIEW, CREATE ROUTINE, ALTER ROUTINE, EVENT, TRIGGER, DELETE HISTORY, GRANT OPTION`), auch wenn jemand sie von Hand vergeben hat; ohne Lücke im Betrieb. Damit kann die Anwendung Schutz-Trigger weder löschen (`DROP TRIGGER`) noch umgehen (`TRUNCATE` braucht `DROP`, `RENAME`/`ALTER TABLE`, eigene Routinen, Events). Der Nutzer `piler` behält `ALL` und dient nur Einrichtung und Migrationen (Tabellen, Trigger anlegen); das Modul gibt der Anwendung nur das Laufzeitkonto (`database()`: `runtime_user`, `runtime_password`). Zeile in der Liste: `<name> <passwort> <name>_runtime <passwort>`. Fällt `runtime_account` weg, wird das Konto gesperrt (wie unten). Ohne `runtime_account` und mit älterem havora-core bleibt alles wie bisher.
- Vermerkte Nutzer, die kein aktives Modul mehr nennt, bekommen `ACCOUNT LOCK`; die Daten bleiben. Kommt das Modul zurück, entsperrt der Abgleich den Nutzer und setzt das Passwort neu.
- Reserviert: `havora`, `mysql`, `sys`, `test`, `information_schema`, `performance_schema`.
- Passwörter stehen nie auf einer Kommandozeile: SQL über stdin, `root` über eine Optionsdatei im Tmpfs (0600, nach dem Lauf gelöscht).

## Container

- `User=999:999` (UID des Images, ein subuid von `hv-mariadb`); der Entrypoint richtet ohne root ein (kein `gosu`, keine Capabilities). Das Dataset bleibt `hv-mariadb` (0751); nur `db/` darin gehört 999 (`ExecStartPre` mit `podman unshare install -d`).
- `ReadOnly=true`, `NoNewPrivileges`, `DropCapability=all`, Tmpfs für `/run/mysqld` und `/tmp`.
- Einstellungen als Argumente (nicht `conf.d`, das Home ist für UID 999 nicht lesbar): `utf8mb4`, `--skip-name-resolve`, `max_connections` und `innodb_buffer_pool_size` aus der Antwortdatei, `innodb_flush_log_at_trx_commit=1`, `innodb_doublewrite=0` (ZFS schreibt atomar, recordsize 16K wie die InnoDB-Seiten).
- `MARIADB_AUTO_UPGRADE=1`: Nach einem neuen Image (auch innerhalb der Linie) aktualisiert der Entrypoint die Systemtabellen. Zeitzonen-Tabellen werden nicht geladen.
- Healthcheck `healthcheck.sh --connect --innodb_initialized` (Nutzer `healthcheck@localhost`, legt der Entrypoint bei der Einrichtung an), `Notify=healthy`, `HealthOnFailure=kill`, `Restart=on-failure`, `RestartSec=10s`; `MemoryHigh=384M`, `MemoryMax=512M`; `TimeoutStopSec=120`.

Lokal geprüft (2026-11-02, podman, `mariadb:11.8.9`): Einrichtung als UID 999 mit `--read-only` und ohne Capabilities, healthy; Abgleich mit Passwort mit `'` und `\`, Trigger anlegen als Modulnutzer, kein Zugriff auf fremde Datenbank, Sperren und Entsperren, Passwortwechsel, Neustart mit vorhandenen Daten.

Laufzeitkonto lokal geprüft (2026-11-05, podman, `mariadb:11.8`): `scripts/accounts` und `bin/hooks release` gegen ein echtes MariaDB. Laufzeitkonto: `INSERT/SELECT/UPDATE/DELETE` und temporäre Tabellen gehen; Trigger des Schema-Kontos blockieren Löschen in der Frist und Verkürzen der Frist; `DROP TRIGGER`, `TRUNCATE`, `DROP TABLE`, `ALTER TABLE`, `RENAME TABLE`, `CREATE TABLE`, `CREATE PROCEDURE` und fremde Datenbank verweigert. Von Hand vergebene `DROP, TRIGGER, ALTER` entzieht der nächste Abgleich; ohne `runtime_account` wird das Konto gesperrt; `release` löscht Datenbank, beide Nutzer und Vermerke.

## Antwortdatei

```yaml
mariadb:
  max_connections: 100          # alle Module zusammen
  innodb_buffer_pool_size: 128M # der ZFS-ARC puffert zusätzlich; unter MemoryHigh (384M) bleiben
```

## Sicherung

Replikation (bashclub-zsync), Update-Snapshots und die regelmäßigen Snapshots von `havora snapshot auto` (havora-core >= 0.40.0) erfassen `mariadb/data` wie jedes Dataset, nur die 5-Minuten-Snapshots (`frequent`) nicht (`com.sun:auto-snapshot:frequent=false`): Eine Datenbank schreibt ständig, stündlich und seltener reicht. Ein Snapshot des laufenden Servers ist absturzkonsistent: InnoDB schreibt jede Transaktion ins Redo-Log (`innodb_flush_log_at_trx_commit=1`), Daten und Redo-Log liegen im selben Dataset, ein ZFS-Snapshot ist atomar (auch über mehrere Datasets bei `havora snapshot`). Nach dem Zurückspielen läuft die Wiederherstellung wie nach einem Stromausfall. Ein Snapshot-Hook (`FLUSH TABLES WITH READ LOCK`) ist deshalb nicht nötig (ADR 0030); er würde alle Module während des Snapshots blockieren. Logische Dumps je Datenbank sind offen (wie bei PostgreSQL).

## Bauen und testen

```
tests/run-in-container.sh          # Lint, pytest, Paketbau, lintian, Installationstest (SUITE=trixie)
```

Image-Test: `freehold-images/tests/havora-mariadb/mariadb.sh`. E2E zusammen mit havora-archive (nach dessen Umstellung).

## Offen

- Logische Dumps (`mariadb-dump`) je Datenbank als Timer, Wiederherstellung einzelner Datenbanken.
- Wechsel der Linie (11.8 → nächste LTS) als geführter Ablauf.
- Restrisiko Laufzeitkonto: Wer das Passwort des Schema-Kontos `<name>` (oder `root`) hat, kann Trigger weiterhin entfernen; das Modul darf es deshalb nicht in die Konfiguration der Anwendung schreiben. Schutz dagegen nur über Snapshots und das Replikat ohne Löschrecht.

Lizenz: AGPL-3.0-or-later.

## Zielgruppe und bestimmungsgemäße Verwendung

Havora Workspace ist eine Software für Unternehmen, Selbstständige und Organisationen (Unternehmer im Sinne von § 14 BGB). Sie ist dafür bestimmt, von fachkundigem Personal oder einem IT-Dienstleister auf einem eigenen Server installiert und betrieben zu werden, und ausschließlich für berufliche Zwecke gedacht. Ein Angebot an Verbraucher besteht nicht.

Der Quellcode in diesem Repository wird unentgeltlich unter der AGPL-3.0-or-later veröffentlicht, ohne Gewährleistung im Rahmen dieser Lizenz. Wer die Software aus diesem Repository selbst installiert und betreibt, tut das in eigener Verantwortung; Support, Updates und Betrieb sind nur Gegenstand eines gesonderten Vertrags mit Spille IT Solutions oder einem anderen Dienstleister.

Eine Haftung ist ausgeschlossen, soweit dies gesetzlich zulässig ist; die zwingende gesetzliche Haftung, insbesondere nach dem Produkthaftungsgesetz, bleibt unberührt.

### Sicherheitsregeln

Der Betrieb setzt voraus, dass der Betreiber diese Regeln einhält:

- Betrieb nur mit eingerichteter und regelmäßig geprüfter Datensicherung.
- Automatische Updates und Snapshots nicht abschalten.
- Dienste nur bewusst nach außen freigeben.

Einzelheiten stehen im Handbuch für Administratoren unter „Sicherheitskonzept“ (freehold-docs: `handbuch/admin/sicherheitskonzept.md`).

### Sicherheitslücken melden

Vermutete Sicherheitslücken bitte vertraulich an security@havora-it.de melden, nicht als öffentliches Ticket. Ablauf und unterstützte Versionen stehen in [SECURITY.md](SECURITY.md).

### Intended use

Havora Workspace is intended for businesses, self-employed professionals and organisations, for professional use only, installed and operated by qualified staff or an IT service provider. It is not offered to consumers. The source code is published free of charge under AGPL-3.0-or-later without warranty as set out in that licence; self-installation from this repository is at your own responsibility. Liability is excluded to the extent permitted by law; mandatory statutory liability, in particular under product liability law, remains unaffected.

Security rules for operators: run the server only with a configured and regularly tested backup; do not disable automatic updates and snapshots; expose services to the internet only deliberately. Details: administrator handbook, “Security concept” (freehold-docs: `handbuch/admin/sicherheitskonzept.md`).

Please report suspected vulnerabilities privately to security@havora-it.de, not as a public issue; see [SECURITY.md](SECURITY.md).
