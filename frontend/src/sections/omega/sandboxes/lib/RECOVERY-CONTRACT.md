# Sandboxes recovery — Phase 1 contract

Normative for the four Phase 1 writers. `SPEC` means `docs/ux/sbx-design-spec/SPEC.md`; line numbers refer to r3 at `ef9348b2f`, code references to `b67d6afa`. This document freezes JS interfaces, not new wire fields. The implementation gates are independent: red resolver, real-Response adapter, and controlled-promise coordinator tests before migration; the legacy guard and the live admission gate are separate.

## A. Pure resolver (`lib/recovery.js`)

```ts
type Cause =
  | "HOST"
  | "REASON"
  | "SERVICE"
  | "SIZE_NONE"
  | "SIZE_SOME"
  | "TEMPLATE_NONE"
  | "TEMPLATE_SOME"
  | "NEUTRAL"
  | "READY"
  | null;
type Component = "list" | "settings" | "record" | "creation";
type Surface = "list" | "banner" | "drawer" | "settings" | "record";
type Actor = "deployment-admin" | "workspace-admin" | null;
type Destination = "deployment" | "sizes" | "templates" | null;
type Recipient = "your deployment admin" | "your workspace admin";
type Row = { label: string; value: string };
type Action =
  | {
      id: "copy-request" | "copy-details" | "check-again";
      label: string;
      target: null;
    }
  | { id: "open-setup-guide"; label: string; target: "setup-guide" }
  | { id: "open-updates"; label: string; target: "updates" }
  | { id: "open-settings"; label: string; target: "sizes" | "templates" }
  | { id: "sign-in"; label: string; target: "sign-in" };
type Recovery = {
  cause: Cause;
  title: string | null;
  body: [] | [causeSentence: string, actorSentence: string];
  actor: Actor;
  change: string | null;
  destination: Destination;
  primary: Action | null;
  secondary: Action[];
  request: {
    recipient: Recipient | null;
    label: string | null;
    text: string | null;
    toast: string | null;
    diagnosticRows: Row[];
    visibleStatus: Row | null;
  };
  check: {
    component: Component;
    outcome: "same" | "changed" | "ready" | "failed" | null;
    lines: [] | [string] | [string, string];
    secondary: Action | null;
  };
  canCreateNow: boolean;
  createReason: string | null;
  settingsSubtitle: string | null;
};
```

- Cause names are K2's C1–C7 names in order. C8 `CHECK_FAILED` is represented only by `check.outcome: 'failed'`; it is **not** a possible top-level cause, including before confirmation. `NEUTRAL` is a confirmed off/full block with no diagnosis, `READY` a positive scoped answer, and `null` no accepted recovery-eligible answer (including terminal record states). Always return every key, the nested objects, and real arrays. No own properties with `undefined`. No model mutation, I/O, clock, route, credential, raw error, renderer state or backend request inside the resolver.
- `body` holds the two exact catalogue sentences in order, not a single paragraph. `actor` is **who can make the change**, not necessarily Copy's recipient. `destination` is the repair locus, not permission to navigate. D/M therefore has `actor: 'deployment-admin'`, `destination: 'deployment'`, and workspace-admin recipient. W/M can have a proven card destination but absolutely no Settings **action**. On revocation recompute the proven repair without privileged inputs; drop the card destination if its proof is gone. `change` is the exact catalogue phrase, with case for proper names and without final punctuation.
- `Action` is a closed, callback-free discriminated union. Targets are tokens, never raw routes/return URLs: `setup-guide` binds existing `SELF_HOST_DOCS` (new tab); `updates` binds `paths.dashboard.settings.updates`; `sizes`/`templates` bind `sandboxSettingsHref(target)` or in-page card focus; `sign-in` binds the existing JWT login/host reset-and-return flow. No other targets or ID/target pairings. The check target is always null: bind to the owning component, not a URL. Copy binds the same rendered request snapshot, never a subsequent read. `New sandbox`, submit, Save, continuation, breadcrumb and Back are structural controls, not recovery actions.
- Order: D/A Copy then optional C1 guide then Check; D/M Copy then Check; W/A Settings then workspace Copy then Check; W/M Copy then Check; C3 A/U Details then optional independently authorized Updates then Check. `primary` is the only filled recovery action. The busy check keeps ID/target and label `Checking…`. The copy descriptor stays at its resting label; its four-second confirmation and fallback are UI interactions, not other actions.
- All four request strings null when there is no handoff. Otherwise `label` agrees with the copy action, `toast` is inline **success** feedback and `text` is the exact clipboard bytes (LF, no extra blank/final line). Only C3 A/U has nonempty `diagnosticRows` (the **complete** ordered §3.4 serialization including Workspace/scope/Finding/time/change). `visibleStatus` equals the Status row only there. Render disclosure rows by omitting Status, but copy the original order. Member C3 has no rows and only the literal `Status: 503` extra line in its outgoing request. Do not let any restatement of `diagnosticRows` leak to M.
- `check.component` is the supplied checked component; `outcome: null` has `lines: []`. Ready has one line; same/changed/failed have two. `check.secondary` is one descriptor for signed-out **mint** only, null otherwise; never add it to page actions. Drawer's paired `creation` check uses the list-ready line on success and the creation slot label; diagnostic `What was checked` uses the list read's value. Terminal record results bypass the recovery slot. Settings 200 with an authorized opening and a surviving size/template hard marker can have a `ready` **check** with a C4/C6 **cause** and matching subtitle/actions. It restores the authorized form alongside the refusal, not broad readiness (SPEC 946, 1415). Compare against the previous accepted answer, not C8; a first confirmation from no held answer does not invent a previous cause. Ready has null title/actor/change/destination/primary/request strings/subtitle and empty body/secondary/rows, except the existing outlined check may be retained for a workspace-bound Settings return intent (SPEC 679). Ordinary chrome retains its normal subtitle where model subtitle is null.
- `canCreateNow` is a list/banner/drawer affordance, not proof of workspace capacity, Settings edit permission or record availability. It is false on Settings/record; `createReason` may still carry shared refusal copy there but is null for scoped ready with no creation affordance. `settingsSubtitle` carries the cause's subtitle on every recovery surface (only Settings displays it). False in the active creation surface requires a visible reason when the control is shown; a no-answer shell may hide the control. In a healthy list use the ordinary form path if current typed caps support it, even without mixed membership evidence. For C5/C7 require all mixed evidence, a coherent admitted pair, and a known numeric visible count strictly below the known numeric max. True returns no `createReason`; the list uses an **outlined** entry on C5/C7 and fills only the K4 recovery primary. `canCreateNow` also does not override submit's real form validation. Never count paused, destroyed, or agent-run rows or infer completeness from role, count, max, or absence of other rows. At `count >= max`, gate false; on confirmed C5/C7 keep cause and change, put the cap in `createReason` and same-answer result. A broad block reason wins over cap when independently full. No missing count/limit may enable mixed entry.

### Selection order

1. Reject mismatched scope/generation; handle terminal record confirmation outside recovery. A successful record GET is `READY` even if a separate list read has a creation refusal. Do not read a live query from the resolver.
2. For the selected answer, apply its wire authority to a confirmed deployment-off marker. Canonical family selects `REASON`; only absent/blank/stock-eligible 200/409 selects `HOST`; answered typed 503 without a family selects `SERVICE`; other confirmed 200/409 deployment-off selects `NEUTRAL`. Eligible promoted create answers can only supply their own proven deployment-level `REASON`; local failures never enter this table.
3. For otherwise usable list/Settings answers, a non-null global marker blocks. Proven full size/template selects `SIZE_NONE`/`TEMPLATE_NONE`; unknown scope or unproved full dimension selects `NEUTRAL` with its non-diagnostic deployment handoff. A proven full template block with unknown subtype stays `TEMPLATE_NONE` (see SPEC 620). In marker-free caps assign `SIZE_SOME`/`TEMPLATE_SOME` only with the protected/current proof below; without it keep ordinary scoped `READY` if the read itself confirms readiness. A marker-free list without usable normal-form evidence can be scoped `READY` but cannot enable creation.
4. Evaluate the independent known cap and entry gate; resolve the actor and repair from coherent evidence filtered by current authority. Last, project the accepted timed check; it never feeds back into cause, action authority or entry permission. For ordinary list-ready with known cap, use the same visible cap reason; no cap-only recovery title or artificial C5/C7 banner.

### Evidence passed to `resolveRecovery(evidence, viewer)`

```ts
type Scope = {
  workspaceId: string;
  kind: "list" | "settings" | "record";
  recordId: string | null;
};
type Stamp = { issuedAt: number; sequence: number }; // monotonic instant + tie-break

type Viewer = {
  canEdit: boolean;
  canOpenUpdates: boolean;
  role: "owner" | "admin" | "member" | null;
  workspaceName: string | null;
};
type Evidence = {
  scope: Scope;
  generation: number;
  component: Component;
  surface: Surface;
  current: Answer | null;
  held: Answer | null;
  check: AcceptedCheck | null;
  interactions: {
    checking: boolean;
    hasStartedManualCheck: boolean;
    openedSetup: boolean;
    bodyVisible: boolean;
    workspaceAdminDefined: boolean;
    returnCheck: boolean;
  };
};
type Answer = {
  scope: Scope;
  generation: number;
  issue: Stamp;
  source: "read" | "create";
  primaryComponent: "list" | "settings" | "record";
  checkedAt: number | null; // UTC epoch ms for supporting answer, never click time
  identity: string; // canonical material identity from the read owner
  wire: WireFacts;
  caps: CapsFacts | null;
  offer: OfferFacts | null;
  candidates: CandidateFacts;
  cap: { visibleActiveCount: number | null; maxActiveSandboxes: number | null };
};
type CapsFacts = {
  createRefusal: null | {
    field: "deployment" | "size" | "template" | "unknown";
    code: "sandboxes_unavailable" | "other" | null;
    full: boolean; // scoped full size/template block proved; not merely inferred from field
    templateBlock:
      | "image-missing"
      | "size-fit"
      | "image-limit"
      | "restricted"
      | null;
    findings: Finding[];
  };
  sizes: Item[];
  templates: Item[];
  defaultSizeId: string | null;
  defaultTemplateId: string | null;
};
type Item = {
  id: string;
  label: string;
  available: boolean | null;
  refusedBy: "workspace" | "host" | "operator" | "size" | "ceiling" | null;
  minimumSizeId: string | null; // templates only
  findings: Finding[];
};
type Finding = {
  kind:
    | "host"
    | "ceiling"
    | "restricted"
    | "image-missing"
    | "size-fit"
    | "image-limit";
  itemId: string | null;
  required: Measure[];
  observed: Measure[];
};
type Measure = {
  value: number;
  unit: "CPU" | "GB" | "GiB" | "MB" | "MiB" | "KB" | "KiB" | "TB" | "TiB";
};
type OfferFacts = {
  offeredIds: { size: string[] | null; template: string[] | null };
  storedCount: { size: number | null; template: number | null };
  requiresEdit: boolean; // false only for an independently permitted current read
};
type Pair = {
  sizeId: string;
  templateId: string;
  fit: "verified" | "incompatible" | "unknown";
  formValid: boolean;
};
type CandidateFacts = {
  ordinaryFormUsable: boolean; // validated ordinary, marker-free caps/form path
  pairs: Pair[];
  repairs: {
    kind:
      | "offer-size"
      | "offer-template"
      | "offer-both"
      | "cleanup-size"
      | "cleanup-template"
      | "size-default";
    pair: Pair;
    excludedIds: { size: string[]; template: string[] };
    removeIds: string[];
    netChange: boolean;
    save: "verified" | "rejected" | "unknown";
    badDefault: boolean;
    requiresEditEvidence: boolean;
  }[];
};
type AcceptedCheck = {
  component: Component;
  issue: Stamp;
  kind: "answer" | "failure";
  completedAt: number; // accepted settlement/join time
  previousIdentity: string | null;
  answerIdentity: string | null; // also binds failure to held answer, if any
  sameSecondOrdinal: number; // positive; 1 for first in a formatted UTC second
  failure: Failure | null;
};
```

Scope/identity checks use equal values, not object identity; record ID is non-null for `record` only and internal. List and drawer share `scope.kind: 'list'`; component `creation` is the owned creation/refusal check (including the paired case), not a new key. `current` means latest accepted read or eligible promoted create evidence, not latest query cache data; `held` is the still-presented previous scoped snapshot while a replacement is pending, cancelled or failed. Choose matching `current`, otherwise matching `held`; do not merge legs from two snapshots in the resolver. Use only a result matching the selected answer, scope/generation and owner's ordering decision. A fresh invalidated/terminal result cannot fall back to outdated `held`. Query normalization and scope tagging happen before the call. Adapter revalidates model shape, live authority, target invariants and launch proof before using it (not just `typeof` checks).

`role` describes only the selected workspace; normalize other known non-owner/admin roles to `member`, unknown to null. The caller chooses display name, then workspace name, then null; resolver expands null to `this workspace`. Adapter applies the live route-equivalent gate to the current explicit permission bit or existing role fallback (SPEC 535, 819), independently from identity and from `canOpenUpdates`. Held caps/Settings booleans grant nothing. On a current revoke, omit privileged names and proposals immediately, retain safe cause/measurements/time, and do not let `canOpenUpdates: true` alone produce an action. `workspaceAdminDefined` describes existing visible context, not a role claim. `openedSetup` resets on workspace/cause change; `returnCheck` is ephemeral and scope-bound. The check nonce/ordinal and clipboard mechanics never advance answer identity.

A nonempty actual `createRefusal` yields a non-null normalized marker, even with malformed/unknown field/code; do not drop it when discarding prose. Missing field with the known deploy-off code is normalized to `deployment`; null/empty markers are absent. Under a hard size/template marker, `full` requires the scoped structured refusal or verified aggregate block, not a generic error, an unrelated finding, or a product of `storedCount`. `templateBlock` requires coverage of the complete affected offer to select the subtype. Keep validated quantitative facts with the correct catalog item; render reported `GB` host memory against a `GB` requirement as `{item} needs {required} GB of memory, but the sandbox host has {observed} GB.`. Use the finite named host-capacity clause in C5 when the blocked row is known without measures. Raw clauses, instructions, machine IDs and implied host capacities do not cross the boundary. Empty list facts are known empty only from a validated answer, never truthiness/defaulting on absence.

Offers follow `offeredIds(view, field)` (checked choice order), `storedCount(view, field)` separately. Null means withheld/unread, `[]` known empty; never treat a default, prose or count as membership. As at the pin, the inherited operator offer can prove checked available IDs but no saved kept blocked names. Explicit `refusedBy: 'workspace'` supports an excluded candidate, not a saved membership list. Item names from catalog and structured findings may be used without revealing authorized-only checked names. `requiresEditEvidence`/`requiresEdit` mean projection must remove that input when current viewer cannot edit; never retain a proposal just because it was validated under old authority. The denied path can still suggest a W/M repair with explicit exclusion, a verified fit and enough independent remaining data to prove net effect and applicable save constraints; otherwise use D/M. A boolean `canOffer` cannot satisfy any of these checks.

Pair order is deterministic: current valid defaults first, then existing card/choice order; repairs single-card before two-card, then that same order (Sizes first for a necessary two-card change). A mixed admitted pair has both **current** rows explicitly available, known fit and `formValid: true`, differs from the blocked item, and conflicts with no hard evidence. Choose C5 before C7 if both dimensions are proven on the same unscoped list and cap/entry proof is equivalent; use the scoped refusal dimension when one is known, never combine causes. Do not let an unoffered template's facts override a confirmed offered blocker. A repair is not admission: a compatible explicit workspace-excluded candidate may be eligible for a validated change but cannot be preselected in a currently runnable pair. Check actual net change with current defaults and retained choices, `validateSettings`/form constraints, and verified fit; rejection or unknown proof routes D. Two-card proposal takes one save, not two and not an implied create. Image policy alone does not establish readiness.

On same-second manual completions, count accepted outcomes only (including slot-only failures), reset after a different accepted second or generation; no click, cancellation or passive settle counts. Use existing UTC format with English abbreviated month; suffix only the result, never `request.text`. First passive answer uses the actual accepted supporting leg time; a manual confirmation uses joined settlement time. Repeated same-identity passive confirmations retain the matching result and draft time. A changed manual outcome exposes new body sentence 1 on line 2 iff `bodyVisible` is false, otherwise its next step. When a mixed answer has a verified pair but no valid cap comparison, keep its safe diagnosis, use the availability-not-confirmed entry reason and reuse it as same-result line 2 instead of claiming a below-limit comparison (SPEC 628, 633, 1040, 1468). Signed-out/nonterminal failures arriving before any held recovery-eligible answer leave the preexisting ordinary error/signed-out shell.

## B. Wire facts (`api/sandboxesApi.js`)

```ts
type ReasonFamily = "upgrade" | "maintenance" | "plan" | "artifact_store";
type WireSlot = {
  kind:
    | "absent"
    | "blank"
    | "stock"
    | "canonical"
    | "nonstock"
    | "masked"
    | "unreadable";
  family: ReasonFamily | null; // only 'canonical'
};
type Failure = {
  kind:
    | "offline"
    | "network"
    | "timeout"
    | "http-504"
    | "signed-out"
    | "reauth-required" // still signed in; Omega wants a recent check that it's them
    | "session-refused"
    | "sign-in-unconfirmed"
    | "session-unavailable"
    | "session-invalid"
    | "session-throttled"
    | "other";
  retryAfter: number | null; // finite, nonnegative seconds for throttled only
};
type WireFacts = {
  operation: "list" | "settings" | "record" | "create";
  origin: "http" | "session" | "transport" | "unverified";
  status: number | null; // HTTP status of the final Sandboxes answer only
  marker: "deployment-off" | "other-create-refusal" | null;
  reason: WireSlot;
  message: WireSlot;
  reasonAuthority:
    | "reason"
    | "message"
    | "stock-or-absent"
    | "conflict"
    | "unresolved"
    | null;
  reasonFamily: ReasonFamily | null;
  diagnostic: {
    status: 503;
    version: string | null;
    redactedMessage: boolean;
  } | null;
  record: "opened" | "not-found" | "private" | null;
  settingsDenial: "possible-role-denial" | null;
  create: "full-scope" | "bare-503" | "network-on-only" | "local" | null;
  failure: Failure | null;
};
```

Attachment and legacy compatibility:

- `list({ signal } = {})` and `settings({ signal } = {})` preserve their existing data and add top-level `result.facts: WireFacts` on a successful object answer (200 caps); never attach to or rewrite `caps.createRefusal`. The adapter creates the fact envelope, not the server. `get(id, { signal } = {})` still resolves to the sandbox object, not `{ sandbox, facts }`; on confirmed fresh successful query completion the query selector emits the equivalent `operation: 'record', origin: 'http', status: 200, record: 'opened'` facts. A missing/invalid record is a failed answer, not a ready record. Leave the successful create result and other API methods unchanged.
- On a final error from those reads or the existing create call, attach `error.sandboxesFacts: WireFacts` and rethrow the same error. Preserve existing error fields, including legacy `error.sandboxMessage` on its existing 503 path; the new contract never reads that old field or shared display copy. Preserve native abort/cancellation semantics without attaching a C8 failure. No keys/headers, argument encoding, shared retry change, endpoint, additional wire send, record shape change or raw payload in the new facts.
- Slot defaults are `{ kind: 'absent', family: null }` for an actually absent slot, not a substitute for unreadability. Other nullable fields default null unless applicable. For no observable response, do not set `marker`, diagnostics, terminal record or status; pre-read status may discriminate normalized session failures, but is **not** a Sandboxes HTTP status. A mock/legacy error without a callback is not a wire confirmation.

Use the shared client's existing `onSend` and `onAnswer` (READ ONLY `omegaClient.js:119–232`, `omegaStates.js:101–124`, `omegaReasons.js:342–384,396–408`). Track sent ordinal and candidate answer **per invocation**. On send increment and clear prior candidate; on each answer retain a clone-derived promise under that ordinal; neither callback alters network flow. A send with no answer means transport failure; a mint without a send means session (recognized exchange signal, otherwise unverified). A retry can re-mint **before** the next `onSend`; merely clearing on send or comparing returned and observed statuses is insufficient. Detect a first-answer retry candidate using shared `isStaleAssertion`, `isWaitRetry`, `retryAfterSeconds`, method/idempotency eligibility and the existing 3000 ms bound; that first answer is displaced if no next send occurs. Also treat recognized session exchange failures, `SIGNED_OUT` and `REAUTH` as non-Sandboxes answers, including after retry. Only a terminal final candidate reconciled with the returned error's status and described code can contribute error facts. If provenance is ambiguous, fail closed to unverified, not C1/C3, terminal denial or full-scope POST. For a truly answered but unreadable payload, do not claim its reason is absent; without a real code no typed off marker is proved. Do not use a synthetic retry status or await unrelated earlier clones.

For coded 409/503 normalize the actual `describeBody` values, inspecting the original parsed JSON slots first so non-string values do not masquerade as absent. Slot order follows `describeBody`: top-level, nested `error`, object `detail.reason` for reason; top-level `message`, string `detail`, nested `error.message` for message. Absent/null is absent, whitespace-only blank; an earlier supported malformed slot (e.g. a reason object) is unreadable, not an invitation to fall through. An object `detail` used as the structured detail bag is not itself a malformed message. Unparseable/non-object bodies cannot prove absent slots. Normalize once (trim edges, case-fold, strip final period); match complete values only against SPEC 594–597, 730 and the eight strings in 734–741. Canonical alias retains only family. `nonstock` is observed unrecognized substantive text, `masked` is that same observation when the shared presentation replaces the message; both suppress stock/absent-only inference. Discard text after computing facts. An exact `Service unavailable.` proxy boilerplate value is **not** C1 stock, but doesn't set `redactedMessage` for a typed 503. Client fallback copy is never a reported message; an actual response slot is classified from the wire even if the client renders the same words.

| Effective inputs                                                       | Authority and classification                                                                                                                  |
| ---------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------- |
| 200 deploy-off marker                                                  | Only `caps.createRefusal.reason` is used. Canonical → `reason`/C2; absent/blank/stock → `stock-or-absent`/C1; otherwise `unresolved`/neutral. |
| Coded 409/503 with two different canonical families                    | `conflict`, null family; neutral / C3 respectively. Never disclose either canonical reason.                                                   |
| Coded 409/503 with canonical reason and no different canonical message | `reason`, its family → C2.                                                                                                                    |
| Coded 409/503 with absent/blank/stock reason and canonical message     | `message`, its family → C2.                                                                                                                   |
| Coded 409/503 with both absent/blank/stock                             | `stock-or-absent`, no family → C1 / C3 respectively.                                                                                          |
| Remaining typed coded 409/503                                          | `unresolved` → neutral / C3. In particular stock + substantive, nonstock + canonical, and unreadable reason object + canonical message.       |

Confirmed coded off means final HTTP 409/503 and the actual `sandboxes_unavailable` code, excluding network-on (`egress_firewall_missing`, `runsc_required`, `sandbox_network_posture`), existing sandbox-machine paths (`sandbox_host_unreachable`, `sandbox_host_failed`, `sandbox_host_refused`) and real shared session/wait signals; HTTP 504 and bare proxy 503 never prove off. `diagnostic` is non-null only for confirmed answered read 503 with no C2. Use validated existing version only, never fetch or infer it (legacy validation is `^v?\d{1,5}(?:\.\d{1,5}){1,3}(?:[-+][a-z0-9.-]{1,24})?$`, case-insensitive). `redactedMessage` means actual nonboilerplate substantive message was observed and could not be shared; absent, stock, unobserved, or conflict between recognized C2 inputs is not positive evidence of untrusted prose. An obsolete region-pause message or machine-only prose is unrecognized and redacted, not a cause. Safe presence is not a claim that the shared client's fallback was wire text.

On actual final HTTP record response, answered 404 or typed `route_not_in_manifest`/`path_refused` maps to `record: 'not-found'`; exact `role_forbidden` with reason `not_creator` and `verb: 'view'` maps to `private`. Only the existing typed record-specific envelopes qualify; generic 403, pre-read/mint denial and wire 401 do not. For Settings only, actual HTTP 403 with no code, `role_forbidden` or `forbidden` and no session/scope signal exposes `possible-role-denial`; coordinator still requires current member and a usable confirming list leg. On own Settings scope it stays access failure, not a caps-only joined answer. Keep existing record terminal/error renderers.

Normalize failure from provenance, typed state/code and supported transport signals only. Confirmed HTTP 504 wins over a timeout heuristic; gateway 401 is `sign-in-unconfirmed` unless the pre-read mint actually returned signed-out. A mint that asks for a recent check (`REAUTH`) is `reauth-required`: one text line and no secondary action, because the page's own strip carries the button. Mint refusal is `session-refused`, invalid reply `session-invalid`, throttled `session-throttled`; mint unavailable with an actual **session** HTTP response is `session-unavailable`, without one `network`. Known offline is an explicit browser signal at a real failure, not pause; without that proof use `network` for transport failure. Typed timeout without confirmed 504 is `timeout`. The remaining real required read failures use `other`. Pending/paused/cancelled events never manufacture `Failure`.

Create-call errors use the same provenance tracking with `operation: 'create'`, but are **not reads**. `create: 'full-scope'` requires a final typed 409/503 plus an explicit canonical deployment-wide reason resolving through the precedence table (a canonical message is sufficient only when permitted by that table); no bare code, stock-host wording, cap, POST `field`, stale error or selected source implies global block. `network-on-only` is the typed network exclusion; `bare-503` is any final non-promotable 503 other than network-on-only (may have ambiguous details, but supplies no global block); all remaining create errors are `local`. Only `full-scope` may produce a promoted answer, with its own wire facts, no read result, no guessed time from an earlier GET. Bare and network-only responses stay local, as do selected source/quota/form/session/machine errors; exclude the classified full-scope, bare 503 and network-only responses from the drawer's separate `maySendAgain` rule (`api/makeOnce.js`) at its migration. Keep shared stale-assertion/short-wait handling and idempotency policy unchanged.

## C. Read owner (`lib/recoveryRead.js`)

The owner is external to React and to the resolver. It accepts safe scoped confirmations, not rendered strings, raw errors or cached `isSuccess`. It does not import `recovery.js`. Each list (including its drawer), Settings route or record route has one owner. Use existing QueryClient with a shared per-client key registry across owner lifetimes. Local monotonic issue order and actual transport lifetime are different from TanStack update timestamps.

```ts
type Leg = "list" | "settings" | "record";
type Key = readonly string[]; // the corresponding sandboxKeys tuple, unchanged
// `caps`, `offer`, `candidates`, and `cap` use Answer's field types.
type LegOutcome =
  | {
      kind: "confirmed";
      wire: WireFacts;
      settledAt: number;
      caps: Answer["caps"];
      offer: Answer["offer"];
      candidates: CandidateFacts;
      cap: Answer["cap"];
    }
  | {
      kind: "possible-role-denial";
      wire: WireFacts;
      settledAt: number;
      failure: Failure;
    }
  | { kind: "failed"; settledAt: number; failure: Failure }
  | { kind: "cancelled"; settledAt: number };
type ConfirmedLeg = Extract<LegOutcome, { kind: "confirmed" }>;
type ListProjection = Pick<Answer, "caps" | "offer" | "candidates" | "cap">;
type Ticket = {
  id: number;
  key: Key;
  leg: Leg;
  generation: number;
  issue: Stamp;
  fetchStatus: "fetching" | "paused"; // initial state; pause is not settlement
  outcome: Promise<LegOutcome>;
  transportDone: Promise<void>; // fulfilled on actual settlement/abort; independent of observer outcome
  cancel(): void;
};
type ReadSource = {
  key(scope: Scope, leg: Leg): Key;
  newGeneration(): number;
  stamp(): Stamp; // source-wide monotonic order, also used when passive work starts
  combineList(
    list: ConfirmedLeg,
    settings: ConfirmedLeg | null,
  ): ListProjection;
  // Register before observers enable; calls on newly issued passive tickets, not cached data.
  listen(
    scope: Scope,
    generation: number,
    onPassive: (ticket: Ticket) => void,
  ): () => void;
  // Includes paused/current and observer-cancelled but transport-live old tickets.
  pending(key: Key): Ticket | null;
  // Request exactly one new logical fetch under the existing key and retry policy.
  start(scope: Scope, generation: number, leg: Leg, issue: Stamp): Ticket;
};
type ReadSnapshot = {
  scope: Scope | null;
  generation: number;
  checking: boolean;
  hasStartedManualCheck: boolean;
  answer: Answer | null; // latest presented accepted snapshot, retained while pending/failing
  check: AcceptedCheck | null;
  slot: "page" | "drawer";
};
function createRecoveryRead({
  source,
  now,
  isMember,
}: {
  source: ReadSource;
  now: () => number;
  isMember: () => boolean;
}): {
  enter(scope: Scope): number;
  getSnapshot(): ReadSnapshot;
  subscribe(listener: (snapshot: ReadSnapshot) => void): () => void;
  checkAgain(component: Component): void;
  setDrawerOpen(open: boolean): void;
  promoteCreateBlock(input: {
    scope: Scope;
    generation: number;
    wire: WireFacts;
  }): boolean;
  dispose(): void;
};
```

`enter` means navigation commit (even going back to an identical key), not rerender or branch swap; it calls `source.newGeneration()` for a fresh generation coordinated across lifetimes sharing that source. Clears answer/result and modal ownership immediately, cancels old work and registers the fresh listener. `dispose()` invalidates publication, requests owned cancellation and unregisters; it does **not** delete a pending transport barrier. `getSnapshot`/subscriber return immutable-by-contract snapshots; a new snapshot + one notification per state change/atomic acceptance, not per leg. `checkAgain` is synchronous activation, not a promise a component needs to await. Reject a mismatched component, retired generation, or duplicate activation; use latest owner snapshot when rendering. `setDrawerOpen` affects slot ownership, not transaction scope. A result completed after close may update the list but cannot announce or refocus the closed drawer. Clear modal announcement/focus tokens on close. Choose the rendered check component from the owning accepted `check` when present; `creation` is a list check with a required Settings leg, including an expected member denial that settled that leg.

Use `Ticket.issue` from the primary leg's original start (or manual activation's owned primary fetch start); join cannot retime it. Compare `(issuedAt, sequence)` lexicographically; counters strictly increase across issue, promotion and same-generation ties independently of wall clock. Settings staged under a list attempt uses the list **transaction** issue even if its own leg began later, and no independent Settings publication into that owner. No cross-generation or completed-ticket join. Scope mismatch/old generation cancels and drains same-key work before starting a replacement; only actual `transportDone` clears that barrier. Source must guard against a queued TanStack poll/revalidation starting duplicate work while draining and must use non-replacing/refetch coalescing for a pending query.

Primary List uses list, Settings uses Settings, Record uses `one`. A known size/template block may require the existing Settings leg; stage/adopt that read under the list transaction, never publish half of the join, and do not add it for C1–C3 or list-only ready. Initial off check is list-only until the fresh list reply makes a scoped offer leg necessary. An accepted previously authorized offer in this same generation may support a marker-free mixed classification when reconcilable against fresh caps; a cold list does not discover Settings just to prove mixed. When fresh Settings is needed start it or adopt the enabled observer's ticket, not both. Expected Settings role denial may settle as caps-only only after a usable list confirmation and `isMember()` at settlement, with no copied offer memberships; otherwise treat real required denial as failure. Any definite required-leg failure counts despite a cancelled/successful sibling; choose primary failure first if both really fail. Cancellation/incomplete/paused without a real required failure publishes no answer or C8 (paused stays pending). Typed off and terminal record answers are confirmations; an incompatible Settings success is never proof to override a current hard marker. Record ancillary list subscriptions for role cannot publish record evidence.

Build `Answer.wire` from the primary leg, join only safe facts from required settled legs via `source.combineList`, and compute normalized material identity without the resolver. Canonical serialization uses stable field/key and meaningful card order, not object identity. Include current typed reason authority/family and meaningful safe off/service/terminal facts, hard marker dimension, retained offer memberships and fit/admission/repair evidence, and the material cap class (reached with max, below visible max, or unproved). Exclude raw wording, timestamps, retry internals, transport/role flags, runtime edit/Updates authority and below-limit visibility/count differences which do not change the admitted pair or result. Status/family/known measurements/version and redacted-message presence remain material when used. Normalization is a pre-projection comparison; a live authority change alone does not advance the fence or retime the existing answer. Stable identity, including an exact prior identity appearing again at a later issue, never bypasses ordering.

| SPEC 803–811 situation                                | Required result                                                                                                                                                                 |
| ----------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Manual pending, poll answers                          | Matching legs share one ticket; publish once as manual. Later independent confirmed issue settling first supersedes; incomplete or failed passive work cannot do so.            |
| Poll pending, manual starts                           | Adopt in-flight/paused fresh work at its existing issue (no cached value), including required join. Show checking; exception is the first check after promotion.                |
| Two manual activations                                | First owns pending; ignore repeat with no issue/time/extra GET.                                                                                                                 |
| Older manual success after newer passive confirmation | Drop even at identical material identity. New passive changes replace evidence atomically, no manual time/result from a poll.                                                   |
| Manual failure after passive success                  | Only a still-current manual failure adds a slot-only `kind: 'failure'`; no new `Answer`, cause or draft time. A fenced old failure and every passive failure publish no result. |
| Workspace or checked scope changes                    | Prior-generation data, drafts, results and completion are rejected. Even for same-key return, drain the first transport before new work.                                        |
| Drawer open or closed during check                    | Same list owner and tickets; drawer has active result slot while open, no second GET, no late announcement/focus after close.                                                   |

Manual activation clears the previous result immediately, keeps the supporting answer, records `hasStartedManualCheck` for this generation, and sets `checking` until accepted, cancelled or superseded. On confirmation update `answer` and matching `check` together, storing `previousIdentity` for changed tests and completion epoch `now()` at actual settlement/join. Passive same-identity acceptance advances fence without retiming held draft or a matching result; passive changed acceptance discards unmatched result. Use supporting primary or latest required leg `settledAt` for passive `checkedAt`. Terminal record confirmation always retires the recovery result, even passive. Failure `answerIdentity` binds to held answer; no accepted read timestamp is changed. Count ordinal using accepted manual completion epoch seconds only and reset per generation.

`promoteCreateBlock` returns true only for current scoped list generation, valid-open drawer and adapter-proven `operation: 'create'`, `create: 'full-scope'`. Reject stale/mismatched attempt before calling (captured scope, generation and submit token checked by drawer); no side effects on false. Advance issue fence immediately, clear stale result, publish a source-`create` block with its safe evidence and time of promotion (or null if unavailable), no check result. Do not cancel or suppress mandatory drain by treating `observer cancelled` as network ended. First explicit check after promotion waits on any pending same-key list ticket's `transportDone` then starts exactly one new list GET at its own fresh issue from the same activation; never adopts a pending list GET. Busy spans both steps; abort of the prior GET doesn't end the manual check. Fence pre-promotion resolutions, and drop if scope/generation changes while waiting. Subsequent checks use normal semantics. Promotion consumes only the represented drawer footer error; it does not replay mutation or trigger probe POSTs.

## D. Query seams (`api/queries.js`)

```ts
function createRecoveryQuerySource({
  queryClient,
  api,
  now,
  monotonicNow,
}): ReadSource;
function recoveryOfferFor(
  view,
  { requiresEdit }: { requiresEdit: boolean },
): OfferFacts | null;
function recoveryCapsFor(caps): CapsFacts | null;
function recoveryCandidatesFor({ caps, offer, settingsView }): CandidateFacts;
function recoveryCapFor(listData): Answer["cap"];
function recoveryLegFor(leg: Leg, settlement): LegOutcome;
```

`settlement` is a terminal event tagged by the source (not a query object): `{ kind: 'success', data, settledAt }`, `{ kind: 'error', error, settledAt }`, or `{ kind: 'cancelled', settledAt }`. Use `error.sandboxesFacts` and `data.facts` for confirmed status/marker; preserve owned source data (`sandbox`/list/Settings) for ordinary renderers. `recoveryCapsFor` reads existing caps/marker/item shape; `recoveryOfferFor` reads authorized Settings view only. `recoveryCandidatesFor` takes scoped source `caps`/`settingsView` plus the normalized `offer` (the raw sources are private to the query layer). It uses existing `settingsForm`/`createForm` validations, caps availability and explicit excluded IDs, actual fit/defaults and save constraints; it may receive no `settingsView` and must not fill an offer by inference. Whole-pair proof for a joined answer is evaluated with the primary list caps and scoped authorized Settings, not borrowed from an unrelated Settings ticket. `combineList` runs this projection for the exact settled legs (query-side source payloads may stay private, keyed by those settlements); `settings: null` yields caps-only classification. Never resolve a missing join by rereading QueryClient cache. Invalid/missing 200 data classifies as unconfirmed rather than fabricated ready evidence. `recoveryCapFor` uses qualifying visible rows and safe nonnegative integer count/max; never substitutes zero for missing data. No API object or raw prose in the published `LegOutcome`.

The existing query bindings still expose legacy data and `settingsOfferFor`/`useSettingsOffer` (`canOffer`, `kept`, `stored`, `refetch`) to unmigrated callers. The additive `ReadSource`/selectors are the new recovery-facing exposure: scoped ticket keys, pending/paused, settlement times (the query's actual data/error update time or source completion for a join), expected-denial candidate and cancellation, plus explicit membership and compatible/excluded pair facts. Pass TanStack query-function `{ signal }` to `api.list/settings/get`; use one registry of actual query/transport lifecycles per QueryClient so mounted observers, owner starts, pauses, retries and cancellations refer to the same logical ticket. Register and release actual outstanding transport around query-function promises; observer `isSuccess` and data update counters alone cannot impersonate flights, fresh results or completion after cancellation. Neither publish an existing cached result nor run two `queryFn`s to bridge observers. The staged owner and enabling observer coordinate the existing Settings key; do not create a parallel cache or change the settings access gate.

Unchanged keys: `sandboxKeys.list(scope)`, `sandboxKeys.settings(scope)`, `sandboxKeys.one(scope,id)`. Keep 15 s list and 10 s detail polling; no added Settings polling, key, retry policy, record-subresource change, or broadened route access. Existing focus/reconnect/mutation revalidations remain passive events with no manual result. Drawer uses list source, not its own subscription/read owner. Shared client and auth are READ ONLY.

## E. Legacy fail-closed gate (before any resolver consumer moves)

`SandboxesListPage.jsx:244–280` currently computes `atCap || Boolean(refusal && !canInspect)` where `canInspect` is true for size/template, and passes an unconditional `setCreating(true)`. Remove `canInspect`; replace both the disabled-affordance predicate and the click guard with one decision: block a hard/nonempty `caps.createRefusal`, ambiguous/unverified admission, absent current usable caps, or known cap. Do not block independently admitted ordinary marker-free creation just because there is no Settings membership. Do not open an inspection drawer or synthesize C5/C7 before the gate. Nonempty hard marker wins over fitting-looking items, a retained checked Base, and an edit bit. At the cap keep the legacy `capReason(max)` notice; a confirmed non-off hard refusal on the legacy path uses `CREATE_BLOCKED_LINE` (`New sandboxes can't be created until this is fixed.`). Use `Can't create sandboxes: availability could not be confirmed.` for ambiguous/unverified evidence with a visible entry. Display the applicable reason adjacent with matching `aria-describedby`, not only in a tooltip. Existing deployment-off early branch already supplies no creation entry before migration; Phase 2 adds the disabled entry in that frame (SPEC 1462, 1468).

Leave an already validly open drawer open when a new size/template marker arrives. `CreateSandboxDrawer.jsx:101–109,273–279` already uses `refusal` to guard submit and disable the button; keep both enforcement paths on a hard marker and match the visible legacy block rationale. `lib/offerCopy.js` and `lib/offStateCopy.js` legacy rendering helpers keep their consumers until that surface's gate. `lib/recipients.js` vocabulary feeds the resolver (not separate renderer labels); `lib/actors.js` handles Activity audit names, not recovery identity or an admin roster. Existing `SandboxesUnavailable`, `SandboxesOffState` and `OffActions` child owners/builders are retired only at their gates; keep their old call contracts meanwhile.

Tests: `__tests__/SandboxesListPage.test.jsx`, `L130 hard marker prevents drawer and submit from list` (independent hard-marker fixture, fitting caps with saved Base, empty and nonempty to cover both entries; disabled + described reason, click/keyboard yields **zero opens and POSTs**, include marker-free healthy control and known cap). `__tests__/CreateSandboxDrawer.test.jsx`, `L130 hard marker arriving after valid open disables submit` (open genuine marker-free form, preserve draft and shell on hard marked rerender, disabled described submit and forced submit handler sends zero POSTs). Use legacy guard integration too if needed to exercise the live caps change in the list owner. `s8-hard-refusal-no-create` is independently runnable, not gated by the live positive. `BS-ADMISSION-GATE` still requires observed marker-free supported deployment, actual submit + read-back and its recorded shape for positive replay, or `failed-unverified` and stop promotion. Unit/wire tests have mocked traffic only; they never substitute for this gate.

## F. Exact copy inventory

Source line numbers are part of this mapping. `body[0]` is also `{causeSentence}` in `request.text` and, when hidden on a changed result, in `check.lines[1]`. Fields `check.lines[0]` and `[1]` are below abbreviated `check[0]` and `check[1]`. Braces denote interpolation; `\n` is the literal LF in serialization, not two clipboard characters. Leading spaces inside the two timestamp suffixes are significant. A row marked prohibited or wire-only has **no** model output.

No new K1 fields are added for surrounding chrome. The shared copy vocabulary in `recovery.js` also exports `recoveryCopy` (not a second recovery selector): `actionHelp(evidence, viewer, model)` gives `{ operator, timing, host, member, updates, recipientDefinition }` nullable strings; `recipientDefinition` is only the workspace role fragment next to W/A permission-only Copy, when the body does not define it (SPEC 1003); `checkLabel(component)` and `recordHint` bind accessible copy; `initialChecked(evidence)` supplies the initial Last checked line only before the first manual activation, only for a read-backed matching recovery answer with a known supporting time; `copyUi` owns `disclosure`, `copied`, `failed`, and `fallbackLabel`. Each contextual help function only selects/expands the exact tied string against the existing cause/ordered actions/visibility flags, never chooses a cause, actor or permission by itself. Hide default timing if the same next step is already in the slot; never hide the distinct guide-return cue for that reason. Only an actual live authorized action may have action help. `copyUi` label/status mechanics remain outside the resolver; successful text is always `request.toast`. `For:` + `request.recipient` is the shared preview binding. Field/route/structural strings below are local copy (SPEC 825), not ad hoc variants of K1 fields.

<!-- prettier-ignore -->
| SPEC line | Resolver field or explicit binding | Exact string |
| --- | --- | --- |
| 505, 887, 1154 | `recoveryCopy.initialChecked` | "Last checked {checkedAt}" |
| 483 | action `.label` (ordered per §A) | "Copy request for your deployment admin" |
| 483 | `secondary[].label` | "Open setup guide" |
| 483 | prohibited here (not an output) | "Set up a sandbox host" |
| 483 | `actionHelp.operator` | "If you run this deployment, open the setup guide to connect a host. If someone else runs it, copy the request for them." |
| 560 | workspace fallback (body/request/help) | "this workspace" |
| 560 | `request.text` `{names}` | "Blocked sizes in the workspace offer: {blockedSizeNames}." |
| 560 | `request.text` `{names}` | "Blocked templates in the workspace offer: {blockedTemplateNames}." |
| 560 | `request.text` `{names}` | "Usable size: {runnableSize}." |
| 560 | `request.text` `{names}` | "Usable template: {runnableTemplate}." |
| 560 | `request.text` supporting time | "Not recorded" |
| 568 | `body[1]` | "Ask your deployment admin (the person who runs Future AGI for your organization) to {change}." |
| 568 | action `.label` (ordered per §A) | "Copy request for your deployment admin" |
| 568 | action `.label` (ordered per §A) | "Check again" |
| 568 | action `.label` (ordered per §A) | "Open setup guide" |
| 568 | action `.label` (ordered per §A) | "Check again" |
| 568 | `request.text` | "Workspace: {workspace}\n{causeSentence}\n{names}{facts}Please {change}.\nChecked at: {checkedAt}" |
| 569 | `body[1]` | "Send the copied request to your workspace admin (an Owner or Admin of {workspace}) so they can ask the person who runs Future AGI for your organization to {change}." |
| 569 | `body[1]` | "an Owner or Admin of this workspace" |
| 569 | action `.label` (ordered per §A) | "Copy request for your workspace admin" |
| 569 | action `.label` (ordered per §A) | "Check again" |
| 569 | `request.text` | "Workspace: {workspace}\n{causeSentence}\n{names}{facts}Please pass this to the deployment admin and ask them to {change}.\nChecked at: {checkedAt}" |
| 570 | `body[1]` | "As a workspace admin (an Owner or Admin of {workspace}), you can {change}." |
| 570 | `body[1]` | "You can {change} in Sandbox settings." |
| 570 | action `.label` (ordered per §A) | "Open Sandbox settings" |
| 570 | action `.label` (ordered per §A) | "Copy request for your workspace admin" |
| 570 | action `.label` (ordered per §A) | "Check again" |
| 570 | `request.text` | "Workspace: {workspace}\n{causeSentence}\n{names}{facts}In Sandbox settings, please {change}.\nChecked at: {checkedAt}" |
| 571 | `body[1]` | "Ask your workspace admin (an Owner or Admin of {workspace}) to {change}." |
| 571 | action `.label` (ordered per §A) | "Copy request for your workspace admin" |
| 571 | action `.label` (ordered per §A) | "Check again" |
| 572 | action `.label` (ordered per §A) | "Copy details for your deployment admin" |
| 572 | action `.label` (ordered per §A) | "Check again" |
| 572 | action `.label` (ordered per §A) | "Open Updates" |
| 572 | action `.label` (ordered per §A) | "Check again" |
| 572 | action `.label` (ordered per §A) | "Open Updates" |
| 572 | `actionHelp.updates` | "See whether a newer version is available. An update isn't a confirmed fix." |
| 574 | action `.label` (ordered per §A) | "Check again" |
| 574 | action `.label` (ordered per §A) | "Checking…" |
| 574 | local list entry | "New sandbox" |
| 574 | local drawer submit | "Create sandbox" |
| 574 | prohibited here (not an output) | "Learn more" |
| 576 | `copyUi.disclosure` | "Show what will be copied" |
| 576 | preview binding with `request.recipient` | "For: your workspace admin" |
| 576 | preview binding with `request.recipient` | "For: your deployment admin" |
| 576 | `request.visibleStatus` / `diagnosticRows` | "Status: 503 — unavailable" |
| 576 | preview binding with `request.recipient` | "For: your deployment admin" |
| 576 | `actionHelp.member` | "Not sure who your workspace admin is? Ask the person who invited you, or ask in your team channel: 'Who is an Owner or Admin of {workspace}?' Then send them the copied request. If neither is available, send the request to your organization's IT or help desk." |
| 578 | `copyUi.copied` | "Copied" |
| 578 | `request.toast` | "Request copied. Paste it to your workspace admin." |
| 578 | `request.toast` | "Request copied. Paste it to your deployment admin." |
| 578 | `copyUi.failed` | "Couldn't copy the request. Try again." |
| 578 | `copyUi.fallbackLabel` | "Request text" |
| 578 | preview binding with `request.recipient` | "For:" |
| 578 | `copyUi.copied` | "Copied" |
| 582 | `title` | "Sandboxes are off on this deployment" |
| 582 | `body[0]` | "No sandbox host is connected." |
| 582 | `change` or its exact substitution | "connect a sandbox host to this deployment" |
| 583 | action `.label` (ordered per §A) | "Open setup guide" |
| 583 | action `.label` (ordered per §A) | "Check again" |
| 583 | `actionHelp.timing` | "Check again after your deployment admin connects a host." |
| 583 | `actionHelp.timing` | "The setup guide opened in a new tab. Come back and select Check again after a host is connected." |
| 583 | `actionHelp.host` | "A sandbox host is a machine that gives agents an isolated place to run code." |
| 583 | action `.label` (ordered per §A) | "Check again" |
| 584 | `createReason` | "Can't create sandboxes: no sandbox host is connected." |
| 585 | `check[0]` | "Still off — checked {checkedAt}" |
| 585 | `check[1]` | "Check again after your deployment admin connects a host." |
| 585 | `settingsSubtitle` | "Sizes, network and limits appear here once a sandbox host is connected." |
| 590 | `title` | "Sandboxes are unavailable on this deployment" |
| 590 | wire matching/exclusion only | "Sandboxes are paused for this region." |
| 594 | `body[0]` | "Sandboxes are paused during an upgrade." |
| 594 | `change` or its exact substitution | "confirm when the upgrade is complete" |
| 594 | `createReason` | "Can't create sandboxes: an upgrade is in progress." |
| 594 | `check[1]` | "Try again after the upgrade finishes." |
| 595 | `body[0]` | "Sandboxes are paused for maintenance." |
| 595 | `change` or its exact substitution | "confirm when maintenance is complete" |
| 595 | `createReason` | "Can't create sandboxes: maintenance is in progress." |
| 595 | `check[1]` | "Try again after maintenance finishes." |
| 596 | `body[0]` | "Your plan includes no sandboxes." |
| 596 | `change` or its exact substitution | "switch to a plan that includes Sandboxes" |
| 596 | `createReason` | "Can't create sandboxes: the current plan doesn't include Sandboxes." |
| 596 | `check[1]` | "Check again after the plan includes Sandboxes." |
| 597 | `body[0]` | "Sandboxes need file storage and account services, and neither is connected." |
| 597 | `change` or its exact substitution | "connect file storage and account services to this deployment" |
| 597 | `createReason` | "Can't create sandboxes: file storage and account services aren't connected." |
| 597 | `check[1]` | "Check again after both are connected." |
| 599 | `check[0]` | "Still unavailable — checked {checkedAt}" |
| 599 | `settingsSubtitle` | "Settings appear here when Sandboxes are available again." |
| 603 | `title` | "Sandboxes are unavailable" |
| 603 | `body[0]` | "We don't know what's preventing Sandboxes from opening." |
| 603 | `change` or its exact substitution | "check Sandboxes and restore access" |
| 603 | `request.text` | "Status: 503\n" |
| 604 | `createReason` | "Can't create sandboxes: Sandboxes are unavailable." |
| 605 | `check[0]` | "Still unavailable — checked {checkedAt}" |
| 605 | `check[1]` | "Share the details with your deployment admin." |
| 605 | `check[1]` | "Ask your workspace admin to pass the request on." |
| 605 | `settingsSubtitle` | "Settings appear here when Sandboxes are available again." |
| 606 | `request.visibleStatus` / `diagnosticRows` | "Status: 503 — unavailable" |
| 606 | preview binding with `request.recipient` | "For: your deployment admin" |
| 606 | `request.diagnosticRows` label/value → `request.text` | "What was checked" |
| 606 | `request.text` | "Workspace: {workspace}\nWhat was checked: Sandboxes availability\nFinding: We don't know what's preventing Sandboxes from opening.\n{names}{facts}Checked at: {checkedAt}\nRequested change: Please check Sandboxes and restore access." |
| 606 | `request.diagnosticRows` label/value → `request.text` | "Status: 503 — unavailable" |
| 606 | `request.diagnosticRows` label/value → `request.text` | "Version: {version}" |
| 606 | `request.diagnosticRows` label/value → `request.text` | "Version: Not reported by the server" |
| 606 | `request.diagnosticRows` label/value → `request.text` | "Possible explanation: This deployment may be running an older version. This check did not confirm that." |
| 606 | `request.diagnosticRows` label/value → `request.text` | "Server message: Not available to share" |
| 606 | prohibited here (not an output) | "The service responded." |
| 615 | `title` | "Sandbox creation is blocked by size" |
| 615 | `createReason` | "Can't create sandboxes: no usable size is available." |
| 615 | `settingsSubtitle` | "Review the sandbox sizes and limits for this workspace." |
| 616 | `title` | "Some sandbox sizes can't run here" |
| 616 | `body[0]` | "{sizeFact}; {usableSize} can run here." |
| 616 | `body[0]` | "Large exceeds the sandbox host's capacity; Small can run here." |
| 616 | `settingsSubtitle` | "Review the sizes people can use to create sandboxes." |
| 617 | `title` | "Sandbox creation is blocked by missing template images" |
| 617 | `body[0]` | "The sandbox host doesn't have the image for {affected}." |
| 617 | `body[0]` | "The sandbox host doesn't have the images for {affected}." |
| 617 | `body[0]` | "The sandbox host doesn't have the images needed by the blocked templates." |
| 617 | `createReason` | "Can't create sandboxes: a required template image is missing." |
| 617 | `settingsSubtitle` | "Review sandbox templates and image permissions for this workspace." |
| 618 | `title` | "No available sandbox size fits the template(s)" |
| 618 | `title` | "A template image exceeds the size limit" |
| 618 | `title` | "No usable sandbox template is available" |
| 618 | `body[0]` | "{affected} needs at least {minimumSize}, but no compatible size is available to use." |
| 618 | `body[0]` | "need" |
| 618 | `body[0]` | "{affected} needs at least {minimumSize}, but this workspace doesn't offer a compatible size." |
| 618 | `body[0]` | "No available size meets the blocked templates' requirements." |
| 618 | `body[0]` | "The image for {affected} exceeds this deployment's image size limit." |
| 618 | `createReason` | "Can't create sandboxes: no compatible template can run." |
| 618 | `settingsSubtitle` | "Review sandbox templates and the sizes they need." |
| 619 | `title` | "Template restrictions block sandbox creation" |
| 619 | `body[0]` | "Deployment policy does not allow {affected}." |
| 619 | `body[0]` | "Deployment policy does not allow the templates needed for creation." |
| 619 | `createReason` | "Can't create sandboxes: the templates are restricted on this deployment." |
| 619 | `settingsSubtitle` | "Review sandbox templates and image permissions for this workspace." |
| 620 | `title` | "No usable sandbox template is available" |
| 620 | `body[0]` | "Base is missing its image, and deployment policy does not allow Python data." |
| 620 | `body[0]` | "The deployment did not say what prevents the templates from running." |
| 620 | `createReason` | "Can't create sandboxes: no usable template is available." |
| 620 | `settingsSubtitle` | "Review sandbox templates and image permissions for this workspace." |
| 621 | `title` | "Some sandbox templates can't run here" |
| 621 | `body[0]` | "{templateFact}; {usableTemplate} can run here." |
| 621 | `body[0]` | "The Omega agent image is missing from the sandbox host; Base can run here." |
| 621 | `settingsSubtitle` | "Review the templates people can use to create sandboxes." |
| 623 | `body[0]` or distinct `request.text` `{facts}` | "Large needs 4 GB of memory, but the sandbox host has 3.8 GB." |
| 623 | `body[0]` or distinct `request.text` `{facts}` | "Large needs 4 GB of memory, but the sandbox host has 3.8 GB; XL exceeds the deployment limit of 2 CPUs and 4 GB." |
| 623 | `body[0]` or distinct `request.text` `{facts}` | "The sandbox host is too small for the blocked sizes." |
| 623 | `body[0]` or distinct `request.text` `{facts}` | "The blocked sizes exceed this deployment's sandbox limit." |
| 623 | `body[0]` or distinct `request.text` `{facts}` | "Deployment policy does not allow the blocked sizes." |
| 623 | `body[0]` or distinct `request.text` `{facts}` | "The deployment did not say what prevents these sizes from running." |
| 623 | `body[0]` or distinct `request.text` `{facts}` | "The deployment did not give a reason for the blocked templates" |
| 627 | `change` or its exact substitution | "offer {candidateSize} so people can create a sandbox" |
| 627 | `change` or its exact substitution | "offer {candidateSize} and the {candidateTemplate} template so people can create a sandbox" |
| 627 | `change` or its exact substitution | "provide a sandbox host that can run at least one size for this workspace" |
| 627 | `change` or its exact substitution | "raise the deployment's sandbox size limit enough to run at least one size for this workspace" |
| 627 | `change` or its exact substitution | "make at least one sandbox size available on this deployment" |
| 627 | `change` or its exact substitution | "make at least one runnable sandbox size available on this deployment" |
| 627 | `check[0]` | "Creation is still blocked — checked {checkedAt}" |
| 627 | `check[1]` | "Open Sandbox settings to {change}." |
| 627 | `check[1]` | "Ask your workspace admin to {change}." |
| 627 | `check[1]` | "Check again after a usable size is available." |
| 628 | `change` or its exact substitution | "remove {blockedSizeNames} from the size offer and keep {usableSize} available" |
| 628 | `change` or its exact substitution | "offer {candidateSize} and make it the default" |
| 628 | `change` or its exact substitution | "provide a sandbox host that can run {affected}" |
| 628 | `change` or its exact substitution | "raise the deployment's sandbox size limit so {affected} can run" |
| 628 | `change` or its exact substitution | "make {affected} available on this deployment" |
| 628 | `change` or its exact substitution | "the blocked sandbox sizes" |
| 628 | `check[0]` | "Some sizes still can't run here — checked {checkedAt}" |
| 628 | `check[1]` | "{usableSize} can run here. The workspace's running limit still applies." |
| 629 | `change` or its exact substitution | "install the image for {affected} on the sandbox host" |
| 629 | `change` or its exact substitution | "install the image for at least one blocked template on the sandbox host" |
| 629 | `change` or its exact substitution | "offer the {candidateTemplate} template so people can create a sandbox" |
| 629 | `check[0]` | "Creation is still blocked — checked {checkedAt}" |
| 629 | `check[1]` | "Check again after a required template image is installed." |
| 629 | `check[1]` | "Open Sandbox settings to {change}." |
| 629 | `check[1]` | "Ask your workspace admin to {change}." |
| 630 | `change` or its exact substitution | "offer {candidateSize} so {affected} can run" |
| 630 | `change` or its exact substitution | "offer {candidateSize} and the {candidateTemplate} template so people can create a sandbox" |
| 630 | `change` or its exact substitution | "make a size available that meets {affected}'s minimum of {minimumSize}" |
| 630 | `change` or its exact substitution | "make a compatible size available for at least one blocked template" |
| 630 | `change` or its exact substitution | "make an image for {affected} available within this deployment's size limit" |
| 630 | `check[0]` | "Creation is still blocked — checked {checkedAt}" |
| 630 | `check[1]` | "Check again after a compatible sandbox size is available." |
| 630 | `check[1]` | "Check again after the image for {affected} fits the size limit." |
| 630 | `change` or its exact substitution | "at least one blocked template" |
| 631 | `change` or its exact substitution | "allow the {affected} template on this deployment" |
| 631 | `change` or its exact substitution | "allow at least one of the blocked templates on this deployment" |
| 631 | `check[0]` | "Creation is still blocked — checked {checkedAt}" |
| 631 | `check[1]` | "Check again after your deployment admin allows a usable template." |
| 632 | `change` or its exact substitution | "make at least one runnable sandbox template available on this deployment" |
| 632 | `check[0]` | "Creation is still blocked — checked {checkedAt}" |
| 632 | `check[1]` | "Check again after a usable template is available." |
| 633 | `change` or its exact substitution | "remove {blockedTemplateNames} from the template offer and keep {usableTemplate} available" |
| 633 | `check[0]` | "Some templates still can't run here — checked {checkedAt}" |
| 633 | `check[1]` | "{usableTemplate} can run here. The workspace's running limit still applies." |
| 635 | `createReason` | "Can't create sandboxes: this workspace is at its limit of {max} running sandboxes." |
| 635 | `createReason` | "running sandbox" |
| 635 | `check[0]` | "Workspace limit reached — checked {checkedAt}" |
| 635 | `check[1]` | "Hibernate or delete a running sandbox before creating another." |
| 639 | local list entry | "New sandbox" |
| 639 | local drawer submit | "Create sandbox" |
| 639 | local form choice help | "Configured; needs a usable size" |
| 639 | prohibited here (not an output) | "can run here" |
| 639 | local form choice help | "Can't run here: needs at least {minimumSize}." |
| 639 | local form choice help | "Can't run here: {itemReason}" |
| 639 | local form choice help | "Can't run here" |
| 639 | local form choice help | "Can't run here: not offered on this deployment." |
| 639 | local form choice help | "Can't run here: its image is missing from the sandbox host." |
| 640 | local Settings field help | "Default size" |
| 640 | local Settings field help | "No default size available" |
| 640 | local Settings field help | "Offer a size that can run first." |
| 640 | local Settings field help | "No size can run here." |
| 640 | local Settings field help | "Default template" |
| 640 | local Settings field help | "No default template available" |
| 640 | local Settings field help | "Offer a template that can run first." |
| 640 | local Settings field help | "No offered template fits the available sizes." |
| 640 | local Settings field help | "No template can run here." |
| 640 | local Settings field help | "It can't be unchecked in these settings." |
| 640 | local Settings field help | "They can't be unchecked in these settings." |
| 640 | local Settings field help | "You can remove it from the offer." |
| 640 | local Settings field help | "You can remove them from the offer." |
| 640 | prohibited here (not an output) | "or offer one that can" |
| 641 | local Settings field help | "Images this deployment allows outside the template catalog." |
| 641 | local Settings field help | "Allowed images don't bypass this creation block." |
| 641 | local Settings field help | "Allowed here doesn't mean this image is ready to use." |
| 650 | `check.component` → `recoveryCopy.checkLabel` | "Sandboxes availability check" |
| 650 | `check.component` → `recoveryCopy.checkLabel` | "Sandbox settings check" |
| 650 | `check.component` → `recoveryCopy.checkLabel` | "Sandbox detail check" |
| 650 | `check.component` → `recoveryCopy.checkLabel` | "Sandbox creation check" |
| 650 | action `.label` (ordered per §A) | "Check again" |
| 650 | `recoveryCopy.recordHint` | "Use Check again here to check this sandbox. To check the workspace list, open Sandboxes." |
| 652 | `check.lines` time/suffix | "27 Nov 2026, 14:32:15 UTC" |
| 652 | `check.lines` time/suffix | " (again)" |
| 652 | `check.lines` time/suffix | " (check {n} this second)" |
| 657 | `check[0]` | "Availability changed — checked {checkedAt}" |
| 658 | `check[0]` | "The sandbox list is available — checked {checkedAt}" |
| 658 | `check[0]` | "Sandbox settings are available — checked {checkedAt}" |
| 658 | `check[0]` | "This sandbox opened — checked {checkedAt}" |
| 659 | `check[0]` | "Couldn't confirm availability — tried {checkedAt}" |
| 659 | `check[1]` | "You're offline. Reconnect and try again." |
| 660 | `check[0]` | "Couldn't confirm availability — tried {checkedAt}" |
| 660 | `check[1]` | "Your browser couldn't reach the server. Check your connection, then try again." |
| 661 | `check[0]` | "Couldn't confirm availability — tried {checkedAt}" |
| 661 | `check[1]` | "The check took too long. Try again in a moment." |
| 662 | `check[0]` | "Couldn't confirm availability — tried {checkedAt}" |
| 662 | `check[1]` | "The server didn't get an answer in time. Try again in a moment." |
| 663 | `check[0]` | "Couldn't confirm availability — tried {checkedAt}" |
| 663 | `check[1]` | "Your Future AGI session ended. Sign in again." |
| 663 | `check.secondary.label` | "Sign in" |
| 663 | action `.label` (ordered per §A) | "Check again" |
| 664 | `check[0]` | "Couldn't confirm availability — tried {checkedAt}" |
| 664 | `check[1]` | "Your sign-in doesn't have access to finish this check. Ask your workspace admin to check your access to Sandboxes." |
| 664 | `check[1]` | "your workspace admin (an Owner or Admin of {workspace})" |
| 664 | `check[1]` | "We couldn't confirm your sign-in. Reload the page and try again." |
| 666 | `check.secondary.label` | "Sign in" |
| 666 | action `.label` (ordered per §A) | "Check again" |
| 666 | `check[1]` | "We couldn't start the check. Try again in a moment." |
| 666 | `check[1]` | "Wait {retryAfter} seconds, then try again." |
| 666 | `check[1]` | "1 second" |
| 666 | `check[1]` | "a few seconds" |
| 666 | `check[1]` | "The check didn't complete. Try again in a moment." |
| 668 | `check.secondary.label` | "Sign in" |
| 668 | action `.label` (ordered per §A) | "Check again" |
| 676 | prohibited here (not an output) | "below" |
| 677 | local list entry | "New sandbox" |
| 677 | local list entry | "New sandbox" |
| 679 | local Settings/chrome | "Continue to Templates" |
| 679 | local Settings/chrome | "Save" |
| 679 | local Settings/chrome | "Sandbox settings saved." |
| 679 | local Settings/chrome | "Back to Sandboxes" |
| 679 | action `.label` (ordered per §A) | "Check again" |
| 679 | local Settings/chrome | "Sandboxes" |
| 685 | `title` | "Sandboxes are off on this deployment" |
| 685 | `body[0]` | "No reason was confirmed." |
| 685 | prohibited here (not an output) | "No sandbox host is connected." |
| 687 | `request.diagnosticRows` label/value → `request.text` | "Not reported by the server" |
| 730 | wire matching/exclusion only | "Sandboxes are turned off on this deployment during an upgrade." |
| 730 | wire matching/exclusion only | "Sandboxes need the artifact store and the accounts plane; this deployment has neither wired." |
| 734 | wire matching/exclusion only | "Sandboxes are not enabled on this deployment." |
| 735 | wire matching/exclusion only | "Sandboxes aren't set up on this deployment." |
| 736 | wire matching/exclusion only | "Sandboxes aren't set up." |
| 737 | wire matching/exclusion only | "Sandboxes aren't available on this deployment." |
| 738 | wire matching/exclusion only | "Sandboxes are not available on this deployment." |
| 739 | wire matching/exclusion only | "Sandboxes are off on this deployment." |
| 740 | wire matching/exclusion only | "Sandboxes are unavailable on this deployment." |
| 741 | wire matching/exclusion only | "Sandboxes aren't available right now." |
| 743 | wire matching/exclusion only | "Omega isn't responding right now. Try again in a moment." |
| 743 | wire matching/exclusion only | "Service unavailable." |
| 743 | wire matching/exclusion only | "Sandboxes are not available on this deployment: it runs sandboxes on its sandbox machine only, and builds no local container engine." |
| 743 | wire matching/exclusion only | "Sandboxes are paused for this region." |
| 745 | `title` | "Sandboxes are off on this deployment" |
| 745 | `body[0]` | "No reason was confirmed." |
| 745 | `change` or its exact substitution | "check Sandboxes and restore access" |
| 745 | `createReason` | "Can't create sandboxes: Sandboxes are unavailable." |
| 745 | `settingsSubtitle` | "Settings appear here when Sandboxes are available again." |
| 745 | `check[0]` | "Still unavailable — checked {checkedAt}" |
| 745 | `check[1]` | "Share the request with your deployment admin." |
| 745 | `check[1]` | "Ask your workspace admin to pass the request on." |
| 930 | `request.diagnosticRows` label/value → `request.text` | "Workspace" |
| 930 | `request.diagnosticRows` label/value → `request.text` | "{workspace}" |
| 931 | `request.diagnosticRows` label/value → `request.text` | "What was checked" |
| 931 | `request.diagnosticRows` label/value → `request.text` | "Sandboxes availability" |
| 931 | `request.diagnosticRows` label/value → `request.text` | "Sandbox settings" |
| 931 | `request.diagnosticRows` label/value → `request.text` | "This sandbox" |
| 932 | `request.diagnosticRows` label/value → `request.text` | "Finding" |
| 932 | `request.diagnosticRows` label/value → `request.text` | "We don't know what's preventing Sandboxes from opening." |
| 933 | `request.diagnosticRows` label/value → `request.text` | "Status" |
| 933 | `request.visibleStatus` / `diagnosticRows` | "503 — unavailable" |
| 934 | `request.diagnosticRows` label/value → `request.text` | "Version" |
| 934 | `request.diagnosticRows` label/value → `request.text` | "{version}" |
| 934 | `request.diagnosticRows` label/value → `request.text` | "Not reported by the server" |
| 935 | `request.diagnosticRows` label/value → `request.text` | "Possible explanation" |
| 935 | `request.diagnosticRows` label/value → `request.text` | "This deployment may be running an older version. This check did not confirm that." |
| 936 | `request.diagnosticRows` label/value → `request.text` | "Server message" |
| 936 | `request.diagnosticRows` label/value → `request.text` | "Not available to share" |
| 937 | `request.diagnosticRows` label/value → `request.text` | "Checked at" |
| 937 | `request.diagnosticRows` label/value → `request.text` | "{checkedAt}" |
| 937 | `request.diagnosticRows` label/value → `request.text` | "Not recorded" |
| 938 | `request.diagnosticRows` label/value → `request.text` | "Requested change" |
| 938 | `request.diagnosticRows` label/value → `request.text` | "Please check Sandboxes and restore access." |
| 1129 | `check[1]` | "Share the request with your deployment admin." |
| 1131 | `request.diagnosticRows` label/value → `request.text` | "Sandboxes availability" |
| 1131 | `request.diagnosticRows` label/value → `request.text` | "Sandbox settings" |
| 1131 | `request.diagnosticRows` label/value → `request.text` | "This sandbox" |
| 1131 | `request.diagnosticRows` label/value → `request.text` | "What was checked" |
| 1132 | `check[1]` | "Share the request with your deployment admin." |
| 1132 | `check[1]` | "Ask your workspace admin to pass the request on." |
| 1135 | `body[1]` | "You can {change} in Sandbox settings." |
| 1135 | `body[0]` | "No available size meets the blocked templates' requirements." |
| 1135 | `check[0]` | "Workspace limit reached — checked {checkedAt}" |
| 1135 | `check.lines` time/suffix | " (check {n} this second)" |
| 1135 | `check.lines` time/suffix | " (again)" |
| 1466 | Phase 2 adapter fallback, bypasses model | "Couldn't show sandbox recovery." |
| 1466 | Phase 2 adapter fallback, bypasses model | "Check again" |
| 1468 | `createReason` | "Can't create sandboxes: availability could not be confirmed." |
| 1468 | action `.label` (ordered per §A) | "Checking…" |
| 568–572, K3 472–476 | `request.recipient` | "your deployment admin" / "your workspace admin" |
| 473–475 | First-mention role fragments in `body[1]` or eligible help | "an Owner or Admin of {workspace}" / "the person who runs Future AGI for your organization" |

The slash in the last two rows separates alternatives, not output bytes. `Copy details` uses the same deployment-admin **request** success sentence, not the legacy details toast. Throttling expands the wait with singular/plural and the exact fallback (e.g. `Wait 1 second, then try again.` and `Wait a few seconds, then try again.`). Scoped ready and the Settings return do not imply a successful create. The old creation headline is expressly superseded, not a fallback.

## Examples (JS fixtures and expected K1 values)

The builders below are fixture shorthand, not exported production APIs or a claim of live admission. `active: 0, max: 1` here means only the visible count is lower. Use exact output comparisons after expanding the spreads.

```js
const epoch = Date.UTC(2026, 10, 27, 14, 32, 15);
const t = "27 Nov 2026, 14:32:15 UTC";
const admin = {
  canEdit: true,
  canOpenUpdates: false,
  role: "admin",
  workspaceName: "Example Lab",
};
const member = { ...admin, canEdit: false, role: "member" };
const updater = { ...admin, canOpenUpdates: true };
const list = { workspaceId: "ws_example", kind: "list", recordId: null };
const issue = { issuedAt: 100, sequence: 1 };
const slot = (kind, family = null) => ({ kind, family });
const wire = (patch = {}) => ({
  operation: "list",
  origin: "http",
  status: 200,
  marker: null,
  reason: slot("absent"),
  message: slot("absent"),
  reasonAuthority: null,
  reasonFamily: null,
  diagnostic: null,
  record: null,
  settingsDenial: null,
  create: null,
  failure: null,
  ...patch,
});
const emptyCaps = {
  createRefusal: null,
  sizes: [],
  templates: [],
  defaultSizeId: null,
  defaultTemplateId: null,
};
const noCandidates = { ordinaryFormUsable: false, pairs: [], repairs: [] };
const answer = (identity, patch = {}) => ({
  scope: list,
  generation: 1,
  issue,
  source: "read",
  primaryComponent: "list",
  checkedAt: epoch,
  identity,
  wire: wire(),
  caps: null,
  offer: null,
  candidates: noCandidates,
  cap: { visibleActiveCount: null, maxActiveSandboxes: null },
  ...patch,
});
const evidence = (current, patch = {}) => ({
  scope: current?.scope ?? list,
  generation: 1,
  component: "list",
  surface: "list",
  current,
  held: null,
  check: null,
  interactions: {
    checking: false,
    hasStartedManualCheck: Boolean(patch.check),
    openedSetup: false,
    bodyVisible: true,
    workspaceAdminDefined: false,
    returnCheck: false,
  },
  ...patch,
});
const marker = (field, full = false) => ({
  field,
  code: "sandboxes_unavailable",
  full,
  templateBlock: null,
  findings: [],
});
const offCaps = { ...emptyCaps, createRefusal: marker("deployment", true) };
const c1 = answer("host", {
  caps: offCaps,
  wire: wire({
    marker: "deployment-off",
    reasonAuthority: "stock-or-absent",
  }),
});
const upgrade = answer("upgrade", {
  caps: offCaps,
  wire: wire({
    marker: "deployment-off",
    reason: slot("canonical", "upgrade"),
    reasonAuthority: "reason",
    reasonFamily: "upgrade",
  }),
});
const c3 = answer("service", {
  wire: wire({
    status: 503,
    marker: "deployment-off",
    reasonAuthority: "stock-or-absent",
    diagnostic: { status: 503, version: null, redactedMessage: false },
  }),
});
const neutral = answer("neutral", {
  caps: offCaps,
  wire: wire({
    marker: "deployment-off",
    reason: slot("nonstock"),
    reasonAuthority: "unresolved",
  }),
});
const large = {
  id: "large",
  label: "Large",
  available: false,
  refusedBy: "host",
  minimumSizeId: null,
  findings: [
    {
      kind: "host",
      itemId: "large",
      required: [{ value: 4, unit: "GB" }],
      observed: [{ value: 3.8, unit: "GB" }],
    },
  ],
};
const small = {
  id: "small",
  label: "Small",
  available: true,
  refusedBy: null,
  minimumSizeId: null,
  findings: [],
};
const base = {
  id: "base",
  label: "Base",
  available: true,
  refusedBy: null,
  minimumSizeId: "small",
  findings: [],
};
const pair = {
  sizeId: "small",
  templateId: "base",
  formValid: true,
  fit: "verified",
};
const repair = {
  pair,
  netChange: true,
  save: "verified",
  badDefault: false,
  requiresEditEvidence: true,
};
const mixedOffer = {
  offeredIds: { size: ["small", "large"], template: ["base"] },
  storedCount: { size: 2, template: 1 },
  requiresEdit: true,
};
const c4 = answer("full-size", {
  wire: wire({ marker: "other-create-refusal" }),
  caps: {
    ...emptyCaps,
    sizes: [{ ...small, available: false, refusedBy: "workspace" }, large],
    templates: [base],
    createRefusal: marker("size", true),
  },
  offer: {
    ...mixedOffer,
    offeredIds: { ...mixedOffer.offeredIds, size: ["large"] },
    storedCount: { ...mixedOffer.storedCount, size: 1 },
  },
  candidates: {
    ...noCandidates,
    repairs: [
      {
        ...repair,
        kind: "offer-size",
        excludedIds: { size: ["small"], template: [] },
        removeIds: [],
      },
    ],
  },
});
const c5 = answer("partial-size", {
  caps: {
    ...emptyCaps,
    sizes: [
      small,
      {
        ...large,
        findings: [
          {
            kind: "host",
            itemId: "large",
            required: [],
            observed: [],
          },
        ],
      },
    ],
    templates: [base],
    defaultSizeId: "small",
    defaultTemplateId: "base",
  },
  offer: mixedOffer,
  cap: { visibleActiveCount: 0, maxActiveSandboxes: 1 },
  candidates: {
    ordinaryFormUsable: true,
    pairs: [pair],
    repairs: [
      {
        ...repair,
        kind: "cleanup-size",
        excludedIds: { size: [], template: [] },
        removeIds: ["large"],
      },
    ],
  },
});
const check = (component, kind, answerIdentity, patch = {}) => ({
  component,
  kind,
  answerIdentity,
  issue: { issuedAt: 101, sequence: 2 },
  completedAt: epoch,
  previousIdentity: answerIdentity,
  sameSecondOrdinal: 1,
  failure: null,
  ...patch,
});
const readReady = (kind) =>
  answer(`ready-${kind}`, {
    scope: {
      ...list,
      kind,
      recordId: kind === "record" ? "sbx_example" : null,
    },
    primaryComponent: kind,
    issue: { issuedAt: 101, sequence: 2 },
    wire: wire({
      operation: kind,
      record: kind === "record" ? "opened" : null,
    }),
    caps: kind === "record" ? null : c5.caps,
    candidates: {
      ...noCandidates,
      ordinaryFormUsable: kind === "list",
      pairs: kind === "list" ? [pair] : [],
    },
  });

const act = (id, label, target = null) => ({ id, label, target });
const again = act("check-again", "Check again");
const guide = act("open-setup-guide", "Open setup guide", "setup-guide");
const updates = act("open-updates", "Open Updates", "updates");
const settings = act("open-settings", "Open Sandbox settings", "sizes");
const depCopy = act("copy-request", "Copy request for your deployment admin");
const workCopy = act("copy-request", "Copy request for your workspace admin");
const details = act("copy-details", "Copy details for your deployment admin");
const signIn = act("sign-in", "Sign in", "sign-in");
const blankRequest = {
  recipient: null,
  label: null,
  text: null,
  toast: null,
  diagnosticRows: [],
  visibleStatus: null,
};
const blankCheck = (component) => ({
  component,
  outcome: null,
  lines: [],
  secondary: null,
});
const blank = (component = "list") => ({
  cause: null,
  title: null,
  body: [],
  actor: null,
  change: null,
  destination: null,
  primary: null,
  secondary: [],
  request: blankRequest,
  check: blankCheck(component),
  canCreateNow: false,
  createReason: null,
  settingsSubtitle: null,
});
const handoff = (action, recipient, text) => ({
  ...blankRequest,
  recipient,
  label: action.label,
  text,
  toast: `Request copied. Paste it to ${recipient}.`,
});
const deploy = "your deployment admin";
const workspace = "your workspace admin";
const depLine = (change) =>
  `Ask your deployment admin (the person who runs Future AGI for your organization) to ${change}.`;
const memLine = (change) =>
  `Send the copied request to your workspace admin (an Owner or Admin of Example Lab) so they can ask the person who runs Future AGI for your organization to ${change}.`;
const editLine = (change) =>
  `As a workspace admin (an Owner or Admin of Example Lab), you can ${change}.`;
const depDraft = (sentence, change) =>
  `Workspace: Example Lab\n${sentence}\nPlease ${change}.\nChecked at: ${t}`;
const memDraft = (sentence, change) =>
  `Workspace: Example Lab\n${sentence}\nPlease pass this to the deployment admin and ask them to ${change}.\nChecked at: ${t}`;
const editDraft = (sentence, change, extra) =>
  `Workspace: Example Lab\n${sentence}\n${extra}In Sandbox settings, please ${change}.\nChecked at: ${t}`;
const hostSentence = "No sandbox host is connected.";
const hostChange = "connect a sandbox host to this deployment";
const unavailableSubtitle =
  "Settings appear here when Sandboxes are available again.";
const unavailableReason = "Can't create sandboxes: Sandboxes are unavailable.";
const deployModel = (
  cause,
  title,
  sentence,
  change,
  createReason,
  settingsSubtitle,
) => ({
  ...blank(),
  cause,
  title,
  body: [sentence, depLine(change)],
  actor: "deployment-admin",
  change,
  destination: "deployment",
  primary: depCopy,
  secondary: [again],
  request: handoff(depCopy, deploy, depDraft(sentence, change)),
  createReason,
  settingsSubtitle,
});
const hostAdmin = {
  ...deployModel(
    "HOST",
    "Sandboxes are off on this deployment",
    hostSentence,
    hostChange,
    "Can't create sandboxes: no sandbox host is connected.",
    "Sizes, network and limits appear here once a sandbox host is connected.",
  ),
  secondary: [guide, again],
};
const hostMember = {
  ...hostAdmin,
  body: [hostSentence, memLine(hostChange)],
  primary: workCopy,
  secondary: [again],
  request: handoff(workCopy, workspace, memDraft(hostSentence, hostChange)),
};
const reasonAdmin = deployModel(
  "REASON",
  "Sandboxes are unavailable on this deployment",
  "Sandboxes are paused during an upgrade.",
  "confirm when the upgrade is complete",
  "Can't create sandboxes: an upgrade is in progress.",
  unavailableSubtitle,
);
const serviceSentence =
  "We don't know what's preventing Sandboxes from opening.";
const serviceChange = "check Sandboxes and restore access";
const visibleStatus = { label: "Status", value: "503 — unavailable" };
const diagnosticRows = [
  { label: "Workspace", value: "Example Lab" },
  { label: "What was checked", value: "Sandboxes availability" },
  { label: "Finding", value: serviceSentence },
  visibleStatus,
  { label: "Version", value: "Not reported by the server" },
  {
    label: "Possible explanation",
    value:
      "This deployment may be running an older version. This check did not confirm that.",
  },
  { label: "Checked at", value: t },
  {
    label: "Requested change",
    value: "Please check Sandboxes and restore access.",
  },
];
const serviceUpdater = {
  ...deployModel(
    "SERVICE",
    "Sandboxes are unavailable",
    serviceSentence,
    serviceChange,
    unavailableReason,
    unavailableSubtitle,
  ),
  primary: details,
  secondary: [updates, again],
  request: {
    ...handoff(
      details,
      deploy,
      diagnosticRows.map(({ label, value }) => `${label}: ${value}`).join("\n"),
    ),
    diagnosticRows,
    visibleStatus,
  },
};
const editModel = (
  cause,
  title,
  sentence,
  change,
  extra,
  createReason,
  settingsSubtitle,
) => ({
  ...blank(),
  cause,
  title,
  body: [sentence, editLine(change)],
  actor: "workspace-admin",
  change,
  destination: "sizes",
  primary: settings,
  secondary: [workCopy, again],
  request: handoff(workCopy, workspace, editDraft(sentence, change, extra)),
  canCreateNow: createReason === null,
  createReason,
  settingsSubtitle,
});
const fullSizeAdmin = editModel(
  "SIZE_NONE",
  "Sandbox creation is blocked by size",
  "Large needs 4 GB of memory, but the sandbox host has 3.8 GB.",
  "offer Small so people can create a sandbox",
  "Blocked sizes in the workspace offer: Large.\n",
  "Can't create sandboxes: no usable size is available.",
  "Review the sandbox sizes and limits for this workspace.",
);
const mixedSizeAdmin = editModel(
  "SIZE_SOME",
  "Some sandbox sizes can't run here",
  "Large exceeds the sandbox host's capacity; Small can run here.",
  "remove Large from the size offer and keep Small available",
  "Blocked sizes in the workspace offer: Large.\n",
  null,
  "Review the sizes people can use to create sandboxes.",
); // outlined New sandbox, not in secondary
const neutralAdmin = deployModel(
  "NEUTRAL",
  "Sandboxes are off on this deployment",
  "No reason was confirmed.",
  serviceChange,
  unavailableReason,
  unavailableSubtitle,
);
const readyModel = (component, prefix) => ({
  ...blank(component),
  cause: "READY",
  canCreateNow: component === "list",
  check: {
    ...blankCheck(component),
    outcome: "ready",
    lines: [`${prefix} — checked ${t}`],
  },
});
const c8OverService = {
  ...serviceUpdater,
  check: {
    ...blankCheck("list"),
    outcome: "failed",
    lines: [
      `Couldn't confirm availability — tried ${t}`,
      "The server didn't get an answer in time. Try again in a moment.",
    ],
  },
};
const c8SignedOut = {
  ...c8OverService,
  check: {
    ...c8OverService.check,
    lines: [
      `Couldn't confirm availability — tried ${t}`,
      "Your Future AGI session ended. Sign in again.",
    ],
    secondary: signIn,
  },
};
const c8ReauthRequired = {
  ...c8OverService,
  check: {
    ...c8OverService.check,
    lines: [
      `Couldn't confirm availability — tried ${t}`,
      "Future AGI needs a recent check that it's you. Confirm it's you if the page asks, then check again.",
    ],
    secondary: null,
  },
};

// Each tuple: [evidence, viewer, expected Recovery].
const examples = [
  [evidence(c1), admin, hostAdmin],
  [evidence(c1), member, hostMember],
  [evidence(upgrade), admin, reasonAdmin],
  [evidence(c3), updater, serviceUpdater],
  [evidence(c4), admin, fullSizeAdmin],
  [evidence(c5), admin, mixedSizeAdmin],
  [evidence(neutral), admin, neutralAdmin],
  ...[
    ["list", "The sandbox list is available"],
    ["settings", "Sandbox settings are available"],
    ["record", "This sandbox opened"],
  ].map(([component, prefix]) => {
    const current = readReady(component);
    return [
      evidence(current, {
        component,
        surface: component,
        check: check(component, "answer", current.identity, {
          previousIdentity: "prior-off",
        }),
      }),
      admin,
      readyModel(component, prefix),
    ];
  }),
  [
    evidence(null, {
      held: c3,
      check: check("list", "failure", c3.identity, {
        failure: { kind: "http-504", retryAfter: null },
      }),
    }),
    updater,
    c8OverService,
  ],
  [
    evidence(null, {
      held: c3,
      check: check("list", "failure", c3.identity, {
        failure: { kind: "signed-out", retryAfter: null },
      }),
    }),
    updater,
    c8SignedOut,
  ],
  [
    evidence(null, {
      held: c3,
      check: check("list", "failure", c3.identity, {
        failure: { kind: "reauth-required", retryAfter: null },
      }),
    }),
    updater,
    c8ReauthRequired,
  ],
];
```

## G. Phase 1 test ownership

Tests are in `frontend/src/sections/omega/sandboxes/__tests__/`. Start each title with the **actual §4 ID**, one separating space and a scenario, e.g. `L004 names the deployment admin and exact change for each reason`, `BS-RESOLVER-FROZEN slot failure preserves held service handoff`. For a parameterized case keep the ID first in each expanded title. Reuse IDs across files only for the separate seam assertions shown here. Unit coverage supports, never replaces, a shot, route, clipboard, retry-counter, or live admission requirement in the same acceptance row.

| File                            | Acceptance rows (IDs to prefix tests)                                                                                                                                                                                                                               | Owned invariant                                                                                                                                                                                                                                                                                                                                                                                                                |
| ------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `recovery.test.js`              | §4 `L004`, `L001`, `L009`, `L011`, `L012`, `L013`, `L014`, `L015`, `L031`–`L036`, `L058`                                                                                                                                                                            | Canonical exact C1/C2/neutral × role/action/body/request, first-mention vocabulary, no member guide or proxy prose, next step not duplicated.                                                                                                                                                                                                                                                                                  |
| `recovery.test.js`              | §4 `L024`, `L026`, `L053`, `L085`, `L086`, `L089`, `L091`, `L092`, `L127`, `L144`, `L145`, `L147`; §4.1 `R2-COPY-SCOPED-READY`, `R2-SIGNIN-RESULT`, `BS-RESOLVER-FROZEN`; §4.2 `R3-GAP-S5-READY-WITH-REFUSAL`                                                       | Frozen shape/nulls for full, ready and held failure; changed hidden-body line; exact ready component plus orthogonal Settings refusal; paired failure projection; all C8 lines and the signed-out-only slot action; three accepted same-second completions and no draft suffix.                                                                                                                                                |
| `recovery.test.js`              | §4 `L075`, `L079`, `L082`, `L083`, `L087`, `L090`, `L093`, `L095`, `L099`, `L104`, `L111`, `L124`, `L126`, `L128`–`L131`, `L133`, `L156`; §4.1 `R2-COPY-C6-TITLE`, `S7-CAP-TRANSITION`, `BS-POST-DRAWER`; §4.2 `R3-B1-NO-CAP-PROOF`, `R3-COPY-S8-TOO-BIG`           | Hard/ambiguous blocks, admitted pair/count/fail-closed gate, markers vs image policy, withheld membership and known measurements, actual net savable fit and two-card destination, offered blocker wins, typed full vs local POST projection, exact C6 subtypes and cap lines without a broad creation claim. C7 live replay proof remains external.                                                                           |
| `recovery.test.js`              | §4 `L045`, `L134`, `L138`, `L140`, `L141`, `L142`, `L143`, `L149`; §4.1 `BS-AUTH-REVOKE`; §4.2 `R3-GAP-S9-1`                                                                                                                                                        | Ordered diagnostic serialization/visible row, scope value and no duplicate, unknown/validated/rejected version, untrusted presence omission, A/U to M reprojection of retained C3 and W/C4, no lingering privileged names/target/status.                                                                                                                                                                                       |
| `sandboxesRecoveryWire.test.js` | §4 `L001`, `L012`, `L026`, `L045`, `L053`, `L130`, `L138`, `L141`, `L144`, `L147`, `L149`; §4.1 `BS-RESOLVER-FROZEN`, `S6-RECORD-OUTCOMES`, `BS-POST-DRAWER`; §4.2 `R3-B4-CONFLICT`, `R3-B4-STOCK-SUBSTANTIVE`, `R3-B4-MESSAGE-FALLBACK`, `R3-GAP-S1-WIRE-CONFLICT` | Actual mocked-network JSON `Response` through shared client + adapter, 200/coded 409/503 canonical/alias and masked/unknown/stock/absent/unreadable cases, nested reason object control, diagnostic facts and version, post-retry mint without final answer (same status control), record terminal vs pre-read and POST full vs local. The `L001` and R3 transport-to-render checks still belong to their integration harness. |
| `recoveryRead.test.js`          | §4 `L026`, `L027`, `L053`, `L082`, `L088`, `L089`, `L091`, `L101`, `L144`, `L147`; §4.1 `BS-READ-PRECEDENCE`, `S6-RECORD-OUTCOMES`; §4.2 `R3-B3-POST-CHECK`, `R3-GAP-S6-PASSIVE-TERMINAL-RETIREMENT`, `R3-GAP-S8-1`                                                 | Controlled promises for all seven rows (both attachment orders), cancellation + real failure, expected member denial, no halfway staged publication, same-key generation/drain, passive terminal retirement, drawer close and exact fresh-after-promotion GET count. No UI or mutation; use the integration rows for actual keyboard/focus, POST and real transport behavior.                                                  |

`BS-ADMISSION-GATE` is a live gate, not one of the three green unit files. The hard marker has independent legacy tests (§E); `BS-IMPORT-BOUNDARY` is a later source-inventory check, not a Phase 1 resolver test. No new test title may contain the task's banned terms; use phrasing such as `ignores a repeated activation`.

## Spec choices and boundaries

- SPEC 459, 825, 1448: use a sentence tuple and a closed symbolic target union. Local/ancillary UI copy uses the bindings in §F rather than extending the frozen object. Ready/terminal/no-answer models are distinct; a signed-out check is not a new cause enum member (469, 666).
- SPEC 560, 1005: do not restate a runnable choice as a separate `{names}` line if its availability is already stated in the cause; an independently proven **membership** line is still useful even when the item's name is in the measured cause. Where membership is provably inherited and has no saved kept items, omit the blocked saved-offer lines (541, 1040, 1137).
- SPEC 635, 1040, 1403: a lower visible count gates an already admitted mixed list entry without proving spare capacity; an unavailable count/limit cannot gate it open. For a typed mixed answer with missing cap comparison use the same availability-not-confirmed copy used by the fail-closed adapter instead of claiming capacity.
- SPEC 658, 946, 1029, 1415: readiness is about the actual scope read; the setting check can be ready while the same Settings response still truthfully blocks creation. A list-backed paired read says only that the list is available, never that a POST succeeded. Do not substitute a list/Settings check for a record GET.
- SPEC 730–745, 818: a present reason object is unreadable, not absent; JSON null is treated as omission, an actual non-empty unsupported string is never omission. Report a safe 503 message-presence row only for actual observed substantive unshareable message text, not a non-string value or a conflict between shareable aliases. All other 503 facts stay safe and scoped.
- SPEC 821, 1040, 1462, 1466–1468: keep legacy confirmed-block rationale before migration; use the Phase 2 availability-not-confirmed reason for an independently guarded ambiguous entry. Invalid resolver shape/authority during migration must use the spec's Phase 2 shell, not recover from legacy text or a suggested live mutation.

## Contradictions

- **Unclassified incomplete record read.** SPEC 799 says an incomplete, paused or cancelled attempt _without a required failure_ is not C8. SPEC 952 includes “unclassified incomplete reads” among C8 manual record outcomes, without requiring a real failure. These differ for an incomplete record attempt with neither a confirmed result nor a real failed required leg. The discrepancy is not a reason to manufacture a failure subtype; Phase 1 coordinator tests must assert the explicit precedence-table rule, and a record integration case with a real 504/network/mint failure remains independently testable. Clarification is needed if §3.4 intended a terminal C8 for incompleteness alone.
- No other contradictory Phase 1 behavior found. The r1 broad creation headline is explicitly superseded and does not compete with the current scoped-ready copy.

## Orchestrator rulings (binding)

- **SPEC 799 vs 952 is not a contradiction.** SPEC 952's "unclassified incomplete reads" are record reads that ended in an actual failure the client cannot classify (SPEC 666: "For other unclassified read failures, use 'The check didn't complete. Try again in a moment.'"). SPEC 799's rule stands for attempts with no failure at all: a paused, cancelled or superseded attempt publishes no result and no C8. A manual record read that ends in an actual unclassified failure publishes C8 with that line 2.
- **Detail mount and the list subscription (SPEC 951).** The detail page's existing `useSandboxList()` subscription that supplies the role bit is allowed; it can never advance the record state or provide facts for the record check, and no record check refetches the list as a substitute. "Zero list substitutions" (BS-HARNESS-SMOKE) means exactly that, not zero list GETs on mount.
- **BS-ADMISSION-GATE is failed-unverified** in this build (no isolated supported deployment; mocked network only). See `docs/ux/ome36-build/ADMISSION-GATE.md`. The resolver still implements the §3.5 evidence rule (R3-B1-NO-CAP-PROOF), but no browser positive C7 replay exists and no fixture POST success is ever used as admission.

## H. Phase 2 renderer seam (orchestrator, binding for Phase 2 writers)

Owners (list page in 2A; Settings leaf 2B; detail page 2C; banner/drawer through the list owner 2D/2E) build `evidence` from the coordinator's accepted answers and the live `viewer`, call `resolveRecovery` through `guardRecovery` (below), and pass one **render bundle** down. Renderers never call the resolver, the legacy copy builders or the coordinator themselves.

```ts
type RecoveryBundle = {
  model: Recovery | null; // validated K1 model; null when fallback
  fallback: boolean; // resolver threw or returned an invalid/unauthorized model
  checking: boolean; // owner transaction pending ("Checking…", aria-busy, guarded repeat)
  onCheck: () => void; // delegates to the owner's coordinator; never refetches itself
  onInteraction: (name: "openedSetup") => void; // owner records accepted interactions
  surface: "list" | "banner" | "drawer" | "settings" | "record";
  scopeKey: string; // workspace + component + generation; clipboard/feedback reset when it changes
};
```

- `lib/recoveryGuard.js` (new, written by the 2A owner writer) exports `guardRecovery(evidence, viewer, resolve = resolveRecovery)` → `{ model, fallback }`. It catches throws and validates the returned model against §A (all keys, closed action ids/targets, one primary, request/diagnostic privileges for the current viewer: no `open-settings`/`open-updates`/`open-setup-guide`/diagnostic rows that the live viewer may not have, `canCreateNow` consistency with `createReason`). Invalid → `{ model: null, fallback: true }`. Later owners reuse it.
- Fallback rendering (all surfaces, §5 Phase 2): text "Couldn't show sandbox recovery." plus only the permitted scoped "Check again" (and safe navigation / Close in the drawer). No cause, timed success, diagnostic, copy, Updates or Settings link. A list or banner fallback also disables "New sandbox" with the visible reason "Can't create sandboxes: availability could not be confirmed." (aria-describedby). A fault never grants creation.
- `SandboxesOffState` gains a `recovery` prop (a `RecoveryBundle`); when present it renders only from it (title, two body sentences, cue above actions, C3 visible status row, ordered actions with exactly one filled primary, one `CheckResult` slot under the actions, the "Show what will be copied" disclosure below, member recipient help in the copy cell). Without `recovery` it keeps its b67d6afa props path for unmigrated consumers (`SandboxErrorState` until 2C) — remove that path only in Phase 3.
- `OffActions.jsx` gains model-driven exports (e.g. `RecoveryActions`, `RecoveryCheckResult`, `RecoveryCopy`) that bind action descriptors by `id`: `copy-request`/`copy-details` → clipboard write of `model.request.text` with the 4 s inline "Copied" state and `model.request.toast` live text, rejection fallback "Couldn't copy the request. Try again." + focused, selected read-only "Request text" field, no snackbar; `open-setup-guide` → existing `SELF_HOST_DOCS` in a new tab then `onInteraction("openedSetup")`; `open-updates` → `paths.dashboard.settings.updates`; `open-settings` → `sandboxSettingsHref(target)` (or in-page card focus on Settings); `check-again` → `onCheck` (focusable busy state, label "Checking…", 16 px icon box, stable label x); `sign-in` (only `model.check.secondary`) → the host sign-in flow per §3.2 "Signed-out action and return". Legacy `CopyRequest`/`CheckResult`/`CheckAgain` exports keep working for `CreateRefusalBanner` (2D) and `CreateBlockedPanel` (2E).
- `OffDiagnostic.jsx` gains `rows` (ordered `{label,value}`) rendering one accessible table; legacy `facts` path kept until its last consumer moves.
- The list owner keeps the New sandbox entry in every list branch including off: enabled only when `model.canCreateNow` (outlined on C5/C7), otherwise disabled with the visible `model.createReason` wired by `aria-describedby`; the Phase 1 legacy guard stays in force (a nonempty marker never enables entry).
