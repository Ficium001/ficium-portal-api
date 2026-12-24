# Ficium connector

For a bank that keeps its clients' data in its own database. This small program runs at the bank,
beside that database. It keeps your clients there and answers the Ficium portal when your staff open
one. Ficium stores references, not your clients.

```
your staff ──► Ficium portal ──► Ficium portal API ◄── HTTPS, called from your side ── connector ──► your database
```

- **It only calls out.** One HTTPS connection to Ficium. No port is opened at your side, no VPN.
- **Ficium cannot open what waits for you.** Everything is sealed with a key that is made on your machine
  and never leaves it.
- **It can do a short list of things**: add or update rows in six tables of its own, read them, write the
  access log. There is no way to send it a query. It cannot delete.

| At your bank | At Ficium |
|---|---|
| Who your client is: name, contacts, birth date, ID number | A reference, such as `[[bank:client:4f2a…:full_name]]` |
| Every document: what clients send, letters, contracts, signed copies | A path and a check sum |
| What your staff write about a client: notes, reasons, tasks, credit references and conditions, core banking references | A reference |
| Who looked at which client, and when | Your staff accounts |
| A copy of each deal, for your own reports | Deal numbers, amounts, stages and dates; requests and offers; your set-up |

What is written *to* a client (chat, why a document was sent back, the signing emails) goes through Ficium,
because that is how it reaches them. A client's own Ficium account stays with Ficium.

## Before you start

- **A database**: Oracle, PostgreSQL, SQL Server, MySQL or MariaDB. Every version of the connector is tested on
  Oracle 18 and 23, PostgreSQL 14 and 17, SQL Server 2019 and 2022, MySQL 8.4 and MariaDB 11. The versions in
  between work too. Ask us before you use an older one.
- **A machine** with Docker (or Python 3.12 or later): 1 processor, 1 GB. It keeps one small file, its keys.
- **Network**: from that machine to your database, and to Ficium on port 443. Nothing inwards.
- **Two administrators** of your bank in the Ficium portal.

## 1. Make the tables

Print the SQL, let your DBA read it and run it in a schema of its own:

```
docker run --rm ghcr.io/ficium001/ficium-connector:1.0.0 script --for oracle --user FICIUM_APP
```

`--for` is `oracle`, `postgresql`, `sqlserver` or `mysql` (also for MariaDB). `--user` is the login the
connector will use: the script ends with the few rights it needs. `--schema` if the tables go into another
schema than the login's own. If the login may create tables, `tables` instead of `script` makes them.

## 2. Say where the database is

Copy [`compose.yaml`](compose.yaml) to the machine and write the address, on one line, in the file
`database_url` next to it. It holds a password, so only the connector's user (10001) should be able to read it:

```
sudo chown 10001 database_url && sudo chmod 400 database_url
```

| Database | Address |
|---|---|
| Oracle | `oracle://FICIUM_APP:password@db.bank.local:1521/?service_name=CORE` |
| PostgreSQL | `postgresql://ficium_app:password@db.bank.local:5432/ficium?sslmode=verify-full&sslrootcert=/ca.pem` |
| SQL Server | `sqlserver://ficium_app:password@db.bank.local:1433/ficium` |
| MySQL, MariaDB | `mysql://ficium_app:password@db.bank.local:3306/ficium` |

In the password, write `@` as `%40`, `/` as `%2F` and `:` as `%3A`.

| Setting | What it is |
|---|---|
| `FICIUM_URL` | Ficium's address, given to you |
| `FICIUM_DATABASE_URL` | The address above |
| `FICIUM_DATABASE_SCHEMA` | The schema, when it is not the login's own |
| `FICIUM_DATABASE_ARGS` | More for the driver, as JSON. Oracle over TLS: `{"protocol": "tcps", "ssl_server_dn_match": true}`. MySQL over TLS: `{"ssl": {"ca": "/ca.pem"}}` |
| `FICIUM_KEYS` | The key file. `/var/lib/ficium/keys.json` |
| `FICIUM_CLIENTS_PER_HOUR` | How many different clients may leave in an hour. 2000. Your own brake: set it a little above a busy hour |
| `FICIUM_CA_FILE` | Your own certificate authority, if you inspect outgoing traffic |
| `FICIUM_WORKERS` | How much it does at once. 4 |
| `HTTPS_PROXY` | Your proxy, if there is one |

Each can come from a file: add `_FILE` to its name (`FICIUM_DATABASE_URL_FILE=/run/secrets/database_url`).

## 3. Connect

1. In the portal, an administrator opens **Setup > On-premise** and makes a code. It works once, for an hour.
2. On the machine: `docker compose run --rm connector enrol FIC-…`
   It shows a **fingerprint**.
3. In the portal, a second administrator opens **Approvals**, compares the fingerprint with the one on the
   machine, and approves.
4. `docker compose up -d`, then `docker compose run --rm connector check`. Three times `ok` and it is done.

From then on the bank can bid. Ficium refuses a bid from an on-premise bank without a connector, because an
acceptance would have nowhere to go.

**Try it without a client**, in Ficium's test environment: under **Setup > Test requests** make a request, bid on
it, answer as the client and open the deal. The name on the screen comes from your own database:
`SELECT full_name FROM ficium_client;`

## Running it

- **Back up `keys.json`** like any private key. If it is lost, enrol again. What had not been delivered yet
  can then be opened by nobody, so never throw the old one away while Setup > On-premise shows something
  waiting for it.
- **Log**: one JSON line per event on standard output, never with client data.
- **When it is off**, the portal opens and says that client details are not available. What is new waits at
  Ficium, sealed, and arrives when it is back. After 15 minutes your administrators get an email.
- **Update**: change the version in `compose.yaml`, then `docker compose up -d`. A new version says if the
  tables need a change.
- **Two for one**: run the same version twice, on two machines, with the same `keys.json`. They share the work.
- **Another machine**: enrol it with a new code. Once approved it takes over; the old one collects what was
  meant for it and then says that it can be switched off.
- **Retention** is yours. The connector never deletes: your own job does, by your own rules.

## Your tables

| Table | One row for |
|---|---|
| `ficium_client` | a client |
| `ficium_deal` | a deal: product, amount, rate, stage, credit outcome, booking |
| `ficium_document` | a file, with its content and check sum. A file never changes once it is there |
| `ficium_text` | something your staff wrote: `kind`, `author`, `body` |
| `ficium_access` | somebody opened a client, a text or a file: who, when, through what. The login can add to it, not change it |
| `ficium_meta` | the version of these tables |

They are ordinary tables, so report on them as you like. Times are in UTC.

```sql
SELECT c.full_name, d.product, d.amount, d.stage FROM ficium_deal d JOIN ficium_client c ON c.id = d.client_id;
SELECT seen_at, person, through, what FROM ficium_access WHERE record_id = '4f2a…' ORDER BY seen_at;
```

Read them. Do not change rows by hand: the portal compares a file with its check sum and refuses one that was
changed.

## When something is wrong

`check` names what to fix. In the log:

| It says | Do |
|---|---|
| `Ficium cannot be reached` | Look at the way out: firewall, proxy, DNS. It goes on by itself |
| `Waiting for a second administrator` | Approve it in the portal, under Approvals |
| `The clock of this machine is … seconds behind` | Set the clock |
| `the bank's database refused: …` | The driver's error. The message stays and is tried again |
| `message not handled: hourly_limit` | More clients were opened than `FICIUM_CLIENTS_PER_HOUR` allows. Find out who, in `ficium_access` |
| `A message was not signed by the Ficium this connector was enrolled with` | Nothing was done with it. Call Ficium |
| `Data too long`, `max_allowed_packet` (MariaDB) | Set `max_allowed_packet=64M` on the server: files are up to 20 MB |

## For your security review

- **Sealing**: HPKE, RFC 9180 (X25519, HKDF-SHA256, AES-256-GCM). What Ficium sends opens only with your key.
  An answer opens only with a key made for that one question, which Ficium never stores.
- **Signing**: Ed25519, both ways. The connector does only what Ficium signed; Ficium listens only to what
  your connector signed. The enrolment code carries the fingerprint of Ficium's key, so nobody on the line can
  pass for Ficium.
- **What it runs as**: user 10001, a read-only file system, no Linux capabilities, no port.
- **What it is made of**: about 1,100 lines of Python and a short list of packages, each at one version with its
  check sum. All of it is in the image for you to read, in `/app`.
- **What Ficium can still see**: client data passes through the memory of Ficium's API on its way to your
  staff's screens, and is in the emails that ask a client to sign. It is not stored there.
