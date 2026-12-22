# Changes

This file covers the releases of this fork ([HanJammer/mta-log-parser](https://github.com/HanJammer/mta-log-parser)),
newest first, and below them the history of [drlight17/mta-log-parser](https://github.com/drlight17/mta-log-parser)
up to 1.8.5, the version the fork started from. The fork's 2.x line (React UI, JSON API, its own data model) is
independent of upstream's own 2.x releases: both lines grew separately from 1.8.5, their data models differ, and
the version numbers are not comparable.

## 2.11.1 – 2026-12-22

### Fixed
- The server picker ("All servers") read every entry of three indexes each time it was loaded: seconds on a large database, and past `QUERY_TIMEOUT` when several users opened the page at once. It now jumps from one value to the next and takes a few milliseconds whatever the number of messages; so do the server lists of the REST API, MCP and Administration > Users & access. (318,000 messages, database limited to 2 CPU cores: 4.7 s before, 0.02 s now; ten users at once: over 50 s before, 0.1 s now.)
- When the server list cannot be loaded, the picker says so and offers *Try again*; it used to repeat the slow query three more times and then showed "No servers known yet".
- When an automatic refresh of the message list fails, the rows already shown stay, with a notice above them; they used to be replaced by the error.

### Changed
- Faster statistics per recipient and relay (top recipients of all time in the same database: 14 s before, 4 s now) and faster text filters on sender and queue ID.

## 2.11.0 – 2026-12-17

### New
- **Sign in with Microsoft Entra ID** (OpenID Connect, authorization code flow with PKCE) for the users of one tenant: a "Sign in with Microsoft" button on the login page. Roles from an admin group and an operator group (object ID or display name, nested groups count), read through Microsoft Graph with application permissions (`User.Read.All`, `GroupMember.Read.All`) and checked again every `ROLE_RECHECK_MINUTES` for sessions and API / MCP tokens, like LDAP. Disabled or deleted users lose access at the next check. Settings group *Microsoft Entra ID* (`ENTRA_*`) with a check in the panel and `run.sh entratest [upn]`. Built from Microsoft's documentation; not yet tried against a real tenant. See README, *Microsoft Entra ID sign-in*.
- `AUTH_MODE` (auto, local, ldap, entra) chooses the login method; `auto` keeps the behaviour of earlier versions (LDAP when `LDAP_CONNECT` is set). Locked out: `run.sh settings set AUTH_MODE=auto`.

### Changed
- Entra ID users are identified by their object ID: server lists and API tokens follow the person, the user principal name is only shown. Administration > Users & access adds an Entra ID user by user principal name (looked up in Entra ID) before the first sign-in.
- With Entra ID, as with LDAP, there is no Accounts page and no password change; the password login answers `PASSWORD_LOGIN_DISABLED` while Entra ID is active, also when `LDAP_CONNECT` is still set.

## 2.10.2 – 2026-12-17

### Fixed
- Exchange Online: mail to a group or an alias showed the status "unknown" although the message trace says Resolved. Graph returns the statuses added to its enum later (Resolved, Recalled) as `unknownFutureValue` unless asked with `Prefer: include-unknown-enum-members`; MLP now asks, maps Resolved like Expanded (not a delivery of its own) and no longer reads such messages again and again. Messages saved before stay "unknown" until they are read again (within 2 days) or rebuilt.
- Administration > Exchange Online: "N header errors" now says what they were (no such mailbox / no permission) and shows the first error with a hint; they are mailboxes the headers could not be read from, not errors of the import.

## 2.10.1 – 2026-12-17

### New
- `run.sh settings set KEY=value [KEY=value ...]` (alias `change`) sets panel values from the shell, checked like in the panel and stored all or nothing; a secret named without a value is asked for without echo. Until now the command line could only list and reset them.

### Fixed
- LDAP roles through a Global Catalog (port 3268 / 3269): it has no members of global or domain local groups of other domains, so the users of such a role group got no role. `ldaptest` (and the LDAP check in the panel) now shows the type of each group and warns about this; the application log warns once per group. Fix it in the directory: make the group universal, or use a domain controller of its domain.

## 2.10.0 – 2026-12-17

### New
- REST API `/api/v1`, read-only, with API tokens: messages with every filter of the list, a message with its log lines, the route of a mail across servers, proxies and tenants, summary, timeline, top senders / recipients / relays, per server, delivery problems, possible spam campaigns, flows. OpenAPI 3.1 at `/api/v1/openapi.json` and an API documentation page in the UI with "try it". Off by default (`API_ENABLED`).
- MCP server `/mcp` (streamable HTTP; protocol 2026-07-28 and the 2025 versions) for AI agents such as Claude Code: 10 read-only tools (message search, message and route, delivery problems, top talkers, traffic, spam campaigns, flows, servers, who am I) and 3 prompts (debug delivery to a domain, investigate a spam campaign, explain a bounce). Off by default (`MCP_ENABLED`); `MCP_INCLUDE_LOG_LINES` keeps raw log lines away from the agent, `MCP_ALLOWED_ORIGINS` for browser-based clients.
- Personal API tokens (user menu > API tokens): REST API and/or MCP, expiry (`API_TOKEN_MAX_DAYS`), optionally only some of the user's servers; shown once, only a hash is stored; the owner's role and servers are checked again on every request; rate limit per token (`API_RATE_LIMIT`); operators may create tokens unless `API_OPERATORS_MAY_CREATE_TOKENS` is off.
- Administration > API & MCP: state of both switches, the addresses, a ready `claude mcp add` command, every user's tokens with revoke.
- `TRUSTED_PROXIES`: behind a reverse proxy the client's address is taken from `X-Forwarded-For` of the listed proxies only, so the login throttling counts every client on its own.
- Traefik example (`docker-compose.traefik.example.yaml`) next to the nginx one.

### Changed
- README: compared with upstream's current release (2.1.0), highlights and new screenshots; CHANGES.md reorganised (no strike-through, the fork's releases first).


## 2.9.0 – 2026-12-17

### New

- **Administration > Settings:** every setting in a web panel (grouped, searchable, showing where each value comes
  from - default, `.env` or the panel - and when it applies; validation; reset), stored in RethinkDB and applied
  without a restart. `.env` needs only the bootstrap values (secret key, database, paths). Secrets are encrypted and
  write-only; every change is logged with the administrator's login; `run.sh settings list|reset` is the way back.
  Descriptions in English, Polish and Russian.
- **Roles administrator / operator:** local accounts of earlier versions are administrators. LDAP roles come from
  groups set in the panel (`memberOf`, nested AD groups or a group search), checked again every
  `ROLE_RECHECK_MINUTES` and at once after a change; without groups every LDAP user stays administrator. Operators
  see the data only and change their own password from the user menu.
- **Per-server access:** every server or a list per user (LDAP logins also before their first login), servers for
  administrators only, a default access. Enforced by the server on every list, detail, related message, facet,
  statistic and flow graph; grouped messages count only the entries the user may see.
- **Administration > Exchange Online:** tenants managed in the panel. Client secret or certificate upload (PEM/PFX)
  kept encrypted and write-only; certificate subject, expiry (warning 30 days ahead) and `x5t#S256` thumbprint; the
  last import result per tenant; a **Test** button (the `exotest` check). `tenants.toml` still works: its tenants are
  listed read-only and can be copied into the panel with one click (a tenant in both places is taken from the
  panel). A tenant with imported entries cannot be renamed, so its import state and entries never split.
- **Flows view:** the log sources (mail servers, email-oauth2-proxy instances, Exchange Online tenants) as a live
  graph of the mail between them (same Message-ID). Line width = messages, colour and dashes = share not delivered,
  paths and counts on hover, a click opens the messages, zoom and pan, keyboard and screen reader support, a table of
  the same numbers. Refreshes with the list's auto-refresh; reads at most `FLOWS_MAX_DAYS` (31) days and the newest
  `FLOWS_MAX_DOCS` (50 000) entries, flagged when cut.
- The interface in German, French and Ukrainian too; every language but English is downloaded only when chosen.
- API: `/api/flows`, `/api/admin/settings`, `/api/admin/access`, `/api/admin/servers`, `/api/admin/ldap-test`,
  `/api/admin/exchange-online`.

### Changed

- `/api/login` and `/api/session` return the role; a user without a role gets `403 NO_ROLE`.

## 2.8.0 – 2026-12-17 (released together with 2.9.0)

### New

- **Exchange Online message headers** per tenant, off by default (`headers = true`, `Mail.ReadBasic.All`, may be
  limited to chosen mailboxes with RBAC for Applications): SPF, DKIM, DMARC and the spam verdict as a column (off by
  default) and in the message details, and the hops of the message (`Received`) as a table with the delay of each
  hop. Tried a few times per message; a missing permission is reported once per run.
- **Group messages:** every mail once in the list (its first entry), with "+N" to unfold its entries on other
  servers, proxies and tenants (also `?unique=1` in the API).
- **Message flow** in the message details: the way of the mail from the client through servers, proxies and tenants
  to the recipients, with the delay and status of each step.

### Changed

- The message flow replaces the related messages list of 2.7.

## 2.7.1 – 2026-12-17

### New

- Exchange Online: an occasional 401 (empty body) or 500/502/503/504 from Microsoft is tried once more (with a new
  token after a 401).
- The recipient column shows the status of each recipient when they ended differently (e.g. one of 22 still
  unknown), the worst first; the status message of an unknown message counts its recipients too.
- Postfix in a container logging through Docker's syslog driver (a syslog line inside a syslog line): the server is
  the container's log tag, the time the outer one.

### Fixed

- Exchange Online: a message to several recipients from outside the tenant was split into one entry per recipient
  (Exchange gives each its own trace id). Now one entry per message (same Message-ID and sender), with all its
  recipients, also when their records come in different reads; the entries of 2.7.0 are replaced on the first run.
- Exchange Online: Quarantined was shown as Rejected. New status `quarantined` (Quarantine; counted with rejected in
  the statistics).
- Exchange Online: every read went back to the oldest message still pending, so the whole day was read again and
  again. Messages not final yet (pending, getting status, details missing) are now read again in narrow windows every
  `EXCHANGE_ONLINE_REVISIT_MINUTES` (default 30, `EXCHANGE_ONLINE_MAX_REVISITS` per run) for two days.

## 2.7.0 – 2026-12-14

### New

- **Exchange Online tenants:** the message trace of any number of Microsoft 365 tenants (Microsoft Graph), each shown
  under its own name as the server - sender, recipients with their status, subject, Message-ID, size, client IP, and
  for failed, quarantined or spam-filtered recipients Exchange's processing events with the reason. Tenants in
  `exchange-online/tenants.toml`, sign-in with a client secret or a certificate (PEM or PFX) per tenant; read every
  `EXCHANGE_ONLINE_INTERVAL` minutes with an overlap, within Microsoft's request limits. Errors of one tenant never
  stop the mail log import or other tenants.
- `IMPORT_EXCHANGE_ONLINE=false` turns the Exchange Online import off at once (kill switch); `enabled = false` per
  tenant.
- `run.sh exotest [tenant]` checks the configuration, the sign-in and the last hour of message trace.
- **Related messages:** the message details list the same mail seen by other servers, proxies and tenants (same
  Message-ID; new index `message_key`, API `/api/related/<id>`).
- The import also runs without mail log files (Exchange Online only).

## 2.6.2 – 2026-12-10

### New

- The subject of messages sent through email-oauth2-proxy, also with the content kept out of its log: the patched
  proxy's new `--redact-content-keep-subject` logs the Subject header next to the Message-ID, and MLP reads it.

## 2.6.1 – 2026-12-10

### New

- A proxy restart closes its open sessions.

### Changed

- The service of email-oauth2-proxy entries is the proxy's name: its syslog program name (container log tag, without
  a trailing container id) or a name set in `OAUTH2_PROXY_NAMES` (`pattern=name`, e.g. one per Microsoft 365 tenant).

### Fixed

- Several proxies on one host were followed as one (sessions, duplicate lines and account errors mixed up).

## 2.6.0 – 2026-12-08

### New

- **Logs of email-oauth2-proxy** (`IMPORT_OAUTH2_PROXY`, default on): each SMTP transaction through the proxy becomes
  an entry (account, client, recipients with their replies, the provider's final reply as sent / deferred / bounced,
  Message-ID, size); refused logins (SMTP, IMAP, POP) and the proxy's OAuth account errors become rejected entries.
  Duplicate lines of a proxy in a container are dropped; message content is never stored; works with the incremental
  import.
- A patch for the proxy (`--redact-content`) keeps message content out of its debug log, see README.

## 2.5.2 – 2026-12-07

### New

- **Milter hand-off** (`MERGE_MILTER_HANDOFF`, default on): a reception a milter discarded (`milter-discard`, e.g.
  MailScanner in milter mode) is merged into the copy the milter injected again from the local host - one entry per
  mail, with the real client, SASL login, TLS and all log lines. Paired by the queue id in a logged Received header,
  else by Message-ID within an hour; also across import runs.
- The queue id filter also finds the reception's queue id (`handoff_queue_id`, shown in the message details).

### Changed

- Faster: `MAIL_LOG_TIMESTAMP_CONVERT` is ignored (a warning is logged). It formatted every log line time as text,
  several hundred times slower than the rest of the import, and in UTC instead of the time zone chosen in the UI.

### Fixed

- The incremental import kept messages dropped by a milter (`milter-discard`, end-of-message `milter-reject`) as
  unfinished for `PARSE_PENDING_DAYS`.

## 2.5.1 – 2026-12-07

### Changed

- Faster saving: messages are sent to RethinkDB as one JSON text per batch (`r.json`) instead of the driver's
  per-value query encoding - about 12x less CPU time while saving (on a day's log of 470,000 lines: 8 s -> 0.65 s);
  the stored documents are the same.

## 2.5.0 – 2026-12-07

### New

- **Import loop inside the container** every `PARSE_INTERVAL` minutes (no host cron job needed; same lock as the old
  cron line); compose runs the container with `init: true`.
- **Incremental import** `PARSE_REMEMBER_POSITION` (postfix): reads only new lines, recognises rotated, truncated and
  `.gz` files by content, completes messages that span runs; same documents as a full read.
- `PARSER_*_REGEX` overrides of the parser patterns (upstream's names); a bad pattern is logged and ignored.
- exim per-recipient deliveries (including routing defers/failures), worst-delivery status and relay.
- `EXCLUDE_GUI_COLUMNS`.

### Changed

- `LOG_TIMEZONE` defaults to the machine's zone (TZ, /etc/timezone, /etc/localtime).

### Fixed

- Duplicated or missing recipients on retries, and aliases carried over to later recipients (exim, postfix,
  sendmail).
- "Subject:" without a following space was not parsed.
- Security: Werkzeug 3.1.9.

## 2.4.0 – 2026-12-07

### New

- **Client names from reverse DNS** for clients logged as "unknown" (`RESOLVE_CLIENT_NAMES`, `RESOLVE_NETWORKS`,
  `DNS_SERVERS`), cached in the table `dns_cache`; shown with a "DNS" tag, filterable, in the export.
- Postfix long queue ids (`enable_long_queue_ids=yes`).
- A message dropped by a milter (`milter-discard:`) gets its sender, recipient and the reason.

### Changed

- Fork: the root `docker-compose.yaml` builds this repository (it used the upstream Docker Hub image); `upgrade.sh`
  pulls the code and rebuilds instead of pulling the upstream image; README and the footer link to this fork's source
  (AGPL) and say that its 2.x is independent of upstream 2.x.

## 2.3.0 – 2026-11-30

### New

- Failed SASL logins of smtpd are imported as rejected records with the client and the SASL user
  (`IMPORT_SASL_FAILURES`).

### Changed

- UI: a record without a sender shows its SASL login; a rejected record without a subject shows the reject reason.

### Fixed

- Top recipients and top relays counted hidden recipients (`HIDDEN_RECIPIENTS`); top senders listed an empty sender.
- Subjects folded over several header lines showed "?" between the parts (Postfix logs the line break as "?"); a
  subject cut off by Postfix showed the raw encoded text.

## 2.2.0 – 2026-11-26

### New

- LDAP: several servers in `LDAP_CONNECT` (failover when a server cannot be reached); login by any of several
  attributes (`LDAP_USERNAME_ATTR=sAMAccountName,userPrincipalName`).
- LDAP errors are logged with the step, the server, the server's own message (AD sub-codes, referral target, TLS
  errors) and a hint; `run.sh ldaptest <login>` checks the configuration step by step; the login page names the kind
  of LDAP failure.

### Fixed

- A login with @ was bound as `user@domain@domain`.

## 2.1.0 – 2026-11-16

### New

- `HIDDEN_RECIPIENTS`: recipients added to every message (archive / always_bcc copy) are left out of the recipient
  list, status and relay; failed hidden deliveries are noted in the status message.
- SRS-rewritten senders (`SRS0=`/`SRS1=`) are shown as the original sender; the SRS address is kept in `srs_from`
  (`DECODE_SRS`).

### Changed

- UI: every recipient and relay listed in the table cell instead of the first one and +N (setting "Show all
  recipients and relays").

## 2.0.0 – 2026-11-16

The first release of the fork, built for [upstream issue #30](https://github.com/drlight17/mta-log-parser/issues/30).

### New

- Server (`host`) of every message from the syslog header; the message ID is now `<server>:<queue_id>`; several log
  files / globs / `.gz` in `MAIL_LOG_FILENAME`; `MAIL_HOST_NAME` fallback.
- Postfix fields `client`, `sasl_method`, `sasl_username`, `service`, `dsn`, `delay`, `delays`, `nrcpt`, `dkim`,
  `tls`, `multiple` and per recipient `recipients[]` (to, orig_to, status, relay, dsn, delay, time); relay parsing for
  `relay=none` and LMTP.
- NOQUEUE rejects imported.
- JSON API (`/api/session`, `/api/login`, `/api/setup`, `/api/users`, `/api/emails` with any number of filters,
  `/api/emails/<id>`, `/api/facets`, `/api/stats` with top relays, per server and timeline).
- New single-page web UI (React): column chooser, per-column filters, click-to-filter, status chips, server picker,
  message drawer with recipients and log lines, statistics, dark/light theme, English/Polish/Russian.
- Excel export of the visible columns, current page or all matching rows, optional recipients sheet.
- Security: hashed passwords (legacy rows upgraded at login), session expiry and invalidation, CSRF guard, login
  throttling, CSP and security headers, literal (escaped) filters, validated sort fields, query timeouts.
- Tests (pytest) for the parser, importer and API; synthetic demo log generator `tools/gen_demo_log.py`.

### Changed

- Message status = the worst recipient delivery instead of `multiple` (`LEGACY_MULTIPLE_STATUS=true` for the old
  behaviour); the message relay prefers network deliveries over local/LMTP copies.
- Postfix fields are taken only from the matching line type (no forging through the Subject header).
- Faster: RFC 3339 / BSD timestamp parsing, batched upserts, no per-message get + update.
- Docker: Python 3.12, non-root container, read-only log mount, RethinkDB admin on 127.0.0.1, allow-list
  `.dockerignore`, `RETHINK_USER`/`RETHINK_PASSWORD`.

### Fixed

- Security: account management required no login; plaintext passwords (stored, logged, returned by `/api/auth`);
  LDAP filter injection and anonymous bind with an empty password; default `SECRET_KEY`; reflected XSS through the
  search URL parameter; RethinkDB admin UI exposed. See README "Security".
- The importer retried forever on some log lines and kept the lock file; unbound variables (exim bounces, lines
  without a date, local orig_to, Exchange events/size); base64 subject padding; housekeeping time zone;
  `HOUSEKEEPING_DAYS=0` deleted everything.
- One shared RethinkDB connection failed all requests when one was cancelled; now one connection per request with a
  small pool.

---

## Before the fork: drlight17/mta-log-parser up to 1.8.5

The history of [drlight17/mta-log-parser](https://github.com/drlight17/mta-log-parser) (which continues the
[Privex postfix log parser](https://github.com/Privex/postfix-parser)) up to 1.8.5, the version this fork started
from, as upstream wrote it. Upstream later released its own 2.0.0 and 2.1.0 (a Vue UI line of its own); they are not
part of this history, see [upstream's CHANGES](https://github.com/drlight17/mta-log-parser/blob/master/CHANGES.md).

### Upstream roadmap at the time of the fork

The "Unreleased" list at the top of upstream's 1.8.5 changelog, with what this fork has done since:

- replace momentjs with day.js or luxon (?) - the fork's React UI (2.0) does not use moment.js
- make mailcow PR to integrate into
- remove python privex helpers code (?)
- save settings into cookies (for firefox private window mainly) + accept cookies modal (?)
- fix dropdown update if use fomantic ui div based dropdown - the fork's React UI (2.0) no longer uses Fomantic UI
- upgrade procedure from GUI (?) if decided to do so use [this manual](https://stackoverflow.com/questions/32163955/how-to-run-shell-script-on-host-from-docker-container/63719458#63719458)
- minify - the fork's web UI (2.0) is a minified Vite build
- add multiple simultanious text filters (with and/or concatenator) - partly: the fork (2.0) takes any number of
  column filters at once, combined with AND (no OR)
- MS Exchange multiple mail_to processing
- [fix of non-dockerizeed deploy issue](https://github.com/drlight17/mta-log-parser/issues/10)
- provide variables in .env for user defined parser regexps override - done in the fork's 2.5.0 (`PARSER_*_REGEX`)
- parse log file from the new lines since last parsing - done in the fork's 2.5.0 as the incremental import
  (`PARSE_REMEMBER_POSITION`, postfix)

### 1.8.5 – 2026-02-16
- BUG: dependabot security alert fix
- BUG: install Python packages system-wide instead of virtualenv ([pr#26](https://github.com/drlight17/mta-log-parser/pull/26))
- BUG: wrong vertical popup alias offset in case after email details modal, do forced body height: max-content in css
- GUI: add ability to hide navi or to make in without label to fit in mobile narrow width window
- BUG: on multiple recipient click number goes to filter
- BUG: tips permanently hidden remove summary details tags
- NEW: donate icon in footer

### 1.8.4 – 2025-02-17
- GUI: add ability to config gui max log show interval (now it is 3 days) by .env variable
- BUG: gui add non-breaking space ( ) instead of space in multiple recipients row between number and recipient
- BUG: add flex-wrap: nowrap; to .multiple_with_aliases .multiple_mailtos to create proper vertical column of recipients in #mail_to_details
- BUG: mobile narrow gui users edit page fix
- BUG: add error handler for overlimit query (if query output is overlimit RETHINK_ARR_LIMIT env var)
- GUI: add ability to turn off gui parser operating block (by .env variable)
- GUI: remove > [...] in tips modal
- dependabot security fix (python 3.9, quart 0.20.0, werkzeug 3.0.6)
- BUG: in user edit menu changing gui settings cause infinite loading circle
- BUG: add ability to set length of date string in log file to extract timestamp (by .env variable)

### 1.8.3 – 2024-07-12
- BUG: multipe recipients view in mobile narrow gui
- BUG: block also autorefresh in case of GUI blocking while parsing
- BUG: parser wrong recognize as multiple mail_to the following exim example
- BUG: parser exim no relay and client ip addresses examples
- BUG: parsing exim(only alias as rcpt in example)/postfix(only rcpt as rcpt in example) , with multiple rcpt it works as expected - maybe some algorithm issue
- mobile GUI: make swipe less sensitive
- mobile GUI BUG: dont swipe in log_lines details area
- mobile GUI BUG: title of hidden helper z-index blocks navigation and dont fit narrow width devices
- mobile GUI: stats titles dont fit (visually blocks by refresh button)
- add desciption for "Save filters" option with info about full unblocking dates range  if turned on
- BUG: "Index `timestamp` was not found on table `maildata.sent_mail` in..." error handle if not index found
- BUG: [issue 14](https://github.com/drlight17/mta-log-parser/issues/14)

### 1.8.2 – 2024-06-03
- some GUI styling fixes
- don't update rows in table while parsing is running (cause multiple recipients with wrong status) - block page update while parsing is running by env variable
- BUG: mailto splitting process issue

### 1.8.1 – 2024-05-27
- BUG: exim multiple mail_to parsing fix
- add number of days to overall stats title (from housekeeping var)
- BUG: version check comparision fix
- copyright year add
- add static versioning
- BUG: email details modal -> subject - sometimes colored as status

### 1.8 – 2024-05-26
- [SECURITY: werkzeug debugger vulnerable](https://github.com/drlight17/mta-log-parser/security/dependabot/3)
- parse exim mail_to in milter reject case (rspamd for example), add prepare info to README
- aliases parsing for exim in multiple recipients emails
- BUG: stats for log_lines filter apply fix
- parse relay and client port in exim
- [BUG: postfix rejected lines with NOQUEUE become one db record with multiple status](https://github.com/drlight17/mta-log-parser/issues/13)
- BUG: exim parser for log_selector= +all
- replace CDN js libraries to local
- styling of long subject column
- auto scroll to the top on email details modal when swipe left/right

### 1.7.1 – 2024-03-25
- BUG: Unhandled error during execution of scheduler flush. This is likely a Vue internals bug
- BUG: exit button overflow in mobile view
- multiple mailto added index number
- BUG: not all recipients appear in mail_to column if big newsletter (exim example qid 1rnZID-00DxLS-G1) --- main.py:257 ??
- improve GUI for many recipients - scroll with max-height
- remove TLS from non TLS text

### 1.7 – 2024-03-22
- click arrows for modal view to get first and last message correspondly
- BUG: loading on top sometimes
- home and end key bindings for modal view to get first and last message respectively
- sort icon to the same shevrons as main menu gui show/hide buttons
- BUG: vertical scroll of modals by arrow keys
- TLS + status in the email details
- bigger bars and fonts for top charts
- main menu buttons border
- turn off blur by default for mobile devices (use is_mobile var)
- move settings and tips to modal menus
- change "Hide" to cross (times icon), cross (times icon) to eye icon, add Hide title, change clear exclude slash eye icon to trash alternate icon (or group two icons like [this](https://fomantic-ui.com/elements/icon.html#icons))
- multiple mail_to save as array
- remake multiple filtered stats
- remake multiple filtered emails and details view (TEST in different MTA!!!)
- remake addFilterLink for multiple (TEST in different MTA!!!)
- BUG: unknown with all recipients in exchange top 10 recipients stats
- BUG: trim comma in exchange recipients
- BUG: swipes pass 6 email instead of 1
- BUG: context menu is on the left (Macbook)
- BUG: multiple with no aliases link on the parent TD
- optimize and fix mail_to querie with and without not(!)
- show stats context menu with no data
- BUG: use stats context menu in mobile view
- make stats bars more thick in mobile view
- add tips about stats context menu (long press and right click)
- BUG: vertical scroll mobile view jump to top (modal details)
- BUG: change multiple li to span to fix overflow and hover effects
- add postfix orig_to (alias) to multiple mail_to li list (in brackets after to)
- BUG: email list and detail alias appearance (details look awful)
- BUG: fix stats top mail_to_alias appearance
- stats context menu max height with scroll for many hiddens + place context menu to the left from cursor
- mobile multiple view aliases in one row (hover effect must be fixed)
- BUG: emails list multiple overflow view
- BUG: prevent vertical scrolling when swiping left and right (modal details)
- BUG: prevent swipe when swiping log_lines in (modal details)
- BUG: fix postfix mail_to multiple regex (with orig_to)
- hidden addresses stats indicator
- show slow log_lines queries attention after choosing this filter (notie)
- BUG: emails list width is wider then other gui blocks with editable column width turned on
- BUG: fix stat cached over hover details

### 1.6 – 2024-03-02
- use more then one CPU core when parsing (moment timestamp convert of related logs is variable)
- add ability to exclude some addresses from the TOP charts (frontend gui cookies + backend permanent using settings)
- add stats cached text background for better readability
- show all currently excluded in gui (backend in tips, frontend in gui)
- BUG: currently excluded unknown list fix
- BUG: fix currently excluded context menu (right click) doesn't appear in mobile view
- clear all currently excluded from cookies button
- BUG: exclude unknown
- add not (!) to text filters
- BUG: fix not(!) appearance in mobile mode
- BUGs with all stats after not(!) were added
- process sharelink, save and restore not (!) parameter value and from link
- BUG: stats_app is not defined
- fix "invalid data" in cached stats after cookie clear (replace with error text or copy last date to browser localstorage to use it in this case)
- [security fix](https://github.com/drlight17/mta-log-parser/security/dependabot/1)
- closed graphs and settings/tips by default

### 1.5.5 – 2023-10-23
- BUG: auto turn on "save filters" on every link come even without paramaters
- BUG: not active pages buttons
- localize statuses in table
- localize statuses in stats
- BUG: invalid date in watermarks in some conditions (clear_cookies wrong usage, try drop new logs to docker)
- optimize cleanup rethinkdb query with between

### 1.5.4 – 2023-10-15
- save incoming URL if not authorized to get to this URL after authorization
- widths of footer and main wrapper are now 100%
- fix of filter buttons in responsive mode
- LDAP version override function (for errors like "Operation unavailable without authentication")

### 1.5.3 – 2023-10-12
- share link
- fix order by share_link (call get_URL_params in proper place)
- dont fetch all statuses in filtered_pie if status is in the filter + get all statuses from emails response to form filtered_pie
- fix api error loading hide
- fix invalid date in lt

### 1.5.2 – 2023-10-05
- remove arrow key binding after modal close
- filter on stats click
- auto refresh must change timestamp_lt
- fix maximum call stack size exceeded when draw_donut is called

### 1.5.1 – 2023-10-03
- exim mail_from parser improvement
- quart + werkzeug versions pip fix
- filter notie message doubling fix

### 1.5 – 2023-10-02
- BUG: exim regexp for qid sometimes no mail_from match!
- use between instead of filter in emails api
- add buttons to manually refresh stats
- add timestamps of stats cookies to charts (watermark)
- exported name with date
- stats refresh animation
- notie warning about not filled dates with stay (when filters set to true)
- cache all charts until filters change (compare localStorage filters values with current vue vars values)
- apply current date filter to top_senders and top_recipients (between hack)
- force clear cookie before show filtered stats
- deal with stats visibility and run draw charts
- fix of fetch errors in main_app.js
- reconnection to rethinkdb if disconnected in case of multiple refreshes with heavy queries

### 1.4 – 2023-09-24
- summaries and graphs for period and overall:
- rethinkdb query for overall_pie (statuses %)
- rethinkdb query for filtered_pie (statuses %)
- rethinkdb query for filtered_throughoutput (top senders, top recipients)
- fix of refresh positioning of view (because of hidable GUI blocks)
- fix of wrong titles for multiple recipients filter links
- no data for bar charts
- force local storage, session and cookies clear after upgrade
- search button for text filter instead of watcher
- export to xlsx file (table) (?)
- ldap auth
- add selfsigned ca cert append in Dockerfile for TLS connections i.e. LDAPS
- BUG: dont run emails query on the auth page

### 1.3.1 – 2023-09-14
- add new universal datetime extractor (datefinder) for parser

### 1.3 – 2023-09-12
- mobile swipes in message details
- small css modal arrows fix
- BUG: swipes stays after modal closed
- multi-user access: create/edit/delete accounts gui, first-time access registration gui
- BUG: no notie notification if created from auth menu
- use another page edit and delete form instead of modal - troubles with multiple forms and submits
- BUG: almost empty this.settings on auth page => no dark theme, modal prefs and so on
- force logout if current logged in user account were deleted

### 1.2.1 – 2023-09-01
- improve modal arrows height sticky

### 1.2 – 2023-08-30
- multiple recipients localization 
- modal arrows to open next and previous message details
- bind arrow keys for modal left and right arrows
- initial MS Exchange server csv log file support
- BUG: cloning of #update_available while refreshed
- BUG: no #update_available if nothing found (with refresh)

### 1.1.7.5 – 2023-08-23
- log_lines timestamp format must match current GUI timestamp format
- update available message in footer
- rethinkdb array_limit set in .env

### 1.1.7.4 – 2023-08-22
- BUG: error while search mail_to in last version with exim
- open/hide button for tips and user settings
- refresh rotation animation only in the moment of refresh

### 1.1.7.3 – 2023-08-19
- BUG: postfix queue ID length may not be equal to 10 symbols
- BUG: exim wrong parsing mail_to for some bounces
- add DLR developed logo in footer

### 1.1.7.2 – 2023-07-28
- BUG: log_lines filter outputs the same id emails (only exim?)
- BUG: dark mode filling text search with black font color instead of white
- add TLS encrypted connection icon to message status (maybe TLS info on icon hover?)

### 1.1.7.1 – 2023-07-22
- fix #filter-email coloring in all modes and with resetfilters button
- loading circle after full page reload in dark mode
- wrong row coloring if there are status keywords in table tds
- fix link line color in dark mode

### 1.1.7 – 2023-07-20
- "before refresh" timer in GUI
- dont show loading circle when autorefresh
- force add domain from URL to the titles, if nothing else is filled in .env file
- docker update procedure description in README

### 1.1.6.1 – 2023-07-19
- default_period GUI minutes after 60 to hours and after 1440 to days
- some gui and tips polish
- dirty waits (like in setDark() for 1000 ms) replace with waitForElm or remove waits
- build docker image and place it to docker hub

### 1.1.5 – 2023-07-17
- dark theme mode (use inverted class for ui elements)
- optimize table colored_rows for dark mode
- default dark mode from the browser
- api error darkmode
- save dark mode at login screen
- dark css for hide table header button in mobile view
- toggleLoading show on locale change
- optimization of log_lines and mail_to query filters so threr is no need for the forced 24 hours time period

### 1.1.4 – 2023-07-07
- gui autorefresh 0 value as "no autorefresh"
- to fix log_lines filter 1 min timeout (504 error) by forced apply time period (in frontend)
- to fix mail_to filter in postfix
- padding to the cells in table resizable mode

### 1.1.3 – 2023-06-07
- tail realtime parsing mode + gui autorefresh (with config seconds)
- fix refresh undefined time on login page
- add mail_domain variable to env for the site title (or fetch from the current URL)
- replace input type numbers to range to prevent wrong values
- no table found exception process
- check that nothing found function added
- update log file in docker if rotated
- css hover cell link effect
- nginx rewrite static remove

### 1.1.2 – 2023-05-28
- exclude-marquee remove
- fix broken colResizable
- save filters turn off must apply current last minutes!
- loading circle during api call and request waiting
- fix focus to password input on login load
- fix of emails page if localStorage is empty (force reload page on error like "Cannot read properties of undefined (reading 'log_out')")
- fix wrong text search filter if reload button is clicked
- fix of notie z-index in firefox (under loading modal)
- fix not parsed statuses (unknown status?) for postfix
- on row click instead of show button
- make new refresh button
- fix settings show when reload with no locale loaded

### 1.1.0
- parser cuts the 1st symbol in queue ID (E6E6462414 instead of EE6E6462414 for example)
- add message subject to the parser and GUI
- add message size to the parser and GUI
- log rotation configuration
- calendar js date picker for Older than and Newer than
- add sticky-headers
- add more statuses to parser and GUI (reject, milter-reject)
- add last page, first page buttons to GUI
- add sort columns
- make docker container
- add saving of current filter for page reload (use local storage as user settings)
- add up button
- button to turn on/off blur modal effect
- create logo and favicon
- sort css
- add icons for statuses
- add status styling gui tumbler
- remove marquee in mobile mode
- loading modal instead of div above table
- add other popular MTA support (parser.py + settings.py + .env)
- EXIM: multiple recipients + multiple statuses + multiple relays parsing, processing and output
- add log lines search filter (for multiple recipients)
- SENDMAIL:
- add * to search filters on backend
- fix pagination calculation
- refactor sticky related stuff
- fix parse of relay and client if without ip address "\[x.x.x.x\]"
- add gui table columns resize switcher
- port from vue2 to vue3, fix next bugs
- pager doesn't work
- reset button doesn't work
- no logo shown
- add locale support: + env var for datetime format (to sync datepicker format with webui.py)
- addFilterLink() locale support
- fetch supported locales based on /static/locales folder using python flask and send them to template
- Current browser locale not supported message to notie (row 194)
- fix modal close button position in wide width window
- 500 ms delay for loading circle
- api_error locale handling
- get from browser
- calendar localization based on locale
- fallback locale if browser locale is not in supported locales
- replace "postfixparser" folder and code with "mlp"
- rename to mta log parser
- errors if js modules didn't load
- no results message if no rows returned
- fix broken colResizable
- fix calendar not working
- focus to password input on login page
- login page
- notie
- backend login messages replace with notie
- fix right click to reset column widths
- save lang JSON into localStorage for cache (faster page reloads)
- make placeholders or hide all page content while loading and default language fallback if no localization for element found
- fix no messages on login page (errors, warns, info)
- format datetime inputs with datetimeformat from .env
- fix narrow columns widths (status, dates, IDs) to some percentages with resizable columns off
- filter autofill on click at cells according to its type (timestamp fills date, queue id fills text queue id etc.)
- sticky header gui switcher
- cleanup from tablesorter

### 1.0.0
- page goes to top when refresh without colResize
- save sticky header state in localStorage
- fix append icons to statuses on refresh button with tablesort off
- sort by all found rows instead of current page only
- permanent refresh in mobile mode when text inputs are in focus
- add show/hide thead in mobile mode
- add gui option show logs from last N minutes + env default_value for this
- styling table in modal (+ marquee)
- forbid special symbols (?, / and so on) in text search input
- remaining window height if strong filter is applied (also this happen when maximum results per page is small) - recalc windows height on loadEmails()
- fix page goes to top when loadEmails() is called
- firefox dont support css resize on th and tables (maybe try https://mottie.github.io/tablesorter/docs/example-widget-resizable.html)
- fix loading goes to the top and wrong modal conversion after show details clicks and call any loadEmails()
- firefox overflow hidden css fix (it has no support for :has selector since 103)
- reset date filters and all filters buttons

