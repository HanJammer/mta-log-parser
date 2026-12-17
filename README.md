<h1><img align="center" width="64" height="64" src="docs/logo.svg" alt=""> MTA Log Parser with React Web UI</h1>

MTA Log Parser (MLP) reads the logs of SMTP servers (**postfix**; also exim (see
[this page](https://github.com/drlight17/mta-log-parser/wiki/Exim-and-correct-log-parsing)), sendmail and
Microsoft Exchange), the logs of [email-oauth2-proxy](https://github.com/simonrob/email-oauth2-proxy) and the message
trace of Exchange Online tenants. It stores every message as a queryable document in
[RethinkDB](https://rethinkdb.com/) and lets you trace mail in a web UI: who sent what to whom, through which server,
proxy or tenant, client and relay, and how each delivery ended.

The backend is [Quart](https://github.com/pgjones/quart) (JSON API); the web UI is a single-page app built with
React.

> **Origin.** This project (https://github.com/HanJammer/mta-log-parser) started as a fork of
> [drlight17/mta-log-parser](https://github.com/drlight17/mta-log-parser) 1.8.5 by drlight17, which itself continues
> the [Privex postfix log parser](https://github.com/Privex/postfix-parser) by Privex; it keeps their credits and their
> license. It is developed as a product of its own: its 2.x line (new UI, JSON API, data model) is independent of
> upstream's own 2.x releases. The version numbers are not comparable, the data is not interchangeable, and the
> upstream Docker image or upgrade script must not be used for an installation of this project. See
> [Compared with upstream](#compared-with-upstream-210).

> **This application is NOT intended to be public facing.** Keep it inside a corporate VPN / LAN and put it behind
> HTTPS. It has its own accounts (stored in RethinkDB, hashed), LDAP or Microsoft Entra ID - one of them is active at a time. Each
> user is an administrator or an operator and may be limited to some servers.

## Highlights

- **React web UI** - filter any column, click any value to filter by it, share a link to a view, read every
  recipient's delivery and the raw log lines in the message details; dark and light themes.
- **Many mail servers in one UI** - from one central syslog file or one file per server (also Postfix in Docker); the
  server is part of every message.
- **Beyond the MTA log** - [email-oauth2-proxy](#logs-of-email-oauth2-proxy) logs (OAuth gateway to Microsoft 365 /
  Gmail) and the message trace of any number of [Exchange Online tenants](#exchange-online-tenants) through Microsoft
  Graph, each under its own name.
- **Authentication headers and hops** - SPF, DKIM, DMARC, compauth and the spam verdict of Exchange Online messages,
  and their delivery path hop by hop with the delay of each hop.
- **One mail, several sources** - [group the entries](#one-mail-several-sources-grouping-and-the-message-flow) of the
  same mail and follow its message flow from the client through servers, proxies and tenants to the recipients.
- **Live [Flows](#mail-flows) graph** - the log sources and the mail between them, with the share that was not
  delivered on every line.
- **[Administration panel](#administration-settings-roles-and-server-access)** - every setting in the browser
  (`.env` only for bootstrap values), administrator and operator roles (local, from LDAP groups or from Microsoft Entra
  ID groups with [Sign in with Microsoft](#microsoft-entra-id-sign-in)), per-server access,
  Exchange Online tenants with encrypted secrets.
- **Incremental import** (postfix, opt-in) - only new lines are read; rotation, copytruncate and `.gz` files are
  recognised by content.
- **Reverse DNS** (opt-in) - PTR names for clients logged as `unknown`.
- **[REST API and MCP server](#rest-api-and-mcp-server-ai-agents)** (opt-in) - read-only `/api/v1` with personal tokens and OpenAPI docs, and `/mcp` for
  AI agents such as Claude Code: debug mail routing, delivery problems or a spam campaign together with an agent.
- **6 UI languages** - English, German, French, Polish, Russian, Ukrainian.
- **Security hardening** - fixes for the problems found in a review of 1.8.5, hashed passwords, CSRF guard, login
  throttling, strict Content-Security-Policy, non-root container (see [Security](#security)).

![Message list grouped by mail, light theme](docs/screenshots/messages-light.png)

| | |
|---|---|
| ![Message list in the dark theme with filters and per-recipient statuses](docs/screenshots/messages-dark-filters.png) | ![Message details with the message flow](docs/screenshots/message-drawer.png) |
| ![Flows: the mail between the log sources as a graph](docs/screenshots/flows.png) | ![Statistics, dark theme](docs/screenshots/stats-dark.png) |
| ![Administration > Settings](docs/screenshots/admin-settings.png) | ![Administration > Users & access](docs/screenshots/admin-access.png) |

## Compared with upstream 2.1.0

The original project went on in its own direction after the fork: upstream's 2.0 and 2.1 (December 2026) keep and
extend the Vue UI. Both lines are maintained independently. A summary as of upstream 2.1.0 (see its
[README](https://github.com/drlight17/mta-log-parser) and
[CHANGES](https://github.com/drlight17/mta-log-parser/blob/master/CHANGES.md) for its side):

| Feature | upstream 2.1.0 | this fork |
|---|---|---|
| Web UI | Vue 3 with Fomantic UI | React single-page app on a JSON API |
| UI languages | English, Russian | English, German, French, Polish, Russian, Ukrainian |
| MTA logs | postfix, exim, sendmail, Exchange | the same; most detail for postfix |
| Several mail servers | one log file (plus its rotated files); messages carry no server name | server of every message from the syslog header, lists and globs of files, server picker and per-server statistics |
| Status of multi-recipient mail | `multiple`, with each recipient's status in the details | the worst delivery, with each recipient's status in the list, details and export |
| email-oauth2-proxy logs, Exchange Online tenants | - | yes |
| SPF / DKIM / DMARC and hops (Exchange Online) | - | yes, per tenant |
| Grouping by Message-ID, message flow, Flows graph | - | yes |
| Hidden archive recipients, SRS senders, failed SASL logins, milter hand-off, reverse DNS | - | yes |
| Import loop inside the container | yes, with a "Parse now" button and parsing status in the UI | yes |
| Incremental import (`PARSE_REMEMBER_POSITION`) | yes, not limited to postfix; rotated files drained from their remembered offset, inode/content matching, gzip and copytruncate | postfix only; files recognised by content (rotation, copytruncate, `.gz`), messages that span runs completed from their saved lines |
| Parser patterns from `.env` (`PARSER_*_REGEX`) | yes; a bad pattern stops the parser | yes; a bad pattern is logged and ignored |
| Text filters | up to 5, AND / OR, each can be switched off | any number on any column, AND; contains / does not contain / is exactly |
| Columns | hide from the header menu, reorder by dragging the table headers (drop outside the table to hide) | column chooser: show, hide, reorder by drag or arrow buttons |
| Excel export | visible columns in their custom order, current page or all rows, coloured status rows | visible columns, current page or all rows, optional sheet of all deliveries |
| Statistics | status charts, top senders and recipients | per server, top senders / recipients / relays, timeline |
| Accounts | local or LDAP, "Remember me" | local, LDAP (several servers, several login attributes, `ldaptest`) or Microsoft Entra ID (OpenID Connect, `entratest`), session lifetime setting |
| Roles and per-server access | - | administrator / operator, servers per user |
| Settings | `.env` | `.env` for bootstrap values, everything else in the administration panel |
| Branding | own logo (`BRAND_LOGO_PATH` or upload in the UI) | - |
| Donation prompt | in the UI, hidden with a `DONATE_TOKEN` licence | - (a Ko-fi link in this README) |
| Docker image | published on Docker Hub | built from this repository |
| Upgrade | `upgrade.sh` updates itself and merges `.env` with the new `example.env`; can be started from the UI through a restricted Docker socket proxy | `upgrade.sh`: git pull, rebuild, restart |
| API | endpoints for its own UI | documented JSON API ([docs/DESIGN-v2.md](docs/DESIGN-v2.md)); read-only REST API with tokens and OpenAPI 3.1 |
| AI agents | - | MCP server (Claude Code and other MCP clients), off by default |
| Tests | - | pytest suites for the parser, importer and API |

### What this fork adds, by area

Everything below is new or reworked compared with drlight17/mta-log-parser 1.8.5, the version this fork started
from (the release a version appeared in is in brackets; details in [CHANGES.md](CHANGES.md)). Upstream's own 2.x has
some of these in its own form too (the import loop, `PARSER_*_REGEX`, `EXCLUDE_GUI_COLUMNS`, NOQUEUE rejects, hashed
passwords, an incremental import); the table above compares the two.

**Mail servers and log files**

- **Several mail servers in one UI** (2.0): every message records the server (`host`) that logged it, taken from the
  syslog header, so one central syslog file with many servers works; the message id is `<server>:<queue_id>`, so
  queue ids of different servers never collide. A server picker, per-server statistics and the `host` filter use it.
- **Several log files** (2.0): `MAIL_LOG_FILENAME` takes a list and globs (`mail.log,mail.log.1`, `*/mail.log`), `.gz`
  files are read directly; `MAIL_HOST_NAME` names logs without a syslog header.
- **Postfix in a container** (2.7.1) logging through Docker's syslog driver: the server is the container's log tag.
- **Postfix long queue ids** (2.4, `enable_long_queue_ids=yes`).
- **Timestamps** (2.0): RFC 3339 offsets are honoured, `LOG_TIMEZONE` applies only to timestamps without one; the
  common formats are parsed without `datefinder`, and messages are saved in batches, so imports are much faster.

**More data per message (postfix)**

- **Client and relay** (2.0) as `host [ip]` / `host [ip]:port`, also `relay=none` and LMTP; SASL method and user;
  receiving service (`smtpd`, `submission`, `smtps`, `pickup`); DSN, delay and delay breakdown; number of
  recipients; DKIM signature (opendkim); TLS.
- **Every recipient's own delivery** (2.0): address, original address, status, relay, DSN, delay and time; when the
  recipients of a message ended differently, the recipient column shows each one's status, the worst first (2.7.1).
- **Honest status for multi-recipient mail** (2.0): the status of the worst delivery (bounced > rejected > deferred >
  sent) instead of the catch-all `multiple`, which hid failed deliveries on servers that add an archive copy to every
  message (`LEGACY_MULTIPLE_STATUS=true` restores 1.x).
- **Hidden recipients** (2.1): `HIDDEN_RECIPIENTS` (addresses or patterns such as `*@archive.example.com`) keeps an
  archive / `always_bcc` copy out of the recipient list, status, relay and statistics; it is still listed, marked
  *hidden*, in the message details, and a failed archive delivery is noted in the status message.
- **Original sender of forwarded mail** (2.1): SRS-rewritten senders (`SRS0=…=example.com=john@srs.example.net`) are
  shown as `john@example.com` with an *SRS* tag; the sender filter matches both.
- **Failed SASL logins** (2.3): smtpd's `SASL … authentication failed` warnings become rejected records with the
  client, SASL method and user name, so password guessing on the submission port is visible
  (`IMPORT_SASL_FAILURES=false` turns this off).
- **Client names from DNS** (2.4): clients logged as `unknown [10.1.2.3]` - e.g. because the mail servers use an
  external DNS - get their PTR name looked up by the importer (`RESOLVE_CLIENT_NAMES`, only `RESOLVE_NETWORKS`, own
  resolver `DNS_SERVERS`, cached for a day), shown marked *DNS*.
- **Subjects** (2.3): subjects folded over several header lines or cut off by Postfix (~200 characters) decode
  correctly instead of showing `?` or raw `=?UTF-8?…` text.
- **Rejected and dropped mail** (2.0, 2.4): NOQUEUE rejects keep their server, client, sender and recipient; a message
  dropped by a milter (`milter-discard`) keeps its envelope and the reason.
- **Milter hand-off** (2.5.2): when a milter such as MailScanner takes a message and injects it again, the two queue
  entries become one: the delivered message with the real client, login and all log lines (`MERGE_MILTER_HANDOFF`).
- **Fields from the right lines only** (2.0): a Subject header or a remote server's reply can no longer set the
  recipient, status, relay or client of a message.

**Other sources: proxies and Microsoft 365**

- **email-oauth2-proxy** (2.6): the logs of [email-oauth2-proxy](https://github.com/simonrob/email-oauth2-proxy)
  (an OAuth 2.0 gateway to Microsoft 365 / Gmail) among the mail logs show each message sent through it - account,
  client, recipients, the provider's reply (sent / deferred / bounced, e.g. `SendAsDenied`) - and every refused login
  with its reason (`IMPORT_OAUTH2_PROXY`). Needs the proxy's `--debug`; see
  [Logs of email-oauth2-proxy](#logs-of-email-oauth2-proxy) for keeping message content out of the logs.
- **Exchange Online tenants** (2.7): the message trace of any number of Microsoft 365 tenants, read from Microsoft
  Graph, each tenant shown under its own name as the server: sender, recipients with their delivery status, subject,
  Message-ID, size, client address, and for failed recipients the events that explain why. Sign-in with a client secret
  or a certificate, chosen per tenant, managed in the administration panel (2.9; the tenants file of 2.7 still works);
  `IMPORT_EXCHANGE_ONLINE=false` turns it off at once. See
  [Exchange Online tenants](#exchange-online-tenants).
- **Authentication headers and hops** (2.8, Exchange Online, per tenant): SPF, DKIM, DMARC, compauth, SCL and BCL in
  the message details and as an optional column, and the hops from the `Received` headers with the delay of each hop.

**One mail, several sources**

- **Related messages** (2.7; the message flow since 2.8): the message details list the same mail as seen elsewhere -
  other mail servers, proxies, tenants - found by its Message-ID.
- **Group by mail** (2.8): each mail once in the list, with `+N` to unfold its other entries (`unique=1` in the API).
- **Message flow** (2.8): the route of the mail through all sources in time order, with the status and delay of each
  step.
- **Flows** (2.9): the log sources as a live graph of the mail between them; see [Mail flows](#mail-flows).

**Web UI (rewritten in React)**

- Choose, reorder and resize columns; every recipient and relay listed in the table cell (or the first one and +N).
- Filter any column (contains / does not contain / is exactly); click any value to filter by it, Alt+click to
  exclude it; status chips, server picker, time presets; the address bar holds the filters, *Share* copies a link.
- Message drawer with all metadata, every recipient's delivery and the raw log lines.
- Statistics: per server, top senders / recipients / relays, timeline.
- Excel export of the visible columns (current page or all matching rows) with an optional sheet of all deliveries.
- Dark and light themes, English / German / French / Polish / Russian / Ukrainian (German, French and Ukrainian since
  2.9; only the chosen language is downloaded), times in local time or UTC.

**Importing** (2.5)

- **Import loop inside the container:** every `PARSE_INTERVAL` minutes, no host cron job.
- **Faster saving** (2.5.1): about 12x less CPU time when writing messages to RethinkDB.
- `MAIL_LOG_TIMESTAMP_CONVERT` is ignored (2.5.2): it slowed the import down several hundred times.
- **Incremental import** (`PARSE_REMEMBER_POSITION=true`, postfix): only new lines are read; files are recognised by
  content across rename rotation, copytruncate and `.gz` compression; messages that span runs are completed from
  their saved lines, so the documents are the same as with a full read.
- **Parser patterns from `.env`** (`PARSER_SUBJECT_REGEX` and the other `PARSER_*_REGEX`, the names upstream uses): a
  pattern that does not fit is logged and ignored instead of stopping the import.
- **exim:** every recipient's own delivery (including routing defers and failures), worst-delivery status and relay
  as for postfix; no duplicated or missing recipients on retries, an alias no longer carries over to the next
  recipient (also fixed for postfix and sendmail).
- `LOG_TIMEZONE` defaults to the machine's time zone; `EXCLUDE_GUI_COLUMNS` removes columns from the web UI;
  Werkzeug 3.1.9.

**Administration** (2.9)

- **Settings panel:** every setting in the browser, with its description, its value and where it comes from;
  `.env` keeps only the bootstrap values. See [Settings panel](#settings-panel).
- **Roles:** administrator or operator, for local accounts or from LDAP or Microsoft Entra ID groups. See [Roles](#roles).
- **Server access:** every server or a list of servers per user, servers for administrators only. See
  [Server access](#server-access).

**API, accounts and LDAP**

- **JSON API** (2.0) with any number of filters, documented in [docs/DESIGN-v2.md](docs/DESIGN-v2.md); related
  messages (2.7), flows and administration endpoints (2.9).
- **LDAP** (2.2): several servers in `LDAP_CONNECT` (failover), login by sAMAccountName or userPrincipalName
  (`LDAP_USERNAME_ATTR` list), explained errors in the log and `run.sh ldaptest <login>` to check the configuration
  step by step; referrals are reported, never followed.
- **Microsoft Entra ID** (2.11): sign in with Microsoft (OpenID Connect with PKCE), roles from Entra ID groups through
  Microsoft Graph, `run.sh entratest`. See [Microsoft Entra ID sign-in](#microsoft-entra-id-sign-in).

**Security and operations**

- **Security fixes** (2.0) for the problems found in a review of 1.8.5 - see [Security](#security). Secrets entered
  in the administration panel are stored encrypted (2.9).
- **Docker** (2.0, 2.4): non-root container, read-only log mount, RethinkDB admin UI on localhost only; the image is
  built from this repository and `upgrade.sh` pulls and rebuilds it.
- **Tests and demo data** (2.0): pytest suites for the parser, importer and API; a synthetic multi-server log
  generator for demos and screenshots.

The design document with the data model and the full API is in [docs/DESIGN-v2.md](docs/DESIGN-v2.md).

## Columns and filters

All columns can be shown, hidden and reordered (the choice is stored in the browser). Every column below is also a
filter in the API (`/api/emails?<field>=text`, `<field>__not=text`, `<field>__eq=text`) and goes into the export.

| column | field | example |
|---|---|---|
| Time, first / last attempt | `timestamp`, `first_attempt`, `last_attempt` | `2026-10-26 06:28:47` |
| Server | `host` | `mx01` |
| Queue ID | `queue_id` | `25CF61E7BCF` |
| Sender, recipient(s) | `mail_from`, `mail_to` | `dms@example.com` (SRS senders decoded, the SRS address is in `srs_from`) |
| Subject, Message-ID, size | `subject`, `message_id`, `size` | needs `header_checks` with `WARN` for the subject; Postfix logs only the first ~200 characters of a header (a cut subject ends with …) |
| Status, status message | `status.code`, `status.message` | `sent`, `deferred`, `bounced`, `reject`, `unknown` |
| Relay | `relay` | `example-com.mail.protection.outlook.com [52.101.91.156]:25` |
| Client | `client` | `unknown [192.0.2.50]` |
| SASL user / method | `sasl_username`, `sasl_method` | `dms@example.com`, `login` |
| Service | `service` | `submission` |
| DSN, delay | `dsn`, `delay` | `2.6.0`, `1.9` |
| Recipients count | `nrcpt` | `2` |
| DKIM | `dkim.domain` | `example.com` (`s=default`) |
| TLS | `tls` | secured / not secured |
| More than one recipient | `multiple` | `multiple__eq=true` |
| Raw log lines | `log_lines` | full-text, needs a time range |

### One mail, several sources: grouping and the message flow

The same mail often shows up more than once: a Postfix relay, then an email-oauth2-proxy, then an Exchange Online
tenant, and every one of them is an entry in the list. Entries with the same Message-ID form a *thread*.

- **Group by mail** (button above the list, off by default, remembered in the browser): the list shows each mail once,
  by its earliest entry, and counts mails instead of entries. A `+N` button in front of a row unfolds the other entries
  of that mail below it, with the same columns (keyboard: `→` / `←` on a focused row). Filters apply to the entry that
  is shown, so `Server = tenant-a` with grouping on lists only the mails whose first entry is in that tenant. In the
  API: `/api/emails?unique=1` (also `/api/stats?...&unique=1`).
- **Message flow** (message details): the route of the mail through all sources in time order - the client, each
  server, proxy or tenant with its time, status and the delay since the previous step, then the recipients - and the
  same steps as a small table. Hover a step to find it in the list, click it to open it.

The importer keeps `thread_size` and `thread_first` up to date on every save. After the upgrade to 2.9 the first import
runs compute them for the existing data in the background of the import (up to 5 minutes per run, logged as
`Threads: ...`); until then older entries may still show up twice in the grouped list.

## Mail flows

**Flows** (next to Statistics) draws the log sources - mail servers, email-oauth2-proxy instances and Exchange Online
tenants - as a graph, linked by the mail they share (the same Message-ID seen by several sources), from where mail
enters (clients, other senders) to where it leaves (local mailboxes, onward delivery). Line width = messages, colour =
share not delivered (green, amber, vermilion; dashed from 25 % and dotted from 50 %, with the percentage on the line).
Hover or focus a source or connection for its counts by status and its paths; click it to open its messages. The
graph uses the time range and filters of the message list and refreshes with its auto-refresh setting; zoom with
Ctrl + wheel or the buttons, drag to pan. The same numbers are listed in a table below it. Filters select log entries,
so a server or status filter also cuts the paths that leave the selection. One graph reads at most 31 days and
50 000 entries (the newest are kept; settings `FLOWS_MAX_DAYS` and `FLOWS_MAX_DOCS`); the page says when it shows less. API: `GET /api/flows` (see
[docs/DESIGN-v2.md](docs/DESIGN-v2.md)).

## Dockerized usage (recommended)

**Requirements:** Docker with the compose plugin.

```bash
git clone https://github.com/HanJammer/mta-log-parser
cd mta-log-parser
cp example.env .env
nano .env          # MAIL_LOG_PATH, a long random SECRET_KEY and the log file names (MAIL_LOG_FILENAME)

# the image is built from this repository (there is no published image of this fork)
docker compose up -d --build
```

The container imports the mail log itself every `PARSE_INTERVAL` minutes (default 1; no host cron job is needed). An
older installation may still have the host cron line `docker exec -t mta-log-parser flock /tmp/lck_mlp /app/run.sh
cron`: remove it, or keep it and set `PARSE_INTERVAL=0` (both use the same lock, so they never run at the same time).

For big logs set `PARSE_REMEMBER_POSITION=true`: each run then reads only the new lines (log rotation, copytruncate
and `.gz` files are recognised by content), which turns a full re-read of every file each minute into a fraction of
a second. Add the rotated file to `MAIL_LOG_FILENAME` (`mail.log,mail.log.1`) so lines written just before a
rotation are not missed.

Open `http://<host>:<PORT><PATH_PREFIX>/`. The first visit asks you to create the first account (an administrator);
more accounts are managed under **Accounts**, and every other setting under **Administration** (see
[Administration](#administration-settings-roles-and-server-access)).

Docker notes:

- The app container runs as an unprivileged user (uid 1000) and mounts the mail log **read-only**; give it the group
  that may read the log with `MAIL_LOG_GID` (default `4` = `adm` on Debian/Ubuntu).
- The RethinkDB admin UI listens on the host's loopback interface only (`127.0.0.1:${RETHINK_EXP_GUI_PORT}`); use an
  SSH tunnel to reach it. Set `RETHINK_USER` / `RETHINK_PASSWORD` if your RethinkDB has accounts.
- RethinkDB data stays in `./rethinkdb_data`, as in 1.x.
- If `SECRET_KEY` is empty or a known default, a random key is generated once and kept in the `mlp_instance` volume
  (with a warning in the log). Behind HTTPS set `SESSION_COOKIE_SECURE=true`.

### Several mail servers

- **Central syslog** (one file with lines from many servers): nothing to do - the server name is read from every line.
- **One file per server**, e.g. collected into `/var/log/mail/<server>/mail.log`:
  `MAIL_LOG_PATH=/var/log/mail` and `MAIL_LOG_FILENAME=*/mail.log`.
- **Logs without a syslog header** (e.g. exim `mainlog`): set `MAIL_HOST_NAME` to the server's name.
- **Postfix in a container** logging to its stdout, forwarded by Docker's `syslog` log driver (2.7.1): the line
  carries a second syslog header (`<time> <docker host> <tag>[pid]: Nov  3 08:12:05 <hostname> postfix/smtpd[41]: ...`).
  MLP reads the inner one; the server is the container's log tag (without a trailing 12-digit container id, so a
  recreated container stays the same server) - the hostname inside containers is often the same generic one - and the
  time is the outer one (it has a time zone and a year).
- **An archive copy on every message** (`always_bcc`, LMTP to an archive mailbox): list the address in
  `HIDDEN_RECIPIENTS`. The setting is applied when messages are imported, so messages already stored change only if
  their lines are imported again.
- Include the previous rotated file so messages that span a rotation stay complete:
  `MAIL_LOG_FILENAME=mail.log,mail.log.1`.

### Logs of email-oauth2-proxy

[email-oauth2-proxy](https://github.com/simonrob/email-oauth2-proxy) lets clients that only know passwords (a Postfix
relay, Thunderbird) send through Microsoft 365 or Gmail. MLP reads its log lines from the same files as the mail logs
(any syslog program name, `MTA=postfix`):

- Run the proxy with `--debug`: only then does it log the commands and replies MLP needs. Without it MLP can show
  just the proxy's OAuth account errors.
- `--debug` also logs the **content of every message and of every IMAP session** (mail bodies, attachments). The
  patched proxy from the `redact-content` branch of
  [HanJammer/email-oauth2-proxy](https://github.com/HanJammer/email-oauth2-proxy/tree/redact-content) adds
  `--redact-content`: commands and replies stay, content is replaced by its size and Message-ID. Use
  `--no-gui --debug --redact-content`, e.g. by replacing `emailproxy.py` in the proxy's image with the patched one.
  To see the subjects in MLP too, use `--redact-content-keep-subject` instead: it also logs the `Subject` header.
- A proxy in a container usually logs every line twice (stdout and stderr): MLP uses one copy.
- MLP never stores message content, also not from an unpatched proxy (it takes only the `Message-ID` and `Subject`
  headers).
- The service of an entry is the proxy's syslog program name - the container's log tag, without a trailing container
  id (refused IMAP/POP logins: `<name>/imap`, `<name>/pop`). Several proxies, also on one host, are kept apart. Give
  them names with `OAUTH2_PROXY_NAMES`, `pattern=name` entries separated by commas, e.g.
  `OAUTH2_PROXY_NAMES=mta-proxy-tenant-a-*=oauth-proxy-a,mta-proxy-tenant-b-*=oauth-proxy-b`. The account the proxy
  logged in with is the SASL user. Turn the import off with `IMPORT_OAUTH2_PROXY=false`.

### Exchange Online tenants

MLP reads the **message trace** of Microsoft 365 tenants through Microsoft Graph (the API that replaced the Reporting
Web Service `MessageTrace` in 2026) every `EXCHANGE_ONLINE_INTERVAL` minutes (default 5) and stores every message next
to the mail logs. The server column shows the tenant's name. Message content is not available from the API and never
stored.

What an entry shows: sender, recipients with their status (Delivered and Expanded -> sent, Failed -> bounced, Pending
-> deferred, Quarantined -> quarantined, FilteredAsSpam -> reject, others -> unknown, the Exchange status named in the
message),
subject, Message-ID, size, the sending IP (client) and the receiving IP of outgoing mail (relay), service
`exchange-online`. The log lines show the trace records and, for failed, quarantined or spam-filtered recipients
(`details` per tenant: `failed`, `all`, `none`), Exchange's processing events with the reason, which also becomes the
recipient's status message.

**One app registration per tenant** (in Microsoft Entra admin center, by an administrator of that tenant):

1. App registrations -> New registration (single tenant). Note the *Application (client) ID* and the *Directory
   (tenant) ID*.
2. API permissions -> Add a permission -> Microsoft Graph -> Application permissions ->
   `ExchangeMessageTrace.Read.All` -> Grant admin consent.
3. The message trace API needs its service principal in the tenant (once per tenant, it can take a few hours to work):
   `Connect-MgGraph -Scopes Application.ReadWrite.All` then
   `New-MgServicePrincipal -AppId 8bd644d1-64a1-4d4b-ae52-2e0cbf64e373`.
4. Certificates & secrets: either a **client secret** (note its value; it expires) or a **certificate** (upload the
   public part, `.cer`/`.pem`; MLP gets the certificate with its RSA private key as PEM or `.pfx`). A self-signed one
   is fine, e.g.
   `openssl req -x509 -newkey rsa:2048 -nodes -days 730 -subj "/CN=mlp-message-trace" -keyout key.pem -out cert.pem`
   (upload `cert.pem`, give MLP both: `cat cert.pem key.pem > company-b.pem`).

![Administration > Exchange Online: the tenants](docs/screenshots/admin-exchange-online.png)

**Configuration** (2.9): **Administration > Exchange Online** -> **Add tenant**: `name` (shown as the server),
directory (tenant) ID, application (client) ID, and either the client secret or the certificate file (PEM with its
private key, or `.pfx` / `.p12` with its password; at most 32 KiB, uploaded from the browser). Secrets and certificates
are stored in the database encrypted with a key derived from `SECRET_KEY` (a new `SECRET_KEY` means entering them
again), stored nowhere unencrypted and never shown again: the panel shows only that a secret is set, and for a
certificate its subject, expiry (with a warning from 30 days before) and its `x5t#S256` thumbprint. Per tenant: enabled, headers
(below) and details (`failed`, `all`, `none`). The list shows the last import of each tenant (records, saved entries,
the error if it failed). Changes apply at the next import run; a disabled or deleted tenant is not read any more and
its imported entries stay. A tenant whose entries are already imported cannot be renamed (add a new one instead), so
its import state and entries never split between two names. Every change is logged with the administrator's login
and the names of the changed fields (never secret values).

**Test** next to a tenant signs in with the saved settings and shows the steps: certificate, sign-in, the number of
trace records of the last hour and, with headers on, the headers of one message - or the error with a hint. The same
from a shell: `docker compose exec mlp /app/run.sh exotest` (or `exotest <name>`; all tenants of the panel and the
file, with a few records of the last hour).

**Tenants file (legacy, 2.7 - 2.8)**: tenants can still be defined in `exchange-online/tenants.toml` (copy
`exchange-online/tenants.example.toml`; the directory next to `docker-compose.yaml` is mounted read-only at
`/app/exchange-online`, path in `EXCHANGE_ONLINE_CONFIG`): one `[[tenant]]` per tenant with `name`, `tenant_id`,
`client_id`, and `client_secret` / `client_secret_file`, or `certificate_file` (with `private_key_file` or
`certificate_password` / `certificate_password_file` when needed); `enabled = false` skips one tenant. The app runs as
uid 1000: `chown -R 1000 exchange-online && chmod -R go-rwx exchange-online` keeps the secrets readable for it only.
The panel lists these tenants read-only under **From the tenants file**, with **Import** to copy one (or all) into the
panel together with its secret or certificate read from the files; the imported tenant keeps its name, so its import
state and entries carry on. **A name defined in both places is taken from the panel** (names compared ignoring case)
and the file entry is marked *Replaced by the panel*; after importing, remove the tenant from the file (or the whole
file) when convenient.

- **Turn it off**: `IMPORT_EXCHANGE_ONLINE=false` (in the settings panel or `.env`) - nothing is read any more, the
  tenants stay configured. Entries already imported stay too (housekeeping removes them with age).
- The first read of a tenant goes back `EXCHANGE_ONLINE_INITIAL_DAYS` (default 1, at most 90 - the trace keeps 90
  days). Then each read starts `EXCHANGE_ONLINE_OVERLAP_MINUTES` (default 60) before the end of the previous one,
  because records arrive late and statuses change. Messages that are not final yet (Pending, GettingStatus, details
  still to read) are read again in narrow windows around their time every `EXCHANGE_ONLINE_REVISIT_MINUTES` (default
  30, at most `EXCHANGE_ONLINE_MAX_REVISITS` windows per run, default 20) for up to two days - not the whole day again.
  Unchanged messages are not saved again. An occasional 401 or 500 from Microsoft is tried once more.
- Microsoft allows 100 requests per 5 minutes per tenant: details are read for at most `EXCHANGE_ONLINE_MAX_DETAILS`
  recipients per tenant and run (the rest in the next runs), and a run stops after `EXCHANGE_ONLINE_RUN_SECONDS`
  (default 120) and continues later. Errors (sign-in, permission, throttling) are logged for that tenant only and never
  stop the mail log import or other tenants.
- The trace has one record per recipient, and an incoming message has a trace id per recipient (or group of them):
  records with the same Message-ID and sender are one entry (2.7.1; 2.7.0 made one entry per trace id - its entries
  are replaced on the first run of 2.7.1). The same mail sent through a
  Postfix relay or email-oauth2-proxy and seen in a tenant is listed once per source: the message details show the
  others under **Message flow** (same Message-ID; see [grouping and the message flow](#one-mail-several-sources-grouping-and-the-message-flow)).
- Only the global Microsoft 365 cloud (graph.microsoft.com).

#### Message headers: SPF, DKIM, DMARC and hops (optional, per tenant)

The message trace has no authentication results. With `headers = true` in a tenant's table MLP also reads the
**internet headers** of its messages from a mailbox of the tenant and shows:

- **Authentication** in the message details: SPF, DKIM (every signature with its domain), DMARC (with the action),
  composite authentication (`compauth` and its reason), the spam confidence level (SCL) and the bulk complaint level
  (BCL), from `Authentication-Results` (the one added by Microsoft; `ARC-Authentication-Results` when it is missing),
  `Received-SPF`, `X-MS-Exchange-Organization-SCL`, `X-Forefront-Antispam-Report` and `X-Microsoft-Antispam`. An
  optional list column (column chooser, hidden by default) shows SPF / DKIM / DMARC at a glance.
- **Hops**: the delivery path from the `Received` headers, like Microsoft's Message Header Analyzer - submitting and
  receiving host, type, time and the delay of each hop, so a slow hop stands out.
- Every header (except the subject, which is a field already) as a log line of the message, so the log search finds
  them.

Setup in the tenant (on top of the message trace permission), one of:

1. **All mailboxes**: API permissions -> Add a permission -> Microsoft Graph -> Application permissions ->
   `Mail.ReadBasic.All` -> Grant admin consent. It reads every message property **except the body, the preview,
   attachments and extended properties**; MLP asks only for the headers and a few envelope properties (never the
   body) and stores only the headers.
2. **Only some mailboxes** (recommended where that matters): no `Mail.ReadBasic.All` in Entra ID at all - instead
   [RBAC for Applications in Exchange Online](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac)
   (it replaces application access policies): `New-ServicePrincipal` for the app, a management scope (e.g. a recipient
   filter or an administrative unit) and `New-ManagementRoleAssignment -App <app id> -Role "Application
   Mail.ReadBasic" -CustomResourceScope <scope>`. A tenant-wide consent in Entra ID adds up with the scoped role, so
   while it exists the scope limits nothing - remove it. Changes take 30 minutes to 2 hours;
   `Test-ServicePrincipalAuthorization` shows the result at once. Messages in mailboxes the app may not read stay
   without headers (MLP gives up on a mailbox that refuses access).

Then turn on **Read message headers** for the tenant in the panel (`headers = true` in a tenants file entry), then
press **Test** (or `run.sh exotest <name>`): it asks for the headers of one delivered message of the last hour and
prints a summary (number of headers and hops, SPF/DKIM/DMARC/compauth/SCL/BCL) or the error with a hint.

How it works: once a message has a final status, MLP asks the mailbox of a recipient it was delivered to inside the
tenant (incoming and internal mail) or the sender's mailbox (outgoing mail, found in Sent Items - such a copy usually
has no `Received` or authentication headers, since they are added on the receiving side), filtering by the Message-ID. A
message not in the mailbox yet is asked for again in later runs (at least 10 minutes apart, 3 times); the request covers
the whole mailbox (Deleted Items included), so a moved message is found; one deleted for good is given up. At most
`EXCHANGE_ONLINE_MAX_HEADERS` (default 20) header requests per tenant and run, separate from the detail requests: the
rest waits for the next runs while the regular read still covers the message (`EXCHANGE_ONLINE_OVERLAP_MINUTES`) - with
more mail than that, raise the limit (Microsoft allows 10,000 requests per 10 minutes per app and mailbox). Errors of a
request never stop the tenant; throttling (429) stops its run like for the message trace. The state file keeps the
header lines (without the subject) only while a later read may rebuild the message.

## Administration: settings, roles and server access

Administrators find **Administration** in the top bar (operators do not see it, and the server refuses its API to
them).

### Settings panel

**Administration > Settings** lists every setting by group with its description, its current value and where the
value comes from: *default*, *from .env* or *set here*. Search by name or by a word of the description.

- **Order:** a value set in the panel wins over the environment (`.env`), which wins over the built-in default. An
  existing `.env` therefore keeps working: its values are the starting values, and **Reset** in the panel goes back
  to them.
- **When a change applies:** the web UI uses it at once (other web workers within two seconds); settings of the
  importer (log files, parser patterns, DNS, Exchange Online, ...) apply at the start of the next import run. Each
  setting says which.
- **Only in `.env`** (needed before the database can be read, or by `run.sh` / docker compose; shown read-only in the
  panel, a change needs a restart): `SECRET_KEY`, `RETHINK_HOST`, `RETHINK_PORT`, `RETHINK_DB`, `RETHINK_USER`,
  `RETHINK_PASSWORD`, `INSTANCE_PATH`, `PATH_PREFIX`, `MAIL_LOG_PATH`, `LOCK_FILE`, `PARSE_STATE_FILE`,
  `EXCHANGE_ONLINE_CONFIG`, `EXCHANGE_ONLINE_STATE`, `DEBUG`, `HOST`, `PORT`, `PARSE_INTERVAL`, `COMMAND`,
  `MAIL_LOG_GID`, `RETHINK_EXP_GUI_PORT`. The Exchange Online tenants have their own tab (2.9, see
  [Exchange Online tenants](#exchange-online-tenants)); the tenants file is the legacy way.
- **Secrets** (the LDAP service password, the Entra ID client secret) are write-only: the panel shows whether one is set, never its value. They
  are stored encrypted with a key derived from `SECRET_KEY` (a new `SECRET_KEY` means typing them again). Changing
  `LDAP_CONNECT` or `LDAP_BIND_DN` needs the password again in the same save, so it is never sent to a new server
  (likewise `ENTRA_TENANT_ID` / `ENTRA_CLIENT_ID` and the client secret).
- **Checks:** every value is checked before anything is saved (numbers and their limits, choices, regular
  expressions, LDAP URLs, networks, server names); one wrong value saves nothing. A change of the login method
  (`AUTH_MODE`, or `LDAP_CONNECT` between empty and set while `AUTH_MODE=auto`) makes the panel ask first.
- **Audit:** every change is logged with the administrator's login and the setting (values of secrets never).
- **Locked out?** `docker exec -it mta-log-parser /app/run.sh settings list` shows the panel values and
  `run.sh settings reset LDAP_CONNECT` (or `settings reset --all`) drops them, back to `.env` / defaults;
  `run.sh settings set AUTH_MODE=auto` brings back local accounts or LDAP after a Microsoft Entra ID lock-out.
  `run.sh settings set LDAP_DEFAULT_ROLE=operator LDAP_OPERATOR_GROUP=mlp_operators` changes them from the shell,
  checked like in the panel (lists comma-separated, `KEY=` empties a value); a secret named without a value
  (`settings set LDAP_BIND_DN_PWD`) is asked for without echo. The running application applies the change within
  a few seconds.

### Roles

- **Administrator:** everything, on every server: messages and statistics, accounts, settings, server access.
- **Operator:** messages, statistics and exports of the servers they may see; with local accounts also their own
  password (user menu). No access to Accounts or Administration.
- **Local accounts:** accounts that existed before 2.9 are administrators; the role of each account is set under
  **Administration > Users & access** (new accounts: chosen when created, operator by default). The last
  administrator cannot lose the role or be deleted.
- **LDAP:** set `LDAP_ADMIN_GROUP` and/or `LDAP_OPERATOR_GROUP` (group names such as `mlp_admins`, or full DNs) in the
  group *LDAP groups and roles*. Membership is read from the user's `memberOf` (default), from nested groups with
  the Active Directory rule `LDAP_MATCHING_RULE_IN_CHAIN` (`LDAP_GROUP_MEMBERSHIP=nested`), or by searching the group
  for the user (`member`, `uniqueMember`, `memberUid`; `LDAP_GROUP_MEMBERSHIP=member`, optionally below
  `LDAP_GROUP_SEARCHBASE`). A group name must match exactly one group. Users in neither group get
  `LDAP_DEFAULT_ROLE` (`none` = no access, the login says so; or `operator`).
  **Without any group configured every LDAP user is an administrator, as before 2.9.**
- The role of an LDAP user is checked at login and again every `ROLE_RECHECK_MINUTES` (15) while the session lasts,
  and at once after the group settings change; someone removed from the groups loses access at the next check. If
  LDAP cannot be reached, the known role stays until the next check.
- **Check a login:** *Check an LDAP login* (under *LDAP groups and roles*) or `run.sh ldaptest <login>` shows the
  user entry, the groups found and the resulting role.
- **Microsoft Entra ID** (2.11): `ENTRA_ADMIN_GROUP` / `ENTRA_OPERATOR_GROUP`, nested groups included, checked the
  same way; see [Microsoft Entra ID sign-in](#microsoft-entra-id-sign-in).

### Server access

On **Administration > Users & access** an administrator chooses for each user *every server*, *only these servers*,
or the *default access* (`DEFAULT_SERVER_ACCESS`: every server, or none until someone grants a list). LDAP logins can
be added before their first login. Servers marked **admins only** (`ADMIN_ONLY_SERVERS`) are hidden from every
operator, also when they are on the operator's list.

The server enforces this on every request that reads messages: the message list and its filters, message details,
related messages, the server/status/service lists of the filter bar, every statistic and the exports. A hidden
message answers "not found". Entries without a server name are visible only to users who see every server. In
the grouped list a mail counts only the entries the user may see (its "+N", its first entry).
Administrators always see everything.

## REST API and MCP server (AI agents)

MLP can answer scripts and AI agents with read-only access to the parsed logs and statistics, for example to let an
agent such as Claude help debug mail routing, a spam campaign or delivery problems. Both are off by default:
turn on `API_ENABLED` (REST API) and/or `MCP_ENABLED` (MCP server) in **Administration > Settings**, group "API and
MCP". A switched-off endpoint answers 404 as if it did not exist.

**Tokens.** Every user creates personal tokens in the user menu, **API tokens** (operators only if
`API_OPERATORS_MAY_CREATE_TOKENS` is on): a name, an expiry (at most `API_TOKEN_MAX_DAYS`), the use (REST API, MCP or
both) and optionally a subset of the user's servers. The value (`mlp_...`) is shown once; MLP stores only its SHA-256
hash. A token reads what its owner may read *now*: the role and server access are checked again on every request,
so a removed role, a deleted account or a narrowed server list take effect at once. Tokens never change anything,
never open a web session, and the REST API and `/mcp` never accept the session cookie. Each token may make
`API_RATE_LIMIT` requests per minute (per worker process). Administrators see and revoke every token on
**Administration > API & MCP**.

| | |
|---|---|
| ![Administration > API & MCP: switches, the Claude Code command, every user's tokens](docs/screenshots/admin-api.png) | ![The API documentation page with "try it"](docs/screenshots/api-docs.png) |

**REST API.** `GET <base>/api/v1/...` with `Authorization: Bearer <token>`: messages (the filters of the message list),
one message with its log lines, the thread of a mail across servers, summary, timeline, top senders/recipients/relays,
per server, delivery problems, possible campaigns and flows. Without a date filter, lists and statistics cover the
last `GUI_MAX_LOG_PERIOD` minutes. The OpenAPI 3.1 document is at `<base>/api/v1/openapi.json`; the **API
documentation** page of the UI (linked from the tokens page) renders it and can try requests with a token that stays
in the page.

```sh
curl -H "Authorization: Bearer $MLP_TOKEN" 'https://mail-logs.example.com/api/v1/stats/delivery-problems?group_by=recipient_domain'
```

**MCP server.** Streamable HTTP at `<base>/mcp` (protocol 2026-07-28, also 2025-11-25, 2025-06-18 and 2025-03-26),
read-only tools: search messages, message details, the route of a mail, delivery problems, top talkers, traffic
statistics, spam campaigns, mail flows, servers and who the token is. It needs a token with the MCP use.

- Claude Code: `claude mcp add --transport http mlp https://mail-logs.example.com/mcp --header "Authorization: Bearer <token>"`
  (the **API & MCP** tab shows the command with the right address).
- Other clients that speak streamable HTTP and can send a header: address `<base>/mcp`, header
  `Authorization: Bearer <token>`.
- Clients that only support OAuth (no static headers) need an OAuth gateway in front of MLP; that is out of scope here.
- Browser-based clients (e.g. the MCP Inspector) must be listed in `MCP_ALLOWED_ORIGINS`; requests with any other
  `Origin` header are refused.

**Privacy.** An agent connected over MCP sends what it reads - addresses, subjects and, unless
`MCP_INCLUDE_LOG_LINES` is off, raw log lines - to its AI provider. Give agents tokens limited to the servers they
need, with a short expiry, and revoke them when the work is done.

## Upgrading

`./upgrade.sh` pulls the code (`git pull --ff-only`), rebuilds the image and restarts the containers. Data and
`.env` are kept; new settings are optional (see [CHANGES.md](CHANGES.md); since 2.9 they are described in
**Administration > Settings** and can be set there).

From 2.7 to 2.9: nothing to change. Local accounts become administrators; LDAP users stay administrators until LDAP
groups are configured. Your `.env` keeps working as the starting values of the settings panel; you may later move
the optional values to the panel and keep only the bootstrap ones (see [example.env](example.env)).

## Upgrading from 1.x

1. Rebuild the image from this repository and restart: `./upgrade.sh` (git pull, build, up). Do not use the
   upstream image `drlight17/mta-log-parser` or upstream's upgrade script.
2. **Message IDs changed** from `<queue_id>` to `<server>:<queue_id>`. Messages already stored keep their old ID, so
   messages that are still in the current log appear twice until `HOUSEKEEPING_DAYS` removes the old copies. To drop
   the 1.x documents right away, run in the RethinkDB admin UI (Data Explorer):
   `r.db('maildata').table('sent_mail').filter(r.row.hasFields('host').not()).delete()`
3. Accounts keep working: plaintext passwords stored by 1.x are converted to hashes at the next login. Passwords must
   now have at least 8 characters for new accounts.
4. The old web UI (`/emails`, `/auth`, form logins) is gone; bookmarks to `/emails?...` open the new UI.
5. New settings - all optional - are described in **Administration > Settings** (and still accepted in `.env`): `MAIL_HOST_NAME`,
   `LEGACY_MULTIPLE_STATUS`, `HIDDEN_RECIPIENTS`, `DECODE_SRS`, `IMPORT_SASL_FAILURES`, `MERGE_MILTER_HANDOFF`, `IMPORT_OAUTH2_PROXY`, `OAUTH2_PROXY_NAMES`, `RESOLVE_CLIENT_NAMES` and `DNS_*`, `PARSE_INTERVAL`, `PARSE_REMEMBER_POSITION`, `EXCLUDE_GUI_COLUMNS`, `IMPORT_BATCH_SIZE`, `LOCK_FILE`, `SESSION_COOKIE_SECURE`, `SESSION_LIFETIME_HOURS`,
   `LOGIN_MAX_FAILURES*`, `RETHINK_USER`/`RETHINK_PASSWORD`, `QUERY_TIMEOUT`, `LDAP_TIMEOUT`, `MAIL_LOG_GID`; LDAP_CONNECT / LDAP_USERNAME_ATTR accept lists since 2.2.

## Security

2.0 fixes a number of problems found in a review of 1.8.5; upgrading is strongly recommended.

- Account management required no login (anyone could create or delete accounts) - now only signed-in users, plus a
  one-time setup when there are no accounts.
- Passwords were stored and logged in plaintext and returned by an API - now hashed (werkzeug), never logged or
  returned.
- LDAP: the user name is escaped in the search filter, empty passwords (anonymous bind) are rejected, LDAP calls run
  off the event loop with timeouts.
- The default `SECRET_KEY` allowed forging sessions - it is never used now.
- Sessions expire (`SESSION_LIFETIME_HOURS`) and end when the password changes or the account is deleted; cookies are
  `HttpOnly`, `SameSite=Lax`, optionally `Secure`; state-changing requests need a JSON body and a custom header (CSRF).
- Login throttling; strict Content-Security-Policy and other security headers; the UI never renders log data as HTML.
- Filter text is matched literally (no user regular expressions), sort fields and filters are validated, queries
  have a timeout.
- Docker: non-root container, read-only log mount, RethinkDB admin UI on localhost only, allow-list `.dockerignore`.

## LDAP authentication

The web UI uses LDAP instead of local accounts when `LDAP_CONNECT` is set (in `.env` or in **Administration >
Settings**) and `AUTH_MODE` is `auto` (the default) or `ldap`; see [example.env](example.env). Prefer `ldaps://`.
Roles from LDAP groups: see [Roles](#roles).

- **Several servers:** `LDAP_CONNECT='ldaps://dc1.example.com:636 ldaps://dc2.example.com:636'` - the next server is
  tried only when one cannot be reached (each costs up to `LDAP_TIMEOUT` seconds), never after a wrong password.
- **Short name or user@domain:** `LDAP_USERNAME_ATTR='sAMAccountName,userPrincipalName'` lets people log in with
  either; the session shows the first attribute (the short name).
- **Checking the configuration:** `docker exec -it mta-log-parser /app/run.sh ldaptest <login>` (without Docker:
  `./run.sh ldaptest <login>`) binds the service account, searches for the login and, if you type the password, binds
  as the user - on every configured server - and prints each step with the server's own message and a hint. The
  login page only says which kind of LDAP failure happened; the details are in the application log.
- **"Referral"** means the server in `LDAP_CONNECT` does not hold `LDAP_SEARCHBASE` (e.g. a domain controller of
  another domain). Use a domain controller of the domain that holds the search base, or - in an Active Directory
  forest - the Global Catalog (`ldaps://<dc>:3269`). Referrals are not followed, so the service password is never
  sent to a server named in a reply.
- **Roles through a Global Catalog:** a Global Catalog (port 3268 / 3269) keeps the members of **universal** groups
  only, for every domain but its own. A global or domain local group of another domain is found there, but nobody is
  in it, so its users get no role. Make the role groups universal, or use a domain controller of their domain (port
  636 / 389). `ldaptest` shows the type of each group and warns about this.
- For `ldaps://` with an internal CA, add the CA certificate to the image (see the commented lines in
  `build/Dockerfile`).

## Microsoft Entra ID sign-in

2.11 adds a third login method next to local accounts and LDAP: **Sign in with Microsoft** (OpenID Connect,
authorization code flow with PKCE) for the users of one Microsoft Entra ID tenant. Roles come from two Entra ID groups
(for example AD groups synchronised to Entra ID), read through Microsoft Graph. One login method is active at a time:
`AUTH_MODE` = `auto` (LDAP when `LDAP_CONNECT` is set, else local accounts - the behaviour before 2.11), `local`,
`ldap` or `entra`.

> Built from Microsoft's documentation and tested against a simulated Microsoft; **not yet tried against a real
> tenant**. Run `run.sh entratest <upn>` after setting it up and report what it prints if something fails.

**App registration** (Microsoft Entra admin center, by an administrator of the tenant):

1. **Identity > Applications > App registrations > New registration.** Name: e.g. *MTA Log Parser*. Supported account
   types: *Accounts in this organizational directory only* (single tenant). Redirect URI: platform **Web**, value
   `https://<your MLP address><PATH_PREFIX>/api/auth/entra/callback`, e.g.
   `https://mlp.example.com/api/auth/entra/callback` (it must match exactly, also the scheme; `http://` only works for
   `localhost`).
2. On the app's **Overview** note the **Application (client) ID** -> `ENTRA_CLIENT_ID` and the **Directory (tenant)
   ID** -> `ENTRA_TENANT_ID` (both GUIDs; a domain name is not accepted).
3. **Certificates & secrets > Client secrets > New client secret.** Copy its **Value** (not the Secret ID) at once ->
   `ENTRA_CLIENT_SECRET`. It expires: note the date and put a new one into MLP before then.
4. **API permissions > Add a permission > Microsoft Graph > Application permissions:** `User.Read.All` and
   `GroupMember.Read.All`, then **Grant admin consent for <tenant>**. (The delegated `User.Read` that a new
   registration has can stay; the sign-in itself only needs `openid profile email`.) If a role group has hidden
   membership, also `Member.Read.Hidden`.
5. Note the **Object ID** or the exact **display name** of the admin group and, optionally, the operator group (Groups >
   All groups). A name must match exactly one group; the object ID is safer.

**In MLP** (**Administration > Settings > Microsoft Entra ID**, or `.env` / `run.sh settings set`):

| setting | value |
|---|---|
| `ENTRA_TENANT_ID` | Directory (tenant) ID |
| `ENTRA_CLIENT_ID` | Application (client) ID |
| `ENTRA_CLIENT_SECRET` | the secret's Value (stored encrypted, write-only) |
| `ENTRA_REDIRECT_URI` | the redirect URI of step 1; empty = built from the request, which behind a reverse proxy needs `TRUSTED_PROXIES` (scheme from `X-Forwarded-Proto`) - setting it is simpler |
| `ENTRA_ADMIN_GROUP` | object ID or display name of the admin group (required) |
| `ENTRA_OPERATOR_GROUP` | object ID or display name of the operator group (optional) |
| `ENTRA_DEFAULT_ROLE` | `none` (default: users in neither group cannot sign in) or `operator` |

Save, run **Check Microsoft Entra ID** below the group (with your own user principal name) and, when it passes, set
**`AUTH_MODE` = `entra`** under *Sessions and login*. The panel refuses `entra` while the tenant, client, secret or
admin group is missing: unlike LDAP, no group configured never means "everyone is an administrator". Every session
of the previous method ends; local accounts and LDAP logins stop working while `entra` is active.

- **Roles:** at sign-in MLP reads the user from Graph (`accountEnabled`, user principal name) and asks which of the
  two groups they belong to, nested groups included (`checkMemberGroups`). Admin group first; neither ->
  `ENTRA_DEFAULT_ROLE`. The token's `groups` claim is not used. The role is checked again every
  `ROLE_RECHECK_MINUTES` (default **15**) while the session lasts - and for API / MCP tokens of Entra users - and at
  once after the group settings change: a user removed from the groups, disabled or deleted loses access at the next
  check. If Graph cannot be reached, a known role stays and the next check is a minute later; without a known role the
  request is refused (`503 ENTRA_UNREACHABLE` for tokens).
- **Identity:** users are keyed by their Entra ID object ID (`oid`), which never changes; the login shown is the user
  principal name (lower case), refreshed at each check. Server lists (**Users & access**, where an Entra ID user can
  also be added by user principal name before the first sign-in) and API tokens stay with the person after a rename.
- **Check from a shell:** `docker compose exec mlp /app/run.sh entratest` (or `entratest jdoe@example.com`): the
  settings (the secret only as *set*), Microsoft's discovery document compared with the endpoints MLP uses, the
  signing keys, the Graph sign-in, both groups and, for a user, found / enabled / groups / role - with a hint about
  the permissions when Graph says 403. It never prints a secret or token.
- **Locked out** (wrong group, expired secret, ...): `run.sh settings set AUTH_MODE=auto` (or `local`) on the server
  brings back the previous method; `run.sh settings reset AUTH_MODE` does the same.
- **Sign-out** ends the MLP session only, not the Microsoft one.
- **Security:** authorization code with PKCE (S256) and the client secret; `state` (single use, 10 minutes, bound to
  the browser), `nonce` and the PKCE verifier stay on the server (table `entra_flows`). The ID token is checked by MLP
  itself: RS256 signature against the tenant's published keys, issuer, audience, tenant, expiry and nonce. After
  sign-in only local paths are accepted as the page to return to, and a failure shows a fixed message (the details go
  to the application log, never tokens or codes).
- Only the global Microsoft cloud (login.microsoftonline.com, graph.microsoft.com); one tenant; no SAML.

## Install without Docker (not supported by the upstream author)

Requirements: RethinkDB, Python 3.11+ (3.12 recommended), pipenv. The built web UI is committed in
`mlp/static/app`, so Node.js is only needed to change the UI (see [web/README.md](web/README.md)).

```bash
apt install -y python3 python3-dev python3-pip libsasl2-dev libldap2-dev libssl-dev
python3 -m pip install -U pipenv
adduser --gecos "" --disabled-password mailparser
gpasswd -a mailparser adm        # read access to the mail log
su - mailparser
git clone https://github.com/HanJammer/mta-log-parser && cd mta-log-parser
pipenv install
cp example.env .env && nano .env
```

`./run.sh prod` also imports the log every `PARSE_INTERVAL` minutes, so no cron job is needed; to import from cron
instead, set `PARSE_INTERVAL=0` and use `* * * * * flock /tmp/lck_mlp /home/mailparser/mta-log-parser/run.sh cron`.

`./run.sh dev` starts the development server, `./run.sh parse` imports the logs once, `./run.sh prod` runs Hypercorn
(see `mta-log-parser.service` for systemd).

## Nginx reverse proxy

To serve the UI under a path such as `https://example.org/logs`, set `PATH_PREFIX=/logs` in `.env`:

```nginx
location /logs/ {
    proxy_pass http://127.0.0.1:8487;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}
```

With `TRUSTED_PROXIES=127.0.0.1` (the proxy's address; also in **Administration > Settings**) MLP takes the
client's address from `X-Forwarded-For`, so the login throttling counts each client on its own instead of treating
everyone as the proxy. Only connections from a listed proxy may set it; other clients cannot choose their address.
Set `SESSION_COOKIE_SECURE=true` when the UI is served over HTTPS.

## Traefik reverse proxy

[docker-compose.traefik.example.yaml](docker-compose.traefik.example.yaml) is an override for a Traefik that runs in
Docker (docker provider, an external network `traefik`, an HTTPS entrypoint `websecure`):

```sh
cp docker-compose.traefik.example.yaml docker-compose.traefik.yaml   # adjust host name, entrypoint, resolver
docker compose -f docker-compose.yaml -f docker-compose.traefik.yaml up -d --build
```

It removes the published port (only Traefik reaches MLP), routes `Host(`mlp.example.com`)` (or a path of a shared
host with `PATH_PREFIX`, which Traefik must not strip) to port 8487, and adds an allow-list of internal networks and
HSTS. In `.env`: `HOST=0.0.0.0`, `SESSION_COOKIE_SECURE=true` and `TRUSTED_PROXIES` = the subnet of the `traefik`
network (`docker network inspect traefik`). One router serves everything: the UI, its JSON API, and (when switched
on) the REST API and the MCP endpoint.

## Development

- Tests: `pipenv install --dev`, a RethinkDB on `localhost:28015`, then `python -m pytest` (parser tests use
  anonymised fixtures in `tests/fixtures/`, API tests use their own database).
- Demo data: `python tools/gen_demo_log.py --messages 2000 > demo.log` writes a synthetic multi-server postfix log
  (example domains and documentation IP ranges only) - the screenshots above were made from it.
- Web UI: see [web/README.md](web/README.md) (`npm run dev:mock` runs it without a backend).

The upstream [project wiki](https://github.com/drlight17/mta-log-parser/wiki) describes 1.x; parts of it (e.g. exim logging) still apply.

# License

This project is licensed under the **GNU AGPL v3**. For full details, see `LICENSE.txt` and `AGPL-3.0.txt`.

# Credits and support

This fork is maintained by [HanJammer](https://github.com/HanJammer). If it is useful to you, you can support it on
[Ko-fi](https://ko-fi.com/hanjammer).

MTA Log Parser was written by [drlight17](https://github.com/drlight17/mta-log-parser), based on the
[Privex postfix log parser](https://github.com/Privex/postfix-parser); the original author can be supported through
the upstream project page.
