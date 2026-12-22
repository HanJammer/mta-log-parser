# MTA Log Parser 2.0 — design and contract

Working document for the 2.0 rework (fork of drlight17/mta-log-parser, driven by
[issue #30](https://github.com/drlight17/mta-log-parser/issues/30)). Backend and frontend are
built in parallel against this contract; change it here first if something has to move.

## Goals

1. Show **mail server (host)**, **relay** and **client** as first-class columns: visible in the
   main table, filterable, included in the Excel export.
2. Extract more data from postfix logs (SASL login, DSN, delays, orig_to, per-recipient delivery
   results, DKIM, submission service, nrcpt).
3. One GUI for **several mail servers** (one central syslog file with many hosts, or several files).
4. New web UI: cleaner look, column chooser (show/hide/reorder), per-column filters, saved per user
   in the browser.
5. Fix bugs and security problems found in review (see "Security baseline").

Non-goals: changing the storage engine (RethinkDB stays), changing exim/sendmail/exchange
parsing beyond what the shared code needs (they must keep working, new fields may stay empty).

## Data model — table `sent_mail`

Existing fields stay (old UI-independent consumers and stats code rely on them). New fields marked **new**.

| field | type | notes |
|---|---|---|
| `id` | str | **changed**: `"<host>:<queue_id>"` when the host is known, else `queue_id` (old behaviour). Prevents collisions of queue IDs from different servers. |
| `queue_id` | str | MTA queue id: short (hex) or, with Postfix `enable_long_queue_ids=yes`, long (10 base-52 characters of time, `z`, the inode in base 51, e.g. `4jdSQG1vy5zBZyBF`; case-sensitive) (2.4). A message dropped by a milter (`milter-discard:`) gets its sender and recipient from that line and the status message `milter-discard: <reason>`. |
| `host` | str | **new**. Mail server that wrote the line: the syslog hostname field (`mx08`). Fallback: env `MAIL_HOST_NAME`, else `""`. Indexed. |
| `timestamp`, `first_attempt`, `last_attempt` | time | RethinkDB time, UTC. The offset in the log line (e.g. `+02:00`) must be honoured; `LOG_TIMEZONE` applies only when the line has no offset. |
| `mail_from` | str | **changed** (`DECODE_SRS=true`, default): an SRS-rewritten envelope sender (`SRS0=HHH=TT=example.com=john@srs.forwarder.net`, also SRS1) is stored decoded (`john@example.com`). |
| `srs_from` | str | **new**. The SRS address `mail_from` was decoded from; absent otherwise. The `mail_from` filter matches both. |
| `handoff_queue_id` | str | **new** (2.5.2, `MERGE_MILTER_HANDOFF=true`). Queue id of the reception a milter discarded and injected again under this message's queue id (see *Milter hand-off*); absent otherwise. The `queue_id` filter matches it too. |
| `mail_to` | str | legacy: single address, or JSON-encoded list (strings or `{mail_to, mail_to_alias}`) when status is `multiple`. Keep as is. |
| `mail_to_alias` | dict | legacy |
| `recipients` | list | **new**. One entry per recipient, latest delivery attempt wins: `{to, orig_to, status: {code, message}, relay: {host, ip, port}, dsn, delay, delays, timestamp, hidden}`. `hidden: true` marks recipients matching `HIDDEN_RECIPIENTS` (addresses or shell patterns, e.g. an `always_bcc` archive copy): they are left out of `mail_to`, `multiple`, `status` and `relay` unless the message has no other recipient; a failed hidden delivery is appended to `status.message` as `[hidden recipient <addr>: <code>]`. |
| `subject`, `size` (KiB), `message_id` | | `subject` from a `header_checks` WARN line, RFC 2047 decoded. Postfix logs a folded header's line break as `?` (`"\n "` → `? `, `"\n\t"` → `??`) and cuts the header after ~200 characters: the `?` right after an encoded word is dropped, a cut-off encoded word is decoded as far as it is complete and `…` is appended (2.3). |
| `status` | `{code, message}` | code ∈ `sent, reject, quarantined, deferred, bounced, multiple, unknown` (`quarantined` since 2.7.1, Exchange Online only). **Changed**: when `recipients` exist the code is the *worst* recipient delivery (bounced > reject = quarantined > deferred > unknown > sent) and the message starts with `N recipients: …` (also for `unknown` since 2.7.1); `multiple` only appears on legacy documents or with `LEGACY_MULTIPLE_STATUS=true`. |
| `multiple` | bool | **new**. More than one distinct recipient. |
| `relay` | `{host, ip, port}` | relay of the representative delivery: the worst one if a delivery failed, else the last *network* delivery (LMTP/local hand-offs such as an archive copy are skipped when a network relay exists). For postfix also `relay=none` → `{host: "none"}`. |
| `client` | `{host, ip, name}` | connecting client (`client=unknown[192.0.2.150]`). `host` stays as logged. `name` (2.4, `RESOLVE_CLIENT_NAMES=true`): PTR name looked up by the importer for a client logged as `unknown` whose address is in `RESOLVE_NETWORKS`; not forward-confirmed, shown marked as looked up; the `client` filter matches it. Cache table `dns_cache` `{id: ip, name, checked, answered}`: names kept `DNS_CACHE_HOURS`, failures an hour; per import at most `DNS_MAX_LOOKUPS` lookups within `DNS_LOOKUP_BUDGET` seconds (`DNS_TIMEOUT` each, resolver `DNS_SERVERS`). |
| `sasl_method`, `sasl_username` | str | **new**. From `client=…, sasl_method=login, sasl_username=dms@example.com` |
| `service` | str | **new**. Postfix service that received the message: `smtpd`, `submission`, `smtps`, `pickup`, … (from `postfix/submission/smtpd[…]`). |
| `dsn`, `delay` | str / float | **new**. From the last delivery line (`dsn=2.6.0`, `delay=1.9`). |
| `nrcpt` | int | **new**. From qmgr `nrcpt=2`. |
| `dkim` | `{domain, selector}` | **new**. From `opendkim[…]: <qid>: DKIM-Signature field added (s=default, d=example.com)`. |
| `tls` | bool | **new** (best effort). True when a `TLS connection established` line of the same smtpd/smtp process precedes the message lines. May be left `null` if not cheap to compute. |
| `lines` | list of `{timestamp, queue_id, message}` | raw log lines; **not** returned by the list API any more (see below). |
| `auth` | dict | **new** (2.8, Exchange Online tenants with `headers = true`; absent otherwise). Authentication and spam verdicts from the message headers (`mlp/headers.py`), only the keys found: `source` (`authentication-results` = the topmost such header, added by the receiving organisation; `arc-authentication-results` = fallback, highest `i=`), `spf`, `spf_domain` (smtp.mailfrom), `dkim` (`pass` when any signature passes, else the first result), `dkim_domains` [str], `dkim_signatures` [`{result, domain, selector}`], `dmarc`, `dmarc_action`, `dmarc_from` (header.from), `compauth`, `compauth_reason`, `received_spf` (first word of `Received-SPF`), `scl` (-1..9, `X-MS-Exchange-Organization-SCL`, else the `SCL` of `X-Forefront-Antispam-Report`), `bcl` (0..9, `X-Microsoft-Antispam`), `sfv`, `cip`, `country`, `ptr`, `helo`, `direction` (`SFV`, `CIP`, `CTRY`, `PTR`, `H`, `DIR` of `X-Forefront-Antispam-Report`), `auth_as` (`X-MS-Exchange-Organization-AuthAs`). Results in lower case as written (`pass`, `fail`, `softfail`, `neutral`, `none`, `temperror`, `permerror`, `bestguesspass`, ...). |
| `hops` | list | **new** (2.8, as `auth`). The delivery path from the `Received` headers in delivery order (the last header is hop 1): `{hop, from, from_ip?, by, with, tls?, time, delay}` - `from` submitting host, `by` receiving host (lower case), `with` protocol/type (`ESMTPS`, `Microsoft SMTP Server`, `HTTPS`), `tls` the TLS version named in the header's comment (`TLS1_2`), `time` ISO 8601 in UTC or `null`, `delay` seconds since the previous hop with a time (`null` for the first or without a time; clock skew gives 0, never a negative). At most 50. **Not** returned by the list API. |
| `thread_size` | int | **new** (2.8). Number of documents with the same `message_key` (the same mail seen by several servers, proxies or tenants: its *thread*); 1 for a document without a Message-ID. Maintained by the importer (see *Threads*); missing until computed. |
| `thread_first` | bool | **new** (2.8). The document opens its thread: the earliest `timestamp` of the thread, ties by `id`. Missing = true (not computed yet). |

Indexes: existing ones + `host`; `message_key` (2.7): the `message_id` without `<>`, lower case (ASCII letters only,
like RethinkDB's `downcase`; Postfix logs it without brackets, email-oauth2-proxy and Exchange Online with them), used by
the related messages API and the threads; `thread_timestamp` (2.8, sparse): `timestamp` of the documents with
`thread_first` true or missing (the `unique` list); `thread_pending` (2.8, sparse): `id` of the documents without
`thread_size` (still to be computed).

### Threads (2.8, `mlp/threads.py`)

- Save (`save_documents`: mail logs, incremental import, Exchange Online): before the insert the stored threads of the
  message keys the documents have, and had (a changed Message-ID; read by id), are read through the `message_key` index
  (only `id`, key, `timestamp` and the two fields); the documents are saved with their values (each document is written
  once, an unchanged one stays unchanged), the other stored entries of those threads whose values change are updated
  after the insert (if that fails, the threads of the saved keys are recomputed from the database). A document without a Message-ID is its own thread (`thread_size` 1, `thread_first` true). If the
  threads cannot be read, the documents are saved without the fields (stored values dropped) and computed after the
  save.
- Deletes (housekeeping, milter hand-off stubs moved to `handoff_stubs`, the Exchange Online 2.7.0 -> 2.7.1 migration)
  read the keys of the deleted documents that share a thread and recompute those threads afterwards.
- Backfill: at the end of each import run the documents in `thread_pending` (all of them after the upgrade to 2.8; else
  what a failed save left) are computed in batches of 2000, at most 300 s per run (the next run goes on), progress
  logged. Idempotent; safe to interrupt. Until it is done, uncomputed documents count as the first of their thread (the
  `unique` list may show duplicates for a while).
- Concurrency: only the importer writes (one run at a time, `flock` in `run.sh`); the web app only reads and may see a
  thread mid-update for a moment (two firsts or none). A run killed between the insert and the updates of the other
  entries (or a database failure during both the updates and the recomputation, which is logged) leaves stale values
  in those entries until a document of that mail is saved again; the documents themselves are always consistent.
- Access rules (2.8 per-server access): the stored `thread_size` / `thread_first` count every source. For a user
  limited to some servers the API recomputes both on every document it returns (list, details, related) from the
  entries that user may see (one `message_key` lookup per page), and `unique=1` keeps the first *visible* entry of
  each thread (row predicate with a `message_key` lookup for entries whose stored `thread_first` is false, instead of
  the `thread_timestamp` index). Unrestricted users (admins, "every server" without admin-only servers) keep the
  stored values and the index.

## Parser / importer

- `MAIL_LOG_FILENAME` accepts a comma-separated list and glob patterns (relative to `MAIL_LOG_PATH`).
  Each matching file is parsed; host comes from each line, so a central syslog with many servers works.
- Lines of other programs that carry a postfix queue id and are useful (`opendkim`) are accepted for
  postfix; everything else keeps being skipped.
- Nested syslog (2.7.1): a mail server in a container logging to stdout through Docker's `syslog` driver writes
  `<time> <docker host> <tag>[pid]: Mon DD HH:MM:SS <hostname> <program>[pid]: <message>`. When the message of a line
  is itself a BSD syslog line, host = the outer program (the container's log tag, a trailing `-<12 hex>` container id
  stripped), program, pid and message = the inner ones, time = the outer one.
- Fast timestamp path: RFC 3339 (`2026-10-26T06:28:47.155158+00:00`) and BSD syslog
  (`Oct 26 06:28:47`) are parsed with a regex/`fromisoformat`; `datefinder` is only the fallback.
- Saving: batched `insert(..., conflict="update")` in chunks instead of get + update per message. Since 2.5.1 a
  chunk is sent as one JSON text (`r.json`, datetimes as `TIME` pseudo-types) because the driver's per-value
  term encoding took ~80 % of the import CPU time; a chunk that is not plain JSON falls back to the driver.
- Errors: no unbounded recursive retry; the lock file is always removed (`try/finally`).
- Import loop (2.5): `run.sh prod` runs `flock -n /tmp/lck_mlp python3 manage.py parse` every `PARSE_INTERVAL`
  minutes in the background (0 = off); the compose files run the container with `init: true`.
- Incremental import (2.5, `PARSE_REMEMBER_POSITION`, postfix only; off = unchanged full reads, see
  `mlp/incremental.py`): per file a fingerprint (SHA-1 of the first min(size, 4096) decompressed bytes) and the
  offset after the last complete line; a match continues there, a shorter file or no match is read from 0. Unfinished
  messages (no qmgr `removed`; NOQUEUE rejects and SASL failures are always finished) keep their raw lines in
  `PARSE_STATE_FILE`, replayed before their next line, together with values that depend on other messages' lines
  (TLS flag, open TLS sessions, legacy multiple-recipient list), so every saved document is built from all its lines
  (saving replaces `lines`/`recipients`). The state is written atomically and only after a save without errors;
  pending messages expire after `PARSE_PENDING_DAYS` of log time; a new version or a changed document-related setting
  discards the state (one full read).
- Milter hand-off (2.5.2, `MERGE_MILTER_HANDOFF=true`, postfix, `mlp/handoff.py`): a milter such as MailScanner
  takes the message (Postfix logs `milter-discard:` for the reception A) and injects it again from the local host
  (MailScanner: QMQP), where it is queued and delivered under queue id B. B (client on a loopback address) takes over
  A's client, `service`, `sasl_*`, `tls`, earlier `timestamp`/`first_attempt`, missing envelope values and A's lines
  (sorted by time); `handoff_queue_id` = A. Pairing on the same host, A a `milter-discard` without deliveries, each A
  once: (1) a logged Received header of B names A's queue id (`... with SMTP id <A>`); (2) an earlier pairing;
  (3) same Message-ID, B received within an hour after A, the earliest A first. A is moved from `sent_mail` to the
  table `handoff_stubs` (A's document plus `merged_into` = B's id; indexes `merged_into`, `timestamp`; housekeeping
  deletes it with B's age), so a B rebuilt later (incremental import, deferred delivery) is merged the same way. A
  discard never injected again stays in `sent_mail`. `milter-discard:` and `milter-reject: END-OF-MESSAGE` end a
  message for the incremental import (no qmgr `removed` follows).
- `MAIL_LOG_TIMESTAMP_CONVERT` (1.x: log line times stored as text in `DATETIME_FORMAT`, in UTC) is ignored since
  2.5.2 (several hundred times slower import; the UI formats times itself). Documents imported with it keep text
  times in `lines` until their lines are imported again.
- Parser pattern overrides (2.5): `PARSER_{TO,FROM,SUBJECT,SIZE,CLIENT,RELAY,STATUS,MESSAGE_ID}_REGEX` replace the
  pattern of that field for the configured MTA; it must compile and have the built-in number of capture groups
  (postfix: from 1, subject 1, size 1, client 2, relay 3, status 4, message_id 1, to not supported; exim: to 3,
  from 2, client 3, relay 3, status 8), else an error is logged and the built-in pattern stays. A postfix subject
  taken by an override has the postfix-added ` from host[ip]; from=<..> to=<..>` tail removed.
- exim (2.5): delivery lines (`=>`, `->`, `>>`, `**`, `==`, routing defers) give per-recipient `recipients` records
  like postfix; the multi-recipient `mail_to` list (all MTAs) is built from unique recipients, `{mail_to,
  mail_to_alias}` for an aliased one; `mail_to_alias` holds only the shown recipients' aliases.
- Failed SASL logins (2.3, `IMPORT_SASL_FAILURES`, default on): the smtpd line `warning: <host>[<ip>]: SASL <method> authentication failed: <reason>[, sasl_username=<user>]` has no queue id; it becomes a record like a NOQUEUE reject - synthetic `queue_id` (hash of host, time and line, stable across imports), `status` `reject` with the message `SASL <method> authentication failed: <reason>`, `client`, `sasl_method`, `sasl_username` (capped at 256 characters), `service`, `tls`, no sender or recipients. Only accepted from `*smtpd` programs and at the start of the warning.

- email-oauth2-proxy (2.6, `IMPORT_OAUTH2_PROXY`, default on, MTA=postfix, `mlp/oauthproxy.py`): lines of
  [email-oauth2-proxy](https://github.com/simonrob/email-oauth2-proxy) run with `--debug` among the mail logs are
  recognised by their text (`SMTP|IMAP|POP (<client>-{<local>}-<server>[; <account>]) ...`, `Accepting new connection
  from ...`, the proxy's account errors), whatever the syslog program name. A proxy in a container without `/dev/log`
  logs every line twice (stdout with its own `YYYY-MM-DD HH:MM:SS: ` prefix, stderr without); per proxy and line text
  each copy goes to its stream's counter and a line is used while its stream has seen it more often than the other
  (60 s memory, digests only). A proxy is its host + syslog program name (2.6.1: several containers on one host are
  followed apart); its name for `service` (2.6.1) is the first `OAUTH2_PROXY_NAMES` entry `pattern=name` whose
  case-insensitive shell pattern matches the program name, else the program name without a trailing `-<12 hex>`
  container id, `oauth2-proxy` without a program name. `Initialising Email OAuth` / `Stopping Email OAuth` close the
  proxy's open sessions. Sessions are keyed by proxy + client address:port, only the client side of the proxy is
  read (`-->` client data, `<--` data sent to the client); the proxy's own exchange with the server (`    <--`) only
  explains a refused login.
  - SMTP: after the login (`235`) commands and replies are paired in order (pipelining); each `MAIL FROM` starts a
    document: `service` = the proxy's name, synthetic `queue_id` (hash of host, client, session start, transaction
    number), `client` (`unknown` + address), `sasl_username` = the proxy's account, `sasl_method` = what the client
    used with the proxy, `relay` = the proxy's server (`host`, `port`), `mail_from`, `recipients` (a refused `RCPT`
    keeps its reply, the others get the reply to the message), `status` from the reply to the end of data (2xx sent,
    4xx deferred, 5xx bounced; a refused `MAIL` for the whole transaction), `dsn`, `delay` (MAIL FROM -> final
    reply), `size` (the content size logged by a patched proxy, else `SIZE=`), `message_id` (patched proxy's marker,
    else the `Message-ID` header of the first content chunk, else `<...>` in the 2xx reply as Microsoft 365 sends it),
    `subject` (unpatched proxy: `Subject` header of the first chunk). The session's lines since the previous
    transaction (connection, EHLO, login) go with the transaction; message content is never stored (`--> [ message
    content, not stored ]`). A transaction still open at the end of the lines read is saved with status `unknown` and
    completed by a later run.
  - Refused logins: a `5xx` reply to the client after `AUTH` (SMTP), a tagged `NO`/`BAD` after `LOGIN`/
    `AUTHENTICATE` (IMAP), `-ERR` (POP) -> `reject` record (`service` `<name>[/imap|/pop]`), message
    `<proto> login refused by the proxy: <reply> (server: <server's 5xx>) [<account error>]`.
  - Account errors (`Caught exception while requesting OAuth 2.0 credentials for account X`, `Please visit the
    following URL to authenticate account X`, ...): tied to the next refused login of the same proxy within 120 s (same
    account first); one followed by a successful login of that account is dropped (the proxy recovered); the rest
    become `reject` records `OAuth 2.0 account error: <text>` (URLs replaced by `<URL>`). This is all that is left
    when the proxy runs without `--debug`.
  - IMAP/POP sessions are followed only until their login. Healthchecks (connect + disconnect) leave nothing.
  - `--redact-content` (a patch for the proxy, branch `redact-content` of the fork github.com/HanJammer/email-oauth2-proxy)
    keeps commands and replies in `--debug` but logs `--> [ Message content removed from proxy log: <N> bytes[;
    Message-ID: <id>][; Subject: <as sent>] ]` (Subject with `--redact-content-keep-subject`, 2.6.2; `(incomplete)`
    when the client went away) instead of SMTP content and `[ Client|Server data
    removed from proxy log: <N> bytes ]` instead of IMAP/POP traffic after the login.
  - Incremental import: open sessions keep their accepted raw lines (an unpatched proxy's content lines replaced by a
    marker with size, Message-ID and Subject), account errors younger than 120 s and the duplicate counters as
    pending entries `oauth2-proxy|...`; they are restored at the start of the next run.

## Exchange Online message trace (2.7, `mlp/exchange_online.py`)

Messages of Microsoft 365 tenants, read from the Microsoft Graph message trace API (the Reporting Web Service it replaced
was retired in April 2026), stored as `sent_mail` documents next to the mail logs.

- Configuration (2.9): tenants are managed in the administration panel (*Exchange Online tenants* below: stored in
  RethinkDB, secrets encrypted). The TOML file is the legacy / optional way and still works; a tenant defined in both
  places is taken from the panel.
- Legacy configuration: tenants in a TOML file (`EXCHANGE_ONLINE_CONFIG`, default `/app/exchange-online/tenants.toml`, a
  directory mounted read-only by docker compose), one `[[tenant]]` table each: `name` (shown as the server, `host`;
  letters, digits, `.`, `_`, `-`), `tenant_id` (GUID or domain), `client_id` (app registration), and either
  `client_secret` / `client_secret_file`, or `certificate_file` (PEM with the certificate, and the private key unless
  `private_key_file` is given; or PKCS#12 `.pfx`/`.p12`) with an optional `certificate_password`; optional `enabled`
  (default true) and `details` (`failed` default, `all`, `none`). Relative file names are relative to the config file.
  `IMPORT_EXCHANGE_ONLINE=false` turns the whole import off (kill switch); no config file = off.
- The app: Entra app registration with the application permission `ExchangeMessageTrace.Read.All` (admin consent), in a
  tenant where the service principal of the message trace API (app id `8bd644d1-64a1-4d4b-ae52-2e0cbf64e373`) exists.
  Token: client credentials (`POST https://login.microsoftonline.com/<tenant>/oauth2/v2.0/token`, scope
  `https://graph.microsoft.com/.default`), the certificate as a client assertion (JWT `PS256` with `x5t#S256`,
  `aud` = token URL, `iss` = `sub` = client id, 10 minutes).
- Reading: `GET /v1.0/admin/exchange/tracing/messageTraces?$filter=receivedDateTime ge <start> and receivedDateTime le
  <end>&$top=5000`, following `@odata.nextLink` as given; windows of at most 10 days, never older than 90 days. Each
  run (at most every `EXCHANGE_ONLINE_INTERVAL` minutes, default 5) reads from the end of the last window minus
  `EXCHANGE_ONLINE_OVERLAP_MINUTES` (default 60, statuses change and records arrive late); the first run reads
  `EXCHANGE_ONLINE_INITIAL_DAYS` (default 1, max 90). Messages not final yet (`pending`, `gettingStatus`, a status MLP
  does not know, details still missing) that the regular read has left behind are read again in narrow windows (1 min
  before to 10 min after their time, merged) at most every `EXCHANGE_ONLINE_REVISIT_MINUTES` (default 30), at most
  `EXCHANGE_ONLINE_MAX_REVISITS` (default 20) windows per run, for 2 days (2.7.1; 2.7.0 moved the start of every read
  back to the oldest such message and so read the whole day again and again). A window is saved only when read to its
  end; the position advances only after a clean save. Per run at most `EXCHANGE_ONLINE_RUN_SECONDS` (default 120) for
  all tenants. Answers 401 (Microsoft sends an occasional one with an empty body; a new token is taken), 500, 502, 503
  and 504 are tried once more after 2 s. Throttling (429), errors and a missing permission stop that tenant for this
  run only and never the mail log import. State: `instance/exchange_online_state.json` (`version`, positions, per
  message of the last 3 days its trace records (trace id, recipient, status, time, toIP), the events read and a hash
  to skip unchanged ones; no tokens, secrets or subjects; with headers also their state and, for a while, the header
  lines without `Subject` and `Thread-Topic`).
- Documents (2.7.1): one per message and tenant - the trace records with the same Message-ID (compared like the
  `message_key` index) and sender, whatever their trace `id` (Exchange gives the copies of an incoming message for
  different recipients different ids, and one id may cover several recipients); records without a Message-ID are
  grouped by trace `id`. Each document is built from all records known for the message, also when they come in
  different runs. `id` `"<tenant name>:<queue id>"`, `queue_id` = the first 20 hex digits of the SHA-256 of the group
  key (stable), `host` = tenant name, `service` `exchange-online`, `timestamp` = earliest `receivedDateTime`,
  `mail_from` = `senderAddress`, `subject`, `message_id`, `size` (KiB), `client` = `{host: "unknown", ip: fromIP}`,
  `recipients` (`relay.ip` = `toIP`, `trace_id`), aggregated like Postfix (worst recipient, hidden recipients,
  `IGNORE_DOMAINS`). Status: `delivered`, `expanded` -> `sent`; `failed` -> `bounced`; `pending` -> `deferred`;
  `quarantined` -> `quarantined` (2.7.1; `reject` before); `filteredAsSpam` -> `reject`; `gettingStatus`,
  `recalled`, other -> `unknown`; the message names the Exchange status. The first run of 2.7.1 deletes the documents
  of 2.7.0 (one per trace id) of every tenant of the config (disabled ones too) and reads the time range of the enabled
  ones again, from their oldest document; the state is saved before and after each delete, so an interrupted run goes
  on where it stopped. Details (failure reasons) of messages older than 2 days are only read within the per-run
  budget of that read, never later. `lines`: one line per record, plus the events of
  `getDetailsByRecipient(recipientAddress='...')` (`event (action): description`) for the recipients chosen by
  `details` (`failed`: failed, quarantined, filtered as spam), at most `EXCHANGE_ONLINE_MAX_DETAILS` (default 20)
  calls per tenant and run; the description of the last failing event becomes the recipient's status message (and
  `dsn`). Message content is not available from the API.
- Headers (2.8, opt-in per tenant: `headers = true`, default false): the app needs the application permission
  `Mail.ReadBasic.All` (admin consent; all message properties except body, preview, attachments and extended
  properties). For a message with a Message-ID and a final status, `GET /v1.0/users/<mailbox>/messages?$filter=
  internetMessageId eq '<id>'&$select=internetMessageId,internetMessageHeaders,from,sender,toRecipients,ccRecipients,
  replyTo,receivedDateTime,sentDateTime,conversationId&$top=5` (the id with its angle brackets, `'` doubled, the whole
  query percent-encoded; no `$orderby`; `internetMessageHeaders` only comes with `$select`; the body is never asked
  for). Mailboxes, at most 3: the recipients it was delivered to inside the tenant (status `Delivered` without `toIP`),
  then the sender when the message went out (a record has `toIP`), was delivered to no one inside or comes from the
  domain of such a recipient. Of several copies the one with the most `Received` headers wins. Answers: an empty list
  = not in the mailbox (yet): tried again in a later run at least 10 minutes later, 3 tries in all; 400, 403 or 404 =
  this mailbox cannot be used (external, no mailbox, outside the app's RBAC scope): the next mailbox at once, none left
  = given up; other errors count as a try; 429 stops the tenant for this run (Microsoft: 10,000 requests per 10
  minutes per app and mailbox). Errors of one request never stop the tenant; the first of a run is logged as a
  warning with a hint (403: `Mail.ReadBasic.All`, RBAC scope), the rest at debug level; after 3 refusals (403) without
  a success a run asks no more. At most `EXCHANGE_ONLINE_MAX_HEADERS` (default 20) header requests per tenant and run,
  separate from the detail budget; a message left over is asked for in a later run while the regular read still
  covers it (its overlap) - headers never make a message pending (no revisit windows for them), so messages older
  than the overlap whose turn did not come stay without headers. Document: `auth` and `hops` (see the data model) and
  every header except `Subject` and `Thread-Topic` (the subject is a field already) as a log line
  `Header <Name>: <value>` (value on one line, at most 1000 characters, at most 200 headers), time = the message's
  time, in the order of the message (top first), after the trace lines of that time. State per message (`hd`): `s`
  (`ok` / `gone`), `n` tries, `a` last try, `bad` mailboxes, `x` the header lines (without the subject) while a read
  can still rebuild the entry - dropped once its latest record is more than an hour before the start of the regular
  read and it is not pending; `rf` = a rebuild saved the entry without them, they are read again (within the budget;
  `auth` and `hops` stay in the saved entry meanwhile, because the save merges top-level fields). The digest of a
  message includes `ok` once its headers are read (tenants without headers keep the digests of 2.7.1); a message whose
  records did not change is saved again only when its headers were read now (a try without them changes the state
  only).
- `manage.py exotest [name]` (`run.sh exotest`): checks the tenants of the panel and of the file (the panel wins for a
  name in both), gets a token and reads the last hour of each tenant
  (a few records printed raw); for tenants with headers also one header request for a delivered message of that hour
  (a summary: number of headers and hops, SPF/DKIM/DMARC/compauth/SCL/BCL; no header values) or the error with a
  hint.

## HTTP API (JSON)

All paths are under `PATH_PREFIX`. Every `/api/*` endpoint answers JSON; unauthenticated calls get
`401 {"error": true, "error_code": "UNAUTHORIZED", "message": …}` (never an HTML redirect).
Errors use `{"error": true, "error_code", "message"}` with a proper HTTP status.
State-changing requests (`POST/PUT/DELETE`) must send `Content-Type: application/json` and the header
`X-Requested-With: mlp` (CSRF guard; the session cookie is `HttpOnly`, `SameSite=Lax`).
All timestamps in responses are ISO 8601 strings with offset (`2026-10-26T06:28:47.155158+00:00`).

### Session and accounts

| method & path | body / query | answer |
|---|---|---|
| GET `/api/session` | — | `{authenticated, login, auth_mode: "local"\|"ldap"\|"entra", needs_setup, version, role: "admin"\|"operator"\|null, servers: null\|[host, …], config: {mta, mail_domain, default_limit, max_limit, housekeeping_days, datetime_format, gui_max_log_period, exclude_from_top_senders: [], exclude_from_top_recipients: [], exclude_columns: []}}` (`exclude_columns` = `EXCLUDE_GUI_COLUMNS`, column ids the SPA does not offer, 2.5). `role` and `servers` (2.8, see *Administration*): `servers` = the servers the user may see, `null` = all. Works without login (then `login: null`, `role: null`, `config` limited to `version`, `auth_mode`, `needs_setup`, `mail_domain`). |
| POST `/api/login` | `{login, password}` | `200 {login, role}` / `401`. With LDAP, `login` in the answer and the session is the account's value of the first `LDAP_USERNAME_ATTR` (e.g. the sAMAccountName also when the userPrincipalName was typed). `403 NO_ROLE` (2.8): LDAP groups are configured and the account is in none of them (and `LDAP_DEFAULT_ROLE=none`). LDAP failures: `LDAP_BIND_ERROR` 500 (service account), `LDAP_CONFIG_ERROR` 500 (invalid `LDAP_SEARCHFILTER`), `LDAP_ERROR` 502, `LDAP_UNREACHABLE` 503 (no server of `LDAP_CONNECT` answered), `LDAP_UNAVAILABLE` 500 (python-ldap missing) - generic messages only, the details go to the server log. `400 PASSWORD_LOGIN_DISABLED` (2.11) when `AUTH_MODE=entra` (sign-in through `/api/auth/entra/start`, see *Microsoft Entra ID sign-in*). |
| POST `/api/logout` | — | `204` |
| POST `/api/setup` | `{login, password}` | creates the first account (role `admin`); `409` if any account exists. Logs the new user in. |
| GET `/api/users` | — | `[{login, role}]` (local auth only, admin only; never passwords) |
| POST `/api/users` | `{login, password, role?}` | admin only; `role` default `operator`; `201`; `409` if exists |
| PUT `/api/users/<login>` | `{password?, role?}` | `200`. An admin may change any account; an operator only the own password (`403 FORBIDDEN` otherwise). Demoting the last admin: `409 LAST_ADMIN`. |
| DELETE `/api/users/<login>` | — | admin only; `204`; deleting the last account or the last admin is refused (`409 LAST_ACCOUNT` / `LAST_ADMIN`) |

Passwords are stored hashed (`werkzeug.security`); legacy plaintext rows are upgraded on successful login.
Login: min 3 chars, `[A-Za-z0-9._@-]`; password min 8 chars.

### Emails

GET `/api/emails` — list, paginated. Query parameters:

- `page` (1-based), `limit` (≤ `MAX_LIMIT`), `order` (field, default `last_attempt`), `order_dir` (`asc|desc`).
- `timestamp__gt`, `timestamp__lt` (also `first_attempt__…`, `last_attempt__…`): ISO 8601 preferred;
  values in `DATETIME_FORMAT` are still accepted (legacy).
- Text filters, any number at once, AND-ed: `<field>=<text>` → case-insensitive *contains*;
  `<field>__not=<text>` → does not contain; `<field>__eq=<text>` → exact match.
  The text is literal (escaped before it reaches RethinkDB regex). Allowed fields:
  `id, queue_id, host, mail_from, mail_to, subject, message_id, status.code, status.message,
  relay, relay.host, relay.ip, client, client.host, client.ip, sasl_username, sasl_method, service,
  dsn, dkim.domain, size, log_lines`. Unknown fields → `400`.
  `relay` / `client` match against `host[ip]:port` / `host[ip]`. `mail_to` also matches `mail_to_alias`
  and `recipients[].to`. `log_lines` searches raw lines (slow; same rules).
- `status.code` additionally accepts a comma-separated list (`status.code__eq=sent,deferred`) = OR.
- `host__eq` accepts a comma-separated list = OR.
- Legacy: `equal=false` negates the old-style single filter; keep working.
- `unique=1|true` (2.8; `0|false` = off, the default): one entry per mail - only documents that open their thread
  (`thread_first` true or missing). The other filters apply to that entry (a filter on `host=mx09` shows the mails whose
  *first* entry is on mx09). `count`/`total_pages` count threads. Through the sparse index `thread_timestamp` when the
  time range (if any) is on `timestamp`; with `order=timestamp` the page is read through it as well. Also accepted by
  `/api/stats` (counts mails instead of entries). Other values -> `400 INVALID_FILTER`.

Answer: `{error: false, result: [...], count, remaining, page, total_pages}`; documents **without
`lines`** and without `hops` (2.8; `auth` stays, for the authentication column; with `thread_size`, `thread_first` once computed).

GET `/api/emails/<id>` — one document with `lines`. `404` if missing.

GET `/api/related/<id>` (2.7; 2.8: whole documents) — the other documents of the thread (same Message-ID, index
`message_key`), from any server, mail log or tenant: `{error: false, result: [<document without lines>, …], total}`
ordered by `timestamp`, then `id`, at most 50 (`total` = all of them; the documents carry everything the message list
has: `client`, `relay`, `recipients` with status, `first_attempt`/`last_attempt`, `thread_size`, …, for the thread
rows of the list and the message flow of the drawer); `[]` when the document has no Message-ID; `404` if the document
is missing. Filtered through `apply_filters` (no filters of its own), so central access rules apply.

GET `/api/facets` — values for filter pickers: `{hosts: ["mx08", …], statuses: [...], services: [...]}`
(the values present in the stored data, read by `core.distinct_values`, which jumps through the index from one value
to the next; `table.distinct(index=…)` reads every index entry, 2.11.1). For a user restricted to some servers (2.8)
`hosts` and `services` cover only those servers (compound index `host_service` = `[host, service]`) and `statuses` is
the fixed list of status codes.

### Stats (existing, keep query parameters; must also accept the new filters)

- GET `/api/stats?statuses=<code>` → `{<code>: count}`
- GET `/api/stats?top_senders=1&…filters` → `[{mail_from, count}]` (top 10)
- GET `/api/stats?top_recipients=1&…filters` → `[{mail_to, count}]`
- **new** GET `/api/stats?top_relays=1&…filters` → `[{relay, count}]`
- **new** GET `/api/stats?by_host=1&…filters` → `[{host, count, sent, deferred, bounced, reject}]` (`reject` counts `quarantined` too)
- **new** GET `/api/stats?timeline=1&bucket=hour|day&…filters` → `[{t, sent, deferred, bounced, reject, other}]` (`reject` counts `quarantined` too)

### Flows (2.8, `mlp/flows.py`)

GET `/api/flows?…filters` — graph of the log sources and the mail between them, for the *Flows* view. Accepts the
`/api/emails` filters; they select **documents** (through `apply_filters`, so access rules apply), and threads are
built only from the selected documents: a `host__eq` or `status.code__eq` filter cuts threads where they leave the
selection. Answer:

```
{error: false, capped, docs, threads, range: {from, to},
 nodes: [{id, kind, host, service, count, statuses: {<code>: n}, services: {<service>: n}}],
 edges: [{source, target, count, statuses: {<code>: n}}]}
```

- Sources (`kind`): `tenant` (`service` `exchange-online`, id `tenant:<host>`), `proxy` (email-oauth2-proxy,
  id `proxy:<host>/<name>`; `service` = the proxy name with `/imap`, `/pop` stripped), `server` (everything else, one
  node per `host` whatever the service, id `server:<host>`; `services` counts its documents by service). A
  (host, service) pair is a proxy when the first stored line of one of its documents is a proxy line (`Accepting new
  connection`, `-->`, `<--`, `[ `, `SMTP|IMAP|POP (`, an account error) or its service starts with `oauth2-proxy`
  (a heuristic: documents carry no source marker). Source node `count`/`statuses`: its documents by status code.
- Pseudo-nodes (`kind` `origin` / `destination`): `in:clients` (the first source's document has a SASL user, or
  service `submission`, `submissions`, `smtps`, `pickup`, `sendmail`), `in:other` (any other sender: servers,
  internet, tenants' own users); `out:local` (the last source's representative relay is a local delivery: port 24,
  `private/…`, `public/…` or a socket path, relay `local`/`virtual`, or a transport name without a dot), `out:remote`
  (everything else). Their `count`/`statuses` are the sums of their edges.
- Threads: documents with the same `message_key` ordered by `timestamp` (ties: server, proxy, tenant, then id);
  consecutive documents of the same source are one hop (no self-loops); at most 20 hops per thread. A document
  without a Message-ID is a thread of its own. Each thread adds `in:* -> first`, `hop -> next hop`, and
  `last -> out:*` (not when the last hop refused the message: `reject`/`quarantined`). Edge `count` = threads;
  edge `statuses` = one status per thread: a refusal (`reject`, `quarantined`) of the hop the edge leads to, else
  the delivery status of the hop it leaves (`sent` for edges out of `in:*`).
- Cap: the time window is that of the filters (`timestamp__gt`/`__lt`) but at most `FLOWS_MAX_DAYS` (setting, default
  31) before its end (default: now), read through `apply_filters` on the `timestamp` index. When more than
  `FLOWS_MAX_DOCS` (setting, default 50 000, about 2.5 s to read) documents match, the start is moved forward
  (bisection with counts) so that the newest are kept. Both are panel settings (group `general`, apply at once; the
  cache key includes them). `capped: true` when documents the filters let through were left out (older than the
  window, or past the limit);
  `range` is the window actually read (ISO 8601 UTC).
- Answers are cached for 15 s per login and query (time bounds rounded to 15 s; at most 32 entries).
- `threads` = threads with more than one source; `docs` = documents read.

GET `/api/process_check` → `{processing: bool}` (unchanged, no login needed).

### Implementation notes (backend, binding for clients)

- Timestamps are always returned in UTC (`…+00:00`), whatever offset was stored.
- `__eq` is a case-insensitive exact match. A plain/`__not` filter with empty text is ignored; `<field>__eq=`
  matches documents where the field is empty or missing. `mail_to__eq` also matches an address inside the
  JSON-encoded `mail_to` list of multi-recipient messages.
- `multiple=true|false` (or `multiple__eq=…`): more than one recipient — the 2.0 `multiple` field, or legacy
  documents with status `multiple`. Other values / operators → `400`.
- `order` must be one of `id, queue_id, host, timestamp, first_attempt, last_attempt, mail_from, mail_to,
  subject, size, service` (all indexed); anything else → `400 INVALID_ORDER`. Non-integer `limit`/`page`/`offset` → `400`.
- `log_lines` needs a time window (`timestamp__gt` or another date filter) → otherwise `400 TIME_WINDOW_REQUIRED`.
- Stats: optional `limit` (top lists, default 10, max 100); `timeline` accepts `tz=+02:00` (bucket boundaries in
  that offset, `t` carries the offset). `top_relays` counts per message the distinct `recipients[].relay`
  (`host[ip]:port`), falling back to the legacy `relay`. `top_recipients` counts `recipients[].to` (legacy: `mail_to`,
  incl. JSON lists); aliases are no longer counted separately. Both skip recipients flagged `hidden` (unless a
  message has no other); `top_senders` skips documents without a sender (bounces, failed SASL logins) (2.3).
- `GET /api/session` without login: `config` holds only `mail_domain`; `version`, `auth_mode`, `needs_setup` are
  top-level.
- Error codes: `UNAUTHORIZED` 401, `INVALID_CREDENTIALS` 401, `TOO_MANY_ATTEMPTS` 429 (+`Retry-After`),
  `CSRF_FAILED` 403, `INVALID_FILTER`/`INVALID_DATE`/`INVALID_ORDER`/`INVALID_PARAMETER`/`INVALID_BODY`/
  `INVALID_ACCOUNT`/`LOCAL_AUTH_ONLY`/`INVALID_STATS_MODE`/`RESULT_TOO_LARGE`/`INVALID_SETTINGS`/`INVALID_TENANT` 400,
  `FORBIDDEN`/`NO_ROLE` 403, `NOT_FOUND` 404,
  `USER_EXISTS`/`ALREADY_SET_UP`/`LAST_ACCOUNT`/`LAST_ADMIN`/`TENANT_EXISTS`/`TENANT_HAS_DOCUMENTS` 409, `QUERY_TIMEOUT` 504, `DB_UNAVAILABLE` 503,
  `LDAP_BIND_ERROR`/`LDAP_CONFIG_ERROR`/`LDAP_UNAVAILABLE` 500, `LDAP_ERROR` 502, `LDAP_UNREACHABLE` 503,
  `PASSWORD_LOGIN_DISABLED` 400, `ENTRA_UNREACHABLE` 503 (2.11; the sign-in redirect codes are listed in *Microsoft Entra
  ID sign-in*).
- Every response has `Content-Security-Policy: default-src 'self'; img-src 'self' data:; style-src 'self'
  'unsafe-inline'; script-src 'self'; connect-src 'self'; object-src 'none'; frame-ancestors 'none'; …` — the SPA
  must not rely on inline scripts or third-party origins (fonts, CDNs).
- SPA: `index.html` is served for `PATH_PREFIX/` and every non-API path with `__MLP_PREFIX__` replaced by the prefix
  and `<meta name="mlp-prefix">` injected before `</head>` (`Cache-Control: no-cache`); files under
  `PATH_PREFIX/static/app/assets/` get `max-age=31536000, immutable`.

## Administration (2.8): settings panel, roles, per-server access

### Settings store (`mlp/settings_registry.py`, `mlp/config_store.py`)

Every setting is described once in the registry: env key, `settings` attribute, type (`str`, `int`, `float`, `bool`,
`list`, `enum`), default, group, description, `secret`, `bootstrap`, `applies` (`now` = the web app at once, `import`
= the next import run, `restart` = after a restart), range / choices and an extra check. `mlp/settings.py` computes its
module attributes through the registry, so the env and the panel share one parser (lists are comma separated in env,
JSON arrays in the panel).

- **Bootstrap-only** (env only, shown read-only in the panel; the app needs them before it can read the database, or
  they are deployment layout that a panel value would not change): `RETHINK_HOST`, `RETHINK_PORT`, `RETHINK_DB`,
  `RETHINK_USER`, `RETHINK_PASSWORD`, `SECRET_KEY`, `INSTANCE_PATH`, `PATH_PREFIX`, `DEBUG`, every file system path
  (`MAIL_LOG_PATH`, `LOCK_FILE`, `PARSE_STATE_FILE`, `EXCHANGE_ONLINE_CONFIG` - the legacy tenants file,
  `EXCHANGE_ONLINE_STATE`; an editable path
  together with the editable parser patterns would let an admin import `.env` and read secrets), and the variables
  only `run.sh` / docker compose read (`HOST`, `PORT`, `GU_WORKERS`, `PARSE_INTERVAL`, `COMMAND`, `MAIL_LOG_GID`,
  `RETHINK_EXP_GUI_PORT`; shown as "shell" values, never used by Python).
- Everything else is editable. Precedence: **panel value > env > default**. Existing installations keep working: env
  values apply until a panel value overrides them; resetting a key in the panel goes back to env / default.
- Table `app_settings`: one row per overridden key `{id: KEY, value: <typed JSON>, updated_at, updated_by}`; secrets
  `{id, enc: <Fernet token>, …}` instead of `value`; row `{id: "__revision__", rev: <int>}` is incremented on every
  change. Secrets are encrypted with Fernet, the key derived with HKDF-SHA256 (info `mlp-settings-v1`) from the app's
  secret key (`SECRET_KEY` or the generated `instance/secret_key`); a value that cannot be decrypted (secret key
  changed) is ignored with a warning (env / default apply) and shown as "set again".
- Live values: the web app checks `__revision__` at most every 2 s per worker (one primary-key read) and applies the
  keys that changed; the worker that saved applies them at once. The import reads the table at the start of every run
  (`main()`), then re-installs the parser patterns. Only keys whose panel value appeared, changed or disappeared are
  re-applied (the other attributes are not touched).
- Validation per type (range, choices, list items, regex compiles, `LDAP_SEARCHFILTER` has two `%s`, LDAP URLs, IP
  networks, DNS server addresses, time zone names, `MAIL_LOG_FILENAME` entries neither absolute nor containing `..`).
  Cross-field (2.11): `AUTH_MODE=entra` needs the Entra tenant, client, secret and admin group, `AUTH_MODE=ldap` needs
  `LDAP_CONNECT` (checked on the merged result when the save touches them). Changing `ENTRA_TENANT_ID` or
  `ENTRA_CLIENT_ID` while a client secret exists needs `ENTRA_CLIENT_SECRET` in the same save.
  Changing `LDAP_CONNECT` or `LDAP_BIND_DN` while a panel/env bind password exists needs `LDAP_BIND_DN_PWD` in the
  same save (else `400 INVALID_SETTINGS`): a stolen admin session cannot redirect the stored password to another host.
- Audit: every change logs `Setting KEY changed by <login> (panel)` / `reset by <login>` - never a value of a secret
  (non-secret values are logged).
- Rescue: `manage.py settings list` / `settings set KEY=value…` / `manage.py settings reset KEY…|--all` (`run.sh settings …`) for a lock-out (bad
  `LDAP_CONNECT`, wrong admin group).
- Structured sections have their own table and endpoints and share the encryption and the audit log: the Exchange
  Online tenants (below).

### Exchange Online tenants (2.9, `mlp/exo_tenants.py`)

Tenants are managed in the panel (tab *Exchange Online*); `.env` keeps only what the container needs to start.

- Table `exo_tenants`, one row per tenant: `{id: <name lower case>, name, tenant_id, client_id, auth: "secret" |
  "certificate", enabled, details: "failed" | "all" | "none", headers, enc: <Fernet token>, certificate: {format:
  "pem" | "pfx", subject, not_after, x5t_s256} | null, created_at, updated_at, updated_by}`. `enc` holds the secrets
  as one encrypted JSON object (the key of the settings store, HKDF info `mlp-settings-v1`): `client_secret`, or
  `certificate` (the uploaded PEM or PFX file, base64), `private_key` (an optional separate PEM key, base64) and
  `certificate_password`. The certificate is parsed in memory (`cryptography`) and never written to disk. The
  `certificate` metadata (subject, expiry, x5t#S256 thumbprint - the value Entra shows for an uploaded certificate)
  is stored in plain text, so the list never parses a certificate again.
- Validation (the same rules as the TOML file): `name` 1-63 letters, digits, `.`, `_`, `-`, starting with a letter or
  digit, unique ignoring case; `tenant_id` (a GUID or a domain, at most 255 characters, no spaces or `/`),
  `client_id` (GUID); either a client secret (at most 1024 characters) or a certificate. A certificate upload is at
  most 32 KiB and a separate key 8 KiB (base64 in JSON, both stay under the request limit of 64 KiB; a larger request
  is refused with `413 TOO_LARGE`), PEM (`-----BEGIN`) or PKCS#12 (anything else), and must load with the
  given password into an X.509 certificate and an RSA private key that belong together; anything else is refused
  with `400 INVALID_TENANT` and `errors: {field: message}`.
- Secrets are write-only: the API answers with `secret_set` and the certificate metadata only. On a change an omitted
  secret keeps the stored one; switching the kind (`auth`) needs the new secret or certificate and drops the old
  one; a new password alone is checked against the stored certificate. Secrets are only ever sent to
  `login.microsoftonline.com` (the tenant id is a path segment), so a changed tenant or client id does not need the
  secret again.
- Precedence: panel tenants, then the tenants of the TOML file (`EXCHANGE_ONLINE_CONFIG`, optional) whose name is not
  in the panel (ignoring case): **a tenant defined in both places is taken from the panel** (the file entry is shown
  as overridden). A broken TOML file does not stop the panel tenants (its error is logged and shown in the panel).
  "Import into the panel" copies file tenants with their secrets, read from the files they name, into the table
  (the file stays; its entries are then overridden).
- Rename: the name is the `host` of the tenant's documents and part of their ids, and access lists refer to it.
  **A tenant that has documents cannot be renamed** (`409 TENANT_HAS_DOCUMENTS`; add a new tenant instead, the old
  documents stay under the old name). Without documents the name may change; the import state of the old name is
  dropped by the next run and the new name starts with the first read (`EXCHANGE_ONLINE_INITIAL_DAYS`).
- Import: every run reads the table (and the file) at its start. A disabled or deleted tenant is not read any more;
  its documents stay. When the table cannot be read (database error) or a tenant cannot be used (a secret that
  cannot be decrypted after a change of the secret key, an unreadable file) the run goes on with the others and
  keeps the import state of every tenant (positions are only dropped for tenants no longer configured when all
  sources were read cleanly). `IMPORT_EXCHANGE_ONLINE` stays the kill switch.
- Last result: table `exo_tenant_status`, `{id: <name lower case>, name, at, done, records, documents, unchanged,
  details, headers, headers_found, header_errors, error}` written after each tenant's run (not when its interval or
  the run's time limit skipped it).
- Audit: `Exchange Online tenant <name> added / changed (<fields>) / renamed to <name> / deleted / imported from the
  file by <login>`; changed secrets are named (`client_secret`, `certificate`), never their values.

### Roles

- `admin`: everything, including the panel (settings, users and access). `operator`: all data endpoints (list,
  details, related, facets, stats, export); no settings, no user management (own password only, local auth).
- A user without a role is denied (`403 NO_ROLE` at login; an existing session ends at the next re-check).
- Local accounts: role in table `user_access` (below); an account without a row is `admin` (accounts of 2.7 and
  older keep full rights). The first account (setup) is `admin`; new accounts default to `operator`. The last admin
  cannot be demoted or deleted (`409 LAST_ADMIN`). The role is read on every request.
- LDAP: `LDAP_ADMIN_GROUP` / `LDAP_OPERATOR_GROUP` (a group DN, or a group name resolved to exactly one DN by a
  search for `cn=<name>` under `LDAP_GROUP_SEARCHBASE`, default `LDAP_SEARCHBASE`; DNs are compared, never names).
  `LDAP_GROUP_MEMBERSHIP`: `memberof` (the user's `memberOf` values; AD, OpenLDAP memberof overlay), `nested` (AD:
  a base search on the user with `(memberOf:1.2.840.113556.1.4.1941:=<group DN>)`, includes nested groups), `member`
  (base search on the group: `member` / `uniqueMember` = user DN or `memberUid` = login; OpenLDAP groupOfNames,
  posixGroup). Admin group first. Not in a group: `LDAP_DEFAULT_ROLE` (`none` = denied, default; `operator`).
  **No group configured: every LDAP user who can log in is `admin` (as before 2.8).** Groups are read with the
  service account after the user bind. The role is re-checked every `ROLE_RECHECK_MINUTES` (default 15) and at once
  when the group settings changed: user gone or no role -> session ends; LDAP unreachable -> the role stays, the next
  check one minute later (the session expiry still applies).
- Microsoft Entra ID (2.11): `ENTRA_ADMIN_GROUP` / `ENTRA_OPERATOR_GROUP` checked through Microsoft Graph, nested
  groups included; the same re-check rules. **No group configured is refused** (the admin group is required), see
  *Microsoft Entra ID sign-in*.

### Per-server access (`mlp/access.py`)

- Table `user_access`: `{id: "<auth mode>:<login>", mode, login, role, servers, last_login, updated_at, updated_by}`
  (LDAP logins lower case; rows may exist before the first login; Entra users: `entra:<oid>` with the UPN in `login`). `role`: local accounts only (LDAP: the role seen at
  the last login, informational). `servers`: `null` = all servers, or a list of host names.
- `ADMIN_ONLY_SERVERS` (setting, list): servers only admins see. `DEFAULT_SERVER_ACCESS` (`all` default / `none`):
  operators without a row.
- Effective access: admin = all servers. Operator = (row's list, or all, or per default) minus `ADMIN_ONLY_SERVERS`.
  Documents without a `host` are visible only with "all servers".
- Enforcement, server side: every request starts with "no servers" (a context variable in `mlp.queries`), replaced
  after the session is resolved. `Filters.row_predicate`, `Filters.empty` and so `apply_filters` add the host
  restriction (list, stats, export, anything built on them); `/api/emails/<id>` and `/api/related/<id>` answer 404 for
  a document of a hidden server and leave hidden servers out of related; facets as above; `/api/process_check` holds
  no server data. New endpoints that read `sent_mail` without `Filters` must use `queries.host_scope_predicate()` or
  `access.host_visible(host)`. The importer and the CLI run unrestricted.

### Admin API (admin only; `403 FORBIDDEN` for operators)

| method & path | body | answer |
|---|---|---|
| GET `/api/admin/settings` | — | `{groups: [id…], settings: [{key, group, type, value, default, env, source: "default"\|"env"\|"panel", secret, is_set, bootstrap, shell, applies, description, choices, min, max, optional, restart_pending, updated_at, updated_by, error}]}`; secrets have `value: null` and `is_set`; `restart_pending` when an `applies: restart` value differs from the one the process started with. |
| PUT `/api/admin/settings` | `{values: {KEY: value}, reset: [KEY]}` | all validated first, then saved together; `200` = the GET answer; `400 INVALID_SETTINGS` with `errors: {KEY: message}`. Bootstrap keys -> error. A secret value `""` or `null` in `values` = unset (like reset). |
| GET `/api/admin/access` | — | `{auth_mode, ldap_groups, users: [{login, key, mode, role, account, default, servers, last_login, updated_at, updated_by}], servers: [{host, admin_only, seen}], admin_only: [...], default_access}`. `users`: local accounts (local mode) plus every login with its own entry in `user_access`; `account`: a local account exists; `default: true` = no own server list (`DEFAULT_SERVER_ACCESS` applies, `servers: null`), otherwise `servers: null` = every server; LDAP / Entra `role` = the role of the last login (LDAP: `admin` for everyone when no groups are configured); `key` = the value to use in the URLs below (the login; the `oid` for Entra users, 2.11). `ldap_groups`: LDAP mode only, group names configured. `servers` = every host in the data (`seen: true`) plus `ADMIN_ONLY_SERVERS` entries without data yet. |
| PUT `/api/admin/access/<login>` | `{servers: null\|[...]}` | upsert for the current auth mode (an LDAP login before its first login, too; Entra: a UPN is resolved to its `oid` through Graph, `404` / `503 ENTRA_UNREACHABLE`); `200 {login, servers}` (Entra: `{login, key, servers}`, `login` = the UPN) |
| DELETE `/api/admin/access/<login>` | — | `204`; back to `DEFAULT_SERVER_ACCESS` |
| PUT `/api/admin/servers` | `{admin_only: [...], default_access?}` | stores `ADMIN_ONLY_SERVERS` / `DEFAULT_SERVER_ACCESS` (settings store, audited); `200` = GET access |
| POST `/api/admin/ldap-test` | `{login}` | `{ok, lines: [...]}` - the steps of `manage.py ldaptest` without the user bind, plus groups and the resulting role |
| POST `/api/admin/entra-test` | `{upn?}` | `{ok, lines: [...]}` (2.11) - the steps of `manage.py entratest`: discovery, keys, Graph sign-in, groups and, for a UPN, the user's role; never a secret or token; at most 60 s |
| GET `/api/admin/exchange-online` | — | `{import_enabled, config_file, file_error, tenants: [{name, source: "panel"\|"file", overridden, tenant_id, client_id, auth, enabled, details, headers, secret_set, certificate: {format, subject, not_after, x5t_s256}\|null, error, status: {at, done, records, documents, unchanged, details, headers, headers_found, header_errors, error}\|null, updated_at, updated_by}]}`; panel tenants first, then file tenants (`overridden: true` = a panel tenant of the same name wins); `config_file` = the path when the file exists; `error` = the tenant cannot be used (e.g. a secret that cannot be decrypted, a certificate file that does not load). |
| POST `/api/admin/exchange-online/tenants` | `{name, tenant_id, client_id, auth, enabled?, details?, headers?, client_secret?, certificate?: {data: <base64>, filename?}, private_key?: {data: <base64>}, certificate_password?}` | `201` the tenant entry; `400 INVALID_TENANT` with `errors: {field: message}`; `409 TENANT_EXISTS` |
| PUT `/api/admin/exchange-online/tenants/<name>` | the fields to change (secrets: omitted = kept) | `200` the tenant entry; `404`; `400 INVALID_TENANT`; `409 TENANT_EXISTS` / `TENANT_HAS_DOCUMENTS` (rename) |
| DELETE `/api/admin/exchange-online/tenants/<name>` | — | `204` (documents stay); a file tenant cannot be deleted here (`404`) |
| POST `/api/admin/exchange-online/tenants/<name>/test` | — | `{ok, lines: [...]}` - `exotest` of the effective tenant of that name: certificate, sign-in, the last hour's counts (no records), the header request when `headers` is on, the error with a hint; never a token or a secret; at most 90 s |
| POST `/api/admin/exchange-online/import` | `{names: [...]}` | copies file tenants (secrets read from their files) into the panel; `200` = the GET answer; `400 INVALID_TENANT` with `errors: {name: message}` (nothing stored) |

## REST API and MCP (2.10)

A read-only API for scripts and AI agents: the REST API under `/api/v1` and an MCP server at `/mcp`, both
authenticated with personal API tokens only. Meant for an administrator who connects an agent (Claude Code or
another MCP client) and asks it to debug mail routing, a spam campaign or delivery problems. Everything is off by
default.

### Settings (group `api`, panel-editable, applied live)

| key | default | meaning |
|---|---|---|
| `API_ENABLED` | `false` | REST API `/api/v1/*` (and its `openapi.json`) |
| `MCP_ENABLED` | `false` | MCP server `/mcp` |
| `API_OPERATORS_MAY_CREATE_TOKENS` | `true` | operators may create tokens (admins always may) |
| `API_TOKEN_MAX_DAYS` | `365` | longest token lifetime in days, `0` = tokens may never expire |
| `API_RATE_LIMIT` | `120` | requests per minute per token (per worker process, in memory) |
| `MCP_INCLUDE_LOG_LINES` | `true` | MCP tools may return raw log lines; `false` = never |
| `MCP_ALLOWED_ORIGINS` | `[]` | browser origins allowed to call `/mcp` (e.g. a local MCP inspector); requests without `Origin` (CLI agents) are always allowed |

A switch that is off makes its endpoints answer `404 NOT_FOUND`, exactly like an unknown path (`/mcp` too, for every
method). Nothing else in the app changes. Token management works while at least one switch is on; admins may list
and revoke tokens at any time.

### Tokens (`mlp/tokens.py`, table `api_tokens`)

- Format `mlp_` + 43 URL-safe characters (`secrets.token_urlsafe(32)`, 256 bits). The value is shown **once**, in the
  answer that creates it. Only its SHA-256 (hex) is stored (index `hash`), plus a display prefix (`mlp_` and the
  next 6 characters). The lookup is by the hash index; the stored hash is compared with `hmac.compare_digest`.
- Row: `{id: <16 hex, public>, hash, prefix, name, mode, login, owner: "<mode>:<login>" (index), scopes: ["api"] |
  ["mcp"] | ["api", "mcp"], servers: null | [host, …], created_at, created_by, expires_at | null, last_used_at |
  null, last_used_ip}`. The owner identity is the one of `user_access` (auth mode + login, LDAP logins lower case;
  Entra users `entra:<oid>`, the token's `login` is the UPN for display).
- `name` 1-64 printable characters; at most 50 tokens per owner; `expires_days` 1..`API_TOKEN_MAX_DAYS` (`null` =
  never, only when `API_TOKEN_MAX_DAYS=0`).
- `servers` (optional) can only **narrow** the owner's access: at use the effective scope is the owner's current
  server access (role, own list, `ADMIN_ONLY_SERVERS`, `DEFAULT_SERVER_ACCESS`) intersected with the token's list.
  At creation every listed server must be visible to the creator (`400 INVALID_TOKEN` otherwise).
- Every request re-evaluates the owner: the token's auth mode must be the current one; a local owner must still
  exist (its role is read from `user_access`); an LDAP owner's role comes from a server-side role cache with the
  session rules (re-checked every `ROLE_RECHECK_MINUTES` and at once when the group settings change; LDAP
  unreachable: a known role stays and the next check is a minute later, no known role -> `503 LDAP_UNREACHABLE`;
  2.11: Entra ID owners the same, by oid, `503 ENTRA_UNREACHABLE`).
  No role, a deleted owner, an expired, revoked or unknown token -> `401 INVALID_TOKEN` (one generic message; the
  reason goes to the log with the token prefix and owner, never the token).
- Revoking deletes the row (audited: `API token <prefix> (<name>) of <owner> revoked by <login>`). Deleting a local
  account deletes its tokens. A password change keeps them (they are separate credentials; revoke them explicitly).
- `last_used_at` / `last_used_ip` are written at most once a minute per token and worker.
- Rate limit: sliding window of 60 s per token id and worker; over `API_RATE_LIMIT` -> `429 RATE_LIMITED` with
  `Retry-After` (seconds). With several workers the effective limit is `API_RATE_LIMIT` x workers.
- Scopes: `api` for `/api/v1`, `mcp` for `/mcp`; the other one -> `403 INSUFFICIENT_SCOPE`
  (`WWW-Authenticate: Bearer error="insufficient_scope", scope="api"|"mcp"`).

Token management (session + CSRF guard like every other state-changing call; a bearer token never authenticates
these):

| method & path | body | answer |
|---|---|---|
| GET `/api/tokens` | — | `{tokens: [<token>…], may_create, max_days, api_enabled, mcp_enabled}` - the caller's own tokens |
| POST `/api/tokens` | `{name, scopes, expires_days?, servers?}` | `201 {token: "mlp_…", entry: <token>}`; `400 INVALID_TOKEN` (`errors: {field: message}`); `403 TOKENS_NOT_ALLOWED` (operator and `API_OPERATORS_MAY_CREATE_TOKENS=false`); `404` when both switches are off; `409 TOO_MANY_TOKENS` |
| DELETE `/api/tokens/<id>` | — | `204`; own tokens, admins any token; `404` otherwise |
| GET `/api/admin/tokens` | — | admin only: `{tokens: [<token> + owner fields]}` of every user |

`<token>` = `{id, name, prefix, mode, login, scopes, servers, created_at, created_by, expires_at, last_used_at,
last_used_ip, expired}` (never the hash). `GET /api/session` gains `config.api = {api: bool, mcp: bool, tokens: bool}`
(`tokens` = the user may manage tokens: a switch is on and the user is an admin or operators may create them).

### REST API `/api/v1` (`mlp/api_v1.py`)

- Read-only (`GET` only), `Authorization: Bearer mlp_…` only. **The session cookie is never read** on `/api/v1` (a
  request with only a cookie gets `401`), so CSRF does not apply and is not checked. The token is never accepted in
  the query string.
- Errors: `{error: true, error_code, message}` like the rest of MLP. `401 UNAUTHORIZED` (no / malformed header,
  `WWW-Authenticate: Bearer realm="mlp"`), `401 INVALID_TOKEN`, `403 INSUFFICIENT_SCOPE`, `404 NOT_FOUND`,
  `400 INVALID_FILTER`/`INVALID_DATE`/`INVALID_ORDER`/`INVALID_PARAMETER`, `429 RATE_LIMITED`, `504 QUERY_TIMEOUT`.
- Times are ISO 8601 with offset (UTC). Lists are `{items: [...], …}`.
- Filters: the `/api/emails` syntax (`<field>`, `<field>__not`, `<field>__eq`, `<date>__gt|lt`, `unique=1`), parsed
  by the same `parse_filters`, applied by `apply_filters` (server access included). **Default window:** a list /
  stats / flows request without any date filter gets `timestamp__gt = now - GUI_MAX_LOG_PERIOD minutes` (3 days by
  default, the longest period the UI offers); the answer's `window` says which window applied (`defaulted: true`).
  Explicit windows are not limited (flows keep `FLOWS_MAX_DAYS`).
- Endpoints (one table in the code, `ENDPOINTS`, registers the routes **and** generates the OpenAPI document; a test
  checks that both agree):

| path | answer |
|---|---|
| `/api/v1/openapi.json` | OpenAPI 3.1 document. **No token needed** (it describes the API, holds no data); `404` when the API is off |
| `/api/v1/me` | `{login, auth_mode, role, servers: null\|[...], token: {id, name, prefix, scopes, servers, expires_at}}` |
| `/api/v1/servers` | `{items: [{host, services: [...]}]}` - visible servers |
| `/api/v1/facets` | `{hosts, statuses, services}` (as `/api/facets`) |
| `/api/v1/messages` | filters + `page` (1-based), `limit` (≤ `MAX_LIMIT`, default `DEFAULT_LIMIT`), `order`, `order_dir` -> `{items: [<message without lines>], page, limit, total, total_pages, window}` |
| `/api/v1/messages/{id}` | the document with `lines` |
| `/api/v1/messages/{id}/thread` | `{items: [<message without lines>], total}` - every visible entry of the mail (same Message-ID: other servers, proxies, tenants), the requested one included, by time (at most 50) |
| `/api/v1/stats/summary` | `{total, by_status: {code: n}, window}` |
| `/api/v1/stats/timeline` | `bucket=hour\|day`, `tz=+02:00` -> `{items: [{t, sent, deferred, bounced, reject, other}], window}` |
| `/api/v1/stats/top-senders`, `top-recipients`, `top-relays` | `limit` ≤ 100 -> `{items: [{value, count}], window}` |
| `/api/v1/stats/by-host` | `{items: [{host, count, sent, deferred, bounced, reject}], window}` |
| `/api/v1/stats/delivery-problems` | `group_by=relay\|dsn\|status_message\|recipient_domain\|sender_domain\|host`, `statuses` (default `deferred,bounced`), `limit` -> `{items: [{key, count, statuses: {code: n}, example_id}], window}` - per recipient delivery |
| `/api/v1/stats/campaigns` | `group_by` (comma list of `sender, sender_domain, subject, client_ip`, default all but `sender_domain`), `min_count` (default 5), `limit` -> `{items: [{sender?, sender_domain?, subject?, client_ip?, count, recipients, statuses, first, last, example_id}], window}` |
| `/api/v1/flows` | the `/api/flows` answer (cached per token, not per login) |

### MCP server `/mcp` (`mlp/mcp.py`)

Hand-written on Quart (no SDK). Streamable HTTP transport, JSON answers only (no SSE), stateless (no
`Mcp-Session-Id`). Protocol versions: **2026-07-28** (modern: every request carries `params._meta`
`io.modelcontextprotocol/protocolVersion` and `clientCapabilities`; `server/discover`; `resultType`; list results with
`ttlMs` / `cacheScope: "private"`; the headers `MCP-Protocol-Version`, `Mcp-Method` and `Mcp-Name` must match the
body, else `400` with `-32020`; an unsupported version `400` with `-32022` and `data: {supported, requested}`; unknown
method `404` with `-32601`) and the legacy **2025-11-25**, **2025-06-18**, **2025-03-26** (`initialize` with version
negotiation - the requested version if supported, else 2025-11-25 -, `notifications/initialized`, `ping`;
`MCP-Protocol-Version` header on later requests, missing = 2025-03-26, unsupported = `400`). A request that opens
with `initialize` is legacy, one with the modern `_meta` is modern (dual-era rule of 2026-07-28).

- Order of checks: switch (`404`), `Origin` (present and not in `MCP_ALLOWED_ORIGINS` -> `403`; DNS rebinding: the
  Host of a rebound name is the attacker's too, so MLP's own name is not trusted either - its UI never calls `/mcp`), bearer token (`401` + `WWW-Authenticate: Bearer realm="mlp"`; scope `mcp` else `403`), rate
  limit (`429`), then the JSON-RPC body: one object (a batch / array -> `400 -32600`), parse error `400 -32700`, a
  notification or a response -> `202` without body. `GET`, `DELETE` and other methods -> `405` (`Allow: POST`).
- No OAuth: authorization is optional in MCP and MLP uses its own static bearer tokens, so there is no Protected
  Resource Metadata. Clients that support only OAuth for remote servers need an OAuth gateway in front (out of
  scope).
- Methods: `tools/list`, `tools/call`, `prompts/list`, `prompts/get`, `server/discover`, `initialize`, `ping`.
  Capabilities `{tools: {}, prompts: {}}`. `instructions` explain the data model and the filter syntax.
- Tools (all `annotations: {readOnlyHint: true, idempotentHint: true, openWorldHint: false}`; arguments validated
  by the tool; bad arguments and missing messages are tool errors `isError: true`, an unknown tool is `-32602`):
  `whoami`, `list_servers`, `search_messages`, `get_message`, `get_message_route`, `delivery_problems`,
  `top_talkers`, `traffic_stats`, `spam_campaigns`, `mail_flows`. Each returns `structuredContent` (an object, the
  same data as the REST endpoint) and one compact text rendering. Output caps: at most 50 messages, 200 log lines per
  message, 100 groups, about 24 KB of text; a capped answer says so and asks to narrow the query.
- `get_message` returns log lines only when `MCP_INCLUDE_LOG_LINES` is on (`lines_omitted: true` otherwise).
- Prompts: `debug_delivery` (`domain`), `investigate_spam` (`hours`), `explain_bounce` (`message`).
- Privacy: MCP sends mail metadata (addresses, subjects, IPs, log lines) to the AI provider of the client. Tokens can
  be limited to servers, and `MCP_INCLUDE_LOG_LINES=false` keeps raw lines out.

### UI

- User menu -> "API tokens" (route `/tokens`, lazy): create (name, expiry, scopes, optional servers), the value once
  with a copy button, list with last use and expiry, revoke. Hidden when `config.api.tokens` is false.
- Administration tab "API & MCP" (`/admin/api`): state of the switches (link to the settings group), endpoint URLs
  (with `PATH_PREFIX`), a copyable `claude mcp add` command, every token of every user with revoke.
- "API documentation" (route `/docs/api`, lazy, when `config.api.api`): rendered from `openapi.json` - endpoints by tag,
  parameters, response schemas, and "try it" with a token kept in memory only (never stored), sent with
  `credentials: "omit"`.

## Microsoft Entra ID sign-in (2.11, `mlp/entra.py`)

A third login method next to local accounts and LDAP: OpenID Connect against one Microsoft Entra ID tenant, roles from
Entra ID groups (the customer syncs its AD groups there) read through Microsoft Graph with application permissions.
OIDC only, no SAML. **Built from Microsoft's documentation only; not yet run against a real tenant.** Sources:

- OIDC on the Microsoft identity platform (endpoints, discovery, error responses):
  https://learn.microsoft.com/en-us/entra/identity-platform/v2-protocols-oidc
- Authorization code flow (`response_mode=query`, PKCE `code_challenge` / `code_challenge_method=S256` "recommended
  for all application types, both public and confidential", code redemption with `client_secret` and
  `code_verifier`): https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-auth-code-flow
- ID token claims (`aud`, `iss` ending in `/v2.0`, `tid`, `oid` immutable, `preferred_username` mutable and "can't be
  used to make authorization decisions", `nonce`, `exp`/`nbf`/`iat`):
  https://learn.microsoft.com/en-us/entra/identity-platform/id-token-claims-reference and validation:
  https://learn.microsoft.com/en-us/entra/identity-platform/id-tokens#validate-tokens
- Graph: `checkMemberGroups` (transitive, at most 20 group ids, application permissions for other users
  `User.ReadBasic.All` and `GroupMember.Read.All`, higher: `User.Read.All` and `GroupMember.Read.All`; groups with
  hidden membership also need `Member.Read.Hidden`):
  https://learn.microsoft.com/en-us/graph/api/directoryobject-checkmembergroups?view=graph-rest-1.0;
  get user (application: `User.Read.All` least privileged; `404` for a user that does not exist; `accountEnabled`
  "Requires `$select`"): https://learn.microsoft.com/en-us/graph/api/user-get?view=graph-rest-1.0,
  https://learn.microsoft.com/en-us/graph/api/resources/user?view=graph-rest-1.0;
  get / list groups (`GroupMember.Read.All` is among the accepted application permissions; `displayName` supports
  `$filter` `eq` without advanced queries): https://learn.microsoft.com/en-us/graph/api/group-get?view=graph-rest-1.0,
  https://learn.microsoft.com/en-us/graph/api/group-list?view=graph-rest-1.0,
  https://learn.microsoft.com/en-us/graph/api/resources/group?view=graph-rest-1.0

### Login method (`AUTH_MODE`)

`AUTH_MODE` (group `sessions`, panel-editable): `auto` (default, the behaviour before 2.11: `ldap` when `LDAP_CONNECT`
is set, else `local`), `local`, `ldap`, `entra`. One method is active at a time; a session or API token of another
method is invalid at once (as before). In `entra` mode the password login answers `400 PASSWORD_LOGIN_DISABLED`
(also when `LDAP_CONNECT` is still set), account management stays local-only (`400 LOCAL_AUTH_ONLY`), `/api/setup`
too. Rescue from a lock-out: `run.sh settings set AUTH_MODE=auto` (or `local`) or `run.sh settings reset AUTH_MODE`.

### Settings (group `entra`, panel-editable, applied live)

| key | default | meaning |
|---|---|---|
| `ENTRA_TENANT_ID` | `""` | Directory (tenant) ID, a GUID (a domain name or `common`/`organizations` is refused: `iss` and `tid` are compared exactly) |
| `ENTRA_CLIENT_ID` | `""` | Application (client) ID of the app registration, a GUID |
| `ENTRA_CLIENT_SECRET` | `""` | client secret (secret: encrypted, write-only) |
| `ENTRA_REDIRECT_URI` | `""` | the redirect URI registered in Entra, e.g. `https://mlp.example.com/api/auth/entra/callback` (with `PATH_PREFIX`). Empty = derived from the request: scheme (`X-Forwarded-Proto` only from `TRUSTED_PROXIES`), `Host`, `PATH_PREFIX` + `/api/auth/entra/callback`. Recommended to set it behind a proxy |
| `ENTRA_ADMIN_GROUP` | `""` | group whose members are admins: object ID (GUID) or display name resolved through Graph to exactly one group (none / several = error, the group is ignored) |
| `ENTRA_OPERATOR_GROUP` | `""` | operators, same forms |
| `ENTRA_DEFAULT_ROLE` | `none` | users in neither group: `none` (no access) or `operator` |

Validation (panel and `settings set`, on the merged result of the save - panel values, resets, env, defaults - and
only when the save touches `AUTH_MODE` or an `ENTRA_*` key): with `AUTH_MODE=entra` the tenant id and client id
(GUIDs), the client secret and the admin group are required (**no group configured never means "everyone is admin"**
as with LDAP; without the admin group nobody could administer MLP). `AUTH_MODE=ldap` needs `LDAP_CONNECT`.
`ENTRA_TENANT_ID` / `ENTRA_CLIENT_ID` changes need `ENTRA_CLIENT_SECRET` in the same save (`SECRET_GUARDS`, like the
LDAP bind password). `AUTH_MODE=entra` set in `.env` with incomplete values is not validated: the sign-in then fails
closed (`ENTRA_CONFIG_ERROR`); it never falls back to local accounts (that could open `/api/setup`).

### Sign-in flow (authorization code + PKCE, confidential client)

Sessions are Quart's signed cookies (readable by the browser), so the flow state lives in the database: table
`entra_flows`, `{id: sha256(state), nonce, verifier, next, redirect_uri, fp, created}` (`fp` = fingerprint of tenant
and client id).

1. `GET /api/auth/entra/start?next=<local path>` (a plain browser navigation, not `fetch`): `404` unless
   `AUTH_MODE=entra`; config incomplete -> redirect to the login page with `ENTRA_CONFIG_ERROR`. Creates `state`
   (32 random bytes), `nonce` (32), `code_verifier` (64 bytes, base64url = 86 characters, RFC 7636 allows 43-128),
   stores the row, keeps `sha256(state)` in the session cookie (at most 5 pending flows per browser: several tabs),
   deletes rows older than 10 minutes, refuses with `ENTRA_BUSY` when more than 5000 flows are pending or one client address started more than 30 within those 10 minutes, and redirects
   (`302`) to `https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize` with `client_id`,
   `response_type=code`, `redirect_uri`, `response_mode=query`, `scope=openid profile email`, `state`, `nonce`,
   `code_challenge` (S256), `code_challenge_method=S256`. `next` is kept only when it is a local path (`/`, not `//`,
   no `\`, no scheme, no control characters, at most 512 characters), else `/`.
2. `GET /api/auth/entra/callback?code&state` (or `?error&error_description&state`): the state must be one of the
   browser's pending flows (cookie) **and** its row is deleted atomically (single use; a reused, unknown or other
   browser's state -> `ENTRA_STATE_INVALID`; older than 10 minutes -> `ENTRA_STATE_EXPIRED`; tenant / client changed
   meanwhile -> invalid). Microsoft's `error` -> `ENTRA_DENIED` (`access_denied`) or `ENTRA_ERROR`; the
   `error_description` goes to the server log only (free text from a URL never reaches the page).
3. Code redemption: `POST https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token` with `client_id`,
   `client_secret`, `grant_type=authorization_code`, `code`, the stored `redirect_uri` (never derived again),
   `code_verifier`, `scope=openid profile email`. Failure -> `ENTRA_ERROR` (`invalid_grant`, `invalid_client`, ...;
   logged with the reason, without trace ids) or `ENTRA_UNREACHABLE` (network, 5xx).
4. `id_token` verification (own code, `cryptography`): three base64url parts; header `alg` must be `RS256` (`none`,
   `HS*` and anything else refused), `kid` required; key from the tenant JWKS
   `https://login.microsoftonline.com/{tenant}/discovery/v2.0/keys` (`kty=RSA`, cached 24 h per worker, fetched again
   once for an unknown `kid`, at most once a minute); RSASSA-PKCS1-v1_5 SHA-256 signature; `iss` =
   `https://login.microsoftonline.com/{tenant}/v2.0`, `aud` = client id, `tid` = tenant (else `ENTRA_WRONG_TENANT`),
   `exp` > now, `nbf` and `iat` <= now (120 s skew each way), `nonce` = the stored nonce, `oid` a GUID. Anything else
   -> `ENTRA_TOKEN_INVALID`. Microsoft recommends a validation library; MLP adds no packages, so these checks are
   written out and tested against a fake signer (see tests).
5. Role (below) by `oid`; no role -> `NO_ROLE`. Success: the session is cleared and started anew (the cookie content
   changes completely; there is no server-side session id to rotate), `{login: <UPN>, uid: <oid>, auth: "entra",
   role, rchk, rfp}`, `user_access` records the login, redirect to `PATH_PREFIX + next`.

Every failure redirects (`302`) to `PATH_PREFIX/login?error=<CODE>` (`next` kept); the login page shows a fixed text
per code. Codes: `ENTRA_DENIED`, `ENTRA_ERROR`, `ENTRA_STATE_INVALID`, `ENTRA_STATE_EXPIRED`, `ENTRA_TOKEN_INVALID`,
`ENTRA_WRONG_TENANT`, `ENTRA_UNREACHABLE`, `ENTRA_CONFIG_ERROR`, `ENTRA_BUSY`, `NO_ROLE`. Logout ends the MLP session
only (not the Microsoft one). The session cookie stays `SameSite=Lax`: the redirect back from Microsoft is a top-level
`GET` navigation, which sends Lax cookies. CSRF rules unchanged (both endpoints are `GET`; login CSRF is prevented by
binding the state to the browser's cookie). All network calls have a 15 s timeout; logs never contain codes, tokens,
the verifier or the secret.

### Roles from Entra ID groups (Graph, application permissions)

The `groups` claim of the token is not used (overage above 200 groups, depends on the app's token configuration).
MLP signs in to Graph itself (client credentials, `scope=https://graph.microsoft.com/.default`, token cached until a
minute before expiry) and calls:

1. `GET https://graph.microsoft.com/v1.0/users/{oid}?$select=id,userPrincipalName,accountEnabled` - `404` = the user
   was deleted -> no role; `accountEnabled=false` -> no role. The UPN read here (lower case) becomes the login shown
   (fallback `preferred_username`), so a rename shows at the next check.
2. Group ids: a GUID is read with `GET /v1.0/groups/{id}?$select=id,displayName`; a name with
   `GET /v1.0/groups?$filter=displayName eq '<name>'&$select=id,displayName` (quotes doubled), exactly one match
   (cached per worker for `ROLE_RECHECK_MINUTES`; a missing or ambiguous group is logged and ignored).
3. `POST /v1.0/users/{oid}/checkMemberGroups` `{"groupIds": [admin, operator]}` (transitive: nested groups count).
   Admin group first; neither -> `ENTRA_DEFAULT_ROLE`.

Permissions the admin grants (type **Application**, then "Grant admin consent"): **`User.Read.All`** and
**`GroupMember.Read.All`** (`Member.Read.Hidden` too when a role group has hidden membership). The sign-in itself
needs no API permission beyond the OIDC scopes. Any other Graph answer (`401`, `403`, `429`, `5xx`, timeout, network
error) is "unreachable": it never removes a role on its own.

Re-check: like LDAP - sessions every `ROLE_RECHECK_MINUTES` (default 15) and at once when the group settings change
(fingerprint of tenant, client, both groups and the default role); user deleted, disabled or in no group -> the
session ends; Graph unreachable -> a known role stays and the next check is a minute later, no known role (e.g. right
after a settings change) -> the session ends. API / MCP tokens of Entra users: the same rules in the server-side role
cache of `mlp/tokens.py`; no known role and Graph unreachable -> `503 ENTRA_UNREACHABLE`.

### Identity and access rows

The stable key is the `oid` (immutable per tenant). `user_access` rows of Entra users have `id = "entra:<oid>"`
(lower case), `oid`, and `login` = the UPN of the last login or check (display only). API token owners are
`entra:<oid>` too (`login` of the token row = the UPN at creation, display only). A renamed UPN therefore never hands
a server list or a token to whoever gets the old UPN. Admins may add a server list before the first login by UPN:
`PUT /api/admin/access/<upn>` resolves the UPN to its `oid` through Graph at save time (`404 NOT_FOUND` when Entra has
no such user, `503 ENTRA_UNREACHABLE`); an `oid` (GUID) is accepted directly. `GET /api/admin/access` lists Entra
users with `key` = the `oid` (the UI addresses rows by `key`); `DELETE /api/admin/access/<key>` takes the `oid` or a
UPN of an existing row.

### Diagnostics

`manage.py entratest [upn]` / `run.sh entratest [upn]` and `POST /api/admin/entra-test {upn?}` (`{ok, lines}`, at most
60 s) print: the settings (secret only "set" / "EMPTY"), the discovery document
`https://login.microsoftonline.com/{tenant}/v2.0/.well-known/openid-configuration` and whether its `issuer`,
`authorization_endpoint`, `token_endpoint` and `jwks_uri` are the ones MLP uses, the JWKS (number of keys), the
client-credentials sign-in, each group (object id + display name), and for a UPN: user found, enabled, member of which
group, resulting role. Never a secret, token or code.

## Web UI

Single-page app (React 19 + Vite + TypeScript) in `web/`, built into `mlp/static/app/` (the build
output is committed so a plain Python install works without Node). Quart serves `index.html` for
`PATH_PREFIX/` and the client routes; the app reads `PATH_PREFIX` from a `<meta>` tag injected by Quart.

Screens: login / first-account setup; emails table; message detail (drawer); stats; accounts (local
auth, admins only; operators change their own password from the user menu); settings (language, page size, theme
light/dark/auto, density, auto-refresh, timezone display); help/tips; Administration (2.8, admins only,
lazy-loaded route `/admin`): tab "Exchange Online" (2.9, `/admin/exchange-online`: tenants with auth kind,
certificate expiry - a warning when it is less than 30 days away -, the last import result, add / edit dialog with a
certificate upload, delete with confirmation, test, import of file tenants), tab "Settings" (groups, search, value source default / `.env` / panel, reset,
write-only secrets, validation errors per field, apply-when notes, unsaved-changes bar, LDAP check of a
login under the LDAP groups) and tab "Users & access" (role per local account, server list per user incl.
LDAP logins before their first login, admin-only servers, default access).

Emails table requirements:
- Columns (all can be shown/hidden and reordered; choice persisted in `localStorage`):
  time, host, queue id, from, to, subject, status, relay, client, SASL user, size, DSN, delay,
  message-id, service, nrcpt, DKIM, TLS. Defaults: time, host, from, to, subject, status, relay, client.
- Per-column filter inputs (contains / not contains / exact), status chips, host multi-select,
  date range with quick presets (last 1h / 24h / 7d), global "log lines" search.
- Click a cell value → add it as a filter. Sort by clicking a sortable column header.
- Pagination, page size, auto-refresh, "processing" banner (from `/api/process_check`).
- Share link: the URL query string mirrors the filters.
- Group by mail (2.8, toggle in the filter bar, off by default; preference `threads`, in the URL as `unique=1|0` only when
  it differs from the preference): the list asks for `unique=1`; a row whose `thread_size` > 1 has a `+N` button in a
  leading column that loads the other entries (`/api/related/<id>`) and shows them nested below it with the same columns
  (`aria-expanded`; `→` / `←` on a focused row expand / collapse, `←` on a nested row goes to its first entry).
- Drawer, "Message flow" (2.8; replaces 2.7's "Related messages"): the open entry and `/api/related/<id>` ordered by
  time as a route - client (of the first entry) -> each entry (host, service, time, status icon + colour) with the time
  since the previous one on the leg -> recipients (of the last entry, with status icons) and relay - plus a compact
  table of the same steps. Hover/focus marks the step in the route, the table and the message list behind the drawer;
  click opens it.
- Export to Excel (`.xlsx`, SheetJS): current page or all matching rows (up to `MAX_LIMIT`), visible
  columns only, in visible order; multi-recipient rows list recipients and relays joined with `, `.
  Optional second sheet "Recipients" with one row per recipient delivery.
- Locales: English (bundled, the fallback), Russian (upstream), Polish, German, French, Ukrainian (2.9); every language but English is its own chunk, loaded before the first render (`i18nReady`) or on switching. `tests/test_settings_i18n.py` checks that every locale has the keys, placeholders and tags of `en.json`.

## Security baseline (must hold after 2.0)

- No account management without a session (except `/api/setup` when there are zero accounts).
- Hashed passwords; no passwords in logs or API answers.
- LDAP: escape the username in the search filter; reject empty passwords (anonymous bind bypass). Referrals are
  never followed (that would send the service password to a host named by a server response); LDAP details
  (server names, DNs, AD sub-codes such as locked / expired) go to the server log, never to the login response.
- LDAP (2.2): `LDAP_CONNECT` may list several servers (spaces or commas), tried in order; the next one only when a
  server cannot be reached (`SERVER_DOWN`/`TIMEOUT`), never after a wrong password or an unknown user. The user is
  bound on the server that answered the search. `LDAP_USERNAME_ATTR` may list several attributes; the filter is
  `LDAP_SEARCHFILTER` per attribute, OR-ed, and exactly one entry must match. A login with `@` binds as the
  entry's `userPrincipalName` (else its DN); a plain login keeps the 1.x rule (`login@LDAP_USERNAME_DOMAIN_PART`,
  else the DN). `manage.py ldaptest <login>` / `run.sh ldaptest <login>` prints every step with hints.
- Refuse to run with the default/empty `SECRET_KEY`: generate a random one and persist it
  (`instance/secret_key`, shared by all workers) with a loud warning.
- Session cookie `HttpOnly`, `SameSite=Lax`, `Secure` when `SESSION_COOKIE_SECURE=true`.
- CSRF guard on state-changing requests (header + JSON content type).
- No raw HTML rendering of log data, subjects or user names in the UI (no `dangerouslySetInnerHTML`).
- User-supplied filter text is escaped before RethinkDB `match()`.
- Basic login throttling (per IP + login, in-memory).
- (2.8) Authorization on the server for every endpoint: admin endpoints check the role, data endpoints the host
  scope; secrets of the settings store are write-only (never returned or logged) and encrypted at rest.
- Docker: RethinkDB admin port bound to `127.0.0.1` by default.
- (2.10) API tokens: stored as SHA-256 only, shown once, compared in constant time, never logged (prefix only); the
  owner's role and server access are evaluated on every request; `/api/v1` and `/mcp` never read the session cookie;
  `/mcp` validates `Origin`; per-token rate limit.
