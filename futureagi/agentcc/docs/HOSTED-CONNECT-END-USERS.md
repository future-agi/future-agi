# Hosted connect for an app's own end users

Status: design record for gateway-connectors-2197. Built: the principal, link
record, mint endpoint and hosted start page (slice 1); an end user completing a
connection, with the backend's confirmation (slice 2); the gateway acting for
an end user (slice 3); listing and revoking an organization's end-user
connections (slice 4). Out of scope is named at the end.

## Problem

A per-user MCP server (`credential.mode: per_user`) acts as the person who made
the call. Today that person must be a Future AGI user: the gateway's typed
`auth_required` answer carries a link sealed under the state codec's `connect`
purpose (`agentcc-gateway/internal/mcp/credentials/connect.go`), and its start
page sends the browser to the console, which requires that user's own sign-in
(`services/mcp_upstream_oauth.py`, `_user_start`). A customer's own end users
are not Future AGI users, so they cannot connect an account. Pipedream Connect
(`external_user_id`) and Composio (`user_id`) solve this with a link the
developer's backend mints for one of its end users; this record does the same.

## 1. Principal

An end user is the pair `(organization, external_user_id)`.

- `external_user_id` is opaque to us: 1-128 characters of `[A-Za-z0-9._:@-]`.
  It is the developer's own id for their user. We never parse, normalize or
  case-fold it.
- It is asserted only by a server-side org API key (`X-Api-Key` and
  `X-Secret-Key`, an `OrgApiKey` of type `user` held by an Owner or Admin of
  the organization). It is never a Future AGI `User`, never a membership, and
  never derived from a browser session.
- Storage: `AgentccEndUser` (`agentcc_end_user`), unique on
  `(organization, external_user_id)`. It has no foreign key to `User`, so no
  query keyed on a person can return an end user's row and vice versa.
- Credentials: an end user's upstream tokens are vault rows
  (`AgentccMCPCredential`) with a NEW scope `end_user` and an `end_user`
  foreign key; `user` stays NULL. The existing `user` scope requires a `User`
  and the `shared` scope names neither, so the three never overlap. Every
  existing per-user query filters `scope=user` and therefore never sees them.
- Gateway sealed Redis key (`credentials.Key`, `mtok:{<org>}:<slot>:<server>`):
  `Key` carries `EndUserID string`. Its slot is `eu:` + `external_user_id`.
  A Future AGI user's slot is its UUID (no `:`), the shared slot is `#shared`
  (`#` is outside the end-user alphabet), so no slot can name another kind.
  The `eu:` slot does put a `:` inside the user field, contrary to the
  invariant in gateway `credentials/cache.go` (lines 38-44) that fields hold
  no `:`. The key stays unambiguous only because the org is wrapped in braces
  and server ids exclude `:`, so the slot is everything between the org's
  `}:` and the last `:`. Any change that lets a server id contain `:`, or
  drops the braces, must first move the end-user slot to a separator outside
  every field's alphabet.
  `Key.valid` checks `EndUserID` against the end-user alphabet and requires
  exactly one of `UserID`, `EndUserID` or `Shared`.
  The sealed value's AAD already binds the full key, so a token sealed for an
  end user never opens as a person's or as the org's, and the reverse.
- Revocation: `DELETE /agentcc/end-users/<id>/accounts/` marks the end user's
  vault rows revoked and calls the existing gateway purge with the end-user
  slot. Revoking a Future AGI user (membership removal, Disconnect) never
  touches `end_user` rows; deleting the organization cascades to both.

## 2. Mint

`POST /agentcc/connect-links/`, authenticated by an org API key only. A browser
session (bearer access token) is refused 403 even for an Owner, because a
session is a person and the end user is not that person.

Body `{external_user_id, server_id, return_url, success_redirect_uri?}`.
Answer 201 `{url, expires_at, link_id}`.

- `server_id` must be one of the org's visible servers whose credential mode is
  `per_user` and that the catalogue serves (`per_user_server_url`); anything
  else is 400 `server_not_addable`, with no detail about why.
- `success_redirect_uri` must equal (scheme, host, port and path; no userinfo,
  no fragment) one entry of the org's allow-list
  (`AgentccHostedConnectSettings.success_redirect_uris`). With no allow-list,
  every redirect is refused 400 and the hosted page ends on its own page.
- `return_url` is where the hosted page sends the browser that opens the link,
  carrying the connect proof (section 3). It is a redirect target, so it is
  allow-listed by ORIGIN: its scheme, host and port must equal, exactly, one
  origin the organization registered (`AgentccHostedConnectSettings.
return_origins`, set through `PUT /agentcc/hosted-connect-settings/` with an
  Owner's or Admin's org API key; `GET` reads it). Only `https` origins are
  registered or accepted: the base allows no loopback exception elsewhere, so
  there is none here. A `return_url` is refused with 400 `return_url_not_allowed`,
  before any link or proof exists, when it is longer than 2048 characters,
  is not an absolute `https://` URL (so `//host`, `javascript:` and `data:` are
  out), has userinfo, a fragment, a backslash, whitespace or a control
  character, or names an origin that is not registered (including a different
  port, a different scheme or a longer host that merely starts with a
  registered one). An organization with no registered origin cannot mint.
  The url is stored on the link.
- The link is a row `AgentccEndUserConnectLink` plus a token sealed with the
  existing state codec (same layout, HKDF salt and AES-256-GCM as the gateway's
  `statecodec.go`, keyed on `AGENTCC_MCP_DJANGO_SECRET`) under the NEW purpose
  `end_user_connect`. The purpose is in both the HKDF info and the AAD, so a
  `connect` binding never opens as an end-user link, nor the reverse. Payload:
  `{v: 1, org_id, link_id, server_id, external_user_id}`. TTL 10 minutes, the
  same as `ConnectBindingTTL`.
- `url` is `<API base>/agentcc/hosted-connect/<org_id>/start/?link=<sealed>`.
- Rate limit: at most `MINT_LIMIT_PER_MINUTE` (60) links per organization in
  any rolling minute, counted from the link table under the org lock, so it
  holds across workers without a cache. Over it: 429 with `Retry-After`.

### App profile

The same `PUT /agentcc/hosted-connect-settings/` takes an optional `"app"`:
`{"website", "logo_png", "terms_url", "privacy_url"}`, every key optional
(null or "" is not set). The object replaces the stored profile; with no
`"app"` the profile stays as stored; `null` or `{}` clears it. `GET` answers
`"app": {"website", "terms_url", "privacy_url", "has_logo"}` and never echoes
the logo. Any refusal is 400 `app_profile_invalid` with nothing stored (an
unknown key in `"app"`, like one at the top level, is a 400 validation error):

- the URLs are absolute `https` URLs of at most 2048 printable ASCII URL
  characters, with no userinfo and no fragment, on a public DNS name: not
  localhost, not an IP address in any spelling, and not the deployment's own
  callback, API or console host (or a name under one of them);
- `logo_png` is base64 (optionally a `data:image/png;base64,` URL) of one
  whole PNG, at most 64 KiB: the signature, IHDR first, every chunk's CRC
  right, nothing after IEND, 16 to 1024 pixels on each side.

No migration: the profile is one tagged object `{"kind": "app_profile", ...}`
in the settings row's `return_origins` array, and every reader of the
origins keeps only its strings. Setting the origins keeps the profile and
setting the profile keeps the origins.

The app's own client (`app_client_metadata`, registered by DCR or published
as CIMD) takes `client_uri` from the website only (no website, no
`client_uri`: never a return origin or a host of ours), `tos_uri` and
`policy_uri` from the pages, and `logo_uri` from the logo, served at
`/connect/app-logo/<signed>.png` on the callback host (`image/png`,
`nosniff`, `default-src 'none'; sandbox`, cached an hour). The signed URL
names a digest of the logo, so a new logo has a new URL (the old one answers 404) and new metadata, and the registered client is registered again like
after a rename. With no logo, `logo_uri` stays the monogram mark.

## 3. Hosted page

`/agentcc/hosted-connect/<org_id>/start/` needs no Future AGI sign-in and
runs no authenticator. A link is valid only when ALL hold: it opens under
`end_user_connect`, has not expired, names the org in the path, its row exists
for that org, server and end user, the row is unused and unexpired, and the
server is still a per-user server of the org.

- `GET ?link=` checks the link and writes nothing; it answers 200 with a
  Continue button (a form that POSTs the link back). Link scanners, chat
  unfurlers and prefetch only GET, so they cannot use a link up.
- `POST` (`link` in the form; the sealed link is the form's CSRF token, since
  there is no session to forge) checks again, then consumes the row with a
  conditional UPDATE on `used_at IS NULL`, so two racing posts cannot both
  win, and sets a `__Host-` cookie (Secure, HttpOnly, SameSite=Lax) whose
  hash is stored on the row.

Forwarded links (account-linking CSRF): a link is bound to the browser that
consumes it, not to a person. If someone forwards their link, the recipient
would connect THEIR upstream account under the sender's `external_user_id`.
Both GET and POST therefore name the organization (its display name, else its
name, HTML-escaped) and warn: continue only if you started this from that
organization yourself; if someone sent you the link, close the page. The
warning alone is not sufficient, so a connection completes only after the
developer's backend confirms it (below).

Connect proof (browser to developer): the confirm must come from the browser
that opened the link, not merely from someone who knows the link id. When the
`POST` above consumes the link, it also issues ONE proof to that same browser:
a random value of at least 256 bits, valid for 5 minutes. Only its SHA-256 is
stored on the link (`proof_hash`, `proof_expires_at`; `proof_spent_at` marks
the spend), in the same conditional UPDATE that consumes the link, so a link
opens once and issues its proof once; a second open is the one refusal and
issues nothing. The page answers 303 to the link's `return_url` with the proof
in the URL FRAGMENT, `#link_id=<id>&connect_proof=<proof>`: a fragment is not
sent in requests, so the proof reaches no server log and no `Referer`. The
query string never carries it. The response is `Cache-Control: no-store` and
`Referrer-Policy: no-referrer` and sets the `__Host-` cookie as before.

Confirm: the developer's frontend, in that same browser and under its end
user's own app session, reads the fragment and gives `link_id` and
`connect_proof` to the developer's backend, which confirms only for the user
it has signed in: `POST /agentcc/connect-links/<link_id>/confirm/` with an org
API key and `{external_user_id, connect_proof}`. The confirm matches only this
organization's link, for that `external_user_id`, that a browser has opened
and that has neither expired nor connected, and whose stored proof hash equals
the hash of `connect_proof` (constant-time compare), unspent and unexpired. On
success the proof is spent and the link confirmed, in one conditional UPDATE.
A missing, wrong, expired, reused or other link's proof answers 404 and changes
nothing. A repeated confirm with the spent proof is refused too.
The OAuth callback refuses an unconfirmed link (`confirm_required`).

Why this closes the account-linking CSRF: an attacker who mints a link for
their own end user X and sends the URL to a victim cannot confirm for X. The
victim's browser opens the link, so the proof is delivered to the victim's
browser, to the developer's app, where the victim is signed in as the victim.
The victim's frontend hands it to the developer's backend for the victim's own
`external_user_id`, which is not X, so the confirm is refused; the attacker
never sees the proof (it is in a fragment, never in a request) and cannot
produce it. The `return_url` allow-list stops the same URL being used to send
the proof to an attacker's origin.

After the proof is handed over, the developer's frontend sends the browser to
`/agentcc/hosted-connect/<org_id>/<link_id>/continue/` (a `GET` shows the
Continue button and writes nothing; it needs the opening cookie).

Continue: the page's form (the same page a `GET` of that path shows) posts to
`/agentcc/hosted-connect/<org_id>/<link_id>/continue/`. It needs the cookie
the opening set (the browser whose hash is stored on the row), and starts the
upstream OAuth connect for the end user, redirecting to the vendor's
authorization page. The continue route writes nothing for any other browser
and answers the one refusal.

Access logs: the GET carries the sealed link in `?link=`, so proxies and the
web server in front of this route must strip or redact the `link` query
parameter from access logs. The form posts to the path alone (an explicit
`action` without the query string), so the POST never repeats it.

Preview flag: `AGENTCC_HOSTED_CONNECT_PREVIEW` gates the mint, confirm, start,
continue, settings and the section 5 routes. The confirm is bound to the
opening browser, so the flag is on when it is unset. When set, only the value
`true` keeps it on, read without regard to letter case and with surrounding
spaces ignored (`TRUE` and `true` are on). Any other value (including empty,
`false`, `0`) turns it off: every route answers 404 before
authentication and writes nothing. Deployments that must not expose hosted
connect set it explicitly.

Every failure answers the same 403 body (`link_invalid`, "This connect link is
not valid or has expired."), so a caller cannot tell expired from reused from
tampered from another org's.

Abuse controls: single use; 10 minute expiry; per-org mint rate limit; CSRF
state binding (the OAuth start requires the cookie whose hash is on the
consumed row, and the OAuth `state` row references the link and the end
user); backend confirmation, bound to the opening browser by a one-time proof,
before a connection completes; the link is spent
before the code exchange, so a failed exchange needs a new link and a link is
never replayed; no open
redirect (only allow-listed exact URLs, chosen at mint by the developer's
backend, never from page input); the page is `no-store`, `no-referrer`,
`frame-ancestors 'none'`.

The connect is the existing upstream connect (`mcp_upstream_oauth`:
`start_end_user`, `_begin`, `discover`, `choose_client` and the callback),
generalized to take a principal. `AgentccMCPConnectState` has a nullable
`end_user` and `link`; mode `end_user`. Every gate a person's connect has runs
the same for an end user (hidden servers, Microsoft's hold and platform-client
rules, the connector sign-in clients, the catalogue's scope cap). A completed
callback stores one vault row with scope `end_user` (user NULL), replacing the
end user's current one for the server, then purges the gateway's cache for that
end user's slot only, so a replaced grant is never answered from the old token.

## 4. Use (gateway)

A call acts for an end user when it carries the org's gateway API key plus
`X-Agentcc-End-User: <external_user_id>`, judged at step 12a on tools/call and
by the same header check before the credential step on resources/read and
prompts/get. The gateway accepts that header only from a key with the
`end_users` permission, a reserved metadata entry (`"true"`) only the control
plane sets: a tenant cannot grant it through key metadata. No mint path sets it
yet, so the gateway half cannot be used end to end until one lands. From any other
caller the header is refused 403, `end_user_identity_required` (reason
`end_users_permission_required`), never ignored, on every one of those methods; a value outside the end-user
alphabet is refused 400 (reason `invalid_end_user`).

For a per-user server the credential step then acts for the end user, with
the cache slot `eu:<external_user_id>` (section 1), and fetches the token
with `mcp-upstream-token-v1`'s `end_user` request, `{org_id, end_user,
server_id}`, exclusive with `user_id` (both is 400 `invalid_request`).
Django answers it from the end user's `end_user` credential rows
(`mcp_upstream_tokens.end_user_token`): an active credential of THAT
organization's end user for that server is served, refreshed near expiry,
decrypted and audited as a person's is, through the same path. Another
organization's end user, an end user with no connection, a revoked, expired
or lapsed credential, and a person's credential under the same id all answer
`no_credential`, with no `connect_hint`. Microsoft's hold and the connector
checks apply as for a person.

When there is no usable credential the `auth_required` answer for an end
user carries no link (only the developer's backend can mint one) and
`metadata.connect_required: end_user` instead.

## 5. List and revoke

All take an org API key only (a browser session is refused), are behind the
preview flag, and answer another organization's connection as 404, never 403.

- `GET /agentcc/end-users/accounts/` lists every end-user connection of the
  organization, paged (`page`, `page_size`; `server_id` narrows).
- `GET /agentcc/end-users/<external_user_id>/accounts/` lists one end user's
  connected servers (server id, status, connected_at; never a token).
- `DELETE /agentcc/end-users/<external_user_id>/accounts/` revokes them all
  (or one server with `?server_id=`); `DELETE
/agentcc/end-users/accounts/<credential_id>/` revokes one connection.

Revocation marks the vault rows revoked, deletes the connects the end user has
in flight (for that server, or all) so a callback for one answers
`invalid_state` and stores nothing, ends the end user's links that have not
completed for that server (or all), opened or not and confirmed or not, so
their confirm and Continue are refused and cannot recreate what was revoked,
and calls the gateway purge for that end
user's slot only: the gateway route takes `end_user_id` (exclusive with
`user_id` and `revision`; a raw `user_id` starting `eu:` is refused) and drops
the `eu:<id>` token, leaving every other
slot, the shared account and the server-wide fences alone. The link stays
spent. A callback already past the state lookup (code exchange in progress)
when the revoke runs can still store a credential; revoke again to remove it.
The answer says how many were revoked, whether the gateway
synced, and whether cleanup is still pending (a retried delete finishes it).
Disconnect and membership removal of a person never touch these rows.

## 6. Out of scope

An embeddable iframe UI, webhooks on connect, and per-end-user tool policies.
