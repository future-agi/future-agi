# Changelog

## Unreleased

### Bug Fixes

- **evals:** Editing one dataset column's evaluation no longer changes the evaluation's default version for everyone else.
- **gateway:** Changing a provider's base URL or API format now requires its API key in the same save, so a saved key is never sent to a new address. This includes changing a Bedrock region or a Vertex project or location, which changes the provider's address; the edit dialog explains why it asks for the key again. Unchanged settings still save without re-entering the key.
- **evals:** Versions of an evaluation now keep its choices and whether several may be picked; restoring a version or setting it as the default restores them.
- **integrations:** GitHub connection views now use only the organization and workspace the request is signed in to, and no longer fall back to another organization of the user when none is set.
- **evals:** BLEU and CodeBLEU keep scoring short exact matches correctly and again use add-one smoothing for unmatched n-gram orders in answers of four or more tokens.

- **accounts:** Changing a member's role through the older role update endpoint now changes their access level as well as the role name, in the organization, the workspace and any pending invite. A pending invite's workspace access follows the change, so accepting it no longer restores the old workspace levels. When the person moves from Admin or Owner to a lower organization role, their access in every other workspace of the organization, both their current memberships and any pending invite, is lowered to the new role's workspace level, so no workspace admin access is left behind; re-setting or raising a role leaves other workspaces unchanged. Changing the role of someone who has not accepted their invite yet no longer fails: their waiting memberships, and any workspace membership the change adds or restores, take the new level and stay inactive until they accept. Lowering a pending Owner invitee is not refused as demoting the last owner, since only active owners count. An account with no membership row in the organization that is given an organization role now gets a membership row at that role rather than Viewer, and someone whose memberships in the organization were all deleted, such as a cancelled invitee, is refused with a 400. A removed or deactivated member with no pending invite is also refused with a 400 until they are reactivated, as on the members role endpoint. The endpoint now refuses, with a 403, to assign a role above the caller's own level or to change a member at or above the caller's level, matching the members role endpoint. The same applies to workspace roles: unless the caller is an organization owner or admin, they must be an admin of that workspace, as on the members endpoint, and can only change the workspace role of someone below them there, where each person's level is the higher of their organization and workspace level, counting a workspace role from an invite that has not been accepted yet. Re-inviting someone through the older workspace invite endpoint now restores their removed workspace membership at the invited role's level, rather than at the level it had before it was removed.
- **annotations:** Open returned disagreed items from the Agreement tab in the appropriate workspace mode, show when the returned list is capped, and offer persistent recovery for unavailable items.
- **evals:** A Protect Flash guardrail check whose model reply has no readable verdict (empty, cut short, or with an unrecognized answer) now returns Failed instead of Passed, matching Protect. Readable replies are unchanged.
- **evals:** In template usage, two multi-choice runs scored 75% and 0% now average to 37.5%. Older mapped selections still use the mean of their choice weights; empty or malformed results do not count as scored runs.
- **integrations:** Sync logs and the Slack install and channel endpoints now use only the organization the request is signed in to, and no longer fall back to the user's profile organization when none is set. Sync logs then return nothing, and the Slack endpoints refuse the request.
- **sdk:** The v1 eval endpoint used by guardrails now returns `null` as the output when an evaluation gives no verdict, instead of an empty string.
- **evals:** A code evaluator published without choosing a model now runs in eval tasks and other runs instead of erroring before its code starts. A model or prompt stored on its version no longer reaches the code evaluator; LLM evaluators still use their version's model and prompts.
- **gateway:** Keep a provider out of routing until the cooldown from its latest failure has elapsed, including failures from calls already in flight. Existing readmission and recovery callbacks are unchanged.
- **simulate:** For a score eval set to reverse its output, the Runs tab, trend graph, eval summary and SDK analytics and runs averages and percentiles now use the reversed score, so they match the run results page instead of showing the raw score. The older execution detail page still lists each call's raw score below these averages.
- **simulate:** Version History Compare now shows a file as binary, with no line counts or hunks, when part of it past the first 64 KiB is not valid UTF-8, as the file viewer does. It no longer reports such a file as fully deleted or fully added, and no longer caches that diff.
- **simulate:** Chat and prompt simulation runs no longer stay Running when ten or more older runs never finish. The run monitor now cycles through every open run, ten per minute, instead of only checking the ten oldest.
- **observe:** When a cluster analysis produced no root cause at all, its generic last-resort summary no longer replaces an earlier finished analysis or gets posted to the linked Linear issue. A synthesis the model actually wrote - including one a budget ceiling pushed it to write - still saves and notifies as before.
- **model-hub:** Saving an AI provider key in a workspace now adds or updates that workspace's own key and leaves the organization-wide key unchanged, so other workspaces keep using it. Saving with no workspace still updates the organization-wide key. The provider list shows the workspace's own key when it has one, editing a key never moves it into another workspace, and only an organization admin can change or delete the organization-wide key.
- **observe:** Vapi call imports resolve their API key and assistant once per run, checked against the connection's organization and workspace (for a connection saved without a workspace, the agent's own workspace in that organization) and the linked agent's current version, and use that one pair for every page, call log and recording copy. When the current version has credentials bound to it, those are used. An import stops before listing any calls if its agent is outside the connection's organization or workspace, has no Vapi key saved anywhere, or has bound credentials that belong to another provider (such as Bland) or another version. Such an import keeps its import position and counts as failed. Keys saved before credentials were tied to a version, including the agent's own key and a saved key that belongs to another version, are still read as before until re-entering them is required.
- **falcon:** Revoking an API key through Falcon no longer brings back a key that was deleted while the revoke was in progress. Falcon now reports the key as not found, and the deleted key stays out of the API keys list.
- **integrations:** Creating an integration connection now takes its organization only from the request's validated organization and workspace, never from the user's profile organization, and refuses a workspace outside that organization. Under normal sign-in the request organization is already set, so connections are created as before.
- **annotations:** Listing an organization's members, and choosing or acting as an annotation queue member or workspace admin, now require an active membership of that organization. A workspace membership on its own is no longer enough, so people whose organization membership is inactive, removed or missing can no longer list its members or be added to its queues, and the annotator picker no longer offers them.

### Epoch result labels during a rolling update

Epoch now labels results with no held-back cases “Proven on the targets only” instead of “Limited validation” ([#4248](https://github.com/future-agi/future-agi/pull/4248)). Until the page and backend both use the new version, you may see one of two differences:

- **Old page, new backend:** The Epoch list shows no strength label, and the ship dialog gives no draft warning. The pull request still opens as a draft on GitHub when the repository supports drafts. Reload the page after the rollout to see the new label.
- **New page, old backend:** The result card shows both labels. The list and ship dialog say “Proven on the targets only”, but the backend still marks the pull request’s title and body as “Limited validation”.

The update does not rewrite existing pull requests. Those opened by the old backend keep “Limited validation” for results with no held-back cases, or “Verified by Epoch” and the “Verdict: Verified” heading for verified results. The underlying results do not change.

## [1.63.0](https://github.com/future-agi/future-agi/compare/v1.62.0...v1.63.0) (2026-12-03)


### Features

* **collector:** bound how long a project's PII setting is served ([a7e07ba](https://github.com/future-agi/future-agi/commit/a7e07ba9ae05e6cb2cc983ec340158cd6bc6d133))
* **simulate:** lock and run splits of an environment started from a prebuilt one ([ef06661](https://github.com/future-agi/future-agi/commit/ef0666103482449359795d7eedfe842ace7bed48))
* **simulate:** turn Observe sessions, calls and traces into environment tests inside the Add scenarios drawer ([cd914fc](https://github.com/future-agi/future-agi/commit/cd914fc05f06d7dfbb0dd5bc270ce58e0a1b6abe))


### Bug Fixes

* **datasets:** apply the outbound address policy to API-call and vector-DB columns ([e20680f](https://github.com/future-agi/future-agi/commit/e20680f74c255a8f2cb62c4eb99962d9148e8795))
* **falcon-ai:** keep chat frames to conversations in the socket's workspace ([58de2be](https://github.com/future-agi/future-agi/commit/58de2be2fe83cb6d0010a2d10f59b8c7cb2167af))
* **falcon-ai:** use only workspaces and memories the member can access ([3e35532](https://github.com/future-agi/future-agi/commit/3e355327c633b7162775a813d358403d555933eb))
* **falcon-ai:** use only workspaces and memories the member can access ([aa52cc0](https://github.com/future-agi/future-agi/commit/aa52cc0d9a2def91169296e7bcf6bc6d423e5987))
* **mcp:** refuse revoked OAuth access tokens until they expire ([8a56a8e](https://github.com/future-agi/future-agi/commit/8a56a8e86260c955986346357cf3fd72c32c696e))
* **metrics:** publish metrics for legacy projects without a workspace ([94f8d39](https://github.com/future-agi/future-agi/commit/94f8d392bc0151f7ef12b680d0ed19ee369d3c4c))
* **model-hub:** check eval, knowledge base and version refs before any write ([222f056](https://github.com/future-agi/future-agi/commit/222f05675746195cccd28e878ee967536a2b4ef7))
* **model-hub:** keep experiment comparisons and assistant search within the organization ([732fed0](https://github.com/future-agi/future-agi/commit/732fed0926fd22dd15eb971d7457252f28c90fd1))
* **simulate:** keep the review's waiting toast off its Add button ([4fde950](https://github.com/future-agi/future-agi/commit/4fde9507b43add8a5022cb1af79d554bcf3e021d))
* **simulate:** stopping a finished run keeps its outcome ([1f96f76](https://github.com/future-agi/future-agi/commit/1f96f765bac6ba890a88967495a595f257a29d11))
* **skills:** close follow-ups to the skill-load source denylist ([a4a8eea](https://github.com/future-agi/future-agi/commit/a4a8eeae45b546d7b3fa024fcc8d6cff3f0677e6))
* **skills:** keep the API path prefix in Skills install commands ([c1f7809](https://github.com/future-agi/future-agi/commit/c1f780983fb7801d21acbe712e8c242e80f23243))
* **tracer:** limit trace and span writes to the request organization ([ef56836](https://github.com/future-agi/future-agi/commit/ef56836297d0fa1496c70d4e025622ac28a7df19))
* **tracer:** look up custom eval configs and their references within scope ([fa1cfcc](https://github.com/future-agi/future-agi/commit/fa1cfcce865278d96628f6019b84976061ae45ec))
* **tracer:** scope span eval configs and bulk relation ids to the organization ([05e32e1](https://github.com/future-agi/future-agi/commit/05e32e10a654e3115d265e63400b6b31b64bf97f))
* **tracer:** send provider calls with the project's own workspace key ([c5e59c5](https://github.com/future-agi/future-agi/commit/c5e59c53206f82491af0a32a69c78fde4460e0dd))
* **voice:** bind saved credentials to their version and destination ([7bca7b7](https://github.com/future-agi/future-agi/commit/7bca7b7ad1d9bdf838eb44d8c2f3b0d8d9fd1beb))

## [1.62.0](https://github.com/future-agi/future-agi/compare/v1.61.0...v1.62.0) (2026-12-03)


### Features

* **collector:** resolve each project's PII redaction setting ([becd9f6](https://github.com/future-agi/future-agi/commit/becd9f6731ab5f1114bc90918e819a807da2135f))
* **simulate:** approve an agent's design before every build, World & tools tab, scenario tags ([afdd9b0](https://github.com/future-agi/future-agi/commit/afdd9b086d3569bd1e10c620cac3f45645aa848a))
* **skills:** let operators exclude skill loads from a chosen source per workspace ([5033a50](https://github.com/future-agi/future-agi/commit/5033a50d960f40871e412d9ef46789ccd50bda1d))


### Bug Fixes

* **accounts:** hold two-factor verification limits per account and under concurrent requests ([760a1e2](https://github.com/future-agi/future-agi/commit/760a1e2e6508de57006b977428045bb3a9205fa4))
* **collector:** count failed dead-letter writes and lost rows ([1fbac8e](https://github.com/future-agi/future-agi/commit/1fbac8e89af8129049dafc8bac0db9398e917566))
* **evals:** read audio data URLs with parameters and test the strict path end to end ([f4e5a16](https://github.com/future-agi/future-agi/commit/f4e5a1607ef44e20cd2e1cff38e0710be3a0067b))
* **filter-panel:** reopen negated text filters and __ field names ([cc85f79](https://github.com/future-agi/future-agi/commit/cc85f7971228288b82c83da53ffd8f9714d83557))
* **frontend:** keep read-only and write-only markers on nullable contract fields ([b880837](https://github.com/future-agi/future-agi/commit/b8808377c24de96ff8385e8bd4bdea4298064f74))
* **gateway:** let a platform-marked key use the platform's speech credentials ([77ae77e](https://github.com/future-agi/future-agi/commit/77ae77ef361bad8f68431c87aeb2f6dbeab5d47c))
* **model-hub:** document the prompt folder list response envelope ([c1c3e1f](https://github.com/future-agi/future-agi/commit/c1c3e1f73d135d74d9b250e11e2a2d773d8407ef))
* **simulate:** group dataset-column rows from the run's own calls only ([15f5791](https://github.com/future-agi/future-agi/commit/15f5791dbcce2baffa1ba773aa0b6d8fcb20d4f3))
* **simulate:** keep probe tracebacks out of the credential probe log ([0749ace](https://github.com/future-agi/future-agi/commit/0749ace1fcd1785102e43d13ccddfe94907d2c9a))
* **simulate:** keep scenario archive rewrites byte-identical and skip same-value field edits ([3c14dee](https://github.com/future-agi/future-agi/commit/3c14dee3e4caea630ea9c253d913eb0cb0febe5d))
* **simulate:** never start a replayed or retried build without an approved design ([33528f1](https://github.com/future-agi/future-agi/commit/33528f1ed01f94c1cdc3fed2530d9c67026abcd6))
* **simulate:** read a kept pair as a mapping before checking its keys ([f80f827](https://github.com/future-agi/future-agi/commit/f80f82731a30817975a6b90d6b9f25bc0b04f8ec))
* **simulate:** read harness archives only from the job's own storage paths ([acc1ae4](https://github.com/future-agi/future-agi/commit/acc1ae474ebbd5366e07c4ae949b66e083bfe1e4))
* **simulate:** record one text call usage event per prompt chat simulation ([b94d3ba](https://github.com/future-agi/future-agi/commit/b94d3ba75521209f5065b1fb80fe12430a352d99))
* **simulate:** reserve design keys at job creation and scope design review lookups ([f0d6fa3](https://github.com/future-agi/future-agi/commit/f0d6fa34fb5dbd7f20ac4a3e3ed3aa91a2e1bf74))
* **simulate:** reserve design keys at job creation and scope review lookups ([e9273f3](https://github.com/future-agi/future-agi/commit/e9273f39df1de68ea3bb9ce5d4986d6ad85c08eb))
* **simulate:** reserve design_review and read only the job's own contract keys ([06d892f](https://github.com/future-agi/future-agi/commit/06d892fd88c0c769c6894d870fa5907b72395bf4))
* **simulate:** show each call's graded outcome in the conversation run detail ([a1fa5db](https://github.com/future-agi/future-agi/commit/a1fa5dbe5d790b0d4a9c3f89f00aa6d259813624))
* **skills:** keep a skill's tags when a publish request omits tags ([ae7f1d6](https://github.com/future-agi/future-agi/commit/ae7f1d6be5d496f7adb6b27cfcccf63c64af4027))
* **skills:** show the latest move in the skill page's move chip ([db6cb25](https://github.com/future-agi/future-agi/commit/db6cb2560949ed3b079583bedfce36c1007a26d4))
* **tracer:** resolve each project's PII setting by its identity, not its name ([328a8f5](https://github.com/future-agi/future-agi/commit/328a8f59363f89e9aee17521cbcc6bbc57097cfb))
* **tracer:** scrub the input and output keys conversion stores, on batch ingest ([62eff32](https://github.com/future-agi/future-agi/commit/62eff326e2d5b74dfb4c34121b9c58816e0da88d))


### Performance Improvements

* **observe:** start the LLM tracing trace list before project detail arrives ([2a91370](https://github.com/future-agi/future-agi/commit/2a91370c355c4622e1161aa4de3ab8d06fe00e3e))

## [1.61.0](https://github.com/future-agi/future-agi/compare/v1.60.0...v1.61.0) (2026-12-02)


### Features

* **agents:** remove and check an agent's values; a values-only change becomes production ([b08e36e](https://github.com/future-agi/future-agi/commit/b08e36e1aebe903247a1ed3bb32fc9dab7914c1b))
* **mcp:** simulation actors, workers, lifecycle and readiness tools ([d79ec0b](https://github.com/future-agi/future-agi/commit/d79ec0be1d159c37b0efc3425a77ba9c239fee07))
* **simulate:** a coding agent can't read held-back cases by any path, and submits over MCP ([21c91b9](https://github.com/future-agi/future-agi/commit/21c91b90e8bc99d5d2f521565166076e46155083))
* **simulate:** check a stopped run's calls by the ids sent when placed ([05fcc1b](https://github.com/future-agi/future-agi/commit/05fcc1b2498a564e9939b474306ccb51e8b797cc))
* **simulate:** compare two trials of a scenario side by side ([d21d8cd](https://github.com/future-agi/future-agi/commit/d21d8cdbdbce6dc0298e115fae9f55a6047867f1))
* **simulate:** fix with your coding agent from the run header only, with SIM-E2E-053 ([eacf0e8](https://github.com/future-agi/future-agi/commit/eacf0e849e69d4119f3ad5beec3a31e48ffaca5e))
* **simulate:** integrate environment uploads with grounded scenario generation ([abaecdb](https://github.com/future-agi/future-agi/commit/abaecdb84b7b601b854873cd10d1e97d29e97054))
* **simulate:** offer the coding agent from the run header only ([6a4c105](https://github.com/future-agi/future-agi/commit/6a4c1051d9b1dbdd3a1b03799c42481d71c92666))
* **simulate:** one actor list, role-first rows and join presets on the actors tab [TH-10943] [agent] ([89b0eeb](https://github.com/future-agi/future-agi/commit/89b0eebe53d399713d06071c8d20e2d7740a379e))
* **simulate:** show each compared run's lock and split, and warn when a run isn't comparable with the baseline ([749b8cd](https://github.com/future-agi/future-agi/commit/749b8cd383e2965b5030b1837a7704dbb32c7757))
* **simulate:** use a code agent with a ready environment, as a Retell or Vapi agent (TH-11453) ([f1c1416](https://github.com/future-agi/future-agi/commit/f1c1416cea8a4227ed999b3b8124ba383335c7c0))
* **simulate:** use a code agent with a ready environment, as a Retell or Vapi agent (TH-11453) ([5b8cd95](https://github.com/future-agi/future-agi/commit/5b8cd958ffef616b8cd7c0b3e59ba038aa2c3603))
* **tracer:** derive typed metadata attributes at ingest ([8c9d511](https://github.com/future-agi/future-agi/commit/8c9d511c807b7887ae6ae402b10c6395790a3a67))
* **tracer:** filter traces by numeric and boolean metadata values ([cb2dbe5](https://github.com/future-agi/future-agi/commit/cb2dbe5142abfa480e1061f7aa53693f022e773b))


### Bug Fixes

* **accounts:** answer an undecryptable reset token with 400 ([074210b](https://github.com/future-agi/future-agi/commit/074210bd46ddc588b4077cbc8bebb96c521acd5d))
* **accounts:** answer an undecryptable reset token with 400 ([59ff819](https://github.com/future-agi/future-agi/commit/59ff8191dc9e5dbcd3da289cdda08f1436d44d8c))
* **accounts:** limit sign-ups per source IP and per email domain ([20ed13c](https://github.com/future-agi/future-agi/commit/20ed13c2b1c0438b1decfc4f02f8031150a95940))
* **accounts:** limit sign-ups per source IP and per email domain ([9e62baf](https://github.com/future-agi/future-agi/commit/9e62bafb7fe210180cd0772b603d64acd305ac4f))
* **accounts:** refuse credentials containing a NUL byte as invalid ([1d1c320](https://github.com/future-agi/future-agi/commit/1d1c320075a61b8e6d7c8e63abb6e76af5dc3099))
* **accounts:** refuse sign-ups from email-testing inbox domains ([1f6d3c3](https://github.com/future-agi/future-agi/commit/1f6d3c3c10b4f54344f0fb4b0e11c41e178b454b))
* **accounts:** refuse sign-ups from email-testing inbox domains ([d8dd8cf](https://github.com/future-agi/future-agi/commit/d8dd8cf167a9cc79b326c24675071903134caf69))
* **accounts:** refuse sign-ups from four more throwaway domains ([4118e3a](https://github.com/future-agi/future-agi/commit/4118e3adb204cd1bbe7765bb9b052f5dbc73fa7c))
* **accounts:** refuse sign-ups from four more throwaway domains ([a239502](https://github.com/future-agi/future-agi/commit/a239502d2a636b629ba2d545feeb2bd980683ef7))
* **accounts:** return an empty goals array when user goals are unset ([5123122](https://github.com/future-agi/future-agi/commit/51231229247a35c25c051e9a52344195fe8e53c9))
* **accounts:** skip the sign-up IP cap for addresses inside the deployment ([8b43e32](https://github.com/future-agi/future-agi/commit/8b43e32122f888c07aa48219eb71a7c4a31512a3))
* **ci:** apply the file policy only once its checker exists ([b3cf1a2](https://github.com/future-agi/future-agi/commit/b3cf1a23fe16a496780d4db384d3555dcdaef6b3))
* **ci:** fail an E2E leg whose restore could not be undone, and review fixes ([082dbe0](https://github.com/future-agi/future-agi/commit/082dbe0007f1e4535314ddaa9464e547d22cd226))
* **ci:** give the extended overlay job the release pointer too ([72ecfa8](https://github.com/future-agi/future-agi/commit/72ecfa8c85b31009192fe6785251448ae619b49c))
* **ci:** let a target without the file policy take the reviewed allowlist ([43002ec](https://github.com/future-agi/future-agi/commit/43002ec78ba2827e4e6319148fb991d766aa76a3))
* **ci:** let a target without the file policy take the reviewed allowlist ([a395964](https://github.com/future-agi/future-agi/commit/a39596455d6265ce6033808067e05dc68aacd86a))
* **ci:** pair EE with the release pointer for a release-please PR ([4f3fa0c](https://github.com/future-agi/future-agi/commit/4f3fa0c1e8304daef231bd3d96b5e1c48788831b))
* **ci:** pair EE with the release pointer for a release-please PR ([c644cbf](https://github.com/future-agi/future-agi/commit/c644cbfac8cf4732e8ae06a5c126778094d4d8cd))
* **ci:** pair satellites of a release-please PR with the release pointer ([f967c67](https://github.com/future-agi/future-agi/commit/f967c6716a1d8ebef7007e452c59ee5f90710fae))
* **ci:** pass the release pointer to checkout-ee and pin the new action ([935677b](https://github.com/future-agi/future-agi/commit/935677b125f145e05010a4a057eedaf5a92d3122))
* **ci:** pin checkout-ee to the version that sends its token on stdin ([d2dfdbb](https://github.com/future-agi/future-agi/commit/d2dfdbbb785b973384046232303b3c5ea8023f9a))
* **ci:** pin checkout-ee to the version that sends its token on stdin ([6a74dc3](https://github.com/future-agi/future-agi/commit/6a74dc332b0d209b0957b33e7eb6dc5d635325e5))
* **ci:** retry ghcr's rate-limit reply instead of failing at once ([0254d33](https://github.com/future-agi/future-agi/commit/0254d33f78231b1417404e5effe09b573233b618))
* **ci:** send the EE token to curl on stdin and require jq up front ([3545a84](https://github.com/future-agi/future-agi/commit/3545a84b91890899f62d30afaeaf1353e3aa0338))
* **ci:** send the EE token to curl on stdin and require jq up front ([6e68eb2](https://github.com/future-agi/future-agi/commit/6e68eb2e584790252b18ab085e14c9c95cb7c55a))
* **collector:** keep insert errors unwrapped when no row is left out ([1192efc](https://github.com/future-agi/future-agi/commit/1192efc34cc93537020d139cddeb2cc5a5dd7e24))
* **collector:** never derive a non-finite metadata number ([fe4341c](https://github.com/future-agi/future-agi/commit/fe4341c405d4c8f898e29de1d531bbfef7359b73))
* **collector:** treat an overflowing cost sum as absent; one dead-letter write per insert for unencodable rows ([2436410](https://github.com/future-agi/future-agi/commit/2436410b28c59a7a099abbc12ed6ee4c3fb005e9))
* **collector:** treat non-finite text costs as absent and keep good rows when one cannot be encoded ([ddc4caf](https://github.com/future-agi/future-agi/commit/ddc4cafbfe990da88e129b08fb4e4674c09d0d5e))
* **collector:** treat non-finite text costs as absent; encode span rows per row ([07f3424](https://github.com/future-agi/future-agi/commit/07f3424de01910ffd02a97f223b05941e67c2e2e))
* **experiments:** keep an explicit api_key first for QualitativeEvaluator ([6d59b35](https://github.com/future-agi/future-agi/commit/6d59b359e70795cd0b52b3ba62d202ac4fdcc2b3))
* **gateway:** keep key type and organization out of reach of stored key metadata ([3922d65](https://github.com/future-agi/future-agi/commit/3922d655e31cea8cd7c1df06463ab70f1993e60d))
* **gateway:** keep managed keys on configured providers subject to credits ([0e2f4f1](https://github.com/future-agi/future-agi/commit/0e2f4f175fed54b607f31beecce38cfbe4950958))
* **gateway:** serve byok and managed keys only from their org's providers on lock, async, fallback and failover paths ([38e0359](https://github.com/future-agi/future-agi/commit/38e0359cd0decc672819373e63bdc8875e623b5f))
* **gateway:** serve byok keys only from their org's providers; managed keys keep configured providers subject to credits ([9558c31](https://github.com/future-agi/future-agi/commit/9558c311a5109355cb9bd36cb199f29ba62841a3))
* **llm:** build non-OpenAI provider clients only with that provider's key ([6480824](https://github.com/future-agi/future-agi/commit/6480824a69aed3fd4d6fa456312762e9c56b7000))
* **llm:** build non-OpenAI provider clients only with that provider's key ([553aa84](https://github.com/future-agi/future-agi/commit/553aa847cae19fb68fd7aecd09553d5987fd31e1))
* **llm:** keep the platform env key first; caller key only as its own provider's fallback ([dd05a05](https://github.com/future-agi/future-agi/commit/dd05a058ebf516dee1089a22cf651053412c93f6))
* **model_hub:** use the request's judge model when testing an LLM eval ([15a81af](https://github.com/future-agi/future-agi/commit/15a81af3c20cc297e57b4f9525c37a8edc2dad66))
* **model_hub:** use the request's judge model when testing an LLM eval ([c8cb67a](https://github.com/future-agi/future-agi/commit/c8cb67a1587776e22d606f56429723ad95361ad3))
* register eval-task Temporal search attributes through a one-shot service ([38b3a61](https://github.com/future-agi/future-agi/commit/38b3a61b37775fdfe014a946c0c04b447153e921))
* **release:** publish the first signed update manifest ([e02e76d](https://github.com/future-agi/future-agi/commit/e02e76d101f15cf1b20acfe0686bd3f71ae45b3d))
* **release:** publish the first signed update manifest ([fd7e892](https://github.com/future-agi/future-agi/commit/fd7e892fc3ead67696cdb1dff704cd5d377113ff))
* **sampling:** add the overflow attribute compatibility stage ([3aaab9d](https://github.com/future-agi/future-agi/commit/3aaab9d81e9aa573e3c4458b6ad14c24262a8448))
* **simulate:** a change of values that is dropped while it waits is offered, and its sentences say what happens ([ed00bb0](https://github.com/future-agi/future-agi/commit/ed00bb0c0b68f46754c07410f9580cf5fee527f6))
* **simulate:** a code agent's run reaches the package indexes it installs from (TH-11453) ([be3f864](https://github.com/future-agi/future-agi/commit/be3f8640a46a55238949150e9495bfea90cd6fe9))
* **simulate:** a code agent's run serves it on a port of its own (TH-11453) ([9a979f1](https://github.com/future-agi/future-agi/commit/9a979f153ebc25ee5a48d3195167de6924ea2eb9))
* **simulate:** a left-over card of a moved default is no offer of production ([114844a](https://github.com/future-agi/future-agi/commit/114844a36980b840f03f5e019017b872fc04027f))
* **simulate:** a legacy production adds no name to a rebuild's warning ([b6a0102](https://github.com/future-agi/future-agi/commit/b6a0102934441a43d42c14744560cdb5caa08e47))
* **simulate:** a run whose readiness can't be read is asked to try again, and the endpoint count is the merged one ([aeb2e72](https://github.com/future-agi/future-agi/commit/aeb2e7256383b7920115b14a1dfd273ca7315b02))
* **simulate:** an answer given before the closed card was made does not stop its replacement ([6c5dbab](https://github.com/future-agi/future-agi/commit/6c5dbab3d5d88555ef4aad138e02f4a118830891))
* **simulate:** bound source review activities and fence each acceptance attempt ([0789326](https://github.com/future-agi/future-agi/commit/0789326a5682d3664e863ad4bc0347e9cc5d2dcb))
* **simulate:** keep a ZIP upload's fingerprint from the client too ([f748ed3](https://github.com/future-agi/future-agi/commit/f748ed302f63a676e3376921ce8676fd9126f36a))
* **simulate:** keep run results accurate across trial counts, verdicts and settling runs ([41f42b4](https://github.com/future-agi/future-agi/commit/41f42b4fc2fec1728b1abdaa0968803fa6f3e9ca))
* **simulate:** keep scenario filter operators and guard ready-world runs and adaptations ([05466da](https://github.com/future-agi/future-agi/commit/05466da1122c859a67fd9942554c5a3eec312737))
* **simulate:** keep the authored scenario files in sandbox diagnostics ([6049621](https://github.com/future-agi/future-agi/commit/60496211e37f20880b1f4d1f69e2a1d349e8376d))
* **simulate:** keep the authored scenario files in sandbox diagnostics ([11f4006](https://github.com/future-agi/future-agi/commit/11f4006c72bf52ae234b7a70d142a6bf024c051b))
* **simulate:** keep the livekit cost breakdown when call usage is incomplete ([7149043](https://github.com/future-agi/future-agi/commit/7149043aed13d5ad3c247a1a3c3ef7797bebb41a))
* **simulate:** only a build with code reaches the package indexes from its chat sandbox (TH-11453) ([56c9949](https://github.com/future-agi/future-agi/commit/56c9949cf648a17eb3c4a1353c4af96463d4d18c))
* **simulate:** only production is offered again, and only a newer one holds a card back ([8b0de7c](https://github.com/future-agi/future-agi/commit/8b0de7ca69eed4b5cbcfee50d4229f812f798927))
* **simulate:** production is still offered where a change of values ends short ([1208846](https://github.com/future-agi/future-agi/commit/12088467ba613c64e9990df2970c38826afad6b3))
* **simulate:** read a call by its id when Vapi's list still shows it live ([fc9073e](https://github.com/future-agi/future-agi/commit/fc9073eac245189e6142de2e99ed7c6f37bd4225))
* **simulate:** read a new environment's fingerprint before its transaction ([da4148c](https://github.com/future-agi/future-agi/commit/da4148c7b663dbcd99dec31622d6936e3b247caa))
* **simulate:** read an upload's fingerprint before the version's transaction ([a1de3fa](https://github.com/future-agi/future-agi/commit/a1de3fae881e50b7be34a01163eada4e3680a815))
* **simulate:** save the fingerprint of an uploaded agent's code with its version ([10e41f0](https://github.com/future-agi/future-agi/commit/10e41f0746ccae95eb20b0f7e71d6a6ad0d25e28))
* **simulate:** say to fix the agent's start-up first where it keeps a re-check from starting ([a20c00e](https://github.com/future-agi/future-agi/commit/a20c00ea24b3cbfcd68e470c6e0510c721d9d59d))
* **simulate:** say what to do when a failed check names no fix ([6bb3c30](https://github.com/future-agi/future-agi/commit/6bb3c30469ce05846338a621fd34867b3d5fad0c))
* **simulate:** say what to do when a failed check names no fix ([ba2779c](https://github.com/future-agi/future-agi/commit/ba2779ceedcaac3d88ccfc93029639f83f683bc5))
* **simulate:** say why held scenarios wait, and ask for a re-check only where one can start ([9cc71ee](https://github.com/future-agi/future-agi/commit/9cc71ee88450623c6afe6ff4410e38e1cac43e6e))
* **simulate:** show a code agent's declared tools by name in environment settings (TH-11453) ([179d102](https://github.com/future-agi/future-agi/commit/179d1027c3cdb6f9cfc8d18d6a9efa1a2f26b194))
* **simulate:** test the compare picker and Try again, and split them out ([7a45710](https://github.com/future-agi/future-agi/commit/7a45710179061863d4ef3708e7cdf401744b881a))
* **simulate:** the type errors of the last change are fixed in the code ([143ffde](https://github.com/future-agi/future-agi/commit/143ffde6bbf20f75181e7ed80e13639944551c69))
* **simulate:** treat a customize copy as a copy, not a design ([0759c10](https://github.com/future-agi/future-agi/commit/0759c1011da1b1b99207dd75e6a3826a65e0ec65))
* **simulate:** type the stand-ins of the upload fingerprint tests ([2ceff5b](https://github.com/future-agi/future-agi/commit/2ceff5b9e37fc36dce375a3c81a02737e6eae425))
* **skills:** read display names by own key for producer-reported values ([cac31e0](https://github.com/future-agi/future-agi/commit/cac31e0a9d3e779acca62bec1680382c0bcad095))
* **skills:** read display names by own key for producer-reported values ([858f6d4](https://github.com/future-agi/future-agi/commit/858f6d4e1718de0c4ccf7b777b3464cf36f03a9b))
* **tracer:** keep metadata derivation in lockstep on huge integers ([0f8f4d6](https://github.com/future-agi/future-agi/commit/0f8f4d60221f81f81c104e9d0f4e9a42aa7e0bc6))
* **tracer:** price derived metadata entries and keep their eval values exact ([1fe5677](https://github.com/future-agi/future-agi/commit/1fe56770261d0cd8fd964c529c6cab812c666a8b))

## [1.60.0](https://github.com/future-agi/future-agi/compare/v1.59.1...v1.60.0) (2026-12-01)


### Features

* **collector:** expose usage-event loss counters and log loss as a structured line ([ba80cd3](https://github.com/future-agi/future-agi/commit/ba80cd3ea6e4c15eb75d972b6714e472284b6938))
* **collector:** trajectory config rework, schema gate and CI wiring ([e81c4b4](https://github.com/future-agi/future-agi/commit/e81c4b49b5e0be7212522258630bdfd351b7a43d))
* Compare up to 8 environment runs scenario by scenario ([9c429be](https://github.com/future-agi/future-agi/commit/9c429bed763c5cc8a7b02c20728a6b4710a1c587))
* **error-feed:** group issues by project, with an All Projects filter ([87306f6](https://github.com/future-agi/future-agi/commit/87306f6ca6aca29aa6c28811c15bc9a0d637fdc8))
* **error-feed:** group issues by project, with an All Projects filter ([d860ad8](https://github.com/future-agi/future-agi/commit/d860ad85132f03f850337f84027cfd054a277170))
* **error-feed:** project groups fold open and closed ([fb7afd8](https://github.com/future-agi/future-agi/commit/fb7afd8ee22ed6c052da0d498749b7b7091f4379))
* **gateway:** use Workload Identity for keyless Vertex and GCS credentials ([c615a60](https://github.com/future-agi/future-agi/commit/c615a6079e0337ad73fd0f0e9fc22bd1bcde7baf))
* **mcp:** add Epoch-from-issue tools to the epoch group ([736a400](https://github.com/future-agi/future-agi/commit/736a40097cd9edcc62a242ae20a58a9ffa17fefc))
* **mcp:** Epoch-from-issue tools in the epoch group ([09c61d0](https://github.com/future-agi/future-agi/commit/09c61d0364d68cc9148987304cf15114a0e5ed9c))
* **simulate:** a verify result says whether it held back a sample or a lock's test split ([e06d039](https://github.com/future-agi/future-agi/commit/e06d03904358f5dd65b1801731632b40abaddcae))
* **simulate:** an Epochs page lists every Epoch across your environments ([1b0adaa](https://github.com/future-agi/future-agi/commit/1b0adaa54b53d156d7c8a21ba5868cab06105ff6))
* **simulate:** an Epochs page lists every Epoch across your environments ([b6e92b7](https://github.com/future-agi/future-agi/commit/b6e92b7530bc60fb5b6e2398dd3afd1f06e5d849))
* **simulate:** environment history tab with one version timeline [TH-10546] [agent] ([2babd57](https://github.com/future-agi/future-agi/commit/2babd576f5de7b86dacf57240d5d45a0e5d5fb7d))
* **simulate:** register the pinned ready environments on every deploy (TH-7951) ([04a5533](https://github.com/future-agi/future-agi/commit/04a5533dfdce7af6b1573ed239dd1c645b719af6))
* **simulate:** run an environment from code ([9435625](https://github.com/future-agi/future-agi/commit/94356256409eb3644fedca1c30be51185ef545b2))
* **simulate:** run an environment from code ([0094a99](https://github.com/future-agi/future-agi/commit/0094a990e1d2040e8bf39e97ec196301f3400357))
* **simulate:** run the train or test split of a lock, and compare runs by split ([cad72ef](https://github.com/future-agi/future-agi/commit/cad72ef0c07febc988ba5ecaad536d4bc887d0b6))
* **trajectory:** exact-byte envelope v2 (collector writer + Python reader + shared fixtures) ([7a40794](https://github.com/future-agi/future-agi/commit/7a4079451f63794f9e1370f8dd9362cd1468ac14))


### Bug Fixes

* **accounts:** accept pending invites before the password sign-in membership check ([1860f48](https://github.com/future-agi/future-agi/commit/1860f487b89c56c74a2389ad8d29eb70af6cc881))
* **accounts:** accept punctuation as advertised on the invitation password form ([dfd8d13](https://github.com/future-agi/future-agi/commit/dfd8d1327684ea1177e97a014916734d9939bcdf))
* **accounts:** end sessions on logout and password reset; require verified passkeys for passwordless sign-in ([f298574](https://github.com/future-agi/future-agi/commit/f298574cefe04a7daa13da5015f296ba1180915d))
* **accounts:** keep cross-org invites inactive until accept ([3b8bac4](https://github.com/future-agi/future-agi/commit/3b8bac438d1a9e5b392599ea44e051fd7d16feef))
* **accounts:** keep real mail providers out of the disposable-domain check ([a61e357](https://github.com/future-agi/future-agi/commit/a61e357a50dcaa95dd66038fbb24a98ac25168ba))
* **accounts:** keep the reactivate refusal message in the view ([04d3f41](https://github.com/future-agi/future-agi/commit/04d3f4151892d2d239760c278e6f03e1bb6275f3))
* **accounts:** log a reason for every reCAPTCHA refusal ([0f0aca1](https://github.com/future-agi/future-agi/commit/0f0aca1ceb1a9deb97bab07ca7d27c18dfd91f51))
* **accounts:** only a signed-in session accepts invites from the org list; reactivate waits for a pending invite ([ca49923](https://github.com/future-agi/future-agi/commit/ca49923ea420105eaaf25e719bb3ad72f5aa015e))
* **accounts:** removing a member closes their pending invite in that organization ([7cb858b](https://github.com/future-agi/future-agi/commit/7cb858bfc28dcc10523be5c34c24ab78ff79bb8f))
* **accounts:** removing a waiting invitee cancels the invite; reactivate skips soft-deleted rows ([b37771b](https://github.com/future-agi/future-agi/commit/b37771b95929f205ee408c4c8e6d808b49c2b76d))
* **agents:** a late folder scan waits in the drop zone with Open ([e37953a](https://github.com/future-agi/future-agi/commit/e37953ab15354878fdf8c58287853170645ff5b5))
* **agents:** address review on the connect page ([e58ad1d](https://github.com/future-agi/future-agi/commit/e58ad1d57a132102d98af4dcb03587218edb9e2f))
* **agents:** Browse folder back to the outlined button ([683a12d](https://github.com/future-agi/future-agi/commit/683a12d0c9d250f5e77b58b672f268defc4f4427))
* **agents:** connect page uses the build drawer catalog, folder drop zone and Vapi/Retell/LiveKit/phone forms ([93fc9ff](https://github.com/future-agi/future-agi/commit/93fc9ffbd8839f9fa7bd6636e86edce0e9f37a40))
* **agents:** drop late folder scans; keep GitHub draft on platform close ([aafe058](https://github.com/future-agi/future-agi/commit/aafe0588948f972cf5869378be11ef01947dc941))
* **agents:** filled Connect and Browse folder buttons on the connect catalog ([eba6b94](https://github.com/future-agi/future-agi/commit/eba6b94aaa3bbe2f9bdf70cbc5b6810a25106440))
* **agents:** New agent page and build drawer share the connect catalog, folder drop zone and platform forms ([aee8b78](https://github.com/future-agi/future-agi/commit/aee8b78815228ad3356bc2e9ccb88f6251106775))
* **agents:** one primary next step, Solar prompt toggle, measured clamp ([3a85b34](https://github.com/future-agi/future-agi/commit/3a85b34edb42afbe46cfede84eb761c436f68fdf))
* **agents:** shorter Definition tab, primary next steps ([3bfbd4d](https://github.com/future-agi/future-agi/commit/3bfbd4d03e004c5f4b06ef3e051281b0368498f1))
* **agents:** shorter Definition tab, primary next steps ([3659e28](https://github.com/future-agi/future-agi/commit/3659e28c8819f9c10524889fc0b4318f64e1d1e5))
* **alerts:** show monitors without a project as needing one ([9023877](https://github.com/future-agi/future-agi/commit/9023877d868609f57cea6bdc7f74370ab7f74bf7))
* **alerts:** show monitors without a project as needing one ([27300ce](https://github.com/future-agi/future-agi/commit/27300ce30de2e6c9dc240bdad8e5de5a4204d4a8))
* **analytics:** read the PostHog host when PostHog starts ([1bdcb1c](https://github.com/future-agi/future-agi/commit/1bdcb1ccfa77d5bf31469570280702c025789e4d))
* **analytics:** reset the PostHog identity on automatic sign-out ([efdcd8b](https://github.com/future-agi/future-agi/commit/efdcd8b242a39cc95b69a05192e945d8c737d535))
* **annotations:** exclude archived labels from editable queues ([3a9bbc8](https://github.com/future-agi/future-agi/commit/3a9bbc851aff63c81d5b510055fe9727598943e6))
* **build:** stop retrying NLTK downloads on certificate errors ([b9ae6b4](https://github.com/future-agi/future-agi/commit/b9ae6b40b064a45d210a718b74451613fdaa9ddb))
* **celery:** commit expired result cleanup in bounded batches ([065d38d](https://github.com/future-agi/future-agi/commit/065d38d60f9d5be12188bc5a66df6bdffa43b8e3))
* **celery:** opt in to the queue that consumes result cleanup ([6833a06](https://github.com/future-agi/future-agi/commit/6833a060343e54194048abb307d0ac3aab3e5561))
* **celery:** route and batch the daily result cleanup ([ef12fc4](https://github.com/future-agi/future-agi/commit/ef12fc46a18cf74e95351620290f9c72042f7d76))
* **ci:** decide merge-group contract relevance against the landed base ([34a8682](https://github.com/future-agi/future-agi/commit/34a8682ef979a33a9cf3bcf1efbc12894d7c91d4))
* **ci:** decide merge-group contract relevance against the landed base ([dae60dc](https://github.com/future-agi/future-agi/commit/dae60dced4a2db6c9c276318b26c74af74daa471))
* **ci:** fail closed when a merge group's head has already landed ([e9fafd8](https://github.com/future-agi/future-agi/commit/e9fafd8d3d224086aa69983022f16a9f0911486b))
* **ci:** fail closed when a merge group's head has already landed ([8fd21be](https://github.com/future-agi/future-agi/commit/8fd21be958955a4e9eb3a784b87ae6f1c722a404))
* **ci:** preserve native measurement evidence on failure ([22b6b7e](https://github.com/future-agi/future-agi/commit/22b6b7e1d8dfcf54d67b2636dd79762a914625c1))
* **collector:** apply deadlines to Redis socket I/O ([434fc3e](https://github.com/future-agi/future-agi/commit/434fc3ec1316eaf1381824b053ff821a343db2d8))
* **collector:** back off stale billing mode lookups ([36f64f9](https://github.com/future-agi/future-agi/commit/36f64f959cad9e395ea7ae39dd170d190a3a8dea))
* **collector:** bound billing cache writes after slow database reads ([7c03506](https://github.com/future-agi/future-agi/commit/7c0350631dd4398efc2300c1c6e82485085406f1))
* **collector:** buffer eight batches during Redis stalls ([0f882c5](https://github.com/future-agi/future-agi/commit/0f882c5194f33b174b4807a393b2a30b196fc5ab))
* **collector:** centralize Redis timeout client ([189d932](https://github.com/future-agi/future-agi/commit/189d9320385adc3939b1ee2c6059b5914b246541))
* **collector:** expose usage delivery health counters ([813ff8b](https://github.com/future-agi/future-agi/commit/813ff8b469a6499b0c396878bc02dd6d31e302e8))
* **collector:** import context for drain-aware usage ([f50789c](https://github.com/future-agi/future-agi/commit/f50789c2b728f3581492088e639490f8339cc53b))
* **collector:** isolate cold billing database deadline ([f24984d](https://github.com/future-agi/future-agi/commit/f24984d5a672f6d72a94537aa756e10c027046b0))
* **collector:** keep inline ingest nonblocking during drains ([d631501](https://github.com/future-agi/future-agi/commit/d6315017efc3b8a5717268d3f62cbf9a08d437b1))
* **collector:** keep Redis stalls off trace ingestion ([4154acc](https://github.com/future-agi/future-agi/commit/4154acc2578b7a7f36e05ffa736699bf5dd2d521))
* **collector:** omit billing health when usage is disabled ([503cd57](https://github.com/future-agi/future-agi/commit/503cd5773e4c6bd16d938f1aba34cf78a06968fd))
* **collector:** open the trajectory gate in byte-exact proofs ([68023e9](https://github.com/future-agi/future-agi/commit/68023e986b8af4d3fee05d89a131ec98c280a367))
* **collector:** pipeline buffered billing writes ([fdf5bb6](https://github.com/future-agi/future-agi/commit/fdf5bb6e19f2603b5c27cba4b69615648dfe01cf))
* **collector:** preserve cold billing mode lookup budget ([42509cf](https://github.com/future-agi/future-agi/commit/42509cf588e92e7d0230b3fb7a735ce94c2d62bc))
* **collector:** retain dedup billing events during drains ([3f5eec4](https://github.com/future-agi/future-agi/commit/3f5eec404693eaddee5d65ff0acfcac3d0b9572f))
* **collector:** wait for bound listener addresses in ingestbench fixtures ([994c10d](https://github.com/future-agi/future-agi/commit/994c10dd375f3441484c8be517cab70a8d50885c))
* **compose:** keep the backend dev stacks' internal ports on loopback ([fdabec1](https://github.com/future-agi/future-agi/commit/fdabec1282ed8f1c8113ccd17b86b5634f9e91d1))
* **contracts:** type readiness fix refs as nullable ([4f47fbe](https://github.com/future-agi/future-agi/commit/4f47fbeec678f257f70cc63ea83fda88419d8e0b))
* **datasets:** allow cell inserts during locked file appends ([971dbf7](https://github.com/future-agi/future-agi/commit/971dbf73db541541d7bb0e8c0ee8d671d586e702))
* **docs:** cache repeated OpenAPI schema requests ([aa27fac](https://github.com/future-agi/future-agi/commit/aa27facac1c7423da353a52aefb240259dc6d221))
* **e2e:** accept compatible map widening and allOf reordering in the Skills contract guard ([7d3f418](https://github.com/future-agi/future-agi/commit/7d3f4188f6ce245c1cd551979cb006457c8a90e4))
* **e2e:** compare a new map field's whole schema with the shipped map value ([7039fa2](https://github.com/future-agi/future-agi/commit/7039fa2957960d2c713a3fcf7ce02109de763494))
* **e2e:** refuse a typed map replaced by a struct with incompatible fields ([da3c829](https://github.com/future-agi/future-agi/commit/da3c829a682f6394b3f60d1c77346ef00f0a7863))
* **e2e:** supply the standard backend fixtures for escalation checks ([a9b68cb](https://github.com/future-agi/future-agi/commit/a9b68cb1c5f2ebefe16b055fda085e171befe67b))
* **e2e:** supply the standard backend fixtures for escalation checks ([9749c13](https://github.com/future-agi/future-agi/commit/9749c138e275b0be9175290cd5e55ffe54ac3234))
* **error-feed:** use the shared closable dialog for escalation settings ([4e9b8f9](https://github.com/future-agi/future-agi/commit/4e9b8f93398f9047e634312f155db802e1935453))
* **error-feed:** use the shared closable dialog for escalation settings ([a38d498](https://github.com/future-agi/future-agi/commit/a38d498c174bdfb8f7582f38a488c4ee1c124c10))
* **evals:** align numeric similarity with the built-in score ([0a34ca7](https://github.com/future-agi/future-agi/commit/0a34ca7437010168180e7dcf9b00ba734cfbc815))
* **evals:** annotate the probe and seen collections in the spaced-field binder ([92ecf47](https://github.com/future-agi/future-agi/commit/92ecf4782368a4b148bdce202541ffe86bb172f4))
* **evals:** keep closed eval-task samples fixed at their snapshot cutoff ([3652f66](https://github.com/future-agi/future-agi/commit/3652f66912ff0c2323c1be00f00795a4e4fb00bc))
* **evals:** keep named characters intact when escaping Regex braces ([4ecfec1](https://github.com/future-agi/future-agi/commit/4ecfec13efa37dcd5722c7208be8c7fda0593ef6))
* **evals:** keep Regex function brace handling the same as the standard engine ([802e5b5](https://github.com/future-agi/future-agi/commit/802e5b5848d5001dfe146fdd16c3df98c101ccdc))
* **evals:** offline JSON Schema refs, value-bound spaced judge fields ([4a277c2](https://github.com/future-agi/future-agi/commit/4a277c257ee41e84a8c110b0f0832ba081fdc268))
* **evals:** resolve JSON Schema refs offline and bind spaced judge fields as values ([a4163a0](https://github.com/future-agi/future-agi/commit/a4163a0b6c5d178b0132f4c21971cf2147269e8c))
* **evals:** show an error toast when duplicating an evaluation fails ([2ef658e](https://github.com/future-agi/future-agi/commit/2ef658ee253704c6186705ee58169e534a8d55d9))
* **filter-panel:** show AND between query tokens in the query builder ([37e2695](https://github.com/future-agi/future-agi/commit/37e26956cfa7f3ebc9b7a3e532cc620e6bf22be5))
* **frontend:** preserve legacy picker query encoding ([138c24b](https://github.com/future-agi/future-agi/commit/138c24b8c75e80e2e2f68900bb998c553a135bf4))
* **gateway:** accept a passing chat verdict that ends with finish_reason eos ([142bc34](https://github.com/future-agi/future-agi/commit/142bc343c0aecfc363e54cccfc6949235d408ba2))
* **gateway:** accept hsts_max_age: 0 in the config file ([31f6468](https://github.com/future-agi/future-agi/commit/31f6468103891252911745da371bcf4181d565ee))
* **gateway:** keep completed A2A tasks completed on a late cancel ([024af1e](https://github.com/future-agi/future-agi/commit/024af1eb439ee7cd6d05c0b5d8e206ae3051c05e))
* **gateway:** read a punctuated chat flag verdict as flagged ([f3268cb](https://github.com/future-agi/future-agi/commit/f3268cb1c41f13c2d5ca94a409e56d335f1f5771))
* **gateway:** read text from content-part arrays in guardrails ([e374a02](https://github.com/future-agi/future-agi/commit/e374a02929e19241ea18ef8a7041dc716e5d3139))
* **gateway:** require a license token for chat completions when key auth is off ([f6b37e7](https://github.com/future-agi/future-agi/commit/f6b37e70333b089148ea6ad439b0bc8b4f0c77c4))
* **gateway:** send standard HTTP response headers on every response ([2fb303f](https://github.com/future-agi/future-agi/commit/2fb303f07a9aeab73e9cdccceaad854c13a4a71a))
* **gateway:** send standard HTTP response headers on every response ([9246e6d](https://github.com/future-agi/future-agi/commit/9246e6d0f520af757fb18b21aafa55c67edc837a))
* **gateway:** treat unreadable external guardrail verdicts as failures ([af6e6e3](https://github.com/future-agi/future-agi/commit/af6e6e3e691d90385a3d956d4d6ffd74cb4fc98c))
* identify completed witness output before interpreter shutdown ([ebc120a](https://github.com/future-agi/future-agi/commit/ebc120acadb7041aa0696b52a622fd08614e1a68))
* **install:** count readiness migration lines as attempts ([1609ec5](https://github.com/future-agi/future-agi/commit/1609ec514363001dfcf64d743239738831d5f413))
* **keys:** give each keys row one tab stop for its masked values ([72d1211](https://github.com/future-agi/future-agi/commit/72d1211cf5d561853cdd6d445dae129e4c562ea8))
* **keys:** give each keys row one tab stop for its masked values ([8673e6c](https://github.com/future-agi/future-agi/commit/8673e6c9607716269d02b78264239eeb44bf606a))
* **keys:** open the Keys page from the settings API keys address ([6d46fe8](https://github.com/future-agi/future-agi/commit/6d46fe803c62ad0a92571d6d1d44cbe838886afc))
* **mcp:** answer a server error when the refresh account check can't reach the database ([dbd83ca](https://github.com/future-agi/future-agi/commit/dbd83ca12a68c9ea435eabd25f7f02d945cabd18))
* **mcp:** check the account on every OAuth token use and limit client registration ([4427d71](https://github.com/future-agi/future-agi/commit/4427d7167e0a0516c2225dc1b2b82362f1f6a86f))
* **model_hub:** enforce queue-item review fields and scope prompt label and draft folder targets ([fd07336](https://github.com/future-agi/future-agi/commit/fd073369b7632998faf2f495bccfcbe84bc4062d))
* **model_hub:** lock parent template while assigning prompt labels ([a3c7e6d](https://github.com/future-agi/future-agi/commit/a3c7e6dc9ee864b28e8608ad78865aaf6ff11f09))
* **model_hub:** log delegated annotation imports before any score is written ([e7130ce](https://github.com/future-agi/future-agi/commit/e7130ce4dde55884a02d8b83ab4601ad58b577d6))
* **model-hub:** check the embedding model id when re-running a vector column ([45217b4](https://github.com/future-agi/future-agi/commit/45217b4ca851a8e9e66ff1f9fb5664d4575d0d47))
* **model-hub:** keep attached archived labels on queue update ([46dd20d](https://github.com/future-agi/future-agi/commit/46dd20d1a41a8c72d3b4a23212f9a8b5dcbc10ef))
* **model-hub:** record vector-database lookup failures as error cells ([1057428](https://github.com/future-agi/future-agi/commit/10574289b66324797584acf1fea7863584d515d5))
* **model-hub:** remove resolves the template the way assign does ([82c1220](https://github.com/future-agi/future-agi/commit/82c12207ad06f6c7be57a8e61f3e079df792072d))
* **model-hub:** retain attached archived queue labels ([534b87b](https://github.com/future-agi/future-agi/commit/534b87bcc7ac86089ce181d9d7509c436fc063fd))
* **model-hub:** scope attached archived labels to the request organization ([62e7b54](https://github.com/future-agi/future-agi/commit/62e7b54ed9cf0b6520cbdc1ffd5fcf1ff2eae0e0))
* **model-server:** count every file in module directories toward the Hub size limit; honour TRANSFORMERS_OFFLINE ([cab7eb0](https://github.com/future-agi/future-agi/commit/cab7eb00950444b39ddf43df0e133488016c7c04))
* **model-server:** count only downloaded files toward the Hub size limit and return the refusal reason ([4483065](https://github.com/future-agi/future-agi/commit/4483065b2dc42db304e04650687cd66647e9fda0))
* **model-server:** fetch exactly the counted Hub files and load them locally ([877df83](https://github.com/future-agi/future-agi/commit/877df83f981e53a321a4e52910ad1cef7b8c4209))
* **model-serving:** limit the size of Hub models named in requests ([8e2d931](https://github.com/future-agi/future-agi/commit/8e2d9310537c1c224e2319d491b5af11d3e28731))
* **model-serving:** load only the checked Hub files, refuse redirecting configs, build offline ([6848bf2](https://github.com/future-agi/future-agi/commit/6848bf2136eb2b3c8cd5acacb4cc8bb2f041efd6))
* name a Python shutdown crash after complete witness output in update rehearsal diagnostics ([757330c](https://github.com/future-agi/future-agi/commit/757330cacff2f66c2284d447669b81504d1926d0))
* **observe:** count traces, not spans, in the trace-view Traffic chart ([44e8d25](https://github.com/future-agi/future-agi/commit/44e8d258059dc19a45c5e403e9fdd2a0333e7b93))
* **observe:** fit the trace list and trace detail on phone-width screens ([71e1e1a](https://github.com/future-agi/future-agi/commit/71e1e1a659cbd3dab274b772d9f219ad0a8fc818))
* **observe:** keep narrow trace layouts separate from saved column visibility ([98a8aa5](https://github.com/future-agi/future-agi/commit/98a8aa51f3751cffdd85787d3c470868b48fb706))
* **observe:** keep session long-text IN queries under max_query_size ([7d9e128](https://github.com/future-agi/future-agi/commit/7d9e128acd60ce9f473d620421c6c593b2e1d3eb))
* **observe:** recover missing attribute picker search results ([42d7434](https://github.com/future-agi/future-agi/commit/42d743409b52ae2bd0e7d12520aea90d42cc15dc))
* **observe:** show hourly Last Active as within the last hour on the project list ([ef96323](https://github.com/future-agi/future-agi/commit/ef9632307999e90eb0ce317197e7a6b00ae056fe))
* preserve engine model output budgets ([3d5bbd0](https://github.com/future-agi/future-agi/commit/3d5bbd0da41f05711449af0629ef212d65f65b32))
* price model requests with lone surrogates ([b19e786](https://github.com/future-agi/future-agi/commit/b19e7861b125c18878a52e7a9b698e34c34aa2db))
* **prompts:** refuse label removal for a version with no template ([874cdff](https://github.com/future-agi/future-agi/commit/874cdff035ee832e25a85baf951f5c83874856c9))
* **prompts:** system-label remove and exclusive assign across versions ([3bd3c0d](https://github.com/future-agi/future-agi/commit/3bd3c0daf09695233babfbcc520c29ed7b1ee2fd))
* report host update status support in deployment-info ([8013d5d](https://github.com/future-agi/future-agi/commit/8013d5daf4d9b7fddde964c2896d5c3b4cd933d3))
* report host update status support in deployment-info ([77c4fc7](https://github.com/future-agi/future-agi/commit/77c4fc7c0fb8ebe50badffae8177ac7b75219dfb))
* **run-prompt:** ask for an OpenAI key only for the built-in gpt-4o-mini ([8729c42](https://github.com/future-agi/future-agi/commit/8729c4205715b2501a666dbf7549547abd8b0bbd))
* **run-prompt:** ask for an OpenAI key only for the built-in gpt-4o-mini ([0b61033](https://github.com/future-agi/future-agi/commit/0b610331663e9f90ba98be3d7dc4c92462c801a8))
* **sdk:** include rate limit window and reset time in eval 429 responses ([ab3de7e](https://github.com/future-agi/future-agi/commit/ab3de7e2b93ec079359d9343ea75c74be59d079b))
* **sdk:** include rolling rate limit reset details ([4d92b69](https://github.com/future-agi/future-agi/commit/4d92b69478f7e466856b632d5a6b82c24f77804d))
* **sdk:** send Retry-After only for short minute or hour waits ([f7895e7](https://github.com/future-agi/future-agi/commit/f7895e7aabf8646cbb2cd43c5d4ee0d85e61236d))
* **security:** scope null-workspace rows in the view mixin ([e15c79e](https://github.com/future-agi/future-agi/commit/e15c79e977a6bef9d7f4020e1307633430522879))
* **simulate:** an agent's Environments tab lists builds not yet linked to a test ([01561e8](https://github.com/future-agi/future-agi/commit/01561e84a3efc4f266cc43407948aec1d7f5847e))
* **simulate:** batch connected calls in compare runs and align fixtures with dev's run payload ([08548ce](https://github.com/future-agi/future-agi/commit/08548ce74e2dbccddc4655f73957c81b84802b18))
* **simulate:** count voice calls without a transcript as connected in run analytics ([09d3277](https://github.com/future-agi/future-agi/commit/09d3277f6a0e6cc4a38dcc2dc6b4f9dd2b67ace2))
* **simulate:** cover a plain import winning during the evidence read ([d7c5645](https://github.com/future-agi/future-agi/commit/d7c564570e5c4febd586c109ceed8f5e4ca60d76))
* **simulate:** document issue import lock order ([c5a158b](https://github.com/future-agi/future-agi/commit/c5a158b05befeb5c12429bf72061af7c1873cd67))
* **simulate:** epochs list passes mypy and the contract, search re-syncs, group folds by keyboard ([f7801cc](https://github.com/future-agi/future-agi/commit/f7801ccac41e1b64962c8ad4dcb251bdec3c66e4))
* **simulate:** exercise opposite-order concurrent issue picks ([ac00da9](https://github.com/future-agi/future-agi/commit/ac00da96824d352ef9e21e662b3a3e2c2dcaab1b))
* **simulate:** import Alert for the split notice and use the merged picker label in split tests ([10c33c5](https://github.com/future-agi/future-agi/commit/10c33c5e9fde0743a67442a943ec98fdb19a8a64))
* **simulate:** import VersionBadge from its new module in the split tag ([927a2ba](https://github.com/future-agi/future-agi/commit/927a2ba5dd1a6eec6a612f691017ec0f764062bd))
* **simulate:** keep deltas for older baselines, page and search import destinations, and fill verify holdouts ([6453624](https://github.com/future-agi/future-agi/commit/64536245074a2a863a9af0d27515bcd735a2f90e))
* **simulate:** keep explicitly pinned github commits from following branch pushes ([0207a3d](https://github.com/future-agi/future-agi/commit/0207a3da7b4ac647dc614043af2a61246bb574ed))
* **simulate:** keep newly added shebang scripts executable in fix my agent patches ([80c49f9](https://github.com/future-agi/future-agi/commit/80c49f9a4faed8085eff6557c687ac3c7c548699))
* **simulate:** keep rerun results, run limits and job lists accurate ([49e3817](https://github.com/future-agi/future-agi/commit/49e3817f49517f2ad47539be363a4a1de6070f56))
* **simulate:** leave soft-deleted Fix runs out of the one-active-run constraint ([8896579](https://github.com/future-agi/future-agi/commit/8896579cc1fe42293b8eb49663142d57db15a96f))
* **simulate:** link no results for check runs of a deleted run ([ba158fd](https://github.com/future-agi/future-agi/commit/ba158fdd1da46435004895ae5ab73b4239057589))
* **simulate:** lock hosted phone simulations to inbound calls ([b9e7a11](https://github.com/future-agi/future-agi/commit/b9e7a11b0588bffef51ece7147405ca745598c17))
* **simulate:** offer code connections in the build drawer only when agent reading is available ([18333ef](https://github.com/future-agi/future-agi/commit/18333efe1488b642b3b85a4b78286ba0d0f4b52d))
* **simulate:** on a lock, release only the cases it puts in train ([fcf060a](https://github.com/future-agi/future-agi/commit/fcf060aa7dfc59ebf94aadab6b9a2e020c3d2f9e))
* **simulate:** one heading per code block; name the environment once in the snippets ([760e946](https://github.com/future-agi/future-agi/commit/760e94614f695ce52d128d9d850babbb532d8444))
* **simulate:** only accept livekit recording completion for the matching call, egress and tenant ([7f0852b](https://github.com/future-agi/future-agi/commit/7f0852b6f48fca71548607fa7379254edbc8177a))
* **simulate:** place hosted limits in generated schema order ([e3adbf6](https://github.com/future-agi/future-agi/commit/e3adbf65d166f1d05db5511f10e5028aae12ab46))
* **simulate:** point Epoch review conflicts at its Discard button ([dccc2cb](https://github.com/future-agi/future-agi/commit/dccc2cbee7df3707bb4fa994829722b153bce100))
* **simulate:** publish the explicit GitHub pin contract ([971178c](https://github.com/future-agi/future-agi/commit/971178c37779b1eb960c8775755eb2d8017f95aa))
* **simulate:** read issue evidence before locking the environment ([19fc957](https://github.com/future-agi/future-agi/commit/19fc9575b8131706a9577a4982c7ee5835d5c59b))
* **simulate:** read issue trace evidence before locking the environment ([f81e2ef](https://github.com/future-agi/future-agi/commit/f81e2ef0c7b3d5a4c4ae52b43ca722bdc1774145))
* **simulate:** record only the cases a run sends, keep the request for replays ([3a4d110](https://github.com/future-agi/future-agi/commit/3a4d110575fd388c148dbe7a471ca57d0d34dee0))
* **simulate:** reject malformed upload paths and refresh stale evidence reviews ([671ea52](https://github.com/future-agi/future-agi/commit/671ea523126d58569e8217910bf015e01ea976ac))
* **simulate:** reject selected runs that exceed the sandbox lifetime ([69d9dd4](https://github.com/future-agi/future-agi/commit/69d9dd4e83d6957358a4ceb5e25dc48904fa7f1c))
* **simulate:** renumber the readiness merge migrations after 0130 and point the split flow at the run plan ([b74f87a](https://github.com/future-agi/future-agi/commit/b74f87a516e39fa0f8091478c188161ac44f9205))
* **simulate:** reserve each engine model call's cost so a fix cannot bill past its limit ([f6fccee](https://github.com/future-agi/future-agi/commit/f6fccee8e58ec3a3e7090dea5790d29edc34f48b))
* **simulate:** reset the Run from code tab on close ([7048668](https://github.com/future-agi/future-agi/commit/70486687bd213920565a3f392647991b35ab7b4a))
* **simulate:** restore archived scenarios with the setup files they were archived with ([717a43e](https://github.com/future-agi/future-agi/commit/717a43e54bcbc595a4fc9e86a13e0cd6c35dcc37))
* **simulate:** say lock isn't available yet on a copy of a prebuilt environment ([a41f133](https://github.com/future-agi/future-agi/commit/a41f1339fe96ac42e17a4115ee7e1c39ef81060e))
* **simulate:** say lock isn't available yet on a copy of a prebuilt environment ([cb08fa5](https://github.com/future-agi/future-agi/commit/cb08fa5fbc497dd4e36dc516a867214ba2ff1ac1))
* **simulate:** say where a source agent's model is set on the setup page ([8e97044](https://github.com/future-agi/future-agi/commit/8e970448325e53cea5c7e8d7e2b87c0290d37682))
* **simulate:** scope scenario validation results to the agent and cases proved ([bc2dded](https://github.com/future-agi/future-agi/commit/bc2ddedb5dda3b23338db71c444d812121b5cf47))
* **simulate:** ship and download only the patch of the checked candidate ([ec69c79](https://github.com/future-agi/future-agi/commit/ec69c79608b2776141076edb34b5346c4a268931))
* **simulate:** sign in with a key pair in the Improve steps; wrap long Node lines ([ba71e6a](https://github.com/future-agi/future-agi/commit/ba71e6a7e381491b1f6323b421c443f26b284da5))
* **simulate:** sign in with fagi auth login everywhere; the CLI has no top-level login ([911b395](https://github.com/future-agi/future-agi/commit/911b39505c926ded9b192a0c93c73e33584066c1))
* **simulate:** start runs on the exact versions shown in the run dialog ([9f37108](https://github.com/future-agi/future-agi/commit/9f37108f55da969e1520ffbcc67c54003d91b594))
* **simulate:** stop code builds from running a different agent than the one picked ([7c142d4](https://github.com/future-agi/future-agi/commit/7c142d45ecba039935b79606bd10f36b5f1a2872))
* **simulate:** stop scenario-name search on test runs from failing ([e9391bd](https://github.com/future-agi/future-agi/commit/e9391bdd8a9d22b6226dcd0b2493ec6236decc29))
* **simulate:** stop seeding ready environments once GitHub is unreachable ([df8f8bb](https://github.com/future-agi/future-agi/commit/df8f8bb28fad867a01046a6fee767cf4a2cecf27))
* **simulate:** tabs switch on an explicit kind; test through test-utils; copy says what the agent tab does; guard an Epoch on a run with no failures ([f5d2464](https://github.com/future-agi/future-agi/commit/f5d2464ff51e0b235344423e976410ac25a2a2ac))
* **simulate:** the epochs list API doc opens with "A user's epochs:" ([37af92c](https://github.com/future-agi/future-agi/commit/37af92c6d702c84dc03195e1bf67c674ffffec1f))
* **simulate:** the Epochs page menu and rows follow the Environments list, and an epoch returns to where it was opened ([1f95fde](https://github.com/future-agi/future-agi/commit/1f95fde4526dd75bfe2f22b8db9eb89b660c8987))
* **simulate:** the Epochs page route needs the Epoch capability ([806c778](https://github.com/future-agi/future-agi/commit/806c778d5983bac165ccb0b96074dda150898191))
* **simulate:** type the lock's suite version and narrow a verify with nothing held back ([9585922](https://github.com/future-agi/future-agi/commit/9585922100ea282521080439aac5d8a9e04d1b52))
* **simulate:** type-safe tooltip on Run simulation ([3a136c6](https://github.com/future-agi/future-agi/commit/3a136c66be3be06bfbcd6aadc839616e8cc311d0))
* **simulate:** Verify on a locked pair holds back the lock's test split ([9c177d9](https://github.com/future-agi/future-agi/commit/9c177d99451164831b46060e09955337f3d4e257))
* **simulate:** Verify on a locked pair holds back the lock's test split ([3e82cfa](https://github.com/future-agi/future-agi/commit/3e82cfacf599b84e8d88eb40f78bc79d4cc612db))
* **sockets:** preserve membership during subscription replacement ([7749302](https://github.com/future-agi/future-agi/commit/7749302e02b5b85e6f50083999f4f022245ea296))
* **sockets:** preserve membership during subscription replacement ([7903bc4](https://github.com/future-agi/future-agi/commit/7903bc42925b6fe81dddbcaa8f5a459f99ce8e9d))
* **telemetry:** keep command names on immediate pipeline commands ([3a0cebf](https://github.com/future-agi/future-agi/commit/3a0cebf41c696734050585f1a678be79d2ededc5))
* **telemetry:** name Redis spans by command and record only the key shape ([df6b4d0](https://github.com/future-agi/future-agi/commit/df6b4d0e07b6b92b0da575d9b015c785d5b4ec90))
* **temporal:** keep a schedule's live pause, note and time zone when registration recreates it ([1c5861f](https://github.com/future-agi/future-agi/commit/1c5861f46d9589454abfda17614801c221160204))
* **tracer:** bound cached activity overflow modes ([8e2d6d9](https://github.com/future-agi/future-agi/commit/8e2d6d9157b7be5c215918654c7f597014b8419d))
* **tracer:** bound outbox mirror lag by the oldest pending capture ([900d238](https://github.com/future-agi/future-agi/commit/900d238415116a86f12ffdfe9dc05f71087fbcf1))
* **tracer:** describe idle outbox health and load CDC settings lazily ([29a8c90](https://github.com/future-agi/future-agi/commit/29a8c9009d3f12693485a76ad98bcd0dd252550c))
* **tracer:** log the trace-detail not-found outcome ([461eaa7](https://github.com/future-agi/future-agi/commit/461eaa7cef3aec242f48be31a0c97114695b185b))
* **tracer:** log trace-detail outcomes by cause ([04903e3](https://github.com/future-agi/future-agi/commit/04903e3a8134e3560f47fb1da2b21bc3c03fe43c))
* **tracer:** match Users eval trace keys to the eval table's trace_id type ([d40384c](https://github.com/future-agi/future-agi/commit/d40384cc67bf009a502609281e01422e4e89a614))
* **tracer:** renew lease between snapshot rollup pages ([11613c9](https://github.com/future-agi/future-agi/commit/11613c9b8caac3e89cd5251432ef3e743fd969dd))
* **tracer:** renew the project lease between snapshot rollup pages ([38b2da6](https://github.com/future-agi/future-agi/commit/38b2da6b7fa390d2e6ac81a645bc18f493200118))
* **tracer:** report an idle, caught-up outbox CDC stack as healthy ([17d1389](https://github.com/future-agi/future-agi/commit/17d1389ac3d163c3f75b5b09e8cbc792953a0951))
* **tracer:** require the verified project on span reads that can hydrate ([8e69861](https://github.com/future-agi/future-agi/commit/8e698619ed9af949b796f168f7ff2be84c1c1da4))
* **tracer:** seed has-eval traces from the slice's own roots ([8ba34ee](https://github.com/future-agi/future-agi/commit/8ba34ee9a1716332a487d0fb742e20b804aabaeb))
* **tracing:** name Redis client spans by command ([1cd58bc](https://github.com/future-agi/future-agi/commit/1cd58bcfb91240638cc5ee24a38dfe1d3a6859fe))
* **update:** match released call rerun snapshot shapes ([5e53c87](https://github.com/future-agi/future-agi/commit/5e53c87025d165a4ef577f6a17f5e826d303fd5e))
* **update:** report a restore helper's exit code and stderr class ([f25d7dd](https://github.com/future-agi/future-agi/commit/f25d7dd270cec560605c4ec23ab300056def9022))
* **update:** seed call rerun snapshots in the update rehearsal ([b9ad2e7](https://github.com/future-agi/future-agi/commit/b9ad2e75ac4f6d81b1020e9bb0d0fa273c672656))
* **update:** seed call snapshot history in rehearsals ([e02d588](https://github.com/future-agi/future-agi/commit/e02d58898a230fc9cabc59019e10f0d63082fc8a))
* **update:** stop a restore helper that outlived its client ([ac01639](https://github.com/future-agi/future-agi/commit/ac01639d0c49f405e0ee776390eaa6e02cf00dbf))
* **usage:** annotate the rate-limit call type filter ([3d2e8cc](https://github.com/future-agi/future-agi/commit/3d2e8cc42249d2131d382df1e917bd62bc5dbd3a))
* **usage:** narrow the reset lookup error and use structured limit logging ([c52b5d4](https://github.com/future-agi/future-agi/commit/c52b5d4b162d930428b89bec4a2e24c56573482a))
* **voice:** return consistent provider verification errors ([535425e](https://github.com/future-agi/future-agi/commit/535425e08045d9338f788e078e95552d88f76fce))
* wait for ClickHouse native readiness in property catalog bootstrap ([9705716](https://github.com/future-agi/future-agi/commit/970571640afea38bcfefdd5bc525803a60ded611))


### Performance Improvements

* **analytics:** send product events through PostHog and remove Mixpanel ([5c17e10](https://github.com/future-agi/future-agi/commit/5c17e10f1b10fceb902ad16375d00426298e4889))
* **analytics:** send product events through PostHog and remove Mixpanel ([9f55663](https://github.com/future-agi/future-agi/commit/9f55663e064e1813d9c1aed3e8109299bd28cfbb))
* cut run analytics queries by merging dashboard aggregates ([2f239da](https://github.com/future-agi/future-agi/commit/2f239dac0174dc80340db3a1b5a78b6594052524))
* **datasets:** batch row and cell writes for file imports ([317c7c6](https://github.com/future-agi/future-agi/commit/317c7c621a6dec6bf56d066d46d9a424b0c8b68b))
* **frontend:** keep dialogs and unused locale data out of startup JS ([fbec95d](https://github.com/future-agi/future-agi/commit/fbec95de0674a76d5bd9ef8fc3bade29598235d7))
* **frontend:** keep the generated API contract out of first-load JS ([8a09ce4](https://github.com/future-agi/future-agi/commit/8a09ce4484bade5170d142fe37a737edc1b9b52b))
* **frontend:** keep the generated API contract out of the startup bundle ([26e0ea5](https://github.com/future-agi/future-agi/commit/26e0ea5da92d50f7fda7720d5af18fdcd754436e))
* **frontend:** preload the pricing dialog and template loading screen ([4f1a572](https://github.com/future-agi/future-agi/commit/4f1a57239e2b7e909c482c9962c95983ede4cc96))
* omit unused root ID from trace seeds [agent] ([f20646c](https://github.com/future-agi/future-agi/commit/f20646cc0c4af5616983fdcb17a97703f84e1b76))
* **sdk:** send standalone eval analytics off the request path ([d6e1411](https://github.com/future-agi/future-agi/commit/d6e141133a8ab74e9ee6cc8c30d1d5aa284521e2))
* **simulate:** keep harness environments list queries flat as pages grow ([b8a92ff](https://github.com/future-agi/future-agi/commit/b8a92ff8ae9b6c098db368a4b3240e0bfc4d5214))
* **tracer:** avoid repeated has-eval seed windows ([4427287](https://github.com/future-agi/future-agi/commit/4427287c6af4fa41be571d1273c31dc1d17580e3))
* **tracer:** hydrate only the requested session trace page ([e67c783](https://github.com/future-agi/future-agi/commit/e67c7838f9c8a6add5d34b60c8552c7691fd7d9d))
* **tracer:** open the has-eval trace seed walk at one day ([636ab6f](https://github.com/future-agi/future-agi/commit/636ab6fbc7e2c2f0ae3e1498f084b02aeb77d146))
* **tracer:** read first_llm_contents once in the trace rollup join ([bd04b39](https://github.com/future-agi/future-agi/commit/bd04b3936cf6b9db94d9240329d9eb075587d4c2))
* **tracer:** resolve first LLM content once in the trace-list rollup ([b794cda](https://github.com/future-agi/future-agi/commit/b794cdaf657c6f35fa4caff753dbb3fdb2555a66))
* **tracer:** reuse one final read for small sessions ([fc1989b](https://github.com/future-agi/future-agi/commit/fc1989ba82dc99e683e36b6d177389d1486a17bc))
* **tracer:** reuse recent project activity results ([25002bf](https://github.com/future-agi/future-agi/commit/25002bf7a9326f7684cd74c6bcc508e80ab7f722))
* **tracer:** scope the has-eval trace list seed to its project and slice ([85b79ce](https://github.com/future-agi/future-agi/commit/85b79cee63527148d3c048a6ac966c24caed0938))
* **tracer:** scope the has-eval trace seed to the project's own window ([04ab589](https://github.com/future-agi/future-agi/commit/04ab589331939cc5a6a3c0351693767f07f93e18))

### Hosted simulation runner: Google credentials for the simulated caller

The simulation runner now starts the SDK process for a hosted run with a short list of its own environment variables instead of all of them. Its `GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_CLOUD_PROJECT` and `GOOGLE_CLOUD_LOCATION` are no longer among them. The SDK process gets those three names only from `HOSTED_SIMULATOR_GOOGLE_APPLICATION_CREDENTIALS`, `HOSTED_SIMULATOR_GOOGLE_CLOUD_PROJECT` and `HOSTED_SIMULATOR_GOOGLE_CLOUD_LOCATION` on the runner.

If the simulated caller uses Vertex AI (`SIMULATOR_LLM_PROVIDER=vertex`, the Distributed default), Gemini voices (the default voice for personas that are not in English) without a `GEMINI_API_KEY`, or Google speech, set them on the runner before you update:

- **Distributed (Docker Compose):** `docker-compose.distributed.yml` sets them on `worker-simulation-runner`; a compose override for the runner needs the same change. By default it falls back to the runner's own Google settings (`GOOGLE_APPLICATION_CREDENTIALS`, `GOOGLE_CLOUD_PROJECT` and `global`), so an install that already sets those keeps working, but the simulated caller then uses the runner's own credential. To separate the two, set the `HOSTED_SIMULATOR_GOOGLE_*` keys in `.env` to a different credential. Until you do, the runner logs a `hosted_simulator_google_credentials_shared` warning once per process, at its first hosted run after it starts, naming the shared settings (never their values).
- **Helm:** add them to the `extraEnv` of the `simulation_runner` entry in `worker.queues`, with the credential file mounted through `worker.extraVolumes` and `worker.extraVolumeMounts`.

Without them, calls fail with `google_credentials_missing` or `google_cloud_speech_credentials_missing`, or switch to the Gemini API when a `GEMINI_API_KEY` or `GOOGLE_API_KEY` is set. `HARNESS_CALLER_BARGE_IN_RATE` still reaches the SDK process.

**Deprecation:** the Compose fallback to the runner's own Google settings is planned to be removed in a later release. After that, the `HOSTED_SIMULATOR_GOOGLE_*` keys will be required for Vertex AI and Google voice.

## [1.63.0](https://github.com/future-agi/future-agi/compare/v1.62.0...v1.63.0) (2026-12-03)


### Features

* **collector:** bound how long a project's PII setting is served ([a7e07ba](https://github.com/future-agi/future-agi/commit/a7e07ba9ae05e6cb2cc983ec340158cd6bc6d133))
* **simulate:** lock and run splits of an environment started from a prebuilt one ([ef06661](https://github.com/future-agi/future-agi/commit/ef0666103482449359795d7eedfe842ace7bed48))
* **simulate:** turn Observe sessions, calls and traces into environment tests inside the Add scenarios drawer ([cd914fc](https://github.com/future-agi/future-agi/commit/cd914fc05f06d7dfbb0dd5bc270ce58e0a1b6abe))


### Bug Fixes

* **datasets:** apply the outbound address policy to API-call and vector-DB columns ([e20680f](https://github.com/future-agi/future-agi/commit/e20680f74c255a8f2cb62c4eb99962d9148e8795))
* **falcon-ai:** keep chat frames to conversations in the socket's workspace ([58de2be](https://github.com/future-agi/future-agi/commit/58de2be2fe83cb6d0010a2d10f59b8c7cb2167af))
* **falcon-ai:** use only workspaces and memories the member can access ([3e35532](https://github.com/future-agi/future-agi/commit/3e355327c633b7162775a813d358403d555933eb))
* **falcon-ai:** use only workspaces and memories the member can access ([aa52cc0](https://github.com/future-agi/future-agi/commit/aa52cc0d9a2def91169296e7bcf6bc6d423e5987))
* **mcp:** refuse revoked OAuth access tokens until they expire ([8a56a8e](https://github.com/future-agi/future-agi/commit/8a56a8e86260c955986346357cf3fd72c32c696e))
* **metrics:** publish metrics for legacy projects without a workspace ([94f8d39](https://github.com/future-agi/future-agi/commit/94f8d392bc0151f7ef12b680d0ed19ee369d3c4c))
* **model-hub:** check eval, knowledge base and version refs before any write ([222f056](https://github.com/future-agi/future-agi/commit/222f05675746195cccd28e878ee967536a2b4ef7))
* **model-hub:** keep experiment comparisons and assistant search within the organization ([732fed0](https://github.com/future-agi/future-agi/commit/732fed0926fd22dd15eb971d7457252f28c90fd1))
* **simulate:** keep the review's waiting toast off its Add button ([4fde950](https://github.com/future-agi/future-agi/commit/4fde9507b43add8a5022cb1af79d554bcf3e021d))
* **simulate:** stopping a finished run keeps its outcome ([1f96f76](https://github.com/future-agi/future-agi/commit/1f96f765bac6ba890a88967495a595f257a29d11))
* **skills:** close follow-ups to the skill-load source denylist ([a4a8eea](https://github.com/future-agi/future-agi/commit/a4a8eeae45b546d7b3fa024fcc8d6cff3f0677e6))
* **skills:** keep the API path prefix in Skills install commands ([c1f7809](https://github.com/future-agi/future-agi/commit/c1f780983fb7801d21acbe712e8c242e80f23243))
* **tracer:** limit trace and span writes to the request organization ([ef56836](https://github.com/future-agi/future-agi/commit/ef56836297d0fa1496c70d4e025622ac28a7df19))
* **tracer:** look up custom eval configs and their references within scope ([fa1cfcc](https://github.com/future-agi/future-agi/commit/fa1cfcce865278d96628f6019b84976061ae45ec))
* **tracer:** scope span eval configs and bulk relation ids to the organization ([05e32e1](https://github.com/future-agi/future-agi/commit/05e32e10a654e3115d265e63400b6b31b64bf97f))
* **tracer:** send provider calls with the project's own workspace key ([c5e59c5](https://github.com/future-agi/future-agi/commit/c5e59c53206f82491af0a32a69c78fde4460e0dd))
* **voice:** bind saved credentials to their version and destination ([7bca7b7](https://github.com/future-agi/future-agi/commit/7bca7b7ad1d9bdf838eb44d8c2f3b0d8d9fd1beb))

## [1.62.0](https://github.com/future-agi/future-agi/compare/v1.61.0...v1.62.0) (2026-12-03)


### Features

* **collector:** resolve each project's PII redaction setting ([becd9f6](https://github.com/future-agi/future-agi/commit/becd9f6731ab5f1114bc90918e819a807da2135f))
* **simulate:** approve an agent's design before every build, World & tools tab, scenario tags ([afdd9b0](https://github.com/future-agi/future-agi/commit/afdd9b086d3569bd1e10c620cac3f45645aa848a))
* **skills:** let operators exclude skill loads from a chosen source per workspace ([5033a50](https://github.com/future-agi/future-agi/commit/5033a50d960f40871e412d9ef46789ccd50bda1d))


### Bug Fixes

* **accounts:** hold two-factor verification limits per account and under concurrent requests ([760a1e2](https://github.com/future-agi/future-agi/commit/760a1e2e6508de57006b977428045bb3a9205fa4))
* **collector:** count failed dead-letter writes and lost rows ([1fbac8e](https://github.com/future-agi/future-agi/commit/1fbac8e89af8129049dafc8bac0db9398e917566))
* **evals:** read audio data URLs with parameters and test the strict path end to end ([f4e5a16](https://github.com/future-agi/future-agi/commit/f4e5a1607ef44e20cd2e1cff38e0710be3a0067b))
* **filter-panel:** reopen negated text filters and __ field names ([cc85f79](https://github.com/future-agi/future-agi/commit/cc85f7971228288b82c83da53ffd8f9714d83557))
* **frontend:** keep read-only and write-only markers on nullable contract fields ([b880837](https://github.com/future-agi/future-agi/commit/b8808377c24de96ff8385e8bd4bdea4298064f74))
* **gateway:** let a platform-marked key use the platform's speech credentials ([77ae77e](https://github.com/future-agi/future-agi/commit/77ae77ef361bad8f68431c87aeb2f6dbeab5d47c))
* **model-hub:** document the prompt folder list response envelope ([c1c3e1f](https://github.com/future-agi/future-agi/commit/c1c3e1f73d135d74d9b250e11e2a2d773d8407ef))
* **simulate:** group dataset-column rows from the run's own calls only ([15f5791](https://github.com/future-agi/future-agi/commit/15f5791dbcce2baffa1ba773aa0b6d8fcb20d4f3))
* **simulate:** keep probe tracebacks out of the credential probe log ([0749ace](https://github.com/future-agi/future-agi/commit/0749ace1fcd1785102e43d13ccddfe94907d2c9a))
* **simulate:** keep scenario archive rewrites byte-identical and skip same-value field edits ([3c14dee](https://github.com/future-agi/future-agi/commit/3c14dee3e4caea630ea9c253d913eb0cb0febe5d))
* **simulate:** never start a replayed or retried build without an approved design ([33528f1](https://github.com/future-agi/future-agi/commit/33528f1ed01f94c1cdc3fed2530d9c67026abcd6))
* **simulate:** read a kept pair as a mapping before checking its keys ([f80f827](https://github.com/future-agi/future-agi/commit/f80f82731a30817975a6b90d6b9f25bc0b04f8ec))
* **simulate:** read harness archives only from the job's own storage paths ([acc1ae4](https://github.com/future-agi/future-agi/commit/acc1ae474ebbd5366e07c4ae949b66e083bfe1e4))
* **simulate:** record one text call usage event per prompt chat simulation ([b94d3ba](https://github.com/future-agi/future-agi/commit/b94d3ba75521209f5065b1fb80fe12430a352d99))
* **simulate:** reserve design keys at job creation and scope design review lookups ([f0d6fa3](https://github.com/future-agi/future-agi/commit/f0d6fa34fb5dbd7f20ac4a3e3ed3aa91a2e1bf74))
* **simulate:** reserve design keys at job creation and scope review lookups ([e9273f3](https://github.com/future-agi/future-agi/commit/e9273f39df1de68ea3bb9ce5d4986d6ad85c08eb))
* **simulate:** reserve design_review and read only the job's own contract keys ([06d892f](https://github.com/future-agi/future-agi/commit/06d892fd88c0c769c6894d870fa5907b72395bf4))
* **simulate:** show each call's graded outcome in the conversation run detail ([a1fa5db](https://github.com/future-agi/future-agi/commit/a1fa5dbe5d790b0d4a9c3f89f00aa6d259813624))
* **skills:** keep a skill's tags when a publish request omits tags ([ae7f1d6](https://github.com/future-agi/future-agi/commit/ae7f1d6be5d496f7adb6b27cfcccf63c64af4027))
* **skills:** show the latest move in the skill page's move chip ([db6cb25](https://github.com/future-agi/future-agi/commit/db6cb2560949ed3b079583bedfce36c1007a26d4))
* **tracer:** resolve each project's PII setting by its identity, not its name ([328a8f5](https://github.com/future-agi/future-agi/commit/328a8f59363f89e9aee17521cbcc6bbc57097cfb))
* **tracer:** scrub the input and output keys conversion stores, on batch ingest ([62eff32](https://github.com/future-agi/future-agi/commit/62eff326e2d5b74dfb4c34121b9c58816e0da88d))


### Performance Improvements

* **observe:** start the LLM tracing trace list before project detail arrives ([2a91370](https://github.com/future-agi/future-agi/commit/2a91370c355c4622e1161aa4de3ab8d06fe00e3e))

## [1.61.0](https://github.com/future-agi/future-agi/compare/v1.60.0...v1.61.0) (2026-12-02)


### Features

* **agents:** remove and check an agent's values; a values-only change becomes production ([b08e36e](https://github.com/future-agi/future-agi/commit/b08e36e1aebe903247a1ed3bb32fc9dab7914c1b))
* **mcp:** simulation actors, workers, lifecycle and readiness tools ([d79ec0b](https://github.com/future-agi/future-agi/commit/d79ec0be1d159c37b0efc3425a77ba9c239fee07))
* **simulate:** a coding agent can't read held-back cases by any path, and submits over MCP ([21c91b9](https://github.com/future-agi/future-agi/commit/21c91b90e8bc99d5d2f521565166076e46155083))
* **simulate:** check a stopped run's calls by the ids sent when placed ([05fcc1b](https://github.com/future-agi/future-agi/commit/05fcc1b2498a564e9939b474306ccb51e8b797cc))
* **simulate:** compare two trials of a scenario side by side ([d21d8cd](https://github.com/future-agi/future-agi/commit/d21d8cdbdbce6dc0298e115fae9f55a6047867f1))
* **simulate:** fix with your coding agent from the run header only, with SIM-E2E-053 ([eacf0e8](https://github.com/future-agi/future-agi/commit/eacf0e849e69d4119f3ad5beec3a31e48ffaca5e))
* **simulate:** integrate environment uploads with grounded scenario generation ([abaecdb](https://github.com/future-agi/future-agi/commit/abaecdb84b7b601b854873cd10d1e97d29e97054))
* **simulate:** offer the coding agent from the run header only ([6a4c105](https://github.com/future-agi/future-agi/commit/6a4c1051d9b1dbdd3a1b03799c42481d71c92666))
* **simulate:** one actor list, role-first rows and join presets on the actors tab [TH-10943] [agent] ([89b0eeb](https://github.com/future-agi/future-agi/commit/89b0eebe53d399713d06071c8d20e2d7740a379e))
* **simulate:** show each compared run's lock and split, and warn when a run isn't comparable with the baseline ([749b8cd](https://github.com/future-agi/future-agi/commit/749b8cd383e2965b5030b1837a7704dbb32c7757))
* **simulate:** use a code agent with a ready environment, as a Retell or Vapi agent (TH-11453) ([f1c1416](https://github.com/future-agi/future-agi/commit/f1c1416cea8a4227ed999b3b8124ba383335c7c0))
* **simulate:** use a code agent with a ready environment, as a Retell or Vapi agent (TH-11453) ([5b8cd95](https://github.com/future-agi/future-agi/commit/5b8cd958ffef616b8cd7c0b3e59ba038aa2c3603))
* **tracer:** derive typed metadata attributes at ingest ([8c9d511](https://github.com/future-agi/future-agi/commit/8c9d511c807b7887ae6ae402b10c6395790a3a67))
* **tracer:** filter traces by numeric and boolean metadata values ([cb2dbe5](https://github.com/future-agi/future-agi/commit/cb2dbe5142abfa480e1061f7aa53693f022e773b))


### Bug Fixes

* **accounts:** answer an undecryptable reset token with 400 ([074210b](https://github.com/future-agi/future-agi/commit/074210bd46ddc588b4077cbc8bebb96c521acd5d))
* **accounts:** answer an undecryptable reset token with 400 ([59ff819](https://github.com/future-agi/future-agi/commit/59ff8191dc9e5dbcd3da289cdda08f1436d44d8c))
* **accounts:** limit sign-ups per source IP and per email domain ([20ed13c](https://github.com/future-agi/future-agi/commit/20ed13c2b1c0438b1decfc4f02f8031150a95940))
* **accounts:** limit sign-ups per source IP and per email domain ([9e62baf](https://github.com/future-agi/future-agi/commit/9e62bafb7fe210180cd0772b603d64acd305ac4f))
* **accounts:** refuse credentials containing a NUL byte as invalid ([1d1c320](https://github.com/future-agi/future-agi/commit/1d1c320075a61b8e6d7c8e63abb6e76af5dc3099))
* **accounts:** refuse sign-ups from email-testing inbox domains ([1f6d3c3](https://github.com/future-agi/future-agi/commit/1f6d3c3c10b4f54344f0fb4b0e11c41e178b454b))
* **accounts:** refuse sign-ups from email-testing inbox domains ([d8dd8cf](https://github.com/future-agi/future-agi/commit/d8dd8cf167a9cc79b326c24675071903134caf69))
* **accounts:** refuse sign-ups from four more throwaway domains ([4118e3a](https://github.com/future-agi/future-agi/commit/4118e3adb204cd1bbe7765bb9b052f5dbc73fa7c))
* **accounts:** refuse sign-ups from four more throwaway domains ([a239502](https://github.com/future-agi/future-agi/commit/a239502d2a636b629ba2d545feeb2bd980683ef7))
* **accounts:** return an empty goals array when user goals are unset ([5123122](https://github.com/future-agi/future-agi/commit/51231229247a35c25c051e9a52344195fe8e53c9))
* **accounts:** skip the sign-up IP cap for addresses inside the deployment ([8b43e32](https://github.com/future-agi/future-agi/commit/8b43e32122f888c07aa48219eb71a7c4a31512a3))
* **ci:** apply the file policy only once its checker exists ([b3cf1a2](https://github.com/future-agi/future-agi/commit/b3cf1a23fe16a496780d4db384d3555dcdaef6b3))
* **ci:** fail an E2E leg whose restore could not be undone, and review fixes ([082dbe0](https://github.com/future-agi/future-agi/commit/082dbe0007f1e4535314ddaa9464e547d22cd226))
* **ci:** give the extended overlay job the release pointer too ([72ecfa8](https://github.com/future-agi/future-agi/commit/72ecfa8c85b31009192fe6785251448ae619b49c))
* **ci:** let a target without the file policy take the reviewed allowlist ([43002ec](https://github.com/future-agi/future-agi/commit/43002ec78ba2827e4e6319148fb991d766aa76a3))
* **ci:** let a target without the file policy take the reviewed allowlist ([a395964](https://github.com/future-agi/future-agi/commit/a39596455d6265ce6033808067e05dc68aacd86a))
* **ci:** pair EE with the release pointer for a release-please PR ([4f3fa0c](https://github.com/future-agi/future-agi/commit/4f3fa0c1e8304daef231bd3d96b5e1c48788831b))
* **ci:** pair EE with the release pointer for a release-please PR ([c644cbf](https://github.com/future-agi/future-agi/commit/c644cbfac8cf4732e8ae06a5c126778094d4d8cd))
* **ci:** pair satellites of a release-please PR with the release pointer ([f967c67](https://github.com/future-agi/future-agi/commit/f967c6716a1d8ebef7007e452c59ee5f90710fae))
* **ci:** pass the release pointer to checkout-ee and pin the new action ([935677b](https://github.com/future-agi/future-agi/commit/935677b125f145e05010a4a057eedaf5a92d3122))
* **ci:** pin checkout-ee to the version that sends its token on stdin ([d2dfdbb](https://github.com/future-agi/future-agi/commit/d2dfdbbb785b973384046232303b3c5ea8023f9a))
* **ci:** pin checkout-ee to the version that sends its token on stdin ([6a74dc3](https://github.com/future-agi/future-agi/commit/6a74dc332b0d209b0957b33e7eb6dc5d635325e5))
* **ci:** retry ghcr's rate-limit reply instead of failing at once ([0254d33](https://github.com/future-agi/future-agi/commit/0254d33f78231b1417404e5effe09b573233b618))
* **ci:** send the EE token to curl on stdin and require jq up front ([3545a84](https://github.com/future-agi/future-agi/commit/3545a84b91890899f62d30afaeaf1353e3aa0338))
* **ci:** send the EE token to curl on stdin and require jq up front ([6e68eb2](https://github.com/future-agi/future-agi/commit/6e68eb2e584790252b18ab085e14c9c95cb7c55a))
* **collector:** keep insert errors unwrapped when no row is left out ([1192efc](https://github.com/future-agi/future-agi/commit/1192efc34cc93537020d139cddeb2cc5a5dd7e24))
* **collector:** never derive a non-finite metadata number ([fe4341c](https://github.com/future-agi/future-agi/commit/fe4341c405d4c8f898e29de1d531bbfef7359b73))
* **collector:** treat an overflowing cost sum as absent; one dead-letter write per insert for unencodable rows ([2436410](https://github.com/future-agi/future-agi/commit/2436410b28c59a7a099abbc12ed6ee4c3fb005e9))
* **collector:** treat non-finite text costs as absent and keep good rows when one cannot be encoded ([ddc4caf](https://github.com/future-agi/future-agi/commit/ddc4cafbfe990da88e129b08fb4e4674c09d0d5e))
* **collector:** treat non-finite text costs as absent; encode span rows per row ([07f3424](https://github.com/future-agi/future-agi/commit/07f3424de01910ffd02a97f223b05941e67c2e2e))
* **experiments:** keep an explicit api_key first for QualitativeEvaluator ([6d59b35](https://github.com/future-agi/future-agi/commit/6d59b359e70795cd0b52b3ba62d202ac4fdcc2b3))
* **gateway:** keep key type and organization out of reach of stored key metadata ([3922d65](https://github.com/future-agi/future-agi/commit/3922d655e31cea8cd7c1df06463ab70f1993e60d))
* **gateway:** keep managed keys on configured providers subject to credits ([0e2f4f1](https://github.com/future-agi/future-agi/commit/0e2f4f175fed54b607f31beecce38cfbe4950958))
* **gateway:** serve byok and managed keys only from their org's providers on lock, async, fallback and failover paths ([38e0359](https://github.com/future-agi/future-agi/commit/38e0359cd0decc672819373e63bdc8875e623b5f))
* **gateway:** serve byok keys only from their org's providers; managed keys keep configured providers subject to credits ([9558c31](https://github.com/future-agi/future-agi/commit/9558c311a5109355cb9bd36cb199f29ba62841a3))
* **llm:** build non-OpenAI provider clients only with that provider's key ([6480824](https://github.com/future-agi/future-agi/commit/6480824a69aed3fd4d6fa456312762e9c56b7000))
* **llm:** build non-OpenAI provider clients only with that provider's key ([553aa84](https://github.com/future-agi/future-agi/commit/553aa847cae19fb68fd7aecd09553d5987fd31e1))
* **llm:** keep the platform env key first; caller key only as its own provider's fallback ([dd05a05](https://github.com/future-agi/future-agi/commit/dd05a058ebf516dee1089a22cf651053412c93f6))
* **model_hub:** use the request's judge model when testing an LLM eval ([15a81af](https://github.com/future-agi/future-agi/commit/15a81af3c20cc297e57b4f9525c37a8edc2dad66))
* **model_hub:** use the request's judge model when testing an LLM eval ([c8cb67a](https://github.com/future-agi/future-agi/commit/c8cb67a1587776e22d606f56429723ad95361ad3))
* register eval-task Temporal search attributes through a one-shot service ([38b3a61](https://github.com/future-agi/future-agi/commit/38b3a61b37775fdfe014a946c0c04b447153e921))
* **release:** publish the first signed update manifest ([e02e76d](https://github.com/future-agi/future-agi/commit/e02e76d101f15cf1b20acfe0686bd3f71ae45b3d))
* **release:** publish the first signed update manifest ([fd7e892](https://github.com/future-agi/future-agi/commit/fd7e892fc3ead67696cdb1dff704cd5d377113ff))
* **sampling:** add the overflow attribute compatibility stage ([3aaab9d](https://github.com/future-agi/future-agi/commit/3aaab9d81e9aa573e3c4458b6ad14c24262a8448))
* **simulate:** a change of values that is dropped while it waits is offered, and its sentences say what happens ([ed00bb0](https://github.com/future-agi/future-agi/commit/ed00bb0c0b68f46754c07410f9580cf5fee527f6))
* **simulate:** a code agent's run reaches the package indexes it installs from (TH-11453) ([be3f864](https://github.com/future-agi/future-agi/commit/be3f8640a46a55238949150e9495bfea90cd6fe9))
* **simulate:** a code agent's run serves it on a port of its own (TH-11453) ([9a979f1](https://github.com/future-agi/future-agi/commit/9a979f153ebc25ee5a48d3195167de6924ea2eb9))
* **simulate:** a left-over card of a moved default is no offer of production ([114844a](https://github.com/future-agi/future-agi/commit/114844a36980b840f03f5e019017b872fc04027f))
* **simulate:** a legacy production adds no name to a rebuild's warning ([b6a0102](https://github.com/future-agi/future-agi/commit/b6a0102934441a43d42c14744560cdb5caa08e47))
* **simulate:** a run whose readiness can't be read is asked to try again, and the endpoint count is the merged one ([aeb2e72](https://github.com/future-agi/future-agi/commit/aeb2e7256383b7920115b14a1dfd273ca7315b02))
* **simulate:** an answer given before the closed card was made does not stop its replacement ([6c5dbab](https://github.com/future-agi/future-agi/commit/6c5dbab3d5d88555ef4aad138e02f4a118830891))
* **simulate:** bound source review activities and fence each acceptance attempt ([0789326](https://github.com/future-agi/future-agi/commit/0789326a5682d3664e863ad4bc0347e9cc5d2dcb))
* **simulate:** keep a ZIP upload's fingerprint from the client too ([f748ed3](https://github.com/future-agi/future-agi/commit/f748ed302f63a676e3376921ce8676fd9126f36a))
* **simulate:** keep run results accurate across trial counts, verdicts and settling runs ([41f42b4](https://github.com/future-agi/future-agi/commit/41f42b4fc2fec1728b1abdaa0968803fa6f3e9ca))
* **simulate:** keep scenario filter operators and guard ready-world runs and adaptations ([05466da](https://github.com/future-agi/future-agi/commit/05466da1122c859a67fd9942554c5a3eec312737))
* **simulate:** keep the authored scenario files in sandbox diagnostics ([6049621](https://github.com/future-agi/future-agi/commit/60496211e37f20880b1f4d1f69e2a1d349e8376d))
* **simulate:** keep the authored scenario files in sandbox diagnostics ([11f4006](https://github.com/future-agi/future-agi/commit/11f4006c72bf52ae234b7a70d142a6bf024c051b))
* **simulate:** keep the livekit cost breakdown when call usage is incomplete ([7149043](https://github.com/future-agi/future-agi/commit/7149043aed13d5ad3c247a1a3c3ef7797bebb41a))
* **simulate:** only a build with code reaches the package indexes from its chat sandbox (TH-11453) ([56c9949](https://github.com/future-agi/future-agi/commit/56c9949cf648a17eb3c4a1353c4af96463d4d18c))
* **simulate:** only production is offered again, and only a newer one holds a card back ([8b0de7c](https://github.com/future-agi/future-agi/commit/8b0de7ca69eed4b5cbcfee50d4229f812f798927))
* **simulate:** production is still offered where a change of values ends short ([1208846](https://github.com/future-agi/future-agi/commit/12088467ba613c64e9990df2970c38826afad6b3))
* **simulate:** read a call by its id when Vapi's list still shows it live ([fc9073e](https://github.com/future-agi/future-agi/commit/fc9073eac245189e6142de2e99ed7c6f37bd4225))
* **simulate:** read a new environment's fingerprint before its transaction ([da4148c](https://github.com/future-agi/future-agi/commit/da4148c7b663dbcd99dec31622d6936e3b247caa))
* **simulate:** read an upload's fingerprint before the version's transaction ([a1de3fa](https://github.com/future-agi/future-agi/commit/a1de3fae881e50b7be34a01163eada4e3680a815))
* **simulate:** save the fingerprint of an uploaded agent's code with its version ([10e41f0](https://github.com/future-agi/future-agi/commit/10e41f0746ccae95eb20b0f7e71d6a6ad0d25e28))
* **simulate:** say to fix the agent's start-up first where it keeps a re-check from starting ([a20c00e](https://github.com/future-agi/future-agi/commit/a20c00ea24b3cbfcd68e470c6e0510c721d9d59d))
* **simulate:** say what to do when a failed check names no fix ([6bb3c30](https://github.com/future-agi/future-agi/commit/6bb3c30469ce05846338a621fd34867b3d5fad0c))
* **simulate:** say what to do when a failed check names no fix ([ba2779c](https://github.com/future-agi/future-agi/commit/ba2779ceedcaac3d88ccfc93029639f83f683bc5))
* **simulate:** say why held scenarios wait, and ask for a re-check only where one can start ([9cc71ee](https://github.com/future-agi/future-agi/commit/9cc71ee88450623c6afe6ff4410e38e1cac43e6e))
* **simulate:** show a code agent's declared tools by name in environment settings (TH-11453) ([179d102](https://github.com/future-agi/future-agi/commit/179d1027c3cdb6f9cfc8d18d6a9efa1a2f26b194))
* **simulate:** test the compare picker and Try again, and split them out ([7a45710](https://github.com/future-agi/future-agi/commit/7a45710179061863d4ef3708e7cdf401744b881a))
* **simulate:** the type errors of the last change are fixed in the code ([143ffde](https://github.com/future-agi/future-agi/commit/143ffde6bbf20f75181e7ed80e13639944551c69))
* **simulate:** treat a customize copy as a copy, not a design ([0759c10](https://github.com/future-agi/future-agi/commit/0759c1011da1b1b99207dd75e6a3826a65e0ec65))
* **simulate:** type the stand-ins of the upload fingerprint tests ([2ceff5b](https://github.com/future-agi/future-agi/commit/2ceff5b9e37fc36dce375a3c81a02737e6eae425))
* **skills:** read display names by own key for producer-reported values ([cac31e0](https://github.com/future-agi/future-agi/commit/cac31e0a9d3e779acca62bec1680382c0bcad095))
* **skills:** read display names by own key for producer-reported values ([858f6d4](https://github.com/future-agi/future-agi/commit/858f6d4e1718de0c4ccf7b777b3464cf36f03a9b))
* **tracer:** keep metadata derivation in lockstep on huge integers ([0f8f4d6](https://github.com/future-agi/future-agi/commit/0f8f4d60221f81f81c104e9d0f4e9a42aa7e0bc6))
* **tracer:** price derived metadata entries and keep their eval values exact ([1fe5677](https://github.com/future-agi/future-agi/commit/1fe56770261d0cd8fd964c529c6cab812c666a8b))

## [1.60.0](https://github.com/future-agi/future-agi/compare/v1.59.1...v1.60.0) (2026-12-01)


### Features

* **collector:** expose usage-event loss counters and log loss as a structured line ([ba80cd3](https://github.com/future-agi/future-agi/commit/ba80cd3ea6e4c15eb75d972b6714e472284b6938))
* **collector:** trajectory config rework, schema gate and CI wiring ([e81c4b4](https://github.com/future-agi/future-agi/commit/e81c4b49b5e0be7212522258630bdfd351b7a43d))
* Compare up to 8 environment runs scenario by scenario ([9c429be](https://github.com/future-agi/future-agi/commit/9c429bed763c5cc8a7b02c20728a6b4710a1c587))
* **error-feed:** group issues by project, with an All Projects filter ([87306f6](https://github.com/future-agi/future-agi/commit/87306f6ca6aca29aa6c28811c15bc9a0d637fdc8))
* **error-feed:** group issues by project, with an All Projects filter ([d860ad8](https://github.com/future-agi/future-agi/commit/d860ad85132f03f850337f84027cfd054a277170))
* **error-feed:** project groups fold open and closed ([fb7afd8](https://github.com/future-agi/future-agi/commit/fb7afd8ee22ed6c052da0d498749b7b7091f4379))
* **gateway:** use Workload Identity for keyless Vertex and GCS credentials ([c615a60](https://github.com/future-agi/future-agi/commit/c615a6079e0337ad73fd0f0e9fc22bd1bcde7baf))
* **mcp:** add Epoch-from-issue tools to the epoch group ([736a400](https://github.com/future-agi/future-agi/commit/736a40097cd9edcc62a242ae20a58a9ffa17fefc))
* **mcp:** Epoch-from-issue tools in the epoch group ([09c61d0](https://github.com/future-agi/future-agi/commit/09c61d0364d68cc9148987304cf15114a0e5ed9c))
* **simulate:** a verify result says whether it held back a sample or a lock's test split ([e06d039](https://github.com/future-agi/future-agi/commit/e06d03904358f5dd65b1801731632b40abaddcae))
* **simulate:** an Epochs page lists every Epoch across your environments ([1b0adaa](https://github.com/future-agi/future-agi/commit/1b0adaa54b53d156d7c8a21ba5868cab06105ff6))
* **simulate:** an Epochs page lists every Epoch across your environments ([b6e92b7](https://github.com/future-agi/future-agi/commit/b6e92b7530bc60fb5b6e2398dd3afd1f06e5d849))
* **simulate:** environment history tab with one version timeline [TH-10546] [agent] ([2babd57](https://github.com/future-agi/future-agi/commit/2babd576f5de7b86dacf57240d5d45a0e5d5fb7d))
* **simulate:** register the pinned ready environments on every deploy (TH-7951) ([04a5533](https://github.com/future-agi/future-agi/commit/04a5533dfdce7af6b1573ed239dd1c645b719af6))
* **simulate:** run an environment from code ([9435625](https://github.com/future-agi/future-agi/commit/94356256409eb3644fedca1c30be51185ef545b2))
* **simulate:** run an environment from code ([0094a99](https://github.com/future-agi/future-agi/commit/0094a990e1d2040e8bf39e97ec196301f3400357))
* **simulate:** run the train or test split of a lock, and compare runs by split ([cad72ef](https://github.com/future-agi/future-agi/commit/cad72ef0c07febc988ba5ecaad536d4bc887d0b6))
* **trajectory:** exact-byte envelope v2 (collector writer + Python reader + shared fixtures) ([7a40794](https://github.com/future-agi/future-agi/commit/7a4079451f63794f9e1370f8dd9362cd1468ac14))


### Bug Fixes

* **accounts:** accept pending invites before the password sign-in membership check ([1860f48](https://github.com/future-agi/future-agi/commit/1860f487b89c56c74a2389ad8d29eb70af6cc881))
* **accounts:** accept punctuation as advertised on the invitation password form ([dfd8d13](https://github.com/future-agi/future-agi/commit/dfd8d1327684ea1177e97a014916734d9939bcdf))
* **accounts:** end sessions on logout and password reset; require verified passkeys for passwordless sign-in ([f298574](https://github.com/future-agi/future-agi/commit/f298574cefe04a7daa13da5015f296ba1180915d))
* **accounts:** keep cross-org invites inactive until accept ([3b8bac4](https://github.com/future-agi/future-agi/commit/3b8bac438d1a9e5b392599ea44e051fd7d16feef))
* **accounts:** keep real mail providers out of the disposable-domain check ([a61e357](https://github.com/future-agi/future-agi/commit/a61e357a50dcaa95dd66038fbb24a98ac25168ba))
* **accounts:** keep the reactivate refusal message in the view ([04d3f41](https://github.com/future-agi/future-agi/commit/04d3f4151892d2d239760c278e6f03e1bb6275f3))
* **accounts:** log a reason for every reCAPTCHA refusal ([0f0aca1](https://github.com/future-agi/future-agi/commit/0f0aca1ceb1a9deb97bab07ca7d27c18dfd91f51))
* **accounts:** only a signed-in session accepts invites from the org list; reactivate waits for a pending invite ([ca49923](https://github.com/future-agi/future-agi/commit/ca49923ea420105eaaf25e719bb3ad72f5aa015e))
* **accounts:** removing a member closes their pending invite in that organization ([7cb858b](https://github.com/future-agi/future-agi/commit/7cb858bfc28dcc10523be5c34c24ab78ff79bb8f))
* **accounts:** removing a waiting invitee cancels the invite; reactivate skips soft-deleted rows ([b37771b](https://github.com/future-agi/future-agi/commit/b37771b95929f205ee408c4c8e6d808b49c2b76d))
* **agents:** a late folder scan waits in the drop zone with Open ([e37953a](https://github.com/future-agi/future-agi/commit/e37953ab15354878fdf8c58287853170645ff5b5))
* **agents:** address review on the connect page ([e58ad1d](https://github.com/future-agi/future-agi/commit/e58ad1d57a132102d98af4dcb03587218edb9e2f))
* **agents:** Browse folder back to the outlined button ([683a12d](https://github.com/future-agi/future-agi/commit/683a12d0c9d250f5e77b58b672f268defc4f4427))
* **agents:** connect page uses the build drawer catalog, folder drop zone and Vapi/Retell/LiveKit/phone forms ([93fc9ff](https://github.com/future-agi/future-agi/commit/93fc9ffbd8839f9fa7bd6636e86edce0e9f37a40))
* **agents:** drop late folder scans; keep GitHub draft on platform close ([aafe058](https://github.com/future-agi/future-agi/commit/aafe0588948f972cf5869378be11ef01947dc941))
* **agents:** filled Connect and Browse folder buttons on the connect catalog ([eba6b94](https://github.com/future-agi/future-agi/commit/eba6b94aaa3bbe2f9bdf70cbc5b6810a25106440))
* **agents:** New agent page and build drawer share the connect catalog, folder drop zone and platform forms ([aee8b78](https://github.com/future-agi/future-agi/commit/aee8b78815228ad3356bc2e9ccb88f6251106775))
* **agents:** one primary next step, Solar prompt toggle, measured clamp ([3a85b34](https://github.com/future-agi/future-agi/commit/3a85b34edb42afbe46cfede84eb761c436f68fdf))
* **agents:** shorter Definition tab, primary next steps ([3bfbd4d](https://github.com/future-agi/future-agi/commit/3bfbd4d03e004c5f4b06ef3e051281b0368498f1))
* **agents:** shorter Definition tab, primary next steps ([3659e28](https://github.com/future-agi/future-agi/commit/3659e28c8819f9c10524889fc0b4318f64e1d1e5))
* **alerts:** show monitors without a project as needing one ([9023877](https://github.com/future-agi/future-agi/commit/9023877d868609f57cea6bdc7f74370ab7f74bf7))
* **alerts:** show monitors without a project as needing one ([27300ce](https://github.com/future-agi/future-agi/commit/27300ce30de2e6c9dc240bdad8e5de5a4204d4a8))
* **analytics:** read the PostHog host when PostHog starts ([1bdcb1c](https://github.com/future-agi/future-agi/commit/1bdcb1ccfa77d5bf31469570280702c025789e4d))
* **analytics:** reset the PostHog identity on automatic sign-out ([efdcd8b](https://github.com/future-agi/future-agi/commit/efdcd8b242a39cc95b69a05192e945d8c737d535))
* **annotations:** exclude archived labels from editable queues ([3a9bbc8](https://github.com/future-agi/future-agi/commit/3a9bbc851aff63c81d5b510055fe9727598943e6))
* **build:** stop retrying NLTK downloads on certificate errors ([b9ae6b4](https://github.com/future-agi/future-agi/commit/b9ae6b40b064a45d210a718b74451613fdaa9ddb))
* **celery:** commit expired result cleanup in bounded batches ([065d38d](https://github.com/future-agi/future-agi/commit/065d38d60f9d5be12188bc5a66df6bdffa43b8e3))
* **celery:** opt in to the queue that consumes result cleanup ([6833a06](https://github.com/future-agi/future-agi/commit/6833a060343e54194048abb307d0ac3aab3e5561))
* **celery:** route and batch the daily result cleanup ([ef12fc4](https://github.com/future-agi/future-agi/commit/ef12fc46a18cf74e95351620290f9c72042f7d76))
* **ci:** decide merge-group contract relevance against the landed base ([34a8682](https://github.com/future-agi/future-agi/commit/34a8682ef979a33a9cf3bcf1efbc12894d7c91d4))
* **ci:** decide merge-group contract relevance against the landed base ([dae60dc](https://github.com/future-agi/future-agi/commit/dae60dced4a2db6c9c276318b26c74af74daa471))
* **ci:** fail closed when a merge group's head has already landed ([e9fafd8](https://github.com/future-agi/future-agi/commit/e9fafd8d3d224086aa69983022f16a9f0911486b))
* **ci:** fail closed when a merge group's head has already landed ([8fd21be](https://github.com/future-agi/future-agi/commit/8fd21be958955a4e9eb3a784b87ae6f1c722a404))
* **ci:** preserve native measurement evidence on failure ([22b6b7e](https://github.com/future-agi/future-agi/commit/22b6b7e1d8dfcf54d67b2636dd79762a914625c1))
* **collector:** apply deadlines to Redis socket I/O ([434fc3e](https://github.com/future-agi/future-agi/commit/434fc3ec1316eaf1381824b053ff821a343db2d8))
* **collector:** back off stale billing mode lookups ([36f64f9](https://github.com/future-agi/future-agi/commit/36f64f959cad9e395ea7ae39dd170d190a3a8dea))
* **collector:** bound billing cache writes after slow database reads ([7c03506](https://github.com/future-agi/future-agi/commit/7c0350631dd4398efc2300c1c6e82485085406f1))
* **collector:** buffer eight batches during Redis stalls ([0f882c5](https://github.com/future-agi/future-agi/commit/0f882c5194f33b174b4807a393b2a30b196fc5ab))
* **collector:** centralize Redis timeout client ([189d932](https://github.com/future-agi/future-agi/commit/189d9320385adc3939b1ee2c6059b5914b246541))
* **collector:** expose usage delivery health counters ([813ff8b](https://github.com/future-agi/future-agi/commit/813ff8b469a6499b0c396878bc02dd6d31e302e8))
* **collector:** import context for drain-aware usage ([f50789c](https://github.com/future-agi/future-agi/commit/f50789c2b728f3581492088e639490f8339cc53b))
* **collector:** isolate cold billing database deadline ([f24984d](https://github.com/future-agi/future-agi/commit/f24984d5a672f6d72a94537aa756e10c027046b0))
* **collector:** keep inline ingest nonblocking during drains ([d631501](https://github.com/future-agi/future-agi/commit/d6315017efc3b8a5717268d3f62cbf9a08d437b1))
* **collector:** keep Redis stalls off trace ingestion ([4154acc](https://github.com/future-agi/future-agi/commit/4154acc2578b7a7f36e05ffa736699bf5dd2d521))
* **collector:** omit billing health when usage is disabled ([503cd57](https://github.com/future-agi/future-agi/commit/503cd5773e4c6bd16d938f1aba34cf78a06968fd))
* **collector:** open the trajectory gate in byte-exact proofs ([68023e9](https://github.com/future-agi/future-agi/commit/68023e986b8af4d3fee05d89a131ec98c280a367))
* **collector:** pipeline buffered billing writes ([fdf5bb6](https://github.com/future-agi/future-agi/commit/fdf5bb6e19f2603b5c27cba4b69615648dfe01cf))
* **collector:** preserve cold billing mode lookup budget ([42509cf](https://github.com/future-agi/future-agi/commit/42509cf588e92e7d0230b3fb7a735ce94c2d62bc))
* **collector:** retain dedup billing events during drains ([3f5eec4](https://github.com/future-agi/future-agi/commit/3f5eec404693eaddee5d65ff0acfcac3d0b9572f))
* **collector:** wait for bound listener addresses in ingestbench fixtures ([994c10d](https://github.com/future-agi/future-agi/commit/994c10dd375f3441484c8be517cab70a8d50885c))
* **compose:** keep the backend dev stacks' internal ports on loopback ([fdabec1](https://github.com/future-agi/future-agi/commit/fdabec1282ed8f1c8113ccd17b86b5634f9e91d1))
* **contracts:** type readiness fix refs as nullable ([4f47fbe](https://github.com/future-agi/future-agi/commit/4f47fbeec678f257f70cc63ea83fda88419d8e0b))
* **datasets:** allow cell inserts during locked file appends ([971dbf7](https://github.com/future-agi/future-agi/commit/971dbf73db541541d7bb0e8c0ee8d671d586e702))
* **docs:** cache repeated OpenAPI schema requests ([aa27fac](https://github.com/future-agi/future-agi/commit/aa27facac1c7423da353a52aefb240259dc6d221))
* **e2e:** accept compatible map widening and allOf reordering in the Skills contract guard ([7d3f418](https://github.com/future-agi/future-agi/commit/7d3f4188f6ce245c1cd551979cb006457c8a90e4))
* **e2e:** compare a new map field's whole schema with the shipped map value ([7039fa2](https://github.com/future-agi/future-agi/commit/7039fa2957960d2c713a3fcf7ce02109de763494))
* **e2e:** refuse a typed map replaced by a struct with incompatible fields ([da3c829](https://github.com/future-agi/future-agi/commit/da3c829a682f6394b3f60d1c77346ef00f0a7863))
* **e2e:** supply the standard backend fixtures for escalation checks ([a9b68cb](https://github.com/future-agi/future-agi/commit/a9b68cb1c5f2ebefe16b055fda085e171befe67b))
* **e2e:** supply the standard backend fixtures for escalation checks ([9749c13](https://github.com/future-agi/future-agi/commit/9749c138e275b0be9175290cd5e55ffe54ac3234))
* **error-feed:** use the shared closable dialog for escalation settings ([4e9b8f9](https://github.com/future-agi/future-agi/commit/4e9b8f93398f9047e634312f155db802e1935453))
* **error-feed:** use the shared closable dialog for escalation settings ([a38d498](https://github.com/future-agi/future-agi/commit/a38d498c174bdfb8f7582f38a488c4ee1c124c10))
* **evals:** align numeric similarity with the built-in score ([0a34ca7](https://github.com/future-agi/future-agi/commit/0a34ca7437010168180e7dcf9b00ba734cfbc815))
* **evals:** annotate the probe and seen collections in the spaced-field binder ([92ecf47](https://github.com/future-agi/future-agi/commit/92ecf4782368a4b148bdce202541ffe86bb172f4))
* **evals:** keep closed eval-task samples fixed at their snapshot cutoff ([3652f66](https://github.com/future-agi/future-agi/commit/3652f66912ff0c2323c1be00f00795a4e4fb00bc))
* **evals:** keep named characters intact when escaping Regex braces ([4ecfec1](https://github.com/future-agi/future-agi/commit/4ecfec13efa37dcd5722c7208be8c7fda0593ef6))
* **evals:** keep Regex function brace handling the same as the standard engine ([802e5b5](https://github.com/future-agi/future-agi/commit/802e5b5848d5001dfe146fdd16c3df98c101ccdc))
* **evals:** offline JSON Schema refs, value-bound spaced judge fields ([4a277c2](https://github.com/future-agi/future-agi/commit/4a277c257ee41e84a8c110b0f0832ba081fdc268))
* **evals:** resolve JSON Schema refs offline and bind spaced judge fields as values ([a4163a0](https://github.com/future-agi/future-agi/commit/a4163a0b6c5d178b0132f4c21971cf2147269e8c))
* **evals:** show an error toast when duplicating an evaluation fails ([2ef658e](https://github.com/future-agi/future-agi/commit/2ef658ee253704c6186705ee58169e534a8d55d9))
* **filter-panel:** show AND between query tokens in the query builder ([37e2695](https://github.com/future-agi/future-agi/commit/37e26956cfa7f3ebc9b7a3e532cc620e6bf22be5))
* **frontend:** preserve legacy picker query encoding ([138c24b](https://github.com/future-agi/future-agi/commit/138c24b8c75e80e2e2f68900bb998c553a135bf4))
* **gateway:** accept a passing chat verdict that ends with finish_reason eos ([142bc34](https://github.com/future-agi/future-agi/commit/142bc343c0aecfc363e54cccfc6949235d408ba2))
* **gateway:** accept hsts_max_age: 0 in the config file ([31f6468](https://github.com/future-agi/future-agi/commit/31f6468103891252911745da371bcf4181d565ee))
* **gateway:** keep completed A2A tasks completed on a late cancel ([024af1e](https://github.com/future-agi/future-agi/commit/024af1eb439ee7cd6d05c0b5d8e206ae3051c05e))
* **gateway:** read a punctuated chat flag verdict as flagged ([f3268cb](https://github.com/future-agi/future-agi/commit/f3268cb1c41f13c2d5ca94a409e56d335f1f5771))
* **gateway:** read text from content-part arrays in guardrails ([e374a02](https://github.com/future-agi/future-agi/commit/e374a02929e19241ea18ef8a7041dc716e5d3139))
* **gateway:** require a license token for chat completions when key auth is off ([f6b37e7](https://github.com/future-agi/future-agi/commit/f6b37e70333b089148ea6ad439b0bc8b4f0c77c4))
* **gateway:** send standard HTTP response headers on every response ([2fb303f](https://github.com/future-agi/future-agi/commit/2fb303f07a9aeab73e9cdccceaad854c13a4a71a))
* **gateway:** send standard HTTP response headers on every response ([9246e6d](https://github.com/future-agi/future-agi/commit/9246e6d0f520af757fb18b21aafa55c67edc837a))
* **gateway:** treat unreadable external guardrail verdicts as failures ([af6e6e3](https://github.com/future-agi/future-agi/commit/af6e6e3e691d90385a3d956d4d6ffd74cb4fc98c))
* identify completed witness output before interpreter shutdown ([ebc120a](https://github.com/future-agi/future-agi/commit/ebc120acadb7041aa0696b52a622fd08614e1a68))
* **install:** count readiness migration lines as attempts ([1609ec5](https://github.com/future-agi/future-agi/commit/1609ec514363001dfcf64d743239738831d5f413))
* **keys:** give each keys row one tab stop for its masked values ([72d1211](https://github.com/future-agi/future-agi/commit/72d1211cf5d561853cdd6d445dae129e4c562ea8))
* **keys:** give each keys row one tab stop for its masked values ([8673e6c](https://github.com/future-agi/future-agi/commit/8673e6c9607716269d02b78264239eeb44bf606a))
* **keys:** open the Keys page from the settings API keys address ([6d46fe8](https://github.com/future-agi/future-agi/commit/6d46fe803c62ad0a92571d6d1d44cbe838886afc))
* **mcp:** answer a server error when the refresh account check can't reach the database ([dbd83ca](https://github.com/future-agi/future-agi/commit/dbd83ca12a68c9ea435eabd25f7f02d945cabd18))
* **mcp:** check the account on every OAuth token use and limit client registration ([4427d71](https://github.com/future-agi/future-agi/commit/4427d7167e0a0516c2225dc1b2b82362f1f6a86f))
* **model_hub:** enforce queue-item review fields and scope prompt label and draft folder targets ([fd07336](https://github.com/future-agi/future-agi/commit/fd073369b7632998faf2f495bccfcbe84bc4062d))
* **model_hub:** lock parent template while assigning prompt labels ([a3c7e6d](https://github.com/future-agi/future-agi/commit/a3c7e6dc9ee864b28e8608ad78865aaf6ff11f09))
* **model_hub:** log delegated annotation imports before any score is written ([e7130ce](https://github.com/future-agi/future-agi/commit/e7130ce4dde55884a02d8b83ab4601ad58b577d6))
* **model-hub:** check the embedding model id when re-running a vector column ([45217b4](https://github.com/future-agi/future-agi/commit/45217b4ca851a8e9e66ff1f9fb5664d4575d0d47))
* **model-hub:** keep attached archived labels on queue update ([46dd20d](https://github.com/future-agi/future-agi/commit/46dd20d1a41a8c72d3b4a23212f9a8b5dcbc10ef))
* **model-hub:** record vector-database lookup failures as error cells ([1057428](https://github.com/future-agi/future-agi/commit/10574289b66324797584acf1fea7863584d515d5))
* **model-hub:** remove resolves the template the way assign does ([82c1220](https://github.com/future-agi/future-agi/commit/82c12207ad06f6c7be57a8e61f3e079df792072d))
* **model-hub:** retain attached archived queue labels ([534b87b](https://github.com/future-agi/future-agi/commit/534b87bcc7ac86089ce181d9d7509c436fc063fd))
* **model-hub:** scope attached archived labels to the request organization ([62e7b54](https://github.com/future-agi/future-agi/commit/62e7b54ed9cf0b6520cbdc1ffd5fcf1ff2eae0e0))
* **model-server:** count every file in module directories toward the Hub size limit; honour TRANSFORMERS_OFFLINE ([cab7eb0](https://github.com/future-agi/future-agi/commit/cab7eb00950444b39ddf43df0e133488016c7c04))
* **model-server:** count only downloaded files toward the Hub size limit and return the refusal reason ([4483065](https://github.com/future-agi/future-agi/commit/4483065b2dc42db304e04650687cd66647e9fda0))
* **model-server:** fetch exactly the counted Hub files and load them locally ([877df83](https://github.com/future-agi/future-agi/commit/877df83f981e53a321a4e52910ad1cef7b8c4209))
* **model-serving:** limit the size of Hub models named in requests ([8e2d931](https://github.com/future-agi/future-agi/commit/8e2d9310537c1c224e2319d491b5af11d3e28731))
* **model-serving:** load only the checked Hub files, refuse redirecting configs, build offline ([6848bf2](https://github.com/future-agi/future-agi/commit/6848bf2136eb2b3c8cd5acacb4cc8bb2f041efd6))
* name a Python shutdown crash after complete witness output in update rehearsal diagnostics ([757330c](https://github.com/future-agi/future-agi/commit/757330cacff2f66c2284d447669b81504d1926d0))
* **observe:** count traces, not spans, in the trace-view Traffic chart ([44e8d25](https://github.com/future-agi/future-agi/commit/44e8d258059dc19a45c5e403e9fdd2a0333e7b93))
* **observe:** fit the trace list and trace detail on phone-width screens ([71e1e1a](https://github.com/future-agi/future-agi/commit/71e1e1a659cbd3dab274b772d9f219ad0a8fc818))
* **observe:** keep narrow trace layouts separate from saved column visibility ([98a8aa5](https://github.com/future-agi/future-agi/commit/98a8aa51f3751cffdd85787d3c470868b48fb706))
* **observe:** keep session long-text IN queries under max_query_size ([7d9e128](https://github.com/future-agi/future-agi/commit/7d9e128acd60ce9f473d620421c6c593b2e1d3eb))
* **observe:** recover missing attribute picker search results ([42d7434](https://github.com/future-agi/future-agi/commit/42d743409b52ae2bd0e7d12520aea90d42cc15dc))
* **observe:** show hourly Last Active as within the last hour on the project list ([ef96323](https://github.com/future-agi/future-agi/commit/ef9632307999e90eb0ce317197e7a6b00ae056fe))
* preserve engine model output budgets ([3d5bbd0](https://github.com/future-agi/future-agi/commit/3d5bbd0da41f05711449af0629ef212d65f65b32))
* price model requests with lone surrogates ([b19e786](https://github.com/future-agi/future-agi/commit/b19e7861b125c18878a52e7a9b698e34c34aa2db))
* **prompts:** refuse label removal for a version with no template ([874cdff](https://github.com/future-agi/future-agi/commit/874cdff035ee832e25a85baf951f5c83874856c9))
* **prompts:** system-label remove and exclusive assign across versions ([3bd3c0d](https://github.com/future-agi/future-agi/commit/3bd3c0daf09695233babfbcc520c29ed7b1ee2fd))
* report host update status support in deployment-info ([8013d5d](https://github.com/future-agi/future-agi/commit/8013d5daf4d9b7fddde964c2896d5c3b4cd933d3))
* report host update status support in deployment-info ([77c4fc7](https://github.com/future-agi/future-agi/commit/77c4fc7c0fb8ebe50badffae8177ac7b75219dfb))
* **run-prompt:** ask for an OpenAI key only for the built-in gpt-4o-mini ([8729c42](https://github.com/future-agi/future-agi/commit/8729c4205715b2501a666dbf7549547abd8b0bbd))
* **run-prompt:** ask for an OpenAI key only for the built-in gpt-4o-mini ([0b61033](https://github.com/future-agi/future-agi/commit/0b610331663e9f90ba98be3d7dc4c92462c801a8))
* **sdk:** include rate limit window and reset time in eval 429 responses ([ab3de7e](https://github.com/future-agi/future-agi/commit/ab3de7e2b93ec079359d9343ea75c74be59d079b))
* **sdk:** include rolling rate limit reset details ([4d92b69](https://github.com/future-agi/future-agi/commit/4d92b69478f7e466856b632d5a6b82c24f77804d))
* **sdk:** send Retry-After only for short minute or hour waits ([f7895e7](https://github.com/future-agi/future-agi/commit/f7895e7aabf8646cbb2cd43c5d4ee0d85e61236d))
* **security:** scope null-workspace rows in the view mixin ([e15c79e](https://github.com/future-agi/future-agi/commit/e15c79e977a6bef9d7f4020e1307633430522879))
* **simulate:** an agent's Environments tab lists builds not yet linked to a test ([01561e8](https://github.com/future-agi/future-agi/commit/01561e84a3efc4f266cc43407948aec1d7f5847e))
* **simulate:** batch connected calls in compare runs and align fixtures with dev's run payload ([08548ce](https://github.com/future-agi/future-agi/commit/08548ce74e2dbccddc4655f73957c81b84802b18))
* **simulate:** count voice calls without a transcript as connected in run analytics ([09d3277](https://github.com/future-agi/future-agi/commit/09d3277f6a0e6cc4a38dcc2dc6b4f9dd2b67ace2))
* **simulate:** cover a plain import winning during the evidence read ([d7c5645](https://github.com/future-agi/future-agi/commit/d7c564570e5c4febd586c109ceed8f5e4ca60d76))
* **simulate:** document issue import lock order ([c5a158b](https://github.com/future-agi/future-agi/commit/c5a158b05befeb5c12429bf72061af7c1873cd67))
* **simulate:** epochs list passes mypy and the contract, search re-syncs, group folds by keyboard ([f7801cc](https://github.com/future-agi/future-agi/commit/f7801ccac41e1b64962c8ad4dcb251bdec3c66e4))
* **simulate:** exercise opposite-order concurrent issue picks ([ac00da9](https://github.com/future-agi/future-agi/commit/ac00da96824d352ef9e21e662b3a3e2c2dcaab1b))
* **simulate:** import Alert for the split notice and use the merged picker label in split tests ([10c33c5](https://github.com/future-agi/future-agi/commit/10c33c5e9fde0743a67442a943ec98fdb19a8a64))
* **simulate:** import VersionBadge from its new module in the split tag ([927a2ba](https://github.com/future-agi/future-agi/commit/927a2ba5dd1a6eec6a612f691017ec0f764062bd))
* **simulate:** keep deltas for older baselines, page and search import destinations, and fill verify holdouts ([6453624](https://github.com/future-agi/future-agi/commit/64536245074a2a863a9af0d27515bcd735a2f90e))
* **simulate:** keep explicitly pinned github commits from following branch pushes ([0207a3d](https://github.com/future-agi/future-agi/commit/0207a3da7b4ac647dc614043af2a61246bb574ed))
* **simulate:** keep newly added shebang scripts executable in fix my agent patches ([80c49f9](https://github.com/future-agi/future-agi/commit/80c49f9a4faed8085eff6557c687ac3c7c548699))
* **simulate:** keep rerun results, run limits and job lists accurate ([49e3817](https://github.com/future-agi/future-agi/commit/49e3817f49517f2ad47539be363a4a1de6070f56))
* **simulate:** leave soft-deleted Fix runs out of the one-active-run constraint ([8896579](https://github.com/future-agi/future-agi/commit/8896579cc1fe42293b8eb49663142d57db15a96f))
* **simulate:** link no results for check runs of a deleted run ([ba158fd](https://github.com/future-agi/future-agi/commit/ba158fdd1da46435004895ae5ab73b4239057589))
* **simulate:** lock hosted phone simulations to inbound calls ([b9e7a11](https://github.com/future-agi/future-agi/commit/b9e7a11b0588bffef51ece7147405ca745598c17))
* **simulate:** offer code connections in the build drawer only when agent reading is available ([18333ef](https://github.com/future-agi/future-agi/commit/18333efe1488b642b3b85a4b78286ba0d0f4b52d))
* **simulate:** on a lock, release only the cases it puts in train ([fcf060a](https://github.com/future-agi/future-agi/commit/fcf060aa7dfc59ebf94aadab6b9a2e020c3d2f9e))
* **simulate:** one heading per code block; name the environment once in the snippets ([760e946](https://github.com/future-agi/future-agi/commit/760e94614f695ce52d128d9d850babbb532d8444))
* **simulate:** only accept livekit recording completion for the matching call, egress and tenant ([7f0852b](https://github.com/future-agi/future-agi/commit/7f0852b6f48fca71548607fa7379254edbc8177a))
* **simulate:** place hosted limits in generated schema order ([e3adbf6](https://github.com/future-agi/future-agi/commit/e3adbf65d166f1d05db5511f10e5028aae12ab46))
* **simulate:** point Epoch review conflicts at its Discard button ([dccc2cb](https://github.com/future-agi/future-agi/commit/dccc2cbee7df3707bb4fa994829722b153bce100))
* **simulate:** publish the explicit GitHub pin contract ([971178c](https://github.com/future-agi/future-agi/commit/971178c37779b1eb960c8775755eb2d8017f95aa))
* **simulate:** read issue evidence before locking the environment ([19fc957](https://github.com/future-agi/future-agi/commit/19fc9575b8131706a9577a4982c7ee5835d5c59b))
* **simulate:** read issue trace evidence before locking the environment ([f81e2ef](https://github.com/future-agi/future-agi/commit/f81e2ef0c7b3d5a4c4ae52b43ca722bdc1774145))
* **simulate:** record only the cases a run sends, keep the request for replays ([3a4d110](https://github.com/future-agi/future-agi/commit/3a4d110575fd388c148dbe7a471ca57d0d34dee0))
* **simulate:** reject malformed upload paths and refresh stale evidence reviews ([671ea52](https://github.com/future-agi/future-agi/commit/671ea523126d58569e8217910bf015e01ea976ac))
* **simulate:** reject selected runs that exceed the sandbox lifetime ([69d9dd4](https://github.com/future-agi/future-agi/commit/69d9dd4e83d6957358a4ceb5e25dc48904fa7f1c))
* **simulate:** renumber the readiness merge migrations after 0130 and point the split flow at the run plan ([b74f87a](https://github.com/future-agi/future-agi/commit/b74f87a516e39fa0f8091478c188161ac44f9205))
* **simulate:** reserve each engine model call's cost so a fix cannot bill past its limit ([f6fccee](https://github.com/future-agi/future-agi/commit/f6fccee8e58ec3a3e7090dea5790d29edc34f48b))
* **simulate:** reset the Run from code tab on close ([7048668](https://github.com/future-agi/future-agi/commit/70486687bd213920565a3f392647991b35ab7b4a))
* **simulate:** restore archived scenarios with the setup files they were archived with ([717a43e](https://github.com/future-agi/future-agi/commit/717a43e54bcbc595a4fc9e86a13e0cd6c35dcc37))
* **simulate:** say lock isn't available yet on a copy of a prebuilt environment ([a41f133](https://github.com/future-agi/future-agi/commit/a41f1339fe96ac42e17a4115ee7e1c39ef81060e))
* **simulate:** say lock isn't available yet on a copy of a prebuilt environment ([cb08fa5](https://github.com/future-agi/future-agi/commit/cb08fa5fbc497dd4e36dc516a867214ba2ff1ac1))
* **simulate:** say where a source agent's model is set on the setup page ([8e97044](https://github.com/future-agi/future-agi/commit/8e970448325e53cea5c7e8d7e2b87c0290d37682))
* **simulate:** scope scenario validation results to the agent and cases proved ([bc2dded](https://github.com/future-agi/future-agi/commit/bc2ddedb5dda3b23338db71c444d812121b5cf47))
* **simulate:** ship and download only the patch of the checked candidate ([ec69c79](https://github.com/future-agi/future-agi/commit/ec69c79608b2776141076edb34b5346c4a268931))
* **simulate:** sign in with a key pair in the Improve steps; wrap long Node lines ([ba71e6a](https://github.com/future-agi/future-agi/commit/ba71e6a7e381491b1f6323b421c443f26b284da5))
* **simulate:** sign in with fagi auth login everywhere; the CLI has no top-level login ([911b395](https://github.com/future-agi/future-agi/commit/911b39505c926ded9b192a0c93c73e33584066c1))
* **simulate:** start runs on the exact versions shown in the run dialog ([9f37108](https://github.com/future-agi/future-agi/commit/9f37108f55da969e1520ffbcc67c54003d91b594))
* **simulate:** stop code builds from running a different agent than the one picked ([7c142d4](https://github.com/future-agi/future-agi/commit/7c142d45ecba039935b79606bd10f36b5f1a2872))
* **simulate:** stop scenario-name search on test runs from failing ([e9391bd](https://github.com/future-agi/future-agi/commit/e9391bdd8a9d22b6226dcd0b2493ec6236decc29))
* **simulate:** stop seeding ready environments once GitHub is unreachable ([df8f8bb](https://github.com/future-agi/future-agi/commit/df8f8bb28fad867a01046a6fee767cf4a2cecf27))
* **simulate:** tabs switch on an explicit kind; test through test-utils; copy says what the agent tab does; guard an Epoch on a run with no failures ([f5d2464](https://github.com/future-agi/future-agi/commit/f5d2464ff51e0b235344423e976410ac25a2a2ac))
* **simulate:** the epochs list API doc opens with "A user's epochs:" ([37af92c](https://github.com/future-agi/future-agi/commit/37af92c6d702c84dc03195e1bf67c674ffffec1f))
* **simulate:** the Epochs page menu and rows follow the Environments list, and an epoch returns to where it was opened ([1f95fde](https://github.com/future-agi/future-agi/commit/1f95fde4526dd75bfe2f22b8db9eb89b660c8987))
* **simulate:** the Epochs page route needs the Epoch capability ([806c778](https://github.com/future-agi/future-agi/commit/806c778d5983bac165ccb0b96074dda150898191))
* **simulate:** type the lock's suite version and narrow a verify with nothing held back ([9585922](https://github.com/future-agi/future-agi/commit/9585922100ea282521080439aac5d8a9e04d1b52))
* **simulate:** type-safe tooltip on Run simulation ([3a136c6](https://github.com/future-agi/future-agi/commit/3a136c66be3be06bfbcd6aadc839616e8cc311d0))
* **simulate:** Verify on a locked pair holds back the lock's test split ([9c177d9](https://github.com/future-agi/future-agi/commit/9c177d99451164831b46060e09955337f3d4e257))
* **simulate:** Verify on a locked pair holds back the lock's test split ([3e82cfa](https://github.com/future-agi/future-agi/commit/3e82cfacf599b84e8d88eb40f78bc79d4cc612db))
* **sockets:** preserve membership during subscription replacement ([7749302](https://github.com/future-agi/future-agi/commit/7749302e02b5b85e6f50083999f4f022245ea296))
* **sockets:** preserve membership during subscription replacement ([7903bc4](https://github.com/future-agi/future-agi/commit/7903bc42925b6fe81dddbcaa8f5a459f99ce8e9d))
* **telemetry:** keep command names on immediate pipeline commands ([3a0cebf](https://github.com/future-agi/future-agi/commit/3a0cebf41c696734050585f1a678be79d2ededc5))
* **telemetry:** name Redis spans by command and record only the key shape ([df6b4d0](https://github.com/future-agi/future-agi/commit/df6b4d0e07b6b92b0da575d9b015c785d5b4ec90))
* **temporal:** keep a schedule's live pause, note and time zone when registration recreates it ([1c5861f](https://github.com/future-agi/future-agi/commit/1c5861f46d9589454abfda17614801c221160204))
* **tracer:** bound cached activity overflow modes ([8e2d6d9](https://github.com/future-agi/future-agi/commit/8e2d6d9157b7be5c215918654c7f597014b8419d))
* **tracer:** bound outbox mirror lag by the oldest pending capture ([900d238](https://github.com/future-agi/future-agi/commit/900d238415116a86f12ffdfe9dc05f71087fbcf1))
* **tracer:** describe idle outbox health and load CDC settings lazily ([29a8c90](https://github.com/future-agi/future-agi/commit/29a8c9009d3f12693485a76ad98bcd0dd252550c))
* **tracer:** log the trace-detail not-found outcome ([461eaa7](https://github.com/future-agi/future-agi/commit/461eaa7cef3aec242f48be31a0c97114695b185b))
* **tracer:** log trace-detail outcomes by cause ([04903e3](https://github.com/future-agi/future-agi/commit/04903e3a8134e3560f47fb1da2b21bc3c03fe43c))
* **tracer:** match Users eval trace keys to the eval table's trace_id type ([d40384c](https://github.com/future-agi/future-agi/commit/d40384cc67bf009a502609281e01422e4e89a614))
* **tracer:** renew lease between snapshot rollup pages ([11613c9](https://github.com/future-agi/future-agi/commit/11613c9b8caac3e89cd5251432ef3e743fd969dd))
* **tracer:** renew the project lease between snapshot rollup pages ([38b2da6](https://github.com/future-agi/future-agi/commit/38b2da6b7fa390d2e6ac81a645bc18f493200118))
* **tracer:** report an idle, caught-up outbox CDC stack as healthy ([17d1389](https://github.com/future-agi/future-agi/commit/17d1389ac3d163c3f75b5b09e8cbc792953a0951))
* **tracer:** require the verified project on span reads that can hydrate ([8e69861](https://github.com/future-agi/future-agi/commit/8e698619ed9af949b796f168f7ff2be84c1c1da4))
* **tracer:** seed has-eval traces from the slice's own roots ([8ba34ee](https://github.com/future-agi/future-agi/commit/8ba34ee9a1716332a487d0fb742e20b804aabaeb))
* **tracing:** name Redis client spans by command ([1cd58bc](https://github.com/future-agi/future-agi/commit/1cd58bcfb91240638cc5ee24a38dfe1d3a6859fe))
* **update:** match released call rerun snapshot shapes ([5e53c87](https://github.com/future-agi/future-agi/commit/5e53c87025d165a4ef577f6a17f5e826d303fd5e))
* **update:** report a restore helper's exit code and stderr class ([f25d7dd](https://github.com/future-agi/future-agi/commit/f25d7dd270cec560605c4ec23ab300056def9022))
* **update:** seed call rerun snapshots in the update rehearsal ([b9ad2e7](https://github.com/future-agi/future-agi/commit/b9ad2e75ac4f6d81b1020e9bb0d0fa273c672656))
* **update:** seed call snapshot history in rehearsals ([e02d588](https://github.com/future-agi/future-agi/commit/e02d58898a230fc9cabc59019e10f0d63082fc8a))
* **update:** stop a restore helper that outlived its client ([ac01639](https://github.com/future-agi/future-agi/commit/ac01639d0c49f405e0ee776390eaa6e02cf00dbf))
* **usage:** annotate the rate-limit call type filter ([3d2e8cc](https://github.com/future-agi/future-agi/commit/3d2e8cc42249d2131d382df1e917bd62bc5dbd3a))
* **usage:** narrow the reset lookup error and use structured limit logging ([c52b5d4](https://github.com/future-agi/future-agi/commit/c52b5d4b162d930428b89bec4a2e24c56573482a))
* **voice:** return consistent provider verification errors ([535425e](https://github.com/future-agi/future-agi/commit/535425e08045d9338f788e078e95552d88f76fce))
* wait for ClickHouse native readiness in property catalog bootstrap ([9705716](https://github.com/future-agi/future-agi/commit/970571640afea38bcfefdd5bc525803a60ded611))


### Performance Improvements

* **analytics:** send product events through PostHog and remove Mixpanel ([5c17e10](https://github.com/future-agi/future-agi/commit/5c17e10f1b10fceb902ad16375d00426298e4889))
* **analytics:** send product events through PostHog and remove Mixpanel ([9f55663](https://github.com/future-agi/future-agi/commit/9f55663e064e1813d9c1aed3e8109299bd28cfbb))
* cut run analytics queries by merging dashboard aggregates ([2f239da](https://github.com/future-agi/future-agi/commit/2f239dac0174dc80340db3a1b5a78b6594052524))
* **datasets:** batch row and cell writes for file imports ([317c7c6](https://github.com/future-agi/future-agi/commit/317c7c621a6dec6bf56d066d46d9a424b0c8b68b))
* **frontend:** keep dialogs and unused locale data out of startup JS ([fbec95d](https://github.com/future-agi/future-agi/commit/fbec95de0674a76d5bd9ef8fc3bade29598235d7))
* **frontend:** keep the generated API contract out of first-load JS ([8a09ce4](https://github.com/future-agi/future-agi/commit/8a09ce4484bade5170d142fe37a737edc1b9b52b))
* **frontend:** keep the generated API contract out of the startup bundle ([26e0ea5](https://github.com/future-agi/future-agi/commit/26e0ea5da92d50f7fda7720d5af18fdcd754436e))
* **frontend:** preload the pricing dialog and template loading screen ([4f1a572](https://github.com/future-agi/future-agi/commit/4f1a57239e2b7e909c482c9962c95983ede4cc96))
* omit unused root ID from trace seeds [agent] ([f20646c](https://github.com/future-agi/future-agi/commit/f20646cc0c4af5616983fdcb17a97703f84e1b76))
* **sdk:** send standalone eval analytics off the request path ([d6e1411](https://github.com/future-agi/future-agi/commit/d6e141133a8ab74e9ee6cc8c30d1d5aa284521e2))
* **simulate:** keep harness environments list queries flat as pages grow ([b8a92ff](https://github.com/future-agi/future-agi/commit/b8a92ff8ae9b6c098db368a4b3240e0bfc4d5214))
* **tracer:** avoid repeated has-eval seed windows ([4427287](https://github.com/future-agi/future-agi/commit/4427287c6af4fa41be571d1273c31dc1d17580e3))
* **tracer:** hydrate only the requested session trace page ([e67c783](https://github.com/future-agi/future-agi/commit/e67c7838f9c8a6add5d34b60c8552c7691fd7d9d))
* **tracer:** open the has-eval trace seed walk at one day ([636ab6f](https://github.com/future-agi/future-agi/commit/636ab6fbc7e2c2f0ae3e1498f084b02aeb77d146))
* **tracer:** read first_llm_contents once in the trace rollup join ([bd04b39](https://github.com/future-agi/future-agi/commit/bd04b3936cf6b9db94d9240329d9eb075587d4c2))
* **tracer:** resolve first LLM content once in the trace-list rollup ([b794cda](https://github.com/future-agi/future-agi/commit/b794cdaf657c6f35fa4caff753dbb3fdb2555a66))
* **tracer:** reuse one final read for small sessions ([fc1989b](https://github.com/future-agi/future-agi/commit/fc1989ba82dc99e683e36b6d177389d1486a17bc))
* **tracer:** reuse recent project activity results ([25002bf](https://github.com/future-agi/future-agi/commit/25002bf7a9326f7684cd74c6bcc508e80ab7f722))
* **tracer:** scope the has-eval trace list seed to its project and slice ([85b79ce](https://github.com/future-agi/future-agi/commit/85b79cee63527148d3c048a6ac966c24caed0938))
* **tracer:** scope the has-eval trace seed to the project's own window ([04ab589](https://github.com/future-agi/future-agi/commit/04ab589331939cc5a6a3c0351693767f07f93e18))

## [1.59.1](https://github.com/future-agi/future-agi/compare/v1.59.0...v1.59.1) (2026-11-19)


### Bug Fixes

* **dashboards:** keep the metrics catalog when a workspace has over 64 projects ([#4236](https://github.com/future-agi/future-agi/issues/4236)) ([f34bd0d](https://github.com/future-agi/future-agi/commit/f34bd0df59263f6989ca61497d2a89f3fdc136ee))
* **sql-workbench:** explain query errors in the workbench ([#4256](https://github.com/future-agi/future-agi/issues/4256)) ([4230a21](https://github.com/future-agi/future-agi/commit/4230a21c792d3d02e56303d66c46432302f45f68))
* **tasks:** save composite child input mappings so task scores are correct ([#4254](https://github.com/future-agi/future-agi/issues/4254)) ([9e7655f](https://github.com/future-agi/future-agi/commit/9e7655fba2c3bbe6e0de171d9d5e8c81f405d82c))

## [1.59.0](https://github.com/future-agi/future-agi/compare/v1.58.0...v1.59.0) (2026-11-18)


### Features

* **accounts:** optional API key expiry, enforced on every key auth path and shown on the Keys page ([#3376](https://github.com/future-agi/future-agi/issues/3376)) ([e7322bf](https://github.com/future-agi/future-agi/commit/e7322bf0aba02f008882bc9309061d10307f125a))
* **evals:** add stratified contact-aware sampling ([2728e2d](https://github.com/future-agi/future-agi/commit/2728e2d02a479b244670f9b132115a214ae1fadf))
* **evals:** view source trace or call from Evaluation Logs [agent] ([8ba45d0](https://github.com/future-agi/future-agi/commit/8ba45d0d79a7ce5379fcbdc7ed8137cccfa64755))
* **gateway:** record the provider's reported cost for OpenRouter, Perplexity and xAI ([edbdba7](https://github.com/future-agi/future-agi/commit/edbdba743409ed988f49ea92bd22d9f9b074bbeb))
* **gateway:** record the provider's reported cost for OpenRouter, Perplexity and xAI ([09091cb](https://github.com/future-agi/future-agi/commit/09091cbd69f96df0e568ac51ce93973dfa20f5ce))
* **kb:** authorize knowledge-base file downloads ([#3946](https://github.com/future-agi/future-agi/issues/3946)) ([f25a1a5](https://github.com/future-agi/future-agi/commit/f25a1a50117bce0410e7ffa4155d4b3c07276f1d))
* **simulate:** let Fix my agent write variations when a run has fewer than 12 failing cases (TH-9357, TH-9356) ([67a6a35](https://github.com/future-agi/future-agi/commit/67a6a3598498e7aefe7fdedd5cf3131bb834a715))


### Bug Fixes

* **agentcc:** keep a provider-reported cost only when it is a finite non-negative number ([543a9c4](https://github.com/future-agi/future-agi/commit/543a9c486797879df69862c1bdff9bcecd6351bf))
* **agentcc:** preserve credential update not-found responses ([#3876](https://github.com/future-agi/future-agi/issues/3876)) ([c200c7f](https://github.com/future-agi/future-agi/commit/c200c7f1bb63b3c588461a6450907bc6670e10c5))
* **agenthub:** preserve optimizer log input types ([#4026](https://github.com/future-agi/future-agi/issues/4026)) ([4c3c4fa](https://github.com/future-agi/future-agi/commit/4c3c4fade90184a1d7f619861e596689ee90bf90))
* **agentic_eval:** correct Jaro transposition count ([07c55c5](https://github.com/future-agi/future-agi/commit/07c55c5b46e39d23e2dc4298bae20387da6ae625))
* **agentic_eval:** use Gorodkin R_K formula for multiclass MatthewsCorrelation ([e9d7808](https://github.com/future-agi/future-agi/commit/e9d780881963bfc8cd8666ecd88e505f85e908e6))
* **analytics:** send named fields for synthetic data, setup, invite and billing events ([#4101](https://github.com/future-agi/future-agi/issues/4101)) ([49c6455](https://github.com/future-agi/future-agi/commit/49c6455d5373a68bf14bcdccce71c3adce7d7af1))
* **analytics:** send only declared form fields with events ([#4065](https://github.com/future-agi/future-agi/issues/4065)) ([15b9922](https://github.com/future-agi/future-agi/commit/15b99227fbd5d3317b05d33d1a18b7a112920fd8))
* **anthropic:** normalize blank and malformed tool arguments ([a303619](https://github.com/future-agi/future-agi/commit/a3036195ffd04cb7dfae6aa4e179199fc444df21))
* **anthropic:** normalize empty tool call arguments ([cffe108](https://github.com/future-agi/future-agi/commit/cffe1087a212fd85f5506f61d3b4b996067ec838))
* assert completed runner status before client arguments ([7fd3ef4](https://github.com/future-agi/future-agi/commit/7fd3ef4bbd0bef8b416694fa2f4bd72387cd35ed))
* **ci:** check changed Ruff configs load before they land ([5bddc4c](https://github.com/future-agi/future-agi/commit/5bddc4ca7d55e08fe4e9875b77028ea466517727))
* **ci:** check changed Ruff configs the way Ruff discovers them ([4665f03](https://github.com/future-agi/future-agi/commit/4665f039c0713c191e235954fe5022e18afaf832))
* **ci:** compare committed Ruff settings before linting ([b7aec66](https://github.com/future-agi/future-agi/commit/b7aec66483089cb5306e76aa2780cd4a6f29d133))
* **ci:** compare full trees using base Ruff settings ([727deee](https://github.com/future-agi/future-agi/commit/727deee230545ec04029d0625b5e68ed46728301))
* **ci:** judge backend lint with trusted-tip settings ([f24dc79](https://github.com/future-agi/future-agi/commit/f24dc79fcd4129d71e790c819168beed710d1d35))
* **ci:** judge Python lint with the base branch configuration ([9d27886](https://github.com/future-agi/future-agi/commit/9d2788663bf77346f77f541290d68a1de6b42bba))
* **ci:** judge Python lint with the base branch configuration ([5044da0](https://github.com/future-agi/future-agi/commit/5044da07f96927df32da25e5cd8870c4df1b6154))
* **ci:** limit Ruff discovery to changed paths ([e8d3861](https://github.com/future-agi/future-agi/commit/e8d38617f6d3cfa4f9cb4ac48efe87f2c651e79e))
* **ci:** pass the config ref only to gates that take it; stop on unreadable configs ([f15fe0e](https://github.com/future-agi/future-agi/commit/f15fe0e4abc1522813d6144d5fb3d6026c504fe4))
* **ci:** recognize exact Ruff-only lint changes ([fafd4c8](https://github.com/future-agi/future-agi/commit/fafd4c8de187871c4b869787d5d9d6b432707caa))
* **ci:** stop lint check at symlinked config paths ([e7294a3](https://github.com/future-agi/future-agi/commit/e7294a3da29509b8e7c2ee366b48840e7026c2e3))
* **ci:** validate changed Ruff configs independently ([380f97b](https://github.com/future-agi/future-agi/commit/380f97b89d49f963d0497fe4e8648e654382e2bb))
* **clickhouse-health:** do not read a merge of recent inserts as CDC lag ([79301a7](https://github.com/future-agi/future-agi/commit/79301a7680f225f778b9d8c34fbc96f04ffb9a52))
* **clickhouse-health:** require source evidence for sampled lag ([4d52e76](https://github.com/future-agi/future-agi/commit/4d52e76bf6bfa4bb109c6e65bface0c9581aec9d))
* **clickhouse-health:** verify complete bounded lag coverage ([dda0986](https://github.com/future-agi/future-agi/commit/dda098603084da7a6f8ab4b169420529bf8b541a))
* **clickhouse:** classify booleans as BOOLEAN instead of INTEGER ([f7d243a](https://github.com/future-agi/future-agi/commit/f7d243a554bdb20e35cb573ed923efe605d438e1))
* **clickhouse:** never drop a current part from the lag sample for a prefix ([7152ae8](https://github.com/future-agi/future-agi/commit/7152ae862d7da0f71cac74af4df4894c12404177))
* **dataset:** persist audio duration in column_metadata on cell update ([62fcf60](https://github.com/future-agi/future-agi/commit/62fcf6080f6ec894c7dadd09115d541eb06a3cc2))
* **dataset:** retain metadata when clearing audio duration ([929c6b2](https://github.com/future-agi/future-agi/commit/929c6b2d7d0a68053430cf7e80d23c2869bcc546))
* **datasets:** isolate runners for concurrent selected-row reruns ([8a83980](https://github.com/future-agi/future-agi/commit/8a83980dfa152d54b887c51527c9ed25c8762b5b))
* **docker:** include the pii extra in the standard image ([379b80a](https://github.com/future-agi/future-agi/commit/379b80ab1c2ed1f1b257600b6849cf11aff1e3c4))
* **error-feed:** improve trace formatting and evidence matching ([#3961](https://github.com/future-agi/future-agi/issues/3961)) ([4ec4a8d](https://github.com/future-agi/future-agi/commit/4ec4a8d7e1600f3abad95f50b20235bc073cc672))
* **eval-tasks:** keep a historical drain going after a lost claim reply ([cf121dd](https://github.com/future-agi/future-agi/commit/cf121dd8f7fa60d6c4654bd7b4d691d916342040))
* **eval-tasks:** reconcile control retry windows with outage backoff ([76ba1f3](https://github.com/future-agi/future-agi/commit/76ba1f3e506f4f553ac23ddfa20ffdb915280cd7))
* **evals:** a Usage snapshot is not served after the organization's projects change (TH-4804) ([61d72c9](https://github.com/future-agi/future-agi/commit/61d72c9db9e16ef49974b830c969fac971629603))
* **evals:** align YAML Jaro transposition counts ([ce540b0](https://github.com/future-agi/future-agi/commit/ce540b045b9931b60daf3f0ec707fa205ddcc2c3))
* **evals:** an older log is attributed only to a trace no other org project holds (TH-4804) ([84831b5](https://github.com/future-agi/future-agi/commit/84831b5d3a5b21618eff5aa680c717833baccdd7))
* **evals:** call-neutral wording for older logs; state the dev listing rule precisely (TH-4804) ([4b2938b](https://github.com/future-agi/future-agi/commit/4b2938b4abe62aa0c52e9028b591546977700845))
* **evals:** grade only readable final answers, and keep chat's Retry-After ([3c5a214](https://github.com/future-agi/future-agi/commit/3c5a214bedfba32008ab03e6e5488f17bf08e425))
* **evals:** keep agent video inputs as URL text ([085511e](https://github.com/future-agi/future-agi/commit/085511e73719ad95d40845c017e867eb29ef2129))
* **evals:** keep video URLs out of image payloads ([f609792](https://github.com/future-agi/future-agi/commit/f609792baa269eb1da22cd13dd95f5c01ec3dc5e))
* **evals:** normalize token similarity case ([e3f4fcd](https://github.com/future-agi/future-agi/commit/e3f4fcda3285270f86064a3cb814cdd7bc78fbf2))
* **evals:** older eval logs get no source navigation; drop the org-wide trace check (TH-4804) ([7dce0fe](https://github.com/future-agi/future-agi/commit/7dce0fe10e2ef92b7d20a9d88917a55c8bd322ad))
* **evals:** preserve Protect runtime response semantics ([870c240](https://github.com/future-agi/future-agi/commit/870c2405da5f14e25b93be7ccfc398cd02d4e7b1))
* **evals:** refresh stored similarity templates ([e8d5da0](https://github.com/future-agi/future-agi/commit/e8d5da00fb468e5b9241ee1d9a94f752debe4ae6))
* **evals:** restrict built-in link checks to approved public destinations ([#3936](https://github.com/future-agi/future-agi/issues/3936)) ([0e87702](https://github.com/future-agi/future-agi/commit/0e877028670453323871fabc5fe29b5292af7918))
* **evals:** separate runtime context from mapped inputs ([141fa35](https://github.com/future-agi/future-agi/commit/141fa35c20ef49bcafcdfca22c824a86e21e0d29))
* **evals:** the get-eval-logs query serializer adds `source` without shadowing Field.source (TH-4804) ([9242493](https://github.com/future-agi/future-agi/commit/9242493be6359e0ac57d12c60255925895f51fea))
* **evals:** validate built-in link checks by pattern only, without network requests ([8d275be](https://github.com/future-agi/future-agi/commit/8d275be67a1ea6acdff869198a9412b3edfa1f9d))
* **evals:** validate structured Flash verdict tokens ([6537dee](https://github.com/future-agi/future-agi/commit/6537deeaee3b4777e60e77eceb7eee179587232c))
* **evals:** verify video links remain text through judge evaluation ([928af4c](https://github.com/future-agi/future-agi/commit/928af4c2a1b01144bf9d94a5ecac1034c90f265a))
* **falcon:** route model errors to the current reply ([ce3cc83](https://github.com/future-agi/future-agi/commit/ce3cc8386dc23e9b7546f780b609721846f0a0b1))
* **falcon:** surface stream errors on the active message [agent] ([c608cc6](https://github.com/future-agi/future-agi/commit/c608cc6f868dff4a933d21c44b29ad07aaef4be6))
* format optional model settings runner regression ([3340efc](https://github.com/future-agi/future-agi/commit/3340efc908769a6f24eefa91117d55d9a4d67e55))
* **frontend:** serve PDF preview workers same-origin and document entry points ([#3916](https://github.com/future-agi/future-agi/issues/3916)) ([c5885be](https://github.com/future-agi/future-agi/commit/c5885bee23231cf4d59c633dc1baf064962acce6))
* **gateway:** answer a /v1/messages timeout as timeout_error with code gateway_timeout ([ffefeec](https://github.com/future-agi/future-agi/commit/ffefeecb621d34243ecdfd943c93f7cbdff4a264))
* **gateway:** answer a /v1/messages timeout as timeout_error with code gateway_timeout ([7e0cf31](https://github.com/future-agi/future-agi/commit/7e0cf310361c4d9e19683dcfa7d8c83e04249e3a))
* **gateway:** carry files, refuse what the Responses route cannot carry, name json_schema ([235174d](https://github.com/future-agi/future-agi/commit/235174d9abf81dc74ee3eba13a06e0d6ff9361b3))
* **gateway:** carry gpt-5.6 tool calls on /v1/chat/completions over the Responses API ([7cbd5ef](https://github.com/future-agi/future-agi/commit/7cbd5ef1b041ef6bd7de5b1dcaee4089c5f3c1dd))
* **gateway:** carry gpt-5.6 tool calls on /v1/chat/completions over the Responses API ([1a4342e](https://github.com/future-agi/future-agi/commit/1a4342e6fc1947d4a44fb90644955b26dc01202a))
* **gateway:** charge a bare-name decision caller the org price the listing shows ([2f44ffc](https://github.com/future-agi/future-agi/commit/2f44ffcb809a44fd43f2719c63d10d05244a7f00))
* **gateway:** charge org custom decision prices in a fixed order that matches the listing ([83a8b03](https://github.com/future-agi/future-agi/commit/83a8b03c4c47153fba8cddaf55a95e9297dd6ee1))
* **gateway:** choose the Responses route inside the OpenAI provider ([e82423e](https://github.com/future-agi/future-agi/commit/e82423e526bc4518962111860ece80890db890ab))
* **gateway:** fail a Responses answer that comes back with status failed ([2e9be66](https://github.com/future-agi/future-agi/commit/2e9be66be4be2e04666d0561ca55b64f6e1c5c0c))
* **gateway:** GenAI candidateCount keeps one candidate over Responses; route-correct remedies ([2ad8164](https://github.com/future-agi/future-agi/commit/2ad81648714bac97dcf84834fbea44aaab421664))
* **gateway:** honor explicit organization guardrail failure settings ([#3944](https://github.com/future-agi/future-agi/issues/3944)) ([6cd28b4](https://github.com/future-agi/future-agi/commit/6cd28b4a1e2c00656e414423a17d3e835995938b))
* **gateway:** initialize adaptive routing with live health metrics ([0b8c4a0](https://github.com/future-agi/future-agi/commit/0b8c4a0dc6c47a3c68e1510b364b03dd789a6e0b))
* **gateway:** judge a reported cost by the provider instance that answered; reject a null Perplexity currency ([c365f93](https://github.com/future-agi/future-agi/commit/c365f938b3f02370d67a230e2f461698c8871eeb))
* **gateway:** keep a half-micro reported cost unrounded ([0c6e4bc](https://github.com/future-agi/future-agi/commit/0c6e4bc99fd906c16ff25558cb57647f96c3c81a))
* **gateway:** keep an upstream's own gateway_timeout as api_error on /v1/messages ([c0cde88](https://github.com/future-agi/future-agi/commit/c0cde88f82ffb422c61fa57518dd3f427fb1cdb2))
* **gateway:** keep Jev overrides ahead of the resolved dated name ([ce60cfc](https://github.com/future-agi/future-agi/commit/ce60cfc9572df2f7977888d45de609da4bc60f29))
* **gateway:** list org custom decision prices in the charge's order ([61fa901](https://github.com/future-agi/future-agi/commit/61fa901ddd48f49c086700eb95654947eed30250))
* **gateway:** never record a non-zero cost as 0 micros; cap reported costs ([a4d29f2](https://github.com/future-agi/future-agi/commit/a4d29f28f94422c4b0355827d2f7ed1734c2c2d1))
* **gateway:** never record a provider-reported cost on a cache hit ([793c5e3](https://github.com/future-agi/future-agi/commit/793c5e3fd456306d862eca3ac12f645c2876baec))
* **gateway:** preserve fractional failure latency samples ([4dcba8d](https://github.com/future-agi/future-agi/commit/4dcba8d9f50daafe04903bf8e2196e07376a6b23))
* **gateway:** preserve submillisecond latency for routing [agent] ([9ca688f](https://github.com/future-agi/future-agi/commit/9ca688f501afa9cc18967964a214e92fd16f115c))
* **gateway:** price exact decision names before normalizing Jev names ([f91c002](https://github.com/future-agi/future-agi/commit/f91c002e74cbe172cc1218a8a5c567be3333faa4))
* **gateway:** price Jev decision calls under OpenRouter's model names ([4a738e7](https://github.com/future-agi/future-agi/commit/4a738e7cd6c016080876fc0a033d3751ffaeaf2b))
* **gateway:** price Jev decision calls under OpenRouter's model names ([93fd64c](https://github.com/future-agi/future-agi/commit/93fd64caa915e51b9be415cc0055f3e8f0657480))
* **gateway:** price prefixed decision entries by upstream name; full names first ([f01c417](https://github.com/future-agi/future-agi/commit/f01c417526ea03354d3745b9a4db3eb679de1b63))
* **gateway:** rank operator decision prices above bundled ones across names ([6b571da](https://github.com/future-agi/future-agi/commit/6b571dace2b85769c3a0e27cc41e03cb1237da6a))
* **gateway:** record a saturated cost in the shared budget ledger ([31818fa](https://github.com/future-agi/future-agi/commit/31818fa21574038146fd6a4f843fc0fcb8a59e81))
* **gateway:** record the answering instance on GenAI routes ([5af06e5](https://github.com/future-agi/future-agi/commit/5af06e548f739fa75e1c9e72e63a683fa148c76b))
* **gateway:** record the answering instance on non-chat routes ([7d0fe3d](https://github.com/future-agi/future-agi/commit/7d0fe3d7566ebb2a44fdbecf1ec472995d438c0f))
* **gateway:** review fixes for the Responses route (final-output calls, n, store, allowed_tools) ([6f96682](https://github.com/future-agi/future-agi/commit/6f96682cef49b429b123aecf1eee2cc2727afef0))
* **gateway:** saturate spend at 2^53 micro-dollars so ledgers can add it up ([f1e1ffb](https://github.com/future-agi/future-agi/commit/f1e1ffb55e4ad8fdfa2d7f8dc05b5208c3f2c236))
* **gateway:** saturate spend micros; report the credits actually deducted ([fd7dd0c](https://github.com/future-agi/future-agi/commit/fd7dd0c3d94bb297b4c07db43c0b14a2fa827438))
* **gateway:** say a translated stream timed out before it started ([c36ded7](https://github.com/future-agi/future-agi/commit/c36ded7bd0f9de94e290be36cab51ab705128234))
* **gateway:** send the assistant role with the first Responses output chunk ([8dd6b1a](https://github.com/future-agi/future-agi/commit/8dd6b1abd08946d72fdb277eec7d370965c2ce06))
* **gateway:** try the listed decision id even when the upstream name has the provider's prefix ([d172056](https://github.com/future-agi/future-agi/commit/d1720565d87ccc865971c0d5340b747eb06ddfab))
* **huggingface:** initialize existing dataset options ([5b0b543](https://github.com/future-agi/future-agi/commit/5b0b5433cf905906ac021c239a2acae514298a04))
* **huggingface:** preserve row count edits during option refresh ([e44c784](https://github.com/future-agi/future-agi/commit/e44c784badc60feafc922da07e17f5251879607e))
* **install:** detect Windows netstat listeners in port preflight ([898cf4b](https://github.com/future-agi/future-agi/commit/898cf4b87922cc42b1df2b1feee36c6bd5948696))
* **install:** detect Windows TCP listeners across locales ([85c5a5d](https://github.com/future-agi/future-agi/commit/85c5a5d293bc3d2b5986cfd377c00493feb5a584))
* keep continuous evaluations alive through transient database outages ([ebd443f](https://github.com/future-agi/future-agi/commit/ebd443f7116b6abd0094800cfa100db815d6ff3e))
* keep control messages out of literal TTS speech (TH-2356) ([cd52ac9](https://github.com/future-agi/future-agi/commit/cd52ac9a1067c6e1dd358e71503ef27e971d07bb))
* keep invalid agent grading output unscored ([2a95a58](https://github.com/future-agi/future-agi/commit/2a95a5858ad381fc6f12b073e37e6390d7405bfc))
* keep playground model config when clicking filter tabs ([#2436](https://github.com/future-agi/future-agi/issues/2436)) ([1c47d57](https://github.com/future-agi/future-agi/commit/1c47d57f4274d8a6b2866b044c18f8d893ce6e0d))
* **localizer:** in simulation localization, unlocalizable before any recording opens names ffmpeg ([d058aff](https://github.com/future-agi/future-agi/commit/d058affc1346057e88d26cd1199e48a9df1572aa))
* **localizer:** keep an unlocalizable answer about an input that opened ([acbb8dc](https://github.com/future-agi/future-agi/commit/acbb8dcb33c61bd34ddfa3ca905bc3ab2e5b7052))
* **localizer:** name a missing ffmpeg for an unlocalizable answer on an unopened audio input ([7937424](https://github.com/future-agi/future-agi/commit/79374244be8117c436fb5c4f74673487665f3c90))
* **localizer:** prefer the missing-ffmpeg cause when localization ends early ([8217884](https://github.com/future-agi/future-agi/commit/8217884c826782662e2c3eaf5294c9f3b5938319))
* **localizer:** report a missing ffmpeg by name in audio error localization ([c65a231](https://github.com/future-agi/future-agi/commit/c65a231985d2517239d2ca4ec6c27292e2852999))
* **localizer:** report a missing ffmpeg when the agent gives up as unlocalizable ([3e0468b](https://github.com/future-agi/future-agi/commit/3e0468ba1b6f608232b83b89b8f74dabc25f0787))
* make ClickHouse health checks schema aware ([35698a5](https://github.com/future-agi/future-agi/commit/35698a5ed9908933cf0f6e29d020ff047d7b2029))
* make comparison cleanup consistent and retryable ([b3349e2](https://github.com/future-agi/future-agi/commit/b3349e2d51a43f2f22fa80924354bc1237e57861))
* **model_hub:** apply defaults while building optimization client ([7601051](https://github.com/future-agi/future-agi/commit/7601051056ab4ef15167f7df539335c8e12f9b7e))
* **model_hub:** default optional model settings for optimization runs ([e159ebb](https://github.com/future-agi/future-agi/commit/e159ebb90ed16a6ae058ac65850cc83a1460a33e))
* **model_hub:** default optional model settings when running an optimization ([5460723](https://github.com/future-agi/future-agi/commit/5460723235103196d57a9c27fb18a9e4424d392b))
* **model_hub:** handle empty cell-data ids ([63c6c17](https://github.com/future-agi/future-agi/commit/63c6c177dfdda05df6c24308cc3db2de389d0953))
* **model_hub:** keep experiments running until every column finishes ([#320](https://github.com/future-agi/future-agi/issues/320)) ([1fc7d40](https://github.com/future-agi/future-agi/commit/1fc7d403ef82c2e25a528584a5cc7c21a36484bb))
* **model_hub:** keep run-prompt model availability per request ([55c7ee0](https://github.com/future-agi/future-agi/commit/55c7ee0bda4db80c2149a5fab635c14813c0c462))
* **model_hub:** keep run-prompt model availability per request ([6e7f13a](https://github.com/future-agi/future-agi/commit/6e7f13ab033890aa3ac3296a5eba775ee7599c2a))
* **model_hub:** narrow optimizer config and cover null settings ([8f554fe](https://github.com/future-agi/future-agi/commit/8f554fe34ffbbe24492feff7a434a69f3795dea2))
* **model_hub:** record usage for columnless optimizations ([7cc19b3](https://github.com/future-agi/future-agi/commit/7cc19b36d804b18567fb7b2b1f92a69052b91d23))
* **model_hub:** record usage for columnless optimizations ([54da508](https://github.com/future-agi/future-agi/commit/54da508b0191227025aae0d8644e092a4bbf1200))
* **model_hub:** resolve compared datasets through the request scope ([#4094](https://github.com/future-agi/future-agi/issues/4094)) ([c351ca6](https://github.com/future-agi/future-agi/commit/c351ca6a9d65105c711dc209614f253dc5a1ef8a))
* **model_hub:** return 400 for empty cell-data ids ([afcb725](https://github.com/future-agi/future-agi/commit/afcb725716be638e2af01bbdbb7efb7497a6f484))
* **model_hub:** type per-response model copies ([c2a76c0](https://github.com/future-agi/future-agi/commit/c2a76c0d847a32c3c3aaae41dd97e1f3b7899d83))
* **model-hub:** include linked columns in completion checks ([e84d96a](https://github.com/future-agi/future-agi/commit/e84d96ae45610a432a53b3542bd44539feab0eb7))
* **model-hub:** load evaluation workspace inside the retry before mapping checks ([b49661f](https://github.com/future-agi/future-agi/commit/b49661f8f2aab9857aa2f92a1cbe3c36043b3629))
* **observe:** reflect API processing status in add-to-dataset toasts ([f223cc5](https://github.com/future-agi/future-agi/commit/f223cc5c175aa95513678aa03c0007cb34dad275))
* parse Falcon storage endpoints and close managed streams ([7a80e97](https://github.com/future-agi/future-agi/commit/7a80e9725eb50ae463a0d70313f9b6845545bcef))
* preserve evaluation usage denial outcomes ([575aaf3](https://github.com/future-agi/future-agi/commit/575aaf3dc3b30fd9920a3b9683270ca74c78743f))
* **prompt:** copy JSON output paths without a root prefix ([1da25e2](https://github.com/future-agi/future-agi/commit/1da25e2588165005f0c61665adf99acbb14f8593))
* **prompts:** name a missing ffmpeg for audio_url prompt inputs ([0515ad6](https://github.com/future-agi/future-agi/commit/0515ad69a2edcf132962560e78639541906fc429))
* **prompts:** pass a speech-to-text audio item through when ffmpeg is missing ([67fef00](https://github.com/future-agi/future-agi/commit/67fef00ef64935e26d064c94cbaa8d02628d2044))
* refuse artifact timing values beyond any plausible timestamp ([22a51ee](https://github.com/future-agi/future-agi/commit/22a51eea16bd40ce9e07836a6483f1e1137d492c))
* refuse undecodable or non-finite harness artifacts and keep JSONL separators ([e0c390a](https://github.com/future-agi/future-agi/commit/e0c390a6e97e2e13f5f8d68b70076c4ffbf0c354))
* reject artifact integers exceeding the parser limit ([f9ce307](https://github.com/future-agi/future-agi/commit/f9ce30780be86363ba0188b4b42e14b8bfecbfa8))
* **release:** restore migration 0020 and scope two CI checks ([201f80e](https://github.com/future-agi/future-agi/commit/201f80e9edd11ec623660d4b29f848d556ef63b2))
* request validation, error responses and data-handling consistency ([#4036](https://github.com/future-agi/future-agi/issues/4036)) ([4a94edd](https://github.com/future-agi/future-agi/commit/4a94edd05c413da536f0df0bad67958e0c7a2591))
* resolve Cell lookup FieldError in auto-annotation input fetch ([11a7eff](https://github.com/future-agi/future-agi/commit/11a7eff754d732176b63b293f0b28b6ffd8560d4))
* retry transient dataset evaluation metadata reads ([70e2cad](https://github.com/future-agi/future-agi/commit/70e2cadff1c1c9bda43262172ddfac536e8cc2f2))
* return actionable evaluation configuration errors ([3448458](https://github.com/future-agi/future-agi/commit/344845831f944b7f388b24ebb07924222bf13a21))
* **sdk:** keep analytics average keys stable across row order ([b160f8f](https://github.com/future-agi/future-agi/commit/b160f8f1bae363d7d557386c25c568f6ebe2be5c))
* **sdk:** keep score averages and choice distributions apart in simulation analytics ([4b6e99c](https://github.com/future-agi/future-agi/commit/4b6e99ca4e18b7618b7249c21c9de865001c0096))
* **sdk:** preserve analytics averages for shared evaluators ([f3716e1](https://github.com/future-agi/future-agi/commit/f3716e15c6820a25a401cf48584d7475acc0335e))
* **sdk:** preserve distinct simulation analytics average keys ([8fb93e5](https://github.com/future-agi/future-agi/commit/8fb93e5f366b3b10e6e9a833fd2a38ac123351ec))
* **sdk:** preserve evaluation errors without billing logs ([d5ca065](https://github.com/future-agi/future-agi/commit/d5ca065a1288aa36fd935596a43cda86d206f6c6))
* **sdk:** preserve standalone evaluation errors without billing ([101cf76](https://github.com/future-agi/future-agi/commit/101cf76e6a7ff96df4ea5fbc23bf855371f0d229))
* **simulate:** a retry that asks the builder again checks its variations still fit ([cf48316](https://github.com/future-agi/future-agi/commit/cf48316d89bf527d449b772d5259fb54d5c24931))
* **simulate:** an epoch's variations are never written over unsaved changes ([d80e8a9](https://github.com/future-agi/future-agi/commit/d80e8a99274a56e0030fe308b2161cf0675acfb6))
* **simulate:** import Cast for grouped execution metrics ([dd24a5d](https://github.com/future-agi/future-agi/commit/dd24a5d72f1481b0b0653e79be6249e38d19a38b))
* **simulate:** import Cast for grouped execution metrics ([abcb1b5](https://github.com/future-agi/future-agi/commit/abcb1b5e482446b330ccf94f02d6d597fb624e98))
* **simulate:** keep a fully delivered Run whose last result lands during cleanup ([214f59f](https://github.com/future-agi/future-agi/commit/214f59f914f969bd46b1c99a01333be7ea6d6ce3))
* **simulate:** keep a kept Run's failure clear and count the calls a retry kept ([cd98758](https://github.com/future-agi/future-agi/commit/cd98758104d3cdf604142e068f1f31c511d63980))
* **simulate:** leave a landed epoch's chat alone; recheck a retry's builder ([2f70a37](https://github.com/future-agi/future-agi/commit/2f70a37cf01b66aa740047a50609c0b880326303))
* **simulate:** own, retry and fence a fix's variation work ([b1f29e9](https://github.com/future-agi/future-agi/commit/b1f29e9620377a818f476177075bc1b6286ed58a))
* **simulate:** reset scenario pagination to page 1 when search changes ([aa4b999](https://github.com/future-agi/future-agi/commit/aa4b999556ad2e66aecadb5557f9bc3110b13991))
* **simulate:** retry only the calls a lost hosted attempt left without a result ([627a806](https://github.com/future-agi/future-agi/commit/627a806a25e1f7dbdcd6031277250c4ada14949a))
* **simulate:** retry workflow cancellation by Temporal RPC status ([#2251](https://github.com/future-agi/future-agi/issues/2251)) ([2bddf8d](https://github.com/future-agi/future-agi/commit/2bddf8da1d01fdf6da7f838abe4f128b8dff029e))
* **simulate:** the variation-row sweep batches only fixes with rows left ([250d09d](https://github.com/future-agi/future-agi/commit/250d09d690f0fa98eef202e2d97a64ce6dcd84c0))
* **storage:** keep the missing-ffmpeg and missing-extra messages on more audio paths ([f98f142](https://github.com/future-agi/future-agi/commit/f98f1429edff3d9b275491ca6b538a7ef8b3584b))
* **storage:** name ffmpeg when it is missing instead of failing as a bad file ([af48c17](https://github.com/future-agi/future-agi/commit/af48c176e3d13b35cbf57238318859a8c498b09f))
* **storage:** name ffmpeg when it is missing instead of failing as a bad file ([67c2246](https://github.com/future-agi/future-agi/commit/67c2246e23d42aad4fe4337c34819d69d6e3332b))
* synchronize A2A Agent.Card writes in the registry ([#2337](https://github.com/future-agi/future-agi/issues/2337)) ([2271fe1](https://github.com/future-agi/future-agi/commit/2271fe17d95b45d81d8423814fb5ad7c25111df4))
* **telemetry:** count heartbeat windows in UTC on any ClickHouse server timezone, and run the count tests in CI ([d6d8173](https://github.com/future-agi/future-agi/commit/d6d817368c9ffc71c99f38f0c8e08728833f6993))
* **telemetry:** count heartbeat windows in UTC on any ClickHouse server timezone, and run the count tests in CI ([cc8c4d0](https://github.com/future-agi/future-agi/commit/cc8c4d0a46dd9314c0514bb66bba1ff5ae004fc8))
* **telemetry:** keep builder chat and fix-engine bodies off spans and Sentry ([9cc368a](https://github.com/future-agi/future-agi/commit/9cc368a6ca3a81b701adf16b9be8ebf5efd317e8))
* **tracer:** a failed recovery no longer costs the put-back recheck its tick; docstrings follow the rotating batch ([91af5d9](https://github.com/future-agi/future-agi/commit/91af5d97a99e438255969ec0dc35ec543e79065d))
* **tracer:** a PII retry whose re-store Redis refuses sends no raw byte to Sentry (TH-10230) ([f9efac3](https://github.com/future-agi/future-agi/commit/f9efac34d3ed5aee6ab4a5fb3f381538111fd540))
* **tracer:** a reconciler drop leaves entries the drain claimed meanwhile, and skips held recalculation rows ([29ea6a1](https://github.com/future-agi/future-agi/commit/29ea6a14d494a4926f012a711d3458452cd23d7e))
* **tracer:** class a task result by its task link; a failed composite write does not complete a Recalculate ([749e252](https://github.com/future-agi/future-agi/commit/749e252815fe5deeefe608341736df38abd71031))
* **tracer:** install native dictionaries on every replica ([d788717](https://github.com/future-agi/future-agi/commit/d7887178657f0b941d794f87096e1b97e0f6ec3a))
* **tracer:** keep a scrub failure's cause out of its error (TH-10230) ([2a54ad4](https://github.com/future-agi/future-agi/commit/2a54ad4c04a7988c5a2a937728dad521754b2c29))
* **tracer:** keep every time bucket in evaluation charts ([e90ce24](https://github.com/future-agi/future-agi/commit/e90ce24665a2ddd2f877d4b9e6cf79ed481aaa24))
* **tracer:** keep one result after experiment write failures ([e41d7bd](https://github.com/future-agi/future-agi/commit/e41d7bd0756a560fd756a2df8e6bc5cf156b2fa6))
* **tracer:** keep the fresh eval-config list inside the request's workspace ([44f4250](https://github.com/future-agi/future-agi/commit/44f425089409e5cd4bd38af303e0f152fbb8272b))
* **tracer:** mask a value that can never be scanned instead of dropping its batch (TH-10230) ([646d268](https://github.com/future-agi/future-agi/commit/646d268041389e808a22590e0aae2b597d886a37))
* **tracer:** name choice monitors whose evaluation config has no name ([d50dd7a](https://github.com/future-agi/future-agi/commit/d50dd7a3b55bb1c983d6f472c589ab2f24d41479))
* **tracer:** name choice monitors with unnamed evaluation configs ([9e05bb2](https://github.com/future-agi/future-agi/commit/9e05bb2770901673a23c452823748a1e45cc7273))
* **tracer:** point the Observe code example at a model OpenAI still serves [agent] ([4ac5625](https://github.com/future-agi/future-agi/commit/4ac5625b76c75f3bfda3fb828c64a0604ae5899c))
* **tracer:** preserve selected evaluation name for empty series ([dd2c429](https://github.com/future-agi/future-agi/commit/dd2c429e4bafb196a6d90074ad719bdbbb71d4fb))
* **tracer:** put a Recalculate's previous result back on the sampling reconcile's drops ([2118342](https://github.com/future-agi/future-agi/commit/2118342492a539701d8e6021f2e1cc184de35fa0))
* **tracer:** read just-written rows from the primary so the TH-3119 models can use the read replica ([cf64ebb](https://github.com/future-agi/future-agi/commit/cf64ebbfcc83cd1556e4fe94a9a5437fcf020b4f))
* **tracer:** Recalculate follow-ups for sampling drops, delete races and task-result classing ([7f2f3bd](https://github.com/future-agi/future-agi/commit/7f2f3bd6f8e9109e8bb0c55342b3e40977e536f3))
* **tracer:** Recalculate leaves an engine-owned replacement alone; review follow-ups (TH-3119) ([12f9d7f](https://github.com/future-agi/future-agi/commit/12f9d7f6a232392d1ea7f253464941be7bef8608))
* **tracer:** Recalculate on stuck task results, fence and journal the no-task path, sweep fixes (TH-3119) ([7e9e474](https://github.com/future-agi/future-agi/commit/7e9e47462fdb6b8a73c4b5a7b69396881e5e4cd1))
* **tracer:** Recalculate put-back waits for a delete of its span, trace or config in flight (TH-3119) ([7e4f3ac](https://github.com/future-agi/future-agi/commit/7e4f3ac04ad424fa9da584704af2a05ffe8182f1))
* **tracer:** Recalculate refuses unfinished results and is recoverable after a crash (TH-3119) ([80fb3c3](https://github.com/future-agi/future-agi/commit/80fb3c3b3bd83a32d4ba82618eca86d6a3166827))
* **tracer:** Recalculate refuses unfinished task results, fences the no-task path, respects deletes (TH-3119) ([31b9831](https://github.com/future-agi/future-agi/commit/31b98319a9ab1a87f6557d672c51f25fc1008923))
* **tracer:** record an errored eval row on non-ValueError failures ([283b7fb](https://github.com/future-agi/future-agi/commit/283b7fbf7cec6a3fc17b86f004d83e7ed7bfa57f))
* **tracer:** reject a PII-enabled batch when a value cannot be scrubbed (TH-10230) ([06d54a7](https://github.com/future-agi/future-agi/commit/06d54a779de002a2d9c59b353af8487af5145b6e))
* **tracer:** report stale-recalculation recovery failures ([3d95f5a](https://github.com/future-agi/future-agi/commit/3d95f5a534a367f8ee9c0659f73f9ec415841683))
* **tracer:** report stale-recalculation recovery failures ([f73722e](https://github.com/future-agi/future-agi/commit/f73722e0d7ee7be78d038e0461e4b604d499fca7))
* **tracer:** retain choice values across chart buckets ([0e4d2fa](https://github.com/future-agi/future-agi/commit/0e4d2fa3ddc264d4c5c4e70826fb13d2ec081142))
* **tracer:** retain selected evaluation chart buckets ([ed5bf50](https://github.com/future-agi/future-agi/commit/ed5bf5080d32ea4589de449f86e9795428f19121))
* **tracer:** retire a put-back result whose parent was deleted before the put-back committed ([ae6a83a](https://github.com/future-agi/future-agi/commit/ae6a83a0cae2af1c7c109e3ac6c23a1ffe55b5a3))
* **tracer:** retry a batch whose PII scrub failed, a bounded number of times (TH-10230) ([fa49d5a](https://github.com/future-agi/future-agi/commit/fa49d5a6a070897679297e342b59003ef26cab82))
* **tracer:** return 404 for malformed evaluation task identifiers ([92bf223](https://github.com/future-agi/future-agi/commit/92bf223a997277c4a656b63e91548d86defb2a16))
* **tracer:** review follow-ups for Recalculate round 9 (TH-3119) ([46d4c9b](https://github.com/future-agi/future-agi/commit/46d4c9b2ef82b2b60bce36e8b91577d5d6f7b5f0))
* **tracer:** roll back Observe results when joined readback fails ([7c3d3be](https://github.com/future-agi/future-agi/commit/7c3d3be437747bac0ba00ea93bce2c47bba6469b))
* **tracer:** scope the eval-config list to the request's workspace with or without fresh ([1b190eb](https://github.com/future-agi/future-agi/commit/1b190eb938548bdc441fde2e3ab4c538896d87af))
* **tracer:** send the selected evaluation name as text in empty charts ([25b45df](https://github.com/future-agi/future-agi/commit/25b45df5e8076c70daf9372abe443ffd9c118d4e))
* **tracer:** the put-back recheck batch rotates instead of re-reading the oldest watches ([475a384](https://github.com/future-agi/future-agi/commit/475a3846fdd99334362cf4926bb3208db63f0833))
* **tracer:** the sweep re-reads a put-back's parents for an hour, so a delete that commits later still retires it ([32ba245](https://github.com/future-agi/future-agi/commit/32ba2450dd0c6f927bacffef6ac3f1bcbcf08654))
* **tracer:** type choice series entries for chart aggregation ([4714780](https://github.com/future-agi/future-agi/commit/471478084a377f5046422c0856e0049644f4caf1))
* **update:** let migrations that touch the same table share one envelope bound ([2ec6dfd](https://github.com/future-agi/future-agi/commit/2ec6dfd01b161bd51d6b8e99d68d86e13bcd1258))
* **usage:** check configured rate-limit windows independently ([f31e009](https://github.com/future-agi/future-agi/commit/f31e0099030c51535df46c0c16391a72b1b92d9a))
* **usage:** skip unset rate-limit windows instead of ignoring the rest ([dc7f036](https://github.com/future-agi/future-agi/commit/dc7f036ee83aee8332958af8b32755feed33dce2))
* **utils:** bracket IPv6 hosts in fetched requests and test the connect budget ([#4049](https://github.com/future-agi/future-agi/issues/4049)) ([45da09e](https://github.com/future-agi/future-agi/commit/45da09eea61558de6c3f001fcea9c6320ab67aeb))
* validate hosted harness persistence inputs ([5bcfede](https://github.com/future-agi/future-agi/commit/5bcfede07d55cd2d6160aa811cd116f5293c88e0))


### Performance Improvements

* **frontend:** keep graph stores out of the startup bundle ([4382e85](https://github.com/future-agi/future-agi/commit/4382e85fb03a903dd53b55f989a5128a337f9802))
* **frontend:** keep graph stores out of the startup bundle ([9785c7c](https://github.com/future-agi/future-agi/commit/9785c7cd82e5fdcb6591f12170c06a217f70425b))
* **frontend:** keep page-specific libraries out of the startup bundle ([c3d7558](https://github.com/future-agi/future-agi/commit/c3d7558170896c927e8896af6966183b72bc5ba4))
* **frontend:** keep template parsing out of startup ([760ea5e](https://github.com/future-agi/future-agi/commit/760ea5ec853e714ad565bcec87f9028f81595f43))
* **frontend:** keep template parsing out of startup ([658aa26](https://github.com/future-agi/future-agi/commit/658aa26d09b6f97a5641af6ea25d173eb35f0e56))
* **frontend:** load motion features asynchronously ([1e173e6](https://github.com/future-agi/future-agi/commit/1e173e692c98163c4e00de0293b3c59d1f015063))
* **frontend:** load motion features asynchronously ([7613079](https://github.com/future-agi/future-agi/commit/761307995a36f211a0f574cdc2111f525a60291c))
* **frontend:** load Sentry Replay in its own chunk after first paint ([ec1cb75](https://github.com/future-agi/future-agi/commit/ec1cb75c5ae26c84e2f5dcb964bff73aaec76629))
* **frontend:** load Sentry Replay in its own chunk after first paint ([bbfc66e](https://github.com/future-agi/future-agi/commit/bbfc66e87dd9c3bcecb44a005bb4097383a585ce))
* **frontend:** preserve embedded documentation highlighting ([fcf6786](https://github.com/future-agi/future-agi/commit/fcf67863c8a8479f68dd4ba1a8b81e5645e588a8))
* **frontend:** preserve full-build snippet grammar behavior ([f2b0dba](https://github.com/future-agi/future-agi/commit/f2b0dba1a7e6f48e2aad144b5235f8bc61e16262))
* **frontend:** remove New Relic browser agent ([a562fdc](https://github.com/future-agi/future-agi/commit/a562fdc1c90622785ba3785bd1a85bfe46f7e808))
* **frontend:** remove New Relic browser agent ([23e11a0](https://github.com/future-agi/future-agi/commit/23e11a0b797e0e61a4b019002b979328f253a4c4))
* **frontend:** remove unused Appcues calls ([4e7f247](https://github.com/future-agi/future-agi/commit/4e7f247c45c9333b38b8c557f3baa79a6e6b4496))
* **frontend:** remove unused Appcues calls ([9c97f80](https://github.com/future-agi/future-agi/commit/9c97f805dd493af53413a1911a1c3d5ac2a9dff5))
* **frontend:** use light syntax highlighter builds for snippets ([347e80c](https://github.com/future-agi/future-agi/commit/347e80c8058ba03e4b39d13d79f4485e37357163))
* **frontend:** use light syntax highlighter builds for snippets ([0cd7b39](https://github.com/future-agi/future-agi/commit/0cd7b392208e9a89a16e92a629d1705fd19a0ffc))
* **tracer:** a reconciler drop stays one filtered soft delete; only replacements are read into Python ([7f7240a](https://github.com/future-agi/future-agi/commit/7f7240a02750cf95cc85c2f755b4e715f55c4748))


### Reverts

* **tracer:** drop the put-back row locks from 7e4f3ac04 (TH-3119) ([f3e3e5e](https://github.com/future-agi/future-agi/commit/f3e3e5e7adb2a8b74df5b9bc3f42be830c83eb4c))

## [1.58.0](https://github.com/future-agi/future-agi/compare/v1.57.0...v1.58.0) (2026-11-03)


### Features

* **error-feed:** send the agent's prompt and tool calls with each simulation call ([bb3162d](https://github.com/future-agi/future-agi/commit/bb3162d89cb81b27b0b04754300d9e2cb7e72abf))
* **simulate:** fix my agent improvements tab, fix page and launch form [TH-8955] [agent] ([f28588d](https://github.com/future-agi/future-agi/commit/f28588d24b917b278f2d716923c71ba5b515c59b))
* **simulate:** let a fix protect cases that must still pass ([2747c4b](https://github.com/future-agi/future-agi/commit/2747c4b824e683765c14f78ab419c78332c2fcf4))
* **simulate:** prove a fix for a failing run and open its pull request ([4a4f226](https://github.com/future-agi/future-agi/commit/4a4f2263776d1e3a200741a1707869b9212c31e2))
* **simulate:** ship a candidate the must-pass check vetoed, with a reason ([fec9b17](https://github.com/future-agi/future-agi/commit/fec9b17e3b5b0f7a5eeca7dfd9de3785100067e0))


### Bug Fixes

* **agentic_eval:** keep empty few-shot inputs skipped ([a51310b](https://github.com/future-agi/future-agi/commit/a51310b99a2782b26d24fb808f4984b5f08dcd93))
* **agentic_eval:** keep zero and false few-shot inputs, skip empty ones by the eval rule ([8102cea](https://github.com/future-agi/future-agi/commit/8102cea943cb3a895e5ba6dd6e762a788571c1ea))
* **agentic_eval:** match few-shot text inputs as strings so structured inputs find feedback ([47c94b3](https://github.com/future-agi/future-agi/commit/47c94b3d877c2f60eb80dc1ab878d48796031770))
* **agentic_eval:** send JSON eval inputs to the embedder as text, not objects ([214b225](https://github.com/future-agi/future-agi/commit/214b225a26c2346bba7511a04031736abc1241a7))
* **agentic_eval:** send JSON eval inputs to the embedder as text, not objects [TH-8996] [agent] ([61923d5](https://github.com/future-agi/future-agi/commit/61923d5563a988cb516cddca83dee109e81127e9))
* **error-feed:** keep a tool-heavy call under the evidence page limit ([25f1cb2](https://github.com/future-agi/future-agi/commit/25f1cb20c8d06e19ffd32528dcede03470090c55))
* **gateway:** give every Gemini tool call its own id ([88e8397](https://github.com/future-agi/future-agi/commit/88e8397f0d443ff0d976340ddbab46c3e58db066))
* **gateway:** give every Gemini tool call its own id ([7a2c1be](https://github.com/future-agi/future-agi/commit/7a2c1be3357d1df33d3a066dae6d0d93be4c671f))
* **simulate:** group accepted findings and revisit deferred batches ([478e11a](https://github.com/future-agi/future-agi/commit/478e11a4dfb7e7801e8ff07bff8a36cd1d8d64b4))
* **simulate:** offer only passing cases to protect [TH-8955] ([0cbc866](https://github.com/future-agi/future-agi/commit/0cbc86604d9b964de62b3b5b639540922d746907))
* **simulate:** protect only cases that passed and were scored ([5277fd7](https://github.com/future-agi/future-agi/commit/5277fd702f68f1aac93f5f3086f443ac22e7e281))
* **simulate:** read the frozen plan for a refused candidate's held-back tier ([aed84c6](https://github.com/future-agi/future-agi/commit/aed84c6bdd6ff2ace9671f40586fba43e8994568))
* **simulate:** remove hover tooltips from the environment workspace tabs ([bd36504](https://github.com/future-agi/future-agi/commit/bd3650419648a98fe8f0794b7849a63ba22709e4))
* **simulate:** remove hover tooltips from the environment workspace tabs [TH-8994] [agent] ([0071539](https://github.com/future-agi/future-agi/commit/007153995f2cc7ef263348521817a49cf9712f22))
* **simulate:** ship a must-pass refusal only on a whole final check ([d54614a](https://github.com/future-agi/future-agi/commit/d54614a790eb013759a71dca7770deadefe904b5))
* **simulate:** ship exactly the accepted candidate's files ([773a190](https://github.com/future-agi/future-agi/commit/773a1900dc2c09e9ce0904f522d2ccda9311b0e5))
* **simulate:** skip the fix list when the org lacks fix my agent [TH-8955] ([cb13120](https://github.com/future-agi/future-agi/commit/cb13120a3ea6a2f180321153425ba18db501fe88))

## [1.57.0](https://github.com/future-agi/future-agi/compare/v1.56.1...v1.57.0) (2026-11-02)


### Features

* **eval-tasks:** Slack alert when a continuous eval task fails or stalls ([4bf7724](https://github.com/future-agi/future-agi/commit/4bf772449e9ed4367cbf854aae0a144c519648c9))
* **eval-tasks:** Slack alert when a continuous eval task fails or stalls ([453a037](https://github.com/future-agi/future-agi/commit/453a0375e47ad8493e16f73a4de3365a17fb3456))
* **tasks:** open a run's trace in a drawer from Task Usage [TH-8959] ([a98e201](https://github.com/future-agi/future-agi/commit/a98e2017c4ff64e209249621ff89dc1552756971))
* **tasks:** open a run's trace in a drawer from Task Usage [TH-8959] ([7208af5](https://github.com/future-agi/future-agi/commit/7208af511b52a23953872fca941a7a10ac3162af))


### Bug Fixes

* **agentcc:** decrypt guardrail credentials only from the config's own organization ([b9cc5cb](https://github.com/future-agi/future-agi/commit/b9cc5cb2534faac06621b58f290a8cccc12dfb12))
* **agentcc:** edit guardrails in place when the org config uses the checks map ([7a7fdd8](https://github.com/future-agi/future-agi/commit/7a7fdd8ebd7ac77ea788eee24bdf1a42c72d02fd))
* **agentcc:** let gateway request contracts accept scalar values inside config dicts ([d900f62](https://github.com/future-agi/future-agi/commit/d900f623e53b1c93092394c369e326cc099cb097))
* **agentcc:** report warn-mode guardrail hits in the guardrail Test tab ([0bb7603](https://github.com/future-agi/future-agi/commit/0bb7603873d2f347ad1a7f98591bf48851f9f9f3))
* **agentcc:** store each gateway request log under its own organization ([3274a45](https://github.com/future-agi/future-agi/commit/3274a45f8cc2cc729284b2a6c9deca641fcf0274))
* **annotations:** align label toolbar filter order [agent] ([a07b523](https://github.com/future-agi/future-agi/commit/a07b523ac2a9a73dcc0272003c7153841a213f36))
* **datasets:** prevent silent blank rows from Falcon and MCP (TH-8841) ([a853c1d](https://github.com/future-agi/future-agi/commit/a853c1dbcb3ba687a66e42eade03240409ca205e))
* **datasets:** prevent silent blank rows from Falcon and MCP (TH-8841) ([df96ffb](https://github.com/future-agi/future-agi/commit/df96ffb671bf6f31191fa63d3d7b8c5bf6ad5253))
* **error-feed:** address review of eval membership retire and eval issue scores ([0bcc4c5](https://github.com/future-agi/future-agi/commit/0bcc4c5adc211d2fcac83200abe70de7fa425a98))
* **error-feed:** retire deleted eval results from issues and fix eval issue scores ([215b195](https://github.com/future-agi/future-agi/commit/215b19543a47de8c7ae7e8dc452dc267440e5c8d))
* **gateway:** fill pricing catalogue gaps from models.dev ([4efb205](https://github.com/future-agi/future-agi/commit/4efb20599f420f06c1b2a323b356245ade0678ea))
* **gateway:** hide global models from keys that cannot call them ([59ce271](https://github.com/future-agi/future-agi/commit/59ce271ebee5bd32fd8f8c64287a163b97928c3f))
* **gateway:** hide global models from keys that cannot call them ([65662da](https://github.com/future-agi/future-agi/commit/65662da7a4a4a97eac76d34b7c34908ae50f8ce1))
* **gateway:** keep every org-config section when saving guardrails or fallbacks ([185abdc](https://github.com/future-agi/future-agi/commit/185abdcbecfac27ccdb7e53bcd51e84c9401b700))
* **gateway:** keep the Future AGI Eval Base URL empty unless the user sets one ([4162b8e](https://github.com/future-agi/future-agi/commit/4162b8e1849ae0f5e02c9995bbd68cb31a529c5a))
* **gateway:** load guardrail logs and budget activity without the undeclared gateway_id ([0a0bb56](https://github.com/future-agi/future-agi/commit/0a0bb56f57114bcd4a740ad3a97ef82fe61f7084))
* **gateway:** price search requests per query and flag unpriced ones ([67c4a26](https://github.com/future-agi/future-agi/commit/67c4a26ab73f152912c87ee1f214ec657e13edf4))
* **gateway:** price search requests per query and flag unpriced ones ([68f20bd](https://github.com/future-agi/future-agi/commit/68f20bd8c8afa0d8d7bd26452519559f6f28496e))
* **gateway:** show the gateway's real status code in the guardrail Test tab ([da74570](https://github.com/future-agi/future-agi/commit/da74570db6268d30eaa714bc6e4fdfaa98adaf92))
* **gateway:** treat a CrowdStrike token reply without access_token as a token failure ([53015b9](https://github.com/future-agi/future-agi/commit/53015b9e04518aae4bd0f45e2d57ae21721a233b))
* **gateway:** warn when an org-config save or rollback did not reach the gateway ([6039909](https://github.com/future-agi/future-agi/commit/60399099511946cc0bf2484875828277984d2297))
* **integrations:** fail SQS exports on unacknowledged entries ([ca932f0](https://github.com/future-agi/future-agi/commit/ca932f0b93f00a79ab56e03a97e646deb452517b))
* **integrations:** preserve SQS checkpoints on partial batch failure [agent] ([c8d4ce5](https://github.com/future-agi/future-agi/commit/c8d4ce5c0f2eae1f1bc5701243cebeb60e302de8))
* **repo:** pin LF for shell scripts so the stack boots on Windows ([d027f00](https://github.com/future-agi/future-agi/commit/d027f001727ffc20489daaabf341b958c13632da))
* **simulate:** read the environment scenario count from the server detail [TH-8912] ([78b085b](https://github.com/future-agi/future-agi/commit/78b085bbe5fc9df3c5e3514397bdbd0bcff19450))
* **simulate:** show the live scenario count in the environment workspace [TH-8912] ([5ee05b4](https://github.com/future-agi/future-agi/commit/5ee05b4a395a6b12a38c4fcec4c096dd5ae9f30a))

## [1.56.1](https://github.com/future-agi/future-agi/compare/v1.56.0...v1.56.1) (2026-10-28)


### Bug Fixes

* **gateway:** retest fixes for streams, cost, request logs, tools, providers, budgets, guardrails and alerts ([45fa428](https://github.com/future-agi/future-agi/commit/45fa4280e82a9742c64e4b0c4c73617f57a1b14b))
* **gateway:** retest fixes for streams, cost, request logs, tools, providers, budgets, guardrails and alerts ([7d7a959](https://github.com/future-agi/future-agi/commit/7d7a95900321794fc4a176974bc0c5db3150ddad))

## [1.56.0](https://github.com/future-agi/future-agi/compare/v1.55.0...v1.56.0) (2026-10-27)


### Features

* **mcp:** add error feed read tools (TH-8798) ([3330cfa](https://github.com/future-agi/future-agi/commit/3330cfa4424e5fd11c5e6dd84422c531b82041eb))


### Bug Fixes

* **observe:** OpenRouter Broadcast list/session fallbacks, users, small costs, pricing, span types [TH-8787] ([8ce2e1c](https://github.com/future-agi/future-agi/commit/8ce2e1c10d3fa4264504c3a340423beb2f09512e))
* **pricing:** refresh the model catalogue without losing entries or capability flags ([783e3d3](https://github.com/future-agi/future-agi/commit/783e3d3173ffef1dc3a4521300a998b2cb4d8f14))

## [1.55.0](https://github.com/future-agi/future-agi/compare/v1.54.0...v1.55.0) (2026-10-27)


### Features

* **error-feed:** export an issue's traces as a dataset-ready CSV ([72b59a8](https://github.com/future-agi/future-agi/commit/72b59a87d5be084a64da48595295d8349becdba2))
* **error-feed:** export an issue's traces as a dataset-ready CSV ([57f68c8](https://github.com/future-agi/future-agi/commit/57f68c89effdcef642516661c7a5dfe0ae112914))
* **error-feed:** open the share dialog from the issue page ([231374b](https://github.com/future-agi/future-agi/commit/231374b761a0731657e7250ef2a050564562081d))
* **error-feed:** share an issue through a shared link ([a6ec656](https://github.com/future-agi/future-agi/commit/a6ec6565c6ae175cee1aab9e98974d88e96a599f))
* **shared:** read one trace inside a shared Error Feed issue ([6e0aad3](https://github.com/future-agi/future-agi/commit/6e0aad3f41120f89118ba065bd35dcb869a962ff))
* **shared:** read-only shared Error Feed issue page ([ef5ccfe](https://github.com/future-agi/future-agi/commit/ef5ccfeb3ec09c33e70dc39f131441fb52c4feb0))


### Bug Fixes

* **contracts:** validate the shared sidebar query and match CI's swagger order ([b7d5db2](https://github.com/future-agi/future-agi/commit/b7d5db2e8373fdec1376290360c99b47a4d7601f))
* **error-feed:** copy the cluster ID from the issue page header ([d0887e7](https://github.com/future-agi/future-agi/commit/d0887e7bf11e546508cbc4d7ea696e2101ffe2cd))
* **error-feed:** share an Error Feed issue, hotfix to main [TH-8796] ([6da856d](https://github.com/future-agi/future-agi/commit/6da856dc5c25030ed677261062540670bae2a7aa))
* **error-feed:** show a check on Copy cluster ID instead of a toast ([3983cef](https://github.com/future-agi/future-agi/commit/3983cef6147587a7ea7a2878ad4cc03f81333b63))
* **shared:** fit the hotfix onto main ([b69f98d](https://github.com/future-agi/future-agi/commit/b69f98dfb0851c47846f16b2fed4aba29da31596))
* **shared:** no generic error toast over the shared page's own error screen ([d138caa](https://github.com/future-agi/future-agi/commit/d138caaa44c907d45a990272fd3a77c75dc36f02))
* **shared:** review fixes for the shared Error Feed issue ([205a8f3](https://github.com/future-agi/future-agi/commit/205a8f3059cf664230e9b4e2512f45f1243ff29e))
* **shared:** review round 1 for the shared Error Feed issue ([f663db7](https://github.com/future-agi/future-agi/commit/f663db7cdd2cb5dd883c408df44ba640cda00e1c))
* **shared:** show the right shared-link error and keep signed-out viewers on the page ([037a337](https://github.com/future-agi/future-agi/commit/037a3376b72fcef2ace982360153169fed3a56ac))
* **shared:** show the saved analysis in the real Fix tab and stop cutting short IDs ([589c1f1](https://github.com/future-agi/future-agi/commit/589c1f195b46a7dbc692ba29f4a8a009d2a2ef73))

## [1.54.0](https://github.com/future-agi/future-agi/compare/v1.53.0...v1.54.0) (2026-10-22)


### Features

* **simulate:** agent layer and voice observability, phase 1 (TH-7957) ([be6f2f3](https://github.com/future-agi/future-agi/commit/be6f2f3329cfef991d6dea4e6b2c877191d63946))
* **simulate:** real data and designer updates on the environment detail page [TH-8684] ([4428549](https://github.com/future-agi/future-agi/commit/44285494beb2797506c7394f52e7383300019ace))

## [1.53.0](https://github.com/future-agi/future-agi/compare/v1.52.0...v1.53.0) (2026-10-21)


### Features

* **simulate:** agent layer and voice observability, phase 1, into main (TH-7957) ([ffa6fd2](https://github.com/future-agi/future-agi/commit/ffa6fd21cd11b98cce7f30610197c02709854940))


### Bug Fixes

* **fi-collector:** give the default project config dev's target_type field (TH-7957) ([528c88b](https://github.com/future-agi/future-agi/commit/528c88b8ae63504bd213aa1aead1044bcff4496a))
* **gateway:** answer 504 on a provider timeout, and keep the error writable ([f904189](https://github.com/future-agi/future-agi/commit/f904189b52d5a51e22c2afb616aa9e3e380174b5))
* **gateway:** enforce the token rate limit instead of only accepting it ([d872f7b](https://github.com/future-agi/future-agi/commit/d872f7bd2d0c2e79c568937a4833262fc8acd04d))
* **gateway:** judge every redirect hop against the configured origin ([06554b1](https://github.com/future-agi/future-agi/commit/06554b1e7e23cbddfdf227c0b51d624ad1ab330f))
* **gateway:** keep the Gemini API key out of URLs and error messages ([635f0ad](https://github.com/future-agi/future-agi/commit/635f0ad51e3c4c6ee69235c286a467017f31f25e))
* **gateway:** send a routing alias's model_override upstream; warn on unread config keys ([e9190c5](https://github.com/future-agi/future-agi/commit/e9190c5b24a446d94a22d2d2d845883f21cf152a))
* **gateway:** stop dropping caller tools and provider response fields ([d727ba0](https://github.com/future-agi/future-agi/commit/d727ba018a865888bd72a6c17ed40df67620d6e9))
* **gateway:** timeout classification, credential handling and token limits ([e9e0d3a](https://github.com/future-agi/future-agi/commit/e9e0d3a137600950c1791edeb3496b67f9cf8e48))
* **simulate:** the observability toggle also updates the version copies the config form reads (TH-8683) ([d0cb2d7](https://github.com/future-agi/future-agi/commit/d0cb2d77224704a7b98a11b18f6a25c3b780fc1d))
* **simulate:** the observability toggle also updates the version copies the config form reads (TH-8683) ([728a068](https://github.com/future-agi/future-agi/commit/728a06878c8ac19b767aabe14ed56fe2359b8929))
* **tests:** bring the branch's tests in line with dev (TH-7957) ([4bf61b5](https://github.com/future-agi/future-agi/commit/4bf61b58329bf5b7ccebfcb8245eda0b3528f15b))
* **tests:** the gateway's fake job carries dev's environment link (TH-7957) ([1560164](https://github.com/future-agi/future-agi/commit/15601644a6347a9d9710f24698b5fa5fdd65589c))
* **tests:** two more gateway fakes return dev's plain simulator config (TH-7957) ([ac97da7](https://github.com/future-agi/future-agi/commit/ac97da7847c7fadf5eba3b48b1a48ab8dc708e11))

## [1.52.0](https://github.com/future-agi/future-agi/compare/v1.51.0...v1.52.0) (2026-10-19)


### Features

* **error-feed:** add Slack issue alert rules ([ba5003c](https://github.com/future-agi/future-agi/commit/ba5003c618384af9ce81c238b9764b30b6a184d8))
* **error-feed:** add Slack issue alert rules ([985f806](https://github.com/future-agi/future-agi/commit/985f806499cbd028d9734c4a67ae0e420178881e))
* **simulate:** add builder-session setting; sync saved scenario count ([18b312b](https://github.com/future-agi/future-agi/commit/18b312b547303e469ecc13d3fbf7f53dcc938b0b))
* **simulate:** environment workspace layout cleanup [TH-8603] ([b82168c](https://github.com/future-agi/future-agi/commit/b82168ca0359c8485522f00a26fded43a06e3d41))
* **simulate:** expose scoring status on the calls API and time out stuck scoring ([90e948a](https://github.com/future-agi/future-agi/commit/90e948a5fa72a61e3e428e965a3d3e31ba765717))
* **simulate:** one builder session per environment ([c354847](https://github.com/future-agi/future-agi/commit/c3548474ae7811a580ffc45e670ac2d23b793561))
* **simulate:** send fresh builds through the builder session behind ALK_HOSTED_BUILDER_SESSION, on by default ([3bcb185](https://github.com/future-agi/future-agi/commit/3bcb18569ed8b7f4348001f00253384d483a3c61))
* **simulate:** show scoring state in run detail cells and drawers ([2e3ea90](https://github.com/future-agi/future-agi/commit/2e3ea908d5db2859695147b467246585293eb51e))


### Bug Fixes

* align generated contracts with CI organization limit ([0defe42](https://github.com/future-agi/future-agi/commit/0defe42f24cae06e0e95833c66e8c256ae30d7ef))
* **e2e:** validate settings module per stack ([9f93367](https://github.com/future-agi/future-agi/commit/9f933673db4b2de503aa82f9b031442783be5c23))
* **error-feed:** address PR review and CI blockers ([25e5f6f](https://github.com/future-agi/future-agi/commit/25e5f6fc2d215f957416b472169c8f7c828e8f53))
* **error-feed:** reconcile dev migrations and contracts ([885043f](https://github.com/future-agi/future-agi/commit/885043f4dcc15cfb12a10ef9485f64abb9be0e02))
* **error-feed:** type alert trigger thresholds in API contract ([3b5177d](https://github.com/future-agi/future-agi/commit/3b5177db2eaef81f59d33a521121c356fc36f4cf))
* **evals:** auto-select newly added evals and restore saved model on edit hydration ([97c479d](https://github.com/future-agi/future-agi/commit/97c479d6a1103b162fe9f75c10fc2594a1100249))
* **experiments:** enforce workspace scope in generated get tool ([3e1bdab](https://github.com/future-agi/future-agi/commit/3e1bdab90d3df1281a1360fb5350bb2819ef296c))
* **experiments:** enforce workspace scope in generated MCP reads ([8356b31](https://github.com/future-agi/future-agi/commit/8356b310ef1f0a8033abbbdecd2dc13977f943ca))
* **gateway:** hash org configs before taking the tenant store's write lock ([bdbe945](https://github.com/future-agi/future-agi/commit/bdbe945b8bad16a29e30cf88bbc694acfe698c53))
* **gateway:** hold every request at one timeout ceiling ([558d677](https://github.com/future-agi/future-agi/commit/558d67724baea66a8cbe78ee1bfbc97fba96f702))
* **gateway:** hold every request at one timeout ceiling (TH-8662) ([142391d](https://github.com/future-agi/future-agi/commit/142391da1ceb251705511e07fc36201cfe699c64))
* **gateway:** keep an org's last good config when the control plane cannot build it (TH-8487) ([6af8261](https://github.com/future-agi/future-agi/commit/6af8261e9a02dbd16fed0d0ab23c9ce3ac777a70))
* **gateway:** keep an org's last good config when the control plane cannot build it (TH-8487) ([f41296c](https://github.com/future-agi/future-agi/commit/f41296cbdc6d7e35b70a409e4b0a2f135eea6819))
* **gateway:** re-admit a provider after its circuit breaker cooldown ([c909938](https://github.com/future-agi/future-agi/commit/c909938af9a67e5dbc04d4110b2bfa5ef3509de7))
* **gateway:** report the successful fallback provider timeout (TH-8662) ([95346d4](https://github.com/future-agi/future-agi/commit/95346d4eaeb8e02b501e0fd98702be243c960649))
* **gateway:** share a failed Vertex token exchange and ignore stale invalidations ([cbab74a](https://github.com/future-agi/future-agi/commit/cbab74a472b32b3081324f4345c5d4bbd31d5f8a))
* **gateway:** share failed Vertex token exchanges, re-admit tripped providers, hash outside the tenant lock ([0de18dd](https://github.com/future-agi/future-agi/commit/0de18ddc9bea922d6df336c4025bd76c73aede09))
* make OAuth invalid-attempt lockout atomic ([e8e0546](https://github.com/future-agi/future-agi/commit/e8e05461c162e585d582cfc0a811762cf6d24476))
* **mcp:** harden OAuth throttle fallbacks ([2ce9437](https://github.com/future-agi/future-agi/commit/2ce943774421412343db23cc5d3a0a09c2371e23))
* **mcp:** keep proxy trust scoped to OAuth throttling ([792a3dd](https://github.com/future-agi/future-agi/commit/792a3dd06596cc089a3ca607d6bdc8885f91c897))
* **mcp:** make OAuth throttle fallbacks deterministic ([6a73d38](https://github.com/future-agi/future-agi/commit/6a73d384235e47505eec22ae0ce0b5f05292d955))
* **mcp:** make OAuth throttles atomic ([42c189a](https://github.com/future-agi/future-agi/commit/42c189ae6d206f836aa7177aba1c742f9da634bf))
* **mcp:** pass request into OAuth invalid paths ([a53f492](https://github.com/future-agi/future-agi/commit/a53f49251a2da68fe3a33b3bb6673264ed6b2a68))
* **mcp:** require distributed rate limiting in production ([2d7f372](https://github.com/future-agi/future-agi/commit/2d7f372d94058e9afecad011b26bb12faa031b36))
* **mcp:** throttle OAuth token endpoint ([48623fe](https://github.com/future-agi/future-agi/commit/48623fe474b0ae39ab25ffec6c2b835ef3700737))
* **observe:** load preset dates fresh in saved views and links [TH-8634] ([30247db](https://github.com/future-agi/future-agi/commit/30247db92764aafbe1e5507e5417de9b915ff221))
* **simulate:** keep a run's scenarios as they ran when its chat saves, and start one run per chat request ([798e849](https://github.com/future-agi/future-agi/commit/798e8495ec8d155f84a4c4978f5b600335ad6c72))
* **simulate:** keep the payload scenario count in step with the column after a chat save ([2a70ec9](https://github.com/future-agi/future-agi/commit/2a70ec9f8846c498d7057b0a4133b7a74084e311))
* **simulate:** run dev's chat, adjust and recovery when the builder session is off ([8224748](https://github.com/future-agi/future-agi/commit/822474806a4672f035bbd9b2dcb9cd1f2783643c))
* **system_evals:** count hits from the alignment in word_info_preserved ([e97ccbf](https://github.com/future-agi/future-agi/commit/e97ccbf8a7c93551a5b9e9e0fdc62ff69cc9bc6d))
* **system_evals:** count hits from the alignment in word_info_preserved ([a370f9a](https://github.com/future-agi/future-agi/commit/a370f9a77edb12c4cb99453c7497b09e34fa1086))
* **system-evals:** align SDK word information metrics ([487ee32](https://github.com/future-agi/future-agi/commit/487ee320f5aa5791e5147914cadb4d8e8ecb881c))
* **system-evals:** handle null transcript inputs ([4e0871f](https://github.com/future-agi/future-agi/commit/4e0871fba97c86c13f6be848590529e7839a75c7))
* **system-evals:** sequence the system eval version ([458f6da](https://github.com/future-agi/future-agi/commit/458f6dadd997bcf5401d7579a1c16cc029aab13a))
* **system-evals:** support long transcript alignment ([7d10426](https://github.com/future-agi/future-agi/commit/7d104262ed663daba7e2f6232c3795b3b1e57310))
* throttle MCP OAuth token endpoint ([20b9dfa](https://github.com/future-agi/future-agi/commit/20b9dfa2a8ff298ebf621807e9726eee4aa4d677))

## [1.51.0](https://github.com/future-agi/future-agi/compare/v1.50.0...v1.51.0) (2026-10-15)


### Features

* **error-feed:** exact grouping retrieval and the unrecovered-finding gate ([#3503](https://github.com/future-agi/future-agi/issues/3503)) ([c4f633d](https://github.com/future-agi/future-agi/commit/c4f633d561dc97086ae6ce4ce04a6e3480df0027))
* **simulate:** reach every hosted model through AgentCC ([c4ff1b6](https://github.com/future-agi/future-agi/commit/c4ff1b686a6bf633dd1f1d572d3c76033405d97e))


### Bug Fixes

* **agentic_eval:** sandbox JsonValidation LLM prompt rendering with SandboxedEnvironment ([#3436](https://github.com/future-agi/future-agi/issues/3436)) ([d5a318c](https://github.com/future-agi/future-agi/commit/d5a318cb3fb71003e24b5f67a8db2081407bd384))
* **feedback:** tie feedback vector lifecycle to Feedback record [agent] ([c0fb3bb](https://github.com/future-agi/future-agi/commit/c0fb3bb1d73fd5400243cdcf3d8c4a3dd57cd324))
* **gateway:** fix the native, audio and translated routes simulation traffic uses ([9066a7c](https://github.com/future-agi/future-agi/commit/9066a7cc437d8d1b072179637ef9593d136d282a))
* **saml:** tenant isolation and session boundary (TH-8356) ([ecdbe24](https://github.com/future-agi/future-agi/commit/ecdbe2442ab91ad90c20492f7a3c4c5792f49300))
* **tests:** point feedback vector lifecycle tests at the CH sidecar ([c9e8f75](https://github.com/future-agi/future-agi/commit/c9e8f75d95684da3f510a8d8ed4cfc17201521c6))
* **tests:** point feedback vector lifecycle tests at the CH sidecar ([c2a9220](https://github.com/future-agi/future-agi/commit/c2a92208331654b10eda670fc530cd7452a0bfa2))


### Performance Improvements

* **simulate:** speed up uncached run calls v3 listing ([e1fc145](https://github.com/future-agi/future-agi/commit/e1fc1452b7907f72631fc7ad78871bd4034a9eb4))

## [1.50.0](https://github.com/future-agi/future-agi/compare/v1.49.0...v1.50.0) (2026-10-14)


### Features

* **falcon:** cut over in-app tools to the generated MCP catalog (TH-7893) ([53f6f14](https://github.com/future-agi/future-agi/commit/53f6f1482ae99f415815a146ba7bb0f50246b7be))
* **gateway:** add Request Logs columns for declared custom properties [agent] ([362ba31](https://github.com/future-agi/future-agi/commit/362ba310a88269a3b85691d1f8041abd0bfd70d0))
* **observe:** exact eval count tiles and per-span rollups ([28b805b](https://github.com/future-agi/future-agi/commit/28b805bc85842c38a7e5a02aa8b1d952f8c711a2))
* **simulate:** edit an eval on environment runs and the Evaluations tab [TH-8340] ([4ea4e17](https://github.com/future-agi/future-agi/commit/4ea4e17ccecd32a1ca47627d69ab4e19b28a7122))
* **telemetry:** add OSS customer journey analytics MVP ([ea35594](https://github.com/future-agi/future-agi/commit/ea35594eb0e0dcbc04b44ab5c8b88cfaa528c6e0))


### Bug Fixes

* **deps:** redo the dev merge's lockfile resolve incrementally, not from scratch ([5893418](https://github.com/future-agi/future-agi/commit/58934181dd5d3902e18b7b497da084e4493c7067))
* **deps:** upgrade backend image dependencies to clear critical and high CVEs ([07e68e8](https://github.com/future-agi/future-agi/commit/07e68e86ff573637cbc91e42e39da45207ea2856))
* **gateway:** bound metadata and header accessibility ([6c9e6ce](https://github.com/future-agi/future-agi/commit/6c9e6ce01a367c980dab812f01a8cf7f15bab74b))
* **gateway:** retain request columns after refetch failures ([a6ecd1d](https://github.com/future-agi/future-agi/commit/a6ecd1dc9c3d0aca5f8c64296e646a42a506f2d1))
* **observe:** align eval filters and rollups ([d820239](https://github.com/future-agi/future-agi/commit/d820239aa24f551103b646a0fcac39b4668ea882))
* **observe:** name cut-off filter fields and chosen values in full on hover ([b76c610](https://github.com/future-agi/future-agi/commit/b76c610d410e1b2188344d1abbb90f2afce6970a))
* **observe:** one filter-name tooltip, only when the name is cut off ([7e7bbb3](https://github.com/future-agi/future-agi/commit/7e7bbb381d2782ad239dda22cab49a83cde2325d))
* **observe:** resolve eval tile review regressions ([aa4bdd6](https://github.com/future-agi/future-agi/commit/aa4bdd6dc2ffb68af7db84ad5beeb0eb6d0a39dc))
* **observe:** reveal Save view for custom date bounds and compare-only edits (TH-4883) ([0d31dce](https://github.com/future-agi/future-agi/commit/0d31dce80128da47fa6442f1255e7987760ac946))
* **observe:** show a cut-off filter value's full name on hover ([10f001c](https://github.com/future-agi/future-agi/commit/10f001caf1ead57c8937bfbfc8106ce219cc5975))
* **observe:** show full filter names on hover (TH-8543) ([53147d9](https://github.com/future-agi/future-agi/commit/53147d97cdf37860409e2e3f6a3834f7a1ab1a01))
* **telemetry:** isolate shared outboxes across instances ([ed5f1fb](https://github.com/future-agi/future-agi/commit/ed5f1fbecc6a741f6cfff022e8e8ddfe867b0f60))
* **tests:** stop NLTK corpus test depending on preinstalled data, shrink body-limit test payload ([315c47b](https://github.com/future-agi/future-agi/commit/315c47b197b5434282faa7d438252cf293fd7986))

## [1.49.0](https://github.com/future-agi/future-agi/compare/v1.48.0...v1.49.0) (2026-10-12)


### Features

* **simulate:** connect hosted LiveKit agents to RL environments ([b38288c](https://github.com/future-agi/future-agi/commit/b38288ce87c3a6b677d58f1375879e6bfafad6a9))
* **simulate:** re-run selected scenarios as a new simulation [TH-8196] ([7275e8c](https://github.com/future-agi/future-agi/commit/7275e8cef0b5da28a078191bd078c41819e3a603))
* **simulate:** tick a whole group of calls from its row ([04677be](https://github.com/future-agi/future-agi/commit/04677bec919edfd81ff06d11117c19410b51d502))


### Bug Fixes

* **gateway:** reject org configs the gateway cannot accept ([ea12cc3](https://github.com/future-agi/future-agi/commit/ea12cc3f4456fc568d9694a215c661b15be1cea2))
* **prompt-editor:** atomic media selection, text-only clipboard and restorable undo (TH-150) ([8b0e046](https://github.com/future-agi/future-agi/commit/8b0e0460810dd7429dd56880cd3636b74bf4e487))
* **simulate:** keep Run again for runs with no call to tick ([882b4ce](https://github.com/future-agi/future-agi/commit/882b4ce7fd378608c5b0e08eef4bab569dd985e1))

## [1.48.0](https://github.com/future-agi/future-agi/compare/v1.47.1...v1.48.0) (2026-10-09)


### Features

* **error-feed:** give the investigator the provider log's warnings and errors ([0d288af](https://github.com/future-agi/future-agi/commit/0d288af006b5001cec7318f8e13219f08fa24d60))
* **error-feed:** let an unrecovered finding reach the Feed without a failed requirement ([cc3a693](https://github.com/future-agi/future-agi/commit/cc3a69364339d6d9f078b39eb676cffdf59878a3))
* **error-feed:** let an unrecovered finding reach the Feed without a failed requirement (TH-8420) ([c0c7a3c](https://github.com/future-agi/future-agi/commit/c0c7a3c50b5a13221dc32eb7cb10ed221e34e575))
* **error-feed:** serve compact conversation evidence to the investigator ([7ec0b20](https://github.com/future-agi/future-agi/commit/7ec0b202e5f14769e94d632c029fe6a430753c9b))
* **error-feed:** serve compact conversation evidence to the investigator ([3d2150b](https://github.com/future-agi/future-agi/commit/3d2150b0136ba209a68b865cc81b821c4692c018))
* **gateway:** tag provider models not served on chat completions ([9ec4535](https://github.com/future-agi/future-agi/commit/9ec45353600b01329493cd4d42f1112449726d9e))
* **gateway:** tag the provider models served on /v1/responses, not chat completions ([06c1e8e](https://github.com/future-agi/future-agi/commit/06c1e8ec066456d89db80738f234c50cde77156f))
* **simulate:** environment API to re-grade evals on a finished run and edit one eval ([0b400b0](https://github.com/future-agi/future-agi/commit/0b400b0c36dbd2d2a284cd8ee4ed72b2ba4f349b))
* **simulate:** environment API to re-grade evals on a finished run and edit one eval [TH-8352] ([495e393](https://github.com/future-agi/future-agi/commit/495e393d35ee6f6cf2ff860302c0c2b7d7ae78b5))
* **simulate:** show added eval columns and re-grade evals on a finished run [TH-8121] ([c501f49](https://github.com/future-agi/future-agi/commit/c501f49341c5a6b414da97c322970d7d839a1c78))


### Bug Fixes

* **agent-playground:** keep Agent node discoverable in orgs with no published agent (TH-4549) ([3189122](https://github.com/future-agi/future-agi/commit/3189122c3b51ea396dc7b135d87045270cc41c51))
* **agentcc:** filter gateway analytics by gateway key id, not a UUID ([75b44dc](https://github.com/future-agi/future-agi/commit/75b44dc834db50406a1426e369d20cee1578edb2))
* **agentcc:** filter gateway analytics by gateway key id, not a UUID ([9915911](https://github.com/future-agi/future-agi/commit/9915911986e91da12e6b3ed06a140fbcd8fb295c))
* **agentcc:** stop doubling /v1 in the Go gateway's Anthropic inference paths too ([4b52c66](https://github.com/future-agi/future-agi/commit/4b52c6609f35ded7eda5885ff1779572bd36fefd))
* **agentcc:** stop doubling /v1 when the base URL already has it ([e391443](https://github.com/future-agi/future-agi/commit/e39144366e6b3cc434ed7d71d6a190409441ac25))
* **agentcc:** stop model discovery doubling a /v1 the base URL already has ([b28d2bb](https://github.com/future-agi/future-agi/commit/b28d2bbfe3e2c650e9daa7aa25552f1bc409b128))
* **alerts:** drop a scoring alert's stored choice on update instead of rejecting it ([be2d37a](https://github.com/future-agi/future-agi/commit/be2d37a949340ff31cac610ebefd03447978a252))
* **alerts:** handle an unresolved eval list and a label-less preview ([6824914](https://github.com/future-agi/future-agi/commit/6824914ca7b17eb303118bfef4676fbe4e3f7dfb))
* **alerts:** preview only the eval the picker has settled on ([9411679](https://github.com/future-agi/future-agi/commit/94116799bc51773f0c84d2acbc95933fc0e4316b))
* **alerts:** scoring-eval alerts measure the score, not a label ([51c5738](https://github.com/future-agi/future-agi/commit/51c57380f48012a7ce51383a92b011afd2be58b3))
* **ci:** stop CI installs and tests from registering fake signups ([9077af0](https://github.com/future-agi/future-agi/commit/9077af01599e8e60fd757c43e836a8d779f69031))
* **ci:** stop CI installs and tests from registering fake signups ([a38a574](https://github.com/future-agi/future-agi/commit/a38a574ce0e2da2284a4daa05e976ab5615170de))
* **contracts:** refresh MCP manifest after grouping recovery merge ([0292f18](https://github.com/future-agi/future-agi/commit/0292f18c20b9694d75d7c2ac52031d021554dbfd))
* **contracts:** regenerate grouping failure API contracts ([0310aa2](https://github.com/future-agi/future-agi/commit/0310aa29bafa45d35d1eba13aa26a86ad32e20c9))
* **contracts:** regenerate grouping failure API contracts ([669791a](https://github.com/future-agi/future-agi/commit/669791a08fb9a1700ecc685587c1528c2dbc5b9d))
* **dashboards:** anchor stacked line charts at zero ([36a211f](https://github.com/future-agi/future-agi/commit/36a211ff051ff976b8592afa363df46f70802a76))
* **dashboards:** auto-scale the widget y-axis and give each side one scale [TH-7680] ([0a56d8f](https://github.com/future-agi/future-agi/commit/0a56d8f03d2214487332b11cb5329ac9e27c46bb))
* **dashboards:** drop dense-series markers and stop stacked tooltips reading 0 ([cc8f26c](https://github.com/future-agi/future-agi/commit/cc8f26c68e684719d58778f9a619cc3d8d4c206a))
* **dashboards:** keep explicit bounds for negative bars and a round step for one typed bound ([4d2aacf](https://github.com/future-agi/future-agi/commit/4d2aacffc97e128865b71059bfe200a7f23d85d8))
* **dashboards:** measure the series extent in one pass ([ffd3800](https://github.com/future-agi/future-agi/commit/ffd380037cbd8838278ef39b92f6f9c17c24e531))
* **dashboards:** stop minute-granularity widgets freezing the browser [TH-7757] ([c47cab9](https://github.com/future-agi/future-agi/commit/c47cab9f02f955a66074f57cf12cdf7550a056a9))
* **e2e:** match trace pagination parameters in POST bodies ([caa64e5](https://github.com/future-agi/future-agi/commit/caa64e5616e1671a45a1d2a18f91a0486ca04f6e))
* **e2e:** match trace pagination parameters in POST bodies ([27ed557](https://github.com/future-agi/future-agi/commit/27ed5576accbf9424e789d486d9be7fbac728da6))
* **error-feed:** accept harmless protected example refreshes ([ee96692](https://github.com/future-agi/future-agi/commit/ee96692d6dad3005562f0c552bb264985c5f407f))
* **error-feed:** accept harmless protected example refreshes ([b5aff94](https://github.com/future-agi/future-agi/commit/b5aff94aa37f272d187b98ea8310bf230812c674))
* **error-feed:** accept harmless protected example refreshes ([79da083](https://github.com/future-agi/future-agi/commit/79da0833c9bc322f36d636a039c940b5b9313b41))
* **error-feed:** accept harmless protected refreshes (TH-8367) ([7eb7db6](https://github.com/future-agi/future-agi/commit/7eb7db68fdcea19d3b2a4fc0ab215a4f14c561bd))
* **error-feed:** accept legacy merges and cover redirects ([7a33d17](https://github.com/future-agi/future-agi/commit/7a33d17a040eb9cbfc0207df57c17787e207cd8a))
* **error-feed:** declare the real shape of the conversation evidence response ([c43c463](https://github.com/future-agi/future-agi/commit/c43c4636243ab9a0d8daa14b75eb9b14f26e2222))
* **error-feed:** keep a completed report when a later attempt fails ([31c41df](https://github.com/future-agi/future-agi/commit/31c41df78f64e204a808f4fd478c655e8dbcd776))
* **error-feed:** leave a job that gets its report while the requeue command runs ([725834b](https://github.com/future-agi/future-agi/commit/725834b988a0280cb456c003eed1d3bfffc49d9c))
* **error-feed:** mask the call participants' own numbers in the conversation record ([8f570c2](https://github.com/future-agi/future-agi/commit/8f570c257e8d2e54357983194cbcc42a1d7bd0ee))
* **error-feed:** preserve group IDs and redirect retired issues (TH-8431) ([a6c5e41](https://github.com/future-agi/future-agi/commit/a6c5e419c1a77e1ca96250967558805dae26f973))
* **error-feed:** preserve merge identity and redirect retired groups ([8a24124](https://github.com/future-agi/future-agi/commit/8a24124d5a85b065e460455781fad00cee9baec6))
* **error-feed:** publish sampled merges with complete membership (TH-8368) ([2726c81](https://github.com/future-agi/future-agi/commit/2726c8195a1c71de5553b806fa715f4165a22003))
* **error-feed:** publish sampled merges with complete membership (TH-8368) ([44688e2](https://github.com/future-agi/future-agi/commit/44688e25084b5c5beef3d36307993f1e5e8336db))
* **error-feed:** read compact evidence at the attempt's cutoff and keep every transcript event ([85e6309](https://github.com/future-agi/future-agi/commit/85e63091c3193baa95c12784daeb31435ae6ba55))
* **error-feed:** recover budget-paused grouping and reopen recurring issues ([0c74f7b](https://github.com/future-agi/future-agi/commit/0c74f7bbf2ce5ef60da7e8d6d1edaf01e2aa97d0))
* **error-feed:** recover failed grouping work and reconcile dead leases ([654bec3](https://github.com/future-agi/future-agi/commit/654bec33ad96a77e76cca06d13688542b81a7b02))
* **error-feed:** recover failed grouping work and reconcile dead leases ([6119101](https://github.com/future-agi/future-agi/commit/611910182e620c77452bcfdbfc97e164e1952ca3))
* **error-feed:** recover failed grouping work and reconcile dead leases (TH-8428) ([75c2f79](https://github.com/future-agi/future-agi/commit/75c2f79a9260d4ca6c51b8c94d3613637917adb9))
* **error-feed:** retry failed trace investigations and bound the evidence read ([c249afe](https://github.com/future-agi/future-agi/commit/c249afe12cbf1efa4e68647e5aaead2790109925))
* **error-feed:** retry failed trace investigations and bound the evidence read ([9ed9dd5](https://github.com/future-agi/future-agi/commit/9ed9dd5dce8d4773c0f57aa61d88284bffa64315))
* **error-feed:** use a completed report that lands late and keep jobs that hold one ([a2a5236](https://github.com/future-agi/future-agi/commit/a2a5236166ca0092b6409c9a284818291f89ae95))
* **gateway:** stop tagging hand-typed models as Responses-API-only ([3e51273](https://github.com/future-agi/future-agi/commit/3e51273c17c908803f4e00a0f179df1faa835af6))
* **mcp:** refresh manifest hash after rebasing grouping contracts ([6783a6a](https://github.com/future-agi/future-agi/commit/6783a6ad0261b42cf0de6fd109002dee40997850))
* **mcp:** refresh manifest hash after rebasing grouping contracts ([42c8280](https://github.com/future-agi/future-agi/commit/42c82800016d93d0b5da3fdc2f106b6f89074db0))
* **observe:** keep same-level agent graph nodes on one level (TH-4321) ([9e44fc3](https://github.com/future-agi/future-agi/commit/9e44fc3ce895df46e145f47583e5a04a1f00ba00))
* **observe:** label each Users row with its project (TH-5037) ([a3e7dd1](https://github.com/future-agi/future-agi/commit/a3e7dd16b36242eb25278d70a76c588075499d65))
* **observe:** report a failed stereo split instead of an endless loader ([f3b12cb](https://github.com/future-agi/future-agi/commit/f3b12cb5994364d516d258a1662b476cdff0781e))
* **observe:** reset the play button when a recording finishes ([c3266e0](https://github.com/future-agi/future-agi/commit/c3266e0588d273e90731ae27e198ff208109715d))
* **observe:** span-list-only readable neutral status text (TH-4088) ([1d78900](https://github.com/future-agi/future-agi/commit/1d789002657cfa1fc60701668e67e9ab0fc2300f))
* **observe:** stop the pager inventing a page count that keeps growing ([848a3f3](https://github.com/future-agi/future-agi/commit/848a3f311c6149c1a4dfd9d620ea1aa96581a8e3))
* **observe:** tell the user when a voice recording cannot be played [TH-7758] ([df4cdb9](https://github.com/future-agi/future-agi/commit/df4cdb981a7294022e32a4607e47ef4e53e52feb))
* **prompt-workbench:** keep image/audio metadata on save (TH-7926) ([c173698](https://github.com/future-agi/future-agi/commit/c173698788dff5a9a3ebb20c752f621afbdedd1d))
* restore hosted simulation provider configuration ([797573a](https://github.com/future-agi/future-agi/commit/797573a43bf9e3c819d721d6561b9990887b7b50))
* restore hosted simulation provider configuration ([e86d717](https://github.com/future-agi/future-agi/commit/e86d717dd51df17635d60b40aa5da71aabe3b046))
* **settings:** keep the date disclosure open after a tap or a click ([40b54ab](https://github.com/future-agi/future-agi/commit/40b54ab3a313ea81b125f1d56b76a11b791182ac))
* **settings:** render dates as neutral month-name in the browser timezone ([777221f](https://github.com/future-agi/future-agi/commit/777221fc2a52b2b4f31cb7c6e1e0911b0e2d297a))
* **settings:** use the local month-name date on Workspaces and API keys ([00dc142](https://github.com/future-agi/future-agi/commit/00dc142f4fb956b8eabb1dbdd46bc6e1fb3afe1e))
* **share:** only offer share links and access states the server confirmed (TH-4565) [agent] ([ed9314a](https://github.com/future-agi/future-agi/commit/ed9314a1fc5a7ab41c4b306e5e166aaddbaf4c6a))
* **share:** report share-link failures once, in the dialog ([36ae317](https://github.com/future-agi/future-agi/commit/36ae317b01bc273268ccb79d74f696c9221b643c))
* **share:** split the share dialog and never offer an unconfirmed state ([1ff03b8](https://github.com/future-agi/future-agi/commit/1ff03b89d57bce4bad217c0f1b24085e928cce38))
* **simulate:** cap the Columns menu height so a long eval list scrolls ([427d18b](https://github.com/future-agi/future-agi/commit/427d18b9fad49aa42153d1726d0bfe7333adda76))
* **simulate:** cap the Columns menu width and cut long eval names with an ellipsis ([c5826aa](https://github.com/future-agi/future-agi/commit/c5826aae9bbfe17f0a09fb1499effa66d27a90e1))
* **simulate:** honour page_size on the agent-version call executions ([3becabc](https://github.com/future-agi/future-agi/commit/3becabc353ef6ec7837daa38b80c826bf1a31c9a))
* **simulate:** keep the evals in the Columns menu while calls load ([ec1ffa3](https://github.com/future-agi/future-agi/commit/ec1ffa33f0ce4b43403e55adff654e4f7b3fc95b))
* **simulate:** keep the user's own Expand all when the affected-calls chip is dismissed ([1adf147](https://github.com/future-agi/future-agi/commit/1adf147f3fb99121f7460d75a6408cf871b7cdc0))
* **simulate:** leave soft-deleted calls out of the runs list counts ([0f23dd9](https://github.com/future-agi/future-agi/commit/0f23dd9854c5ef05bc3ba7d5374d5552e52fdf89))
* **simulate:** leave soft-deleted calls out of the runs list counts [TH-8392] ([de6940d](https://github.com/future-agi/future-agi/commit/de6940d6fab731a1665288f171b816c4c5e5a608))
* **simulate:** list each evaluation in the run table's Columns menu ([0b69fe4](https://github.com/future-agi/future-agi/commit/0b69fe4c4fb8160386d51fe8c6d2656507dfb47e))
* **simulate:** offer each evaluation in the run table's Columns menu ([7e9005c](https://github.com/future-agi/future-agi/commit/7e9005c273e320dc5c36d141ecad5681e0e52f0b))
* **simulate:** prefetch the next call-log page from the current page's read ([947b8bb](https://github.com/future-agi/future-agi/commit/947b8bbff7a184aed7f48f3effb61d42c9c785d1))
* **simulate:** refresh call details when an eval is removed from a run ([722110e](https://github.com/future-agi/future-agi/commit/722110e8c515393918c12ee4671d4445c7017b9d))
* **simulate:** report the visible call total in the runs list calls field [TH-8392] ([b4f229b](https://github.com/future-agi/future-agi/commit/b4f229b387793eda7ccac0e7e5f466f7c409a222))
* **simulate:** seal hosted harness usage on the backend, not the runner ([7dceb02](https://github.com/future-agi/future-agi/commit/7dceb0241af97c40386ce97923df9c691698c069))
* **simulate:** send the clicked status chip as the run calls filter ([3e5a0cf](https://github.com/future-agi/future-agi/commit/3e5a0cff9f4f1be79ef74226ec9d23e7f3895a9d))
* **simulate:** show the affected calls when Debug failures hands them to the table ([0ff0724](https://github.com/future-agi/future-agi/commit/0ff072400889f521aca6c37bb244cb4c6135398d))
* **simulate:** tighten the gap between a Columns menu checkbox and its label ([aace95c](https://github.com/future-agi/future-agi/commit/aace95c06a4c7ce09a0f847481aadac43e2145c1))
* **simulate:** use the common error envelope for the new re-grade and eval-edit errors ([db98f36](https://github.com/future-agi/future-agi/commit/db98f360ade84218f1c80ec41827451e189cc67f))
* **simulate:** use the common error envelope for the new re-grade and eval-edit errors ([136da2f](https://github.com/future-agi/future-agi/commit/136da2fdebc2dbe8add83a13a182978660a78919))


### Reverts

* **error-feed:** take the wider grouping gate out of this PR ([5b52b24](https://github.com/future-agi/future-agi/commit/5b52b248a214d11a1c5b29d92f1982a2dd2cea04))

## [1.47.1](https://github.com/future-agi/future-agi/compare/v1.47.0...v1.47.1) (2026-10-05)


### Bug Fixes

* **simulate:** hide Add Label in the environment voice call drawer ([c66a3b7](https://github.com/future-agi/future-agi/commit/c66a3b707f7cd57dff868bd9c7707051ea37b60f))
* **simulate:** hide the Annotations tab in the environment voice call drawer ([fe1d1ab](https://github.com/future-agi/future-agi/commit/fe1d1ab1bf9dc97b03f63db224e81e645c42d5d8))
* **simulate:** refresh the cached calls page on a deleted call and pin its remaining cases ([7734e73](https://github.com/future-agi/future-agi/commit/7734e73700a14622501febf746924e192fed0e64))


### Performance Improvements

* **simulate:** serve the v3 calls page from one cached pass ([b80cda8](https://github.com/future-agi/future-agi/commit/b80cda878be59167e37da4c667cf24cb6829d9f3))

## [1.47.0](https://github.com/future-agi/future-agi/compare/v1.46.0...v1.47.0) (2026-10-05)


### Features

* add call and voice metric tiles to run analytics ([ee4cc51](https://github.com/future-agi/future-agi/commit/ee4cc51e64af98cba6115dd4e92d91fb21cf0129))
* **simulate:** collapsible, resizable builder chat on the environment page ([0605508](https://github.com/future-agi/future-agi/commit/06055088cd987a33a6e357ba8a5f1f7df98e61ad))
* **simulate:** collapsible, resizable builder chat on the environment page ([#3260](https://github.com/future-agi/future-agi/issues/3260)) ([7e29023](https://github.com/future-agi/future-agi/commit/7e2902397486614ac7a3c3f16c06438e01f1350a))


### Bug Fixes

* align simulation call outcomes and run details ([4e178c3](https://github.com/future-agi/future-agi/commit/4e178c311c7ee73173934dc3ce27daa73f748cbc))
* **evals:** count wrong-language, wrong-product and unanswered replies as unhandled queries ([2507764](https://github.com/future-agi/future-agi/commit/2507764c6a5afc9162fa8628167ae10d9426cae6))
* **evals:** generalise customer-agent criteria and give harness evals the full prompt and correct speaker labels ([8edb063](https://github.com/future-agi/future-agi/commit/8edb063a356991e5c8696e9ea1164b863801040b))
* **evals:** generalize and shorten conversation criteria ([e113b27](https://github.com/future-agi/future-agi/commit/e113b27daedcdeb39ad87ca7e9bc91d57901e16d))
* **evals:** keep the added-eval action button still while it loads ([ffb29d4](https://github.com/future-agi/future-agi/commit/ffb29d430eddd24906a01e2279fb2b9902a51002))
* **evals:** keep the added-eval action button still while it loads ([524472b](https://github.com/future-agi/future-agi/commit/524472bc3f974e5ce357e01f594d22065fa83281))
* **evals:** tighten conversation criteria from voice-call audit ([8aa8bd3](https://github.com/future-agi/future-agi/commit/8aa8bd3df990f2d924332e4e496246206d99e957))
* **evals:** tighten generic conversation criteria ([1a641c8](https://github.com/future-agi/future-agi/commit/1a641c8115eefd8f1ce513b00967083d9a551e07))
* **simulate:** builder chat collapse/resize and run calls toolbar wrap ([#3260](https://github.com/future-agi/future-agi/issues/3260), [#3299](https://github.com/future-agi/future-agi/issues/3299)) to main ([0f59200](https://github.com/future-agi/future-agi/commit/0f59200a9c317c9c42492c0bc2f5f4d20cf46127))
* **simulate:** drop the collapsed chat's dot once the chat can't take an answer ([dbedcd6](https://github.com/future-agi/future-agi/commit/dbedcd6fe667fdb95117a6b60aa2a8507342dab2))
* **simulate:** hide only reliability behind the detailed analytics toggle ([aab6ba4](https://github.com/future-agi/future-agi/commit/aab6ba49eb5e1e20bf8e6ed42ee99cbb2f5a30e4))
* **simulate:** hide only the reliability section behind the detailed analytics toggle ([d39d4ae](https://github.com/future-agi/future-agi/commit/d39d4aee21e64fb4b8e0fcd899741d98699eee5c))
* **simulate:** keep run analytics up when the response has no reliability block ([116bef8](https://github.com/future-agi/future-agi/commit/116bef846e526c8a37029643c3f26fcd48a980e8))
* **simulate:** keep the chosen chat width through window resizes and announce the real maximum ([aa6ff43](https://github.com/future-agi/future-agi/commit/aa6ff43b750c17f752b90540d8fcf3a58aff9812))
* **simulate:** keep the chosen chat width when the divider is used in a narrow window; count the divider in the max ([6bae721](https://github.com/future-agi/future-agi/commit/6bae7211af13f0d6e3457c968afdf1406e6cbec0))
* **simulate:** keep the collapsed chat's dot on while the builder waits for an answer ([8e2f8d3](https://github.com/future-agi/future-agi/commit/8e2f8d304a303064f280dbfa4b6753e31540981e))
* **simulate:** keep the run calls toolbar tidy at narrow widths ([24fc3bd](https://github.com/future-agi/future-agi/commit/24fc3bddffc2e92024ecde8dc365eafac8bd8b7f))
* **simulate:** keep the run calls toolbar tidy at narrow widths ([62d8d42](https://github.com/future-agi/future-agi/commit/62d8d4254a48c8ab498ff8e12f568a222726ca57))
* **simulate:** keep the run calls toolbar tidy at narrow widths ([#3299](https://github.com/future-agi/future-agi/issues/3299)) ([7e30a4d](https://github.com/future-agi/future-agi/commit/7e30a4d112ac3298c5e94bc38bf5c7740fc42f89))
* **simulate:** leave the run calls group header's partial counts empty ([a555999](https://github.com/future-agi/future-agi/commit/a55599975bf7e867173274688c233931a63e8f65))
* **simulate:** leave the run calls group header's partial counts empty ([aebd97c](https://github.com/future-agi/future-agi/commit/aebd97c9d91e2d4016135d013a3a1bb433ce0c52))
* **simulate:** lock and re-read each call before the backfill rewrites its metadata ([8557cb0](https://github.com/future-agi/future-agi/commit/8557cb0f1b32b8c4bbc4c8ea89885ebd1dcb9cbf))
* **simulate:** preserve full Others agent prompt ([71f2c07](https://github.com/future-agi/future-agi/commit/71f2c07d4ef4f29a17796e3868b572af29308e5a))
* **simulate:** restore the persona count and partial status dash in the group header ([a24c0e0](https://github.com/future-agi/future-agi/commit/a24c0e0f4e6573bf44d09892f7ab7fdfdffa7d0d))
* **simulate:** restore the persona count in the run calls group header ([1366080](https://github.com/future-agi/future-agi/commit/1366080c6a05062e6444af2c08157497595f65e4))
* **temporal:** leave register_temporal_schedules without interpreter teardown ([6e2fdd4](https://github.com/future-agi/future-agi/commit/6e2fdd4e0acb3ca447b93105b1b74ab2b19b5779))
* **temporal:** leave register_temporal_schedules without interpreter teardown ([066d8b3](https://github.com/future-agi/future-agi/commit/066d8b388961461bb0597beac8d58cf5a1b8cfc6))
* **tracer:** log grouping control conflict reasons ([0f77b87](https://github.com/future-agi/future-agi/commit/0f77b87daa6628f5f9387bbc80e54899b56fee55))
* **tracer:** log grouping control conflict reasons ([4c2914c](https://github.com/future-agi/future-agi/commit/4c2914c043bd11c250b568e25f5e1324c64817ab))
* **tracer:** stop the PeerDB Temporal setup job crashing as it exits ([01d0829](https://github.com/future-agi/future-agi/commit/01d08291edbfd4a645eea2e55dad5d87e07f6fd8))
* **tracer:** stop the PeerDB Temporal setup job crashing as it exits ([05e2707](https://github.com/future-agi/future-agi/commit/05e27073bf88e06a1c8759ea36c1e9c2974b1dde))


### Performance Improvements

* **simulate:** format a tool row's output once per result, not on every render ([e0749dd](https://github.com/future-agi/future-agi/commit/e0749dd2354ab3533fc09c8fc9135954ec4bed4f))


### Reverts

* **evals:** keep the termination handling criteria as on dev ([a1dda02](https://github.com/future-agi/future-agi/commit/a1dda02a62e4288b2771f10c059b7d1a65971223))

## [1.46.0](https://github.com/future-agi/future-agi/compare/v1.45.0...v1.46.0) (2026-10-04)


### Features

* **simulate:** prioritize run analytics decisions ([7f3631d](https://github.com/future-agi/future-agi/commit/7f3631d4917fb86367c076eeab9a899ffcc2f07a))


### Bug Fixes

* **simulate:** badge the Runs tab from the environment's full run count ([ce6af27](https://github.com/future-agi/future-agi/commit/ce6af27fa72afa793e1e89cfd7a7fea0d753cca0))


### Performance Improvements

* **simulate:** aggregate the run summary over a nested subquery ([bde6a26](https://github.com/future-agi/future-agi/commit/bde6a26bb9342b993f7ec6e389dbe80b5bf5e918))
* **simulate:** resolve run jobs once for the v3 calls scenario lookup ([b810cbb](https://github.com/future-agi/future-agi/commit/b810cbbfbfbe1bc80cc56caa4b814d46362c95c2))
* **simulate:** resolve run jobs once for the v3 calls scenario lookup ([3a4aebd](https://github.com/future-agi/future-agi/commit/3a4aebdab1021374f2332cb28f7964b7e54edd24))

## [1.45.0](https://github.com/future-agi/future-agi/compare/v1.44.0...v1.45.0) (2026-10-01)


### Features

* add interruption metrics to simulation call lists ([6d0bd85](https://github.com/future-agi/future-agi/commit/6d0bd85dc8c7ad2021228bbd6b6c16ae32be3c00))
* **simulate:** show stop latency in the call's analytics card ([11bef4b](https://github.com/future-agi/future-agi/commit/11bef4b4548e4d35d4d512bcbf70dffe3d8c21cf))
* **simulate:** split sub-goal checks from evaluations in the run table ([e01fed8](https://github.com/future-agi/future-agi/commit/e01fed8d5875003f10a7a1e43fc0f2255b2e9aa0))


### Bug Fixes

* **simulate:** address review on sub-goal filters, group counts and formatting ([1fb5c4d](https://github.com/future-agi/future-agi/commit/1fb5c4dda0e89b7b4437c028da89a66a4750af80))
* **simulate:** adopt [#3163](https://github.com/future-agi/future-agi/issues/3163)'s group model and cover paging and sub-goals ([8058d3f](https://github.com/future-agi/future-agi/commit/8058d3f87d94769eddbda121dfac4a9111502c3b))
* **simulate:** badge the Runs tab with the run total, not the page ([2d57047](https://github.com/future-agi/future-agi/commit/2d5704775baacebd5fba0a0e1a5d10791cf06ed5))
* **simulate:** count runs and covered scenarios over every execution ([33e567e](https://github.com/future-agi/future-agi/commit/33e567e4a6581a9ff685c7916644f7daa9f7aa18))
* **simulate:** default the runs lists to empty where they are read ([da22f99](https://github.com/future-agi/future-agi/commit/da22f9982081e5626c96ac8c800d3f0840d7cced))
* **simulate:** draw the waveform rows from the backend's stereo channel layout ([d12cddc](https://github.com/future-agi/future-agi/commit/d12cddc4b7982a7fde75312d9c18aa4cfc62a2fb))
* **simulate:** finish the waveform split when the call's direction changes mid-download ([e41f749](https://github.com/future-agi/future-agi/commit/e41f7497268f9b558d1da924ce34b46ca5c5be6c))
* **simulate:** hide interruption metrics on chat runs ([074f9ec](https://github.com/future-agi/future-agi/commit/074f9ec333a6eabf96d95d68b9368c3164019f51))
* **simulate:** hide sub-goal checks from the call drawers' eval lists ([f7c18d9](https://github.com/future-agi/future-agi/commit/f7c18d931d6dc2516df97fc17e719d280b62922c))
* **simulate:** keep each group-by's opened groups separately and cover the review cases ([c56558c](https://github.com/future-agi/future-agi/commit/c56558c3d7b984655d8fd13140a4d9f45211803e))
* **simulate:** keep run table groups open or closed across filters [TH-8118] ([5dd0b72](https://github.com/future-agi/future-agi/commit/5dd0b726e19ce61cc8014b345c6d47dce02307c3))
* **simulate:** keep the call-length fields in the run analytics payload ([5bb2ee5](https://github.com/future-agi/future-agi/commit/5bb2ee5f60d50208581e18724d5f154748d52dc9))
* **simulate:** keep unseen run table groups closed and the open call visible across group-by ([4e47819](https://github.com/future-agi/future-agi/commit/4e47819ce362cc190c41dfda8d2bab5f8e3730a7))
* **simulate:** load the run trace table's group rows while their calls are still coming ([b46f8e0](https://github.com/future-agi/future-agi/commit/b46f8e0358c4c3bed6159daa2f25509eb65e486b))
* **simulate:** loading state for group rows in the run trace table ([61a0b56](https://github.com/future-agi/future-agi/commit/61a0b56785c1fb471507081a0cb24447a6a24ff6))
* **simulate:** page the runs table and pick how many runs the graph shows ([b57861e](https://github.com/future-agi/future-agi/commit/b57861e850d9a431ecd849a6cabea82b9faa0ca7))
* **simulate:** plot agent latency in the run analytics latency charts ([0ef0725](https://github.com/future-agi/future-agi/commit/0ef07259dad1540112176c958005ceacae3edbda))
* **simulate:** plot agent latency in the run analytics latency charts ([9e58ed9](https://github.com/future-agi/future-agi/commit/9e58ed9b118b3ca6a2893f787565090bb4243994))
* **simulate:** read pruned scenarios in rows and draw the graph from page 1 ([09b8d2b](https://github.com/future-agi/future-agi/commit/09b8d2b74726930be93ea429c06f47a77a5b16bb))
* **simulate:** run detail scenario fields and runs tab pagination ([4ac0fcb](https://github.com/future-agi/future-agi/commit/4ac0fcb6f5bc6c24da64a049054d2b0a5d789616))
* **simulate:** say which speaker is on each side of a call's stereo recording ([7141250](https://github.com/future-agi/future-agi/commit/71412502f20dde8eb5c498fc7b885d7ef348cf70))
* **simulate:** say which speaker is on each side of a call's stereo recording ([828c473](https://github.com/future-agi/future-agi/commit/828c47387135cdca3360802fc9932613fe33aa9e))
* **simulate:** say why Run preflight is off for a bad contact number ([e134692](https://github.com/future-agi/future-agi/commit/e1346922f677516858958d8594851139be3dff3d))
* **simulate:** show situation, sub-goals and ideal outcome in run detail ([b92966c](https://github.com/future-agi/future-agi/commit/b92966c8ce29a6d267198762b30c8efa2e1c9edc))

## [1.44.0](https://github.com/future-agi/future-agi/compare/v1.43.3...v1.44.0) (2026-10-01)


### Features

* **simulate:** read HARNESS_MAX_EXECUTIONS_PER_RUN from the environment ([76386dc](https://github.com/future-agi/future-agi/commit/76386dc684fdac3f705227213c3739e9a6f420dc))
* **simulate:** read HARNESS_MAX_EXECUTIONS_PER_RUN from the environment ([9b232e8](https://github.com/future-agi/future-agi/commit/9b232e8039eb31847ec703b80717f4cae3b82ddb))


### Bug Fixes

* bound Error Feed ClickHouse trace lookups ([db069a9](https://github.com/future-agi/future-agi/commit/db069a9d249fd675b2e6499bd0e0a48cd6dd1acb))
* bound Error Feed ClickHouse trace lookups ([21411fd](https://github.com/future-agi/future-agi/commit/21411fd3cc3f0638045dddd6dd62ddcf3749c269))
* **harness:** apply artifact budget floor to every hosted job; stream offline recovery ([207661e](https://github.com/future-agi/future-agi/commit/207661e9e077e6910610ac45f3d259503d6dbf57))
* **harness:** configure artifact budget through environment ([866bdc2](https://github.com/future-agi/future-agi/commit/866bdc25461adeb7a00032812dd835ec78a5b472))
* **harness:** configure hosted artifact budget via environment ([ca5f591](https://github.com/future-agi/future-agi/commit/ca5f5919d77a9cd26134c3ea3bb56835a68f6ade))
* **harness:** inflate the offline spool while downloading so replay stays linear ([c6a65a4](https://github.com/future-agi/future-agi/commit/c6a65a467ccf8325e55a1b6f661b7ada3c474ed1))

## [1.43.3](https://github.com/future-agi/future-agi/compare/v1.43.2...v1.43.3) (2026-09-30)


### Bug Fixes

* **simulate:** provision a finished suite when rows indexed for dropped scenarios remain ([dccb76b](https://github.com/future-agi/future-agi/commit/dccb76b00c34999f49db4ca21d1d283f625ff936))
* **simulate:** provision a finished suite when rows indexed for dropped scenarios remain ([39fc7a0](https://github.com/future-agi/future-agi/commit/39fc7a0ad0ae6c52075b35250adacadee4021e8a))

## [1.43.2](https://github.com/future-agi/future-agi/compare/v1.43.1...v1.43.2) (2026-09-30)


### Bug Fixes

* **images:** install libgomp1 in the serving runtime stage ([1bc9801](https://github.com/future-agi/future-agi/commit/1bc9801b4530f25d3f8bcda759bd60761b16a046))
* **images:** install libgomp1 in the serving runtime stage ([65d1e5b](https://github.com/future-agi/future-agi/commit/65d1e5b47c449952e25583391bab98c9022c4ca6))

## [1.43.1](https://github.com/future-agi/future-agi/compare/v1.43.0...v1.43.1) (2026-09-30)


### Bug Fixes

* **images:** keep .pyi stubs in the serving image ([59db1e9](https://github.com/future-agi/future-agi/commit/59db1e940308e806f93bce4efc5353d7229a0a83))
* **images:** keep .pyi stubs in the serving image ([7a14f32](https://github.com/future-agi/future-agi/commit/7a14f32266324552f7281b5465951e2abb03ea8f))

## [1.43.0](https://github.com/future-agi/future-agi/compare/v1.42.0...v1.43.0) (2026-09-30)


### Features

* **config:** keep the environment reference as data in deploy/env-reference.toml ([27b4c61](https://github.com/future-agi/future-agi/commit/27b4c617ca823df59ad5bd161fa320270f889507))
* **deploy:** light Standalone install by default, Distributed at scale, Helm chart and hot-reload dev ([cd91301](https://github.com/future-agi/future-agi/commit/cd9130183012b63cff67da859386e2521ff8b169))
* **helm:** publish the chart (signed OCI) with production and enterprise options ([6defc7e](https://github.com/future-agi/future-agi/commit/6defc7e66c389393964c6b91ce919dc0956b1774))
* **scripts:** render the self-hosting reference pages for docs.futureagi.com ([fcfb98b](https://github.com/future-agi/future-agi/commit/fcfb98bce96a9d5bcc1c22f559abdc5fc13ae399))
* **simulate:** configure caller barge-in rate for hosted runs ([636686b](https://github.com/future-agi/future-agi/commit/636686bb175d85ef2fdb47465974ae4e2c72513c))
* **simulate:** forward platform caller barge-in setting to hosted harness ([13d45ed](https://github.com/future-agi/future-agi/commit/13d45edab8f4fcf888042ef786f8b2ac198c95b0))


### Bug Fixes

* **cdc:** accept PG smallint in the PeerDB source contract ([22ce670](https://github.com/future-agi/future-agi/commit/22ce6703a3de0dbdec6cbf3dc99010b68ea54c48))
* **cdc:** accept PG smallint in the PeerDB source contract ([076424b](https://github.com/future-agi/future-agi/commit/076424beb64eba2df02068bd2f016207dd52f8c0))
* **cdc:** accept PG smallint in the PeerDB source contract ([000a668](https://github.com/future-agi/future-agi/commit/000a6684d2271cc48ab80e2ca9e2387180d87171))
* **cdc:** accept PG smallint in the PeerDB source contract ([a92506b](https://github.com/future-agi/future-agi/commit/a92506beb19f6c20841d19eefcf3b50d38437765))
* **cdc:** re-copy re-armed tables, keep mid-sweep reconcile requests, backfill added columns ([6744271](https://github.com/future-agi/future-agi/commit/674427150d96018b036424816841f8a29cb5de7c))
* **contracts:** let the generated bulk-key expires_at be null ([c237799](https://github.com/future-agi/future-agi/commit/c237799378f169fae5933bfd3ee748494232e8ea))
* **deploy:** forward SIGTERM so the backend drains in-flight requests ([1a42948](https://github.com/future-agi/future-agi/commit/1a42948befc1641fe9b87baea99c40296a00b055))
* **deploy:** register Temporal schedules on every deploy and keep operator pauses ([cda3e25](https://github.com/future-agi/future-agi/commit/cda3e25dc4b5679c838be0de9eac358f762d69fb))
* **gateway:** deliver buffered request logs on shutdown; no panic after close; bounded log buffer ([d8249b0](https://github.com/future-agi/future-agi/commit/d8249b09ff52829a36dbdb76cc12ea02fe3c467b))
* **gateway:** send an org's key only to its own base URL; opt-in private provider URLs; keys survive restarts ([aaa51cc](https://github.com/future-agi/future-agi/commit/aaa51ccf8a0f7756ef6c5b3931c1c871f5621255))
* **helm:** redact whole secret values in support bundles; list upstream images for the air-gap mirror ([6934acc](https://github.com/future-agi/future-agi/commit/6934acc3bf023815ad8f3f651e0d7ce21f0f4df8))
* **helm:** refuse an LLM gateway host shared with the app or API host ([97f5660](https://github.com/future-agi/future-agi/commit/97f5660431aa8991bf2e27f27e835c5f48a376da))
* **helm:** run the bootstrap job after bundled datastores under Argo CD ([b12a542](https://github.com/future-agi/future-agi/commit/b12a5425efe1379ce7e42527683fe439855fb30c))
* **install:** no false "install failed" on an install without a ClickHouse container ([ba3a9c4](https://github.com/future-agi/future-agi/commit/ba3a9c46d397b706470bc8e124932ccab0ea39f1))
* **install:** stop when a COMPOSE_FILE set in the shell does not start the install's stack ([daba5bf](https://github.com/future-agi/future-agi/commit/daba5bf89f87c6d1eed1299ca358db527d87ff36))
* **knowledge-base:** give each self-hosted setup its own serving command ([d47d554](https://github.com/future-agi/future-agi/commit/d47d554abe6c1130b3098ca5d1c24d447f6aa802))
* **monitors:** skip project-less monitors instead of querying project_id = 'None' ([a39fe8d](https://github.com/future-agi/future-agi/commit/a39fe8dc4ae15287df8c984d6994e03698e556e9))
* **observe:** answer Users filters on native span dimensions [agent] ([a4c11e1](https://github.com/future-agi/future-agi/commit/a4c11e170edd4f1501e8b35c83b763821c6a3760))
* **observe:** latency charts show the mean on every path ([2d089b9](https://github.com/future-agi/future-agi/commit/2d089b920a2fef9f40d96ff59a08dc7e5adbbf78))
* restore the dev e2e suite after [#3065](https://github.com/future-agi/future-agi/issues/3065) (int2 CDC column, EvalsTabView locator, grid row race) ([7392ee1](https://github.com/future-agi/future-agi/commit/7392ee173e1f3be33d3951fc99b733ee3f22a04c))
* self-hosted bugs from end-to-end verification (workspace create and dates, SDK snippets, KB status, code eval model, custom model URL, login lockout, session list 500, dataset grid, secrets in logs, alerts, gateway edit, zero token cost) ([ffc96ac](https://github.com/future-agi/future-agi/commit/ffc96acbabeeeb69b4b27dc5683e1715e60ae66b))
* **serving:** one way to turn model serving on, in every message ([47a8fd4](https://github.com/future-agi/future-agi/commit/47a8fd48e089c8fa4b007b5c42d89e45623bac0b))
* **simulate:** address review on the persona and scenario-count fixes ([29d4359](https://github.com/future-agi/future-agi/commit/29d43592d38e2fc965373ab67b0adaa84ad7d391))
* **simulate:** address review on the RL environment UX fixes ([d2c8569](https://github.com/future-agi/future-agi/commit/d2c85696397e2a542cba7246f68e5b29474348f8))
* **simulate:** align dev runner LiveKit version ([202b4d6](https://github.com/future-agi/future-agi/commit/202b4d616f3ac063e4feb838de4d9f200c3f93c1))
* **simulate:** align dev runner LiveKit version ([2a401ca](https://github.com/future-agi/future-agi/commit/2a401cab52b0db9a345b4244e1dd656329ba7b29))
* **simulate:** align scenarios toolbar controls to one height ([cb7ce49](https://github.com/future-agi/future-agi/commit/cb7ce495d03a469c9a17eb658bce4f90db414d62))
* **simulate:** close the calls table with a bottom border ([b98e5f8](https://github.com/future-agi/future-agi/commit/b98e5f8a1ec99ee34745c3daf118273c9cc03f01))
* **simulate:** count scenarios from runs and the environment, not version mocks ([3d89232](https://github.com/future-agi/future-agi/commit/3d892329d2f75eb768bf09d8b6f8c846836d8c36))
* **simulate:** explain empty eval cells and show loading while a call runs [TH-8116] ([9114d18](https://github.com/future-agi/future-agi/commit/9114d18c40efddbcc53f73537a7eb98235a38080))
* **simulate:** explain empty eval cells and show loading while a call runs [TH-8116] ([6c893a3](https://github.com/future-agi/future-agi/commit/6c893a34215f7f07e82b014ba9618e34addfdc61))
* **simulate:** fence chat checkpoint publication ([1d9317a](https://github.com/future-agi/future-agi/commit/1d9317a629077c5fbf9a9a4fb07a56421b8af1c1))
* **simulate:** gate scenario job flag by runtime policy ([24708ef](https://github.com/future-agi/future-agi/commit/24708efe0191d742b908b4df26b498aba2747eac))
* **simulate:** hide Checklist, Graph and Fix with Falcon in environment call drawers ([cbde96b](https://github.com/future-agi/future-agi/commit/cbde96b1530d26770d1a7fb7b4ab42672ecc7b4e))
* **simulate:** hide Checklist, Graph and Fix with Falcon in environment call drawers ([a3004ed](https://github.com/future-agi/future-agi/commit/a3004ed267aa1f44bc2c588a71eaf1b3650e4f2e))
* **simulate:** let persona values wrap in the run's Test runs table [TH-8197] ([2979283](https://github.com/future-agi/future-agi/commit/2979283f90fa8fe01fc80430693ae208687a6fca))
* **simulate:** make run Analytics chart tooltips readable in both themes [TH-8200] ([a37c3b3](https://github.com/future-agi/future-agi/commit/a37c3b39dead732aeebed48ea1f81d1f67ce6ec2))
* **simulate:** make run Analytics chart tooltips readable in both themes [TH-8200] ([b668211](https://github.com/future-agi/future-agi/commit/b6682115ae705c325e222017c832642e9230e6cc))
* **simulate:** make the country code picker searchable ([a64db41](https://github.com/future-agi/future-agi/commit/a64db41c1bb4eb595f046a69eedada8904c8edfb))
* **simulate:** persona in the call drawer and runs table, scenario count in the version bar [TH-8180, TH-8197] ([55232b3](https://github.com/future-agi/future-agi/commit/55232b3dce9cad25bea4fc54f9f7dc03d7396ee7))
* **simulate:** place direct caller interjections at event time ([03438f8](https://github.com/future-agi/future-agi/commit/03438f864aff683d2a3190feb00c4bc00be7b2f9))
* **simulate:** preserve guest POC PIN env compatibility ([e3c5f62](https://github.com/future-agi/future-agi/commit/e3c5f62159d0eb6c704a577715381e85e9627f94))
* **simulate:** publish chat checkpoints to their environment ([fb34319](https://github.com/future-agi/future-agi/commit/fb34319e5c781b0abd03de7b2d088291477738f0))
* **simulate:** publish chat checkpoints to their environment ([28ba613](https://github.com/future-agi/future-agi/commit/28ba61339fe646898df0b5167e96d119a5536fd8))
* **simulate:** regenerate MCP manifest; update trace reader test for base_time ([fead5bf](https://github.com/future-agi/future-agi/commit/fead5bffa9e6179245cc9cda5a6ac0efa2a38405))
* **simulate:** remove customer-named PIN compatibility aliases ([74dd221](https://github.com/future-agi/future-agi/commit/74dd2211bf9cc07796b37ef1fda112965be9f9f5))
* **simulate:** resizable scenario table columns and row height ([b1dc194](https://github.com/future-agi/future-agi/commit/b1dc194e86d8316568139585fd37af8199f18168))
* **simulate:** RL environment UX fixes (country search, scenario counts, resizable table, toolbar alignment) ([68350db](https://github.com/future-agi/future-agi/commit/68350db42e3632b51879ae8b2963db5f30ff2f50))
* **simulate:** scope guest PIN policy by phone only ([0b049b8](https://github.com/future-agi/future-agi/commit/0b049b80b827f6f3ef6ae1fead4ea30478f3babe))
* **simulate:** scope PIN policy to target phone flows ([b474a1d](https://github.com/future-agi/future-agi/commit/b474a1d63fe6953c68900abdf88a5217aa259530))
* **simulate:** scope private guest PIN policy and clean stale docs ([07352db](https://github.com/future-agi/future-agi/commit/07352dbaedb5d786752be3c9b544ebf81457f732))
* **simulate:** scope private guest PIN policy to approved org ([1f776ea](https://github.com/future-agi/future-agi/commit/1f776ea69b5372548f6330be6eadb772cd93fb54))
* **simulate:** score choice-scored eval results in run groups, rows and analytics ([6d0de07](https://github.com/future-agi/future-agi/commit/6d0de0751d1c7ea998b7118bbce009c9bc898d0a))
* **simulate:** score choice-scored eval results in run groups, rows and analytics [TH-8134] ([4b540cf](https://github.com/future-agi/future-agi/commit/4b540cfe1ac932863c0687beff09a5b130c666f4))
* **simulate:** show sub-goal text in the scenarios list view [TH-8136] ([0f3a1d4](https://github.com/future-agi/future-agi/commit/0f3a1d4492a606d6ab05accaaff53a4568b672d0))
* **simulate:** show sub-goal text in the scenarios list view [TH-8136] ([bf99149](https://github.com/future-agi/future-agi/commit/bf991493b3134e316c76fd43b42afeb8e5fe3757))
* **simulate:** show the persona in the call drawer's Scenario tab [TH-8180] ([9f2e795](https://github.com/future-agi/future-agi/commit/9f2e7956baf22f75b0d346993fac57a9ed5eea14))
* **simulate:** show the run header's Completed chip in green [TH-8117] ([af54497](https://github.com/future-agi/future-agi/commit/af544970d22bb783a7793fa5f6a9540a8fda7d90))
* **simulate:** show the run header's Completed chip in green [TH-8117] ([e217f0a](https://github.com/future-agi/future-agi/commit/e217f0a10ed22d6a6f2dfbef21367a5884b59227))
* **simulate:** show the scenario count in the environment version bar ([4006b3d](https://github.com/future-agi/future-agi/commit/4006b3d8de132cd46fb8202ab9c7fbf128367b1d))
* **simulate:** show tool calls at their turn in the call transcript ([b726776](https://github.com/future-agi/future-agi/commit/b7267767a5c34fbb64825fd03a20cb93c59641ce))
* **simulate:** show tool calls at their turn in the call transcript ([dc5fd79](https://github.com/future-agi/future-agi/commit/dc5fd793d79b22809e5c41b636d73052c300c1e3))
* **simulate:** stop login autofill on hosted-platform agent fields ([f945eac](https://github.com/future-agi/future-agi/commit/f945eac0dc007ffb461207fa7c8b957af532eb01))
* **simulate:** stop login autofill on hosted-platform agent fields ([2e11d60](https://github.com/future-agi/future-agi/commit/2e11d608af79282ac9358e0a863a264e6fc804f3))
* **simulation:** retain established transcript timing fallback ([8a1ae84](https://github.com/future-agi/future-agi/commit/8a1ae84b3c95ee88a8cfb29feb4f379b28c02117))
* **storage:** send object storage through HTTP(S)_PROXY, honouring NO_PROXY ([19cbf73](https://github.com/future-agi/future-agi/commit/19cbf7319cbd425bb0ae7cf81177e2ca1be972ed))
* **temporal:** cap the embedded worker's retry exponent before evaluating it ([4fbf85e](https://github.com/future-agi/future-agi/commit/4fbf85e1656c34d08fb84f011883d03cc872ae8e))
* **tracer:** cap the voice call list's statement timeout at the builder cap ([6e97b79](https://github.com/future-agi/future-agi/commit/6e97b79287aa17d2f7bbafae566a28b9525960f3))
* **tracer:** cap the voice call list's statement timeout at the builder cap ([81a8a8e](https://github.com/future-agi/future-agi/commit/81a8a8eb472c7cbf090f7f19c0fd8680db0ef5eb))
* **tracer:** split pasted UUID lists in text in/not_in filters ([c0e2e63](https://github.com/future-agi/future-agi/commit/c0e2e6319aa05aa88c6598268b9a6295b860838e))

## [1.42.0](https://github.com/future-agi/future-agi/compare/v1.41.3...v1.42.0) (2026-09-29)


### Features

* **evals:** add 10 voice-agent system evals and use-case filter chips ([a21afb4](https://github.com/future-agi/future-agi/commit/a21afb4c96e996019adc722633c212230c690967))
* **evals:** add 10 voice-agent system evals and use-case filter chips [agent] ([c0487b4](https://github.com/future-agi/future-agi/commit/c0487b4696fb05a814711ae61a154ad0bf5e0ba4))
* **evals:** list the ten voice-agent evals in the catalog so RL environments offer them ([69561eb](https://github.com/future-agi/future-agi/commit/69561ebcb71e35535026c45a4c241a7818190f3b))
* **simulate:** 62-clip background noise catalogue and editor choices for every place ([080eba4](https://github.com/future-agi/future-agi/commit/080eba4acb61a28bf782fcef919df6f5b60ea437))
* **simulate:** add a call status column to the run trace table ([53439aa](https://github.com/future-agi/future-agi/commit/53439aafbf65fbfe78ec1833ec71267fde24aed1))
* **simulate:** environment v3 ([aa434ab](https://github.com/future-agi/future-agi/commit/aa434ab38a6523d88d162e6e57d6683d8fa4daac))
* **simulate:** integrate Omega debug failures with environment v3 ([5c3e7ec](https://github.com/future-agi/future-agi/commit/5c3e7ec824f8093281823f54db6541eba96c9347))


### Bug Fixes

* dev QA failures across tracing, datasets and eval tasks ([22b6bbd](https://github.com/future-agi/future-agi/commit/22b6bbded5130c36d2dcd808c143c6e44b38b2da))
* **evals:** address review on tags, eval overlap, consent inputs and seed version ([fbc6059](https://github.com/future-agi/future-agi/commit/fbc60597c602129513d956039c8e224979c1a291))
* **evals:** check proactive disclosure, time knowledge evidence, flag missing tool events ([8eb873e](https://github.com/future-agi/future-agi/commit/8eb873e97982292c9c5cf7c028c7db9d66f3ab44))
* **evals:** consent reads tool calls from the transcript; disclosure pass respects policy ([db19703](https://github.com/future-agi/future-agi/commit/db197033487489e35911aee09d0a0dfcb42da1ed))
* **evals:** drop the interruption-eval pointer from conversational_naturalness ([f72dad4](https://github.com/future-agi/future-agi/commit/f72dad4bada134ea6b94a6b8d7dce6e7bc5afd07))
* **evals:** prompt-governed AI disclosure, drop verification_result, Audio instead of Voice ([901aedb](https://github.com/future-agi/future-agi/commit/901aedbbeea4002124ed23e458c7f0d1abf9ecfe))
* **evals:** rebase onto environment-v3, optional consent transcript, consistent naturalness threshold ([1368bf9](https://github.com/future-agi/future-agi/commit/1368bf93bd0b2b76e9ce33e242269d1b1eb51593))
* **evals:** say the added-evaluations empty state covers only this page ([0e07aa1](https://github.com/future-agi/future-agi/commit/0e07aa184e0119dcb4e5c2b7feaae11a5d8ee31c))
* **evals:** tighten identity, consent and jailbreak judge rules ([7b7e759](https://github.com/future-agi/future-agi/commit/7b7e759a14749de5fdf4353286749133692bc0f5))
* **evals:** unclear_audio_handling judges only audible behaviour ([3c89d1d](https://github.com/future-agi/future-agi/commit/3c89d1dd8312f981db797434a3c8e8c8044b02bc))
* **evals:** unclear_audio_handling takes call audio only ([1ee1c79](https://github.com/future-agi/future-agi/commit/1ee1c79b17293d2ba09b66bb98674b3df310c2d7))
* **simulate:** align the simulation-runner LiveKit pin with ALK ([b95b4f0](https://github.com/future-agi/future-agi/commit/b95b4f05db9067eba739a2d4e66b72983816ece2))
* **simulate:** align the simulation-runner LiveKit pin with ALK ([684e701](https://github.com/future-agi/future-agi/commit/684e7019ed3ab525173dd5b8ba43874ea5e18464))
* **simulate:** count a group's completed calls only once all are loaded ([c985214](https://github.com/future-agi/future-agi/commit/c9852146c1fd32dace3f2ea16ea5b4c4ab4a97ee))
* **simulate:** disable the run header actions while the run is live ([a71cad9](https://github.com/future-agi/future-agi/commit/a71cad966555d306b4f883dc578942c5a055fe72))
* **simulate:** draw only the first five evals on the runs graph by default ([4f7afeb](https://github.com/future-agi/future-agi/commit/4f7afeb62ef82f805af5d2c4ac20b9e9a045c800))
* **simulate:** draw only the first five evals on the runs graph by default [TH-8111] ([4cb3474](https://github.com/future-agi/future-agi/commit/4cb34748c37f09541307fdd35492ee73d8570ef8))
* **simulate:** drop the repeats popup and disable run actions while live [TH-8112] [TH-8115] ([cd55a48](https://github.com/future-agi/future-agi/commit/cd55a486973bbc5181ef14fb8ff65e74f222319e))
* **simulate:** fail chat at once when a run's saved files are gone ([e565c9b](https://github.com/future-agi/future-agi/commit/e565c9be0d1aa8e2c2ae98c68f92587eecaa8527))
* **simulate:** fail chat only when a run's authoring archive is gone ([a6c68ba](https://github.com/future-agi/future-agi/commit/a6c68bae247ccb5fada9062db6e1635bccdb0888))
* **simulate:** fill the Run preflight button with the theme's primary ([5b2ae3d](https://github.com/future-agi/future-agi/commit/5b2ae3dafe59fc5fa6eeaaec50ce50e5e3498323))
* **simulate:** fill the Run preflight button with the theme's primary [TH-8109] ([d48023b](https://github.com/future-agi/future-agi/commit/d48023bb02de22c75dc5649a1f97bf06db218b97))
* **simulate:** keep dropped scenarios a selected run's calls point at ([712440e](https://github.com/future-agi/future-agi/commit/712440e60048a8871a9289bc08d9f100b0e52b72))
* **simulate:** keep dropped scenarios with calls visible so run history still finds them ([07a63cb](https://github.com/future-agi/future-agi/commit/07a63cb5f72d1cf6583d769b548219dd2850cad6))
* **simulate:** leave Runs out of the building tab rail ([f5c39c0](https://github.com/future-agi/future-agi/commit/f5c39c03292e63e0b3fdd10f5554e1a798c88370))
* **simulate:** let people add any eval to a harness environment and map every input ([0628799](https://github.com/future-agi/future-agi/commit/0628799da892ee6dfa14d04c4fbd6c0a57a5d87f))
* **simulate:** map only the call statuses a hosted run sets ([4a93577](https://github.com/future-agi/future-agi/commit/4a93577ec6637b99a49bcbc15288ac3714ecf26d))
* **simulate:** name Vapi and Retell environments by the provider's agent name ([1f34ecf](https://github.com/future-agi/future-agi/commit/1f34ecfe79b1f7c00416169b928e19be00390597))
* **simulate:** name Vapi and Retell environments by the provider's agent name ([682f22c](https://github.com/future-agi/future-agi/commit/682f22c825cf2252bee9eeffa728c0d26a7b1d51))
* **simulate:** refuse a scenario edit the archive cannot take, and hide dropped scenarios that have calls ([d4dafd6](https://github.com/future-agi/future-agi/commit/d4dafd64e308e5bebef7e5f77263848256c42926))
* **simulate:** return the common error envelope from the debug-analysis 409s ([31fbc78](https://github.com/future-agi/future-agi/commit/31fbc78917343dd37bcf94e620e439c6c23fd517))
* **simulate:** return the common error envelope from the debug-analysis 409s ([9c25217](https://github.com/future-agi/future-agi/commit/9c2521718c739181b52ebb5065b7c3aa0c290d9b))
* **simulate:** run straight from the header Run, drop the repeats popup ([a12f0ec](https://github.com/future-agi/future-agi/commit/a12f0ec4396e04a59644f06bb41a29b2c720ef83))
* **simulate:** scenario edits keep every scenario's files and reach the next run ([9874168](https://github.com/future-agi/future-agi/commit/9874168c32b4db1f318bb48d9b155d8c705a490a))
* **simulate:** scenario edits keep every scenario's files and reach the next run ([fbc939b](https://github.com/future-agi/future-agi/commit/fbc939bc72831f7a336f78f02c5c5bc5fc993cfd))
* **simulate:** scenario edits resolve older suites and re-check only the scenarios they change ([19a8366](https://github.com/future-agi/future-agi/commit/19a836616c55c4aa2c3a62626c1e07519e54158c))
* **simulate:** show a spinner while the Runs tab loads, render the summary directly ([0bfd5fc](https://github.com/future-agi/future-agi/commit/0bfd5fc30a9827160806ce3bc1dc1fc845df5602))
* **simulate:** show the run header's Completed chip in green ([5aec2aa](https://github.com/future-agi/future-agi/commit/5aec2aae6edef2087628a4732fa9ef014939a444))
* **simulate:** show the Runs tab only after a run, add a call status column [TH-8110] ([e62e50b](https://github.com/future-agi/future-agi/commit/e62e50bad59537b62931580babd3223ac70fb5cc))
* **simulate:** show the Runs tab only once a run exists ([29deedd](https://github.com/future-agi/future-agi/commit/29deedd69778f390d08a8bb55c09fc376d59a3bd))
* **simulation:** store full-length Omega requirement IDs ([8f0f787](https://github.com/future-agi/future-agi/commit/8f0f7876b97e94865871863a3d9b074c6a403844))
* **simulation:** support 256-character Omega requirement IDs ([869742b](https://github.com/future-agi/future-agi/commit/869742bd2a8258df1b933c2ba10e470ecb977704))
* **tracer:** treat a sub-microsecond Temporal deadline as expired ([e4812d0](https://github.com/future-agi/future-agi/commit/e4812d06c7d68b3e10c916a47e52cc80c46df545))
* **voice:** the background selector parses the catalogue's named clip ids ([846826e](https://github.com/future-agi/future-agi/commit/846826ef345bd6690179afebef298949b898fa8c))

## [1.41.3](https://github.com/future-agi/future-agi/compare/v1.41.2...v1.41.3) (2026-09-28)


### Bug Fixes

* **observe:** support 60-second GCP interactive reads ([f271d0d](https://github.com/future-agi/future-agi/commit/f271d0dd6fede6c002fce1f5e6ad068e8cade62e))
* **observe:** support 60-second GCP read budgets [agent] ([0f9492c](https://github.com/future-agi/future-agi/commit/0f9492c3a1223534018e4201f1c50c5cf7f88639))

## [1.41.2](https://github.com/future-agi/future-agi/compare/v1.41.1...v1.41.2) (2026-09-28)


### Bug Fixes

* **ci:** build the E2E backend image from source on every PR ([1301d21](https://github.com/future-agi/future-agi/commit/1301d218e7e9ce5bb16c84c84df1582241d195e2))
* **ci:** build the E2E backend image from source on every PR ([b628952](https://github.com/future-agi/future-agi/commit/b62895206954a10b073efc6dada8decddea1cf03))
* **evals:** make the code executor's local fallback explicit ([055bd45](https://github.com/future-agi/future-agi/commit/055bd45eae2ef2320f6a98823bf502ed622380e5))
* **model-hub:** bind each eval template choice as its text in choice stats ([9727892](https://github.com/future-agi/future-agi/commit/972789214847c99df4aa2c1d453a7c98714c55a5))
* **model-hub:** pass eval template choices to the choice-stats query as a parameter ([be81b5d](https://github.com/future-agi/future-agi/commit/be81b5d13dcdad7d9ee36667b9b4b5e21bf5e29c))
* **model-hub:** validate eval usage sort column against the grid's columns ([57c7d84](https://github.com/future-agi/future-agi/commit/57c7d846dea0073baa2d262b552f617946c1df02))
* **model-hub:** validate the eval usage sort column and bind choice-stats choices ([0c8db34](https://github.com/future-agi/future-agi/commit/0c8db34a9ebfcfcd9e12ead86665b9aa716e9b28))
* **observe:** grid refresh during load, Users grid never blank, drawer shortcuts only when open ([f7758a1](https://github.com/future-agi/future-agi/commit/f7758a122032c65d5f5d401088994120cde450bf))
* **observe:** retry a Trace/Span block a cancelled refresh left failed ([dbe9303](https://github.com/future-agi/future-agi/commit/dbe930362e0af4cf791796da2a2a291c2f4ca65b))
* **security:** stop granting anonymous write, delete and list on the MinIO bucket ([c4d0857](https://github.com/future-agi/future-agi/commit/c4d08575bfb4c30811dd4a754929aaaa1994e475))
* **security:** stop self-hosted installs sending the org API key to futureagi.com ([6474155](https://github.com/future-agi/future-agi/commit/647415548292b9507ecc827779aa6c0b467c54c0))
* **security:** stop self-hosted installs sending the org API key to futureagi.com ([905d79d](https://github.com/future-agi/future-agi/commit/905d79da488b79c1f75be0b1746cc8aff0b70f48))
* **self-host:** keep peerdb-minio in the default compose profile ([f42163a](https://github.com/future-agi/future-agi/commit/f42163a2270261c5833f5054593289ff21b299c4))
* **storage:** stop granting anonymous write, delete and list on the MinIO bucket ([d77096b](https://github.com/future-agi/future-agi/commit/d77096b0231cc47636b9718285e00c1e8235265d))
* **trace-drawer:** Esc closes the trace drawer, not the full-page trace view ([8aa5c3a](https://github.com/future-agi/future-agi/commit/8aa5c3af0c488a91739e52f4f19f8ada08be5009))
* **trace-drawer:** scope J/K/Esc shortcuts to the open trace drawer ([837c6e8](https://github.com/future-agi/future-agi/commit/837c6e8628d1c302918728eedc653bad2376d95d))
* **users:** a paused first page no longer brings back the empty screen ([255903f](https://github.com/future-agi/future-agi/commit/255903f9c6492c5e6e03b6e9b3693b14473e51f3))
* **users:** show the Users grid in every state that is not confirmed empty ([de9984d](https://github.com/future-agi/future-agi/commit/de9984d4329d343f05384fa566019b32ac8e3261))

## [1.41.1](https://github.com/future-agi/future-agi/compare/v1.41.0...v1.41.1) (2026-09-25)


### Bug Fixes

* **frontend:** point get-started experiment links at develop and drop unused route imports ([8fd831e](https://github.com/future-agi/future-agi/commit/8fd831e8b2e3febe1f67489c65850a2d9ef7cf51))
* **frontend:** retire the prototype routes and repoint get-started links ([e7112f2](https://github.com/future-agi/future-agi/commit/e7112f23f8b4354bb0dd6df854e9a041d425550c))
* **oss:** explain failed pre-flight checks and keep the launch moving ([5d11782](https://github.com/future-agi/future-agi/commit/5d117826660b3e3a1947fdcbc5156b8cc98e9733))
* **oss:** explain failed pre-flight checks and keep the launch moving ([83a7e63](https://github.com/future-agi/future-agi/commit/83a7e631a580768707e0021dd259d3f8a2010b62))
* **self-host:** pin a frozen build of the last community MinIO release ([43026bd](https://github.com/future-agi/future-agi/commit/43026bd5d49dc26d1a7c192d198f394f6057203f))
* **self-host:** pin a frozen build of the last community MinIO release ([871165b](https://github.com/future-agi/future-agi/commit/871165bbf79c61d6cee7377ba65b3b2d513f1096))

## [1.41.0](https://github.com/future-agi/future-agi/compare/v1.40.1...v1.41.0) (2026-09-25)


### Features

* **error-feed:** include source names in worker claims ([7e3f852](https://github.com/future-agi/future-agi/commit/7e3f85218873d293919ec301731df59b585335d8))
* **error-feed:** include source names in worker claims ([c660166](https://github.com/future-agi/future-agi/commit/c6601663ba3aa58b486fadde5979a80c89c0df43))


### Bug Fixes

* **tracer:** batched backfill_legacy_scans command replacing 0101 data step ([d6b96fc](https://github.com/future-agi/future-agi/commit/d6b96fc0ef3060f98836f57b12524061429e3c89))
* **tracer:** batched backfill_legacy_scans command replacing 0101 data step (main) ([a540abf](https://github.com/future-agi/future-agi/commit/a540abf87375244b0236211e356ccc6fc28d8ef7))

## [1.40.1](https://github.com/future-agi/future-agi/compare/v1.40.0...v1.40.1) (2026-09-24)


### Bug Fixes

* **install:** make the first account reachable on a fresh install ([ec9ba10](https://github.com/future-agi/future-agi/commit/ec9ba10765a7a0deb222b169689db86eb8350288))
* **install:** make the first account reachable on a fresh install ([999e70a](https://github.com/future-agi/future-agi/commit/999e70a8598de2f8593848de0733987845295f1c))
* **release:** bump US Property Catalog image tags ([e521968](https://github.com/future-agi/future-agi/commit/e52196801db5be7791d09e460a9b520aa9f39634))
* **release:** include US Property Catalog image tags in release bumps ([516624d](https://github.com/future-agi/future-agi/commit/516624d05e86141222e03c1f625299fc94a64f30))

## [1.40.0](https://github.com/future-agi/future-agi/compare/v1.39.0...v1.40.0) (2026-09-23)


### Features

* **error-feed:** announce stored roots for Omega investigations ([db45e26](https://github.com/future-agi/future-agi/commit/db45e26991bcc37028108390c56ad6b8aa6900fa))
* **error-feed:** assess grouped issue severity with evidence ([3db5580](https://github.com/future-agi/future-agi/commit/3db5580dbfb1c32ac316264660ab7e18b0f17435))
* **error-feed:** backfill legacy scans in Django migrations ([0156268](https://github.com/future-agi/future-agi/commit/0156268ecaef33b1e81cc800d9d9966964008841))
* **error-feed:** checkpoint F6 runtime for local integration testing ([138c72b](https://github.com/future-agi/future-agi/commit/138c72b6814d026ddceb1d8c1583d69f3fe28315))
* **error-feed:** cut over trace admission to Omega ([584b726](https://github.com/future-agi/future-agi/commit/584b72639fde7a40f98ec4d9b8326f65ab72379f))
* **error-feed:** enable grouping, scored evals, and causal breadcrumbs ([772013b](https://github.com/future-agi/future-agi/commit/772013b4cb3daa6e748adb0d22b7c949badef20b))
* **error-feed:** integrate Omega investigation handoff ([bb5311e](https://github.com/future-agi/future-agi/commit/bb5311eb1cc43f36a39c3813a02baa7b5565aa5f))
* **error-feed:** normalize Omega investigation reports ([a63240d](https://github.com/future-agi/future-agi/commit/a63240df846355eacfe70cbbf88d49a3f2718960))
* **error-feed:** prepare scoped grouping snapshots and feature jobs ([4872736](https://github.com/future-agi/future-agi/commit/4872736b034866551cf102d6bb51c75c21022737))
* **error-feed:** prepare scoped grouping snapshots and jobs (TH-7782) ([cf2c168](https://github.com/future-agi/future-agi/commit/cf2c16867e980b9eec717c9ceced75803bdb4ae6))
* **error-feed:** publish F6 clusters and severity to the Feed (TH-7782) ([318771e](https://github.com/future-agi/future-agi/commit/318771eaa468766bd42cb0548285f3c926061677))
* **error-feed:** read current findings in cluster RCA ([29f6f18](https://github.com/future-agi/future-agi/commit/29f6f18874172425c2eb9c32c6138e5cbe92c75e))
* **error-feed:** read normalized investigations in Feed ([6adea8d](https://github.com/future-agi/future-agi/commit/6adea8d94efb0958ab867d3a4fba99e18753ed5d))
* **error-feed:** render cited causal breadcrumbs from Omega roles ([f1c1e19](https://github.com/future-agi/future-agi/commit/f1c1e19dec77b05c5581b077aea3cbba5bd4a1a5))
* **error-feed:** retain tenant-scoped usage receipts ([1c4dd73](https://github.com/future-agi/future-agi/commit/1c4dd73f25ab5cc5cf4a8106026b201a50145395))
* **error-feed:** schedule local Omega processing on the existing stack ([987f4ed](https://github.com/future-agi/future-agi/commit/987f4edb97b759a3e9a01feebde01aef745a1d31))
* **error-feed:** wire durable Omega investigations and grouping ([8343400](https://github.com/future-agi/future-agi/commit/83434007bb749023f709b14abad269dfff80f2bd))
* **release:** gate deployment bumps on verified Error Feed worker images ([508b0c5](https://github.com/future-agi/future-agi/commit/508b0c555126a08668840e6de2e0159679568aaf))
* **release:** gate deployments on verified Error Feed worker images ([5e818f2](https://github.com/future-agi/future-agi/commit/5e818f2e4f98c2c5cbe737b000be87495756c4e9))


### Bug Fixes

* **error-feed:** align causal breadcrumb tests and Feed schema ([fdd83d2](https://github.com/future-agi/future-agi/commit/fdd83d284b7cdc8e04493b205f45ef150fc31d71))
* **error-feed:** align investigation errors with main API envelope ([e164a5a](https://github.com/future-agi/future-agi/commit/e164a5a5591fbf1e449108fd91dad08c0dc5bef4))
* **error-feed:** align runtime contracts and stack test boundaries ([4c1ba76](https://github.com/future-agi/future-agi/commit/4c1ba76ce005fe1688694d12e81a35c4875deaeb))
* **error-feed:** avoid revision churn on repeated severity edits ([746453b](https://github.com/future-agi/future-agi/commit/746453b7a65d72af53856b43eea8ebfe15c69973))
* **error-feed:** derive trace status from resolved outcome ([2cb8dc6](https://github.com/future-agi/future-agi/commit/2cb8dc6460657428856d4bb62c1dce7375e97485))
* **error-feed:** disable legacy scanner in v2 stack ([3cf494f](https://github.com/future-agi/future-agi/commit/3cf494f34d427fe2a929fef635f10794e47c8562))
* **error-feed:** dispatch severity accounting endpoints safely ([6577d5a](https://github.com/future-agi/future-agi/commit/6577d5a9ae23dce69ecdc380ef9efb5cfe9de22f))
* **error-feed:** enable Omega grouping by default ([60321d7](https://github.com/future-agi/future-agi/commit/60321d72b315ebc8acf76ca47feb52f0d7d5c4b2))
* **error-feed:** fence grouping cohort claims ([3b6c0c1](https://github.com/future-agi/future-agi/commit/3b6c0c16cb1a4038233e54cc958c919e4394a691))
* **error-feed:** fence superseded attempts and inconclusive reports ([a225d21](https://github.com/future-agi/future-agi/commit/a225d21915a6ffbb135527443d7d47eb87cb9dcc))
* **error-feed:** gate grouping on budgets and EE deployment ([7882a12](https://github.com/future-agi/future-agi/commit/7882a12a7a800fc63489922a022edf32a3a6d90f))
* **error-feed:** group only unresolved task failures ([c7f0c48](https://github.com/future-agi/future-agi/commit/c7f0c48bc2c089483bcf0a09ab2237e1657ffbe5))
* **error-feed:** honor v2 sampling and stable delivery identity ([1b81dc1](https://github.com/future-agi/future-agi/commit/1b81dc1865027591ff43c0444031fdb2c3c43314))
* **error-feed:** keep collector ingest available without Kafka ([a23f3c9](https://github.com/future-agi/future-agi/commit/a23f3c97645d3f1eed19db5af780be450864d2d1))
* **error-feed:** keep issue details and receipts scannable ([55e8684](https://github.com/future-agi/future-agi/commit/55e86846e42479dea5cefee9c0dea0a51f82ca8f))
* **error-feed:** keep repeated severity edits idempotent (TH-7782) ([11e6389](https://github.com/future-agi/future-agi/commit/11e6389854fad3059221a27d883ca305afd81495))
* **error-feed:** keep scanner issue IDs compact ([2822c48](https://github.com/future-agi/future-agi/commit/2822c487fcbb228ddf2553631a6d98b266df6156))
* **error-feed:** measure native token usage and configure budget enforcement ([1bf063b](https://github.com/future-agi/future-agi/commit/1bf063b2fd5e9f1d68f7b44f38ce0ed3f192e152))
* **error-feed:** merge tracer migration heads ([437153d](https://github.com/future-agi/future-agi/commit/437153d71899bab74b6b781fca757aa343174d6a))
* **error-feed:** omit legacy sweep from v2 schedules ([13da1a4](https://github.com/future-agi/future-agi/commit/13da1a46879072927a54eb9ff395d79e45e9207c))
* **error-feed:** order feature jobs after merged tracer migrations ([ddd30fa](https://github.com/future-agi/future-agi/commit/ddd30fa443d72c9c5dae4748a91ddb558b9e028a))
* **error-feed:** publish concise F6 issue titles ([cc3e87c](https://github.com/future-agi/future-agi/commit/cc3e87c2fc0ddc2db8410271c6fa087cb7fd1fb3))
* **error-feed:** publish concise F6 issue titles ([7d69abd](https://github.com/future-agi/future-agi/commit/7d69abd2f2a0fb4fc1472e45d2b5e823200a6d97))
* **error-feed:** publish evidence-backed fix layer assessments ([2a15325](https://github.com/future-agi/future-agi/commit/2a15325e2e67357cc97e8fa8ae74bedefb6c8df1))
* **error-feed:** publish evidence-backed fix layer assessments ([aa75620](https://github.com/future-agi/future-agi/commit/aa75620a6fbdbe23952a431c472502e2857f7013))
* **error-feed:** route v2 sampling configs to Omega ([3a95528](https://github.com/future-agi/future-agi/commit/3a95528b90364b442324c23da2d046a89a4cbb90))
* **error-feed:** show trace graph load failures explicitly ([c399820](https://github.com/future-agi/future-agi/commit/c399820a8152f8521861fe5b30f6b3996097f11e))
* **error-feed:** show trace graph load failures explicitly ([9df652e](https://github.com/future-agi/future-agi/commit/9df652e0c63c7f7e8da3e9ec2e6f8ff0b8eb6cfc))
* **error-feed:** standardize grouping and severity error envelopes ([ba0f968](https://github.com/future-agi/future-agi/commit/ba0f968380f2619e4a817ec5284f0b5c08a5597d))
* **error-feed:** use scanner IDs for Omega clusters ([86c7216](https://github.com/future-agi/future-agi/commit/86c721641dded952d958d2cb784ada22f44880ff))
* **error-feed:** verify integration against the existing local stack ([bdd2c7b](https://github.com/future-agi/future-agi/commit/bdd2c7ba0a80eed9641b42dd575e365b16ff677a))
* **grouping:** align checkpoint bound with worker transport ([2bd08b3](https://github.com/future-agi/future-agi/commit/2bd08b34ef97eabc900f32a485c74a3426f96228))
* **grouping:** align checkpoint transport bound ([370874c](https://github.com/future-agi/future-agi/commit/370874c4cf6feccdb97fdeb3797f180f61d4f5ec))
* **TH-7782:** use organization lookup for release app token ([5dd891f](https://github.com/future-agi/future-agi/commit/5dd891f553627b88c85c82d09c565d861b091299))
* **TH-7782:** use organization lookup for release app token ([72564f4](https://github.com/future-agi/future-agi/commit/72564f4732935e6e013abf4b79db008e4a5f944e))
* **tracer:** project Omega issue findings into cited reel steps ([63cfefc](https://github.com/future-agi/future-agi/commit/63cfefcb0413b1e7afaad7b8bfd91ac0ccbc4913))
* **tracing:** cluster choice-scored eval failures ([be6a162](https://github.com/future-agi/future-agi/commit/be6a1621f800ed790f45c279642de0574456682e))
* **tracing:** honor eval score thresholds ([f9871c2](https://github.com/future-agi/future-agi/commit/f9871c2b8111007d0d5e363bcdadc1cd4db40c7a))
* **tracing:** ignore deleted eval memberships ([f592153](https://github.com/future-agi/future-agi/commit/f5921537e4c4278cff7149c502bcef591a923c4d))
* **tracing:** resolve structured eval scores safely ([533397a](https://github.com/future-agi/future-agi/commit/533397a167063d1b264e4365bd46fc9835f5a3df))

## [1.39.0](https://github.com/future-agi/future-agi/compare/v1.38.4...v1.39.0) (2026-09-21)


### Features

* **agentcc:** add Vertex provider credentials and deployment guide ([c2ce659](https://github.com/future-agi/future-agi/commit/c2ce65962140895baa051508dc2cd608ba9735fc))
* **agentcc:** filter request logs and group analytics by application and service ([fd08c00](https://github.com/future-agi/future-agi/commit/fd08c0024bac0f604df86bf4fa1c2be6fddc1883))
* **agentcc:** filter request logs and group analytics by application and service (TH-8004) ([a98dffd](https://github.com/future-agi/future-agi/commit/a98dffd3c14433a245b4775467c27319b570ddcc))
* **agentcc:** route Claude Agent SDK requests to Vertex Gemini ([f9d6c50](https://github.com/future-agi/future-agi/commit/f9d6c5035e03bc2bf695201ff7603ccb1e4eab1f))
* **agentcc:** route Claude-compatible requests to Vertex Gemini ([0622851](https://github.com/future-agi/future-agi/commit/062285197d50b39be164762bc3180da57ad7c194))


### Bug Fixes

* **agentcc:** keep a caller's Other application out of the folded tail ([b8440e5](https://github.com/future-agi/future-agi/commit/b8440e5d76314f8e42005326e4eff447fca4e3b9))
* **agentcc:** preserve schema properties and forward resolved aliases ([99ce18b](https://github.com/future-agi/future-agi/commit/99ce18bc106326d67d37803b9df794e74f0a2e1c))
* point every Discord link at the one working invite ([96f12d1](https://github.com/future-agi/future-agi/commit/96f12d1e227bde75d6d7a12214e48da19c0a5081))
* point every Discord link at the one working invite ([d02df8d](https://github.com/future-agi/future-agi/commit/d02df8d96f564253344ed4849435340edd9c52c6))
* **tests:** stabilize backend CI failure groups ([270a146](https://github.com/future-agi/future-agi/commit/270a1460ce21b560d09e5ce91fdea91c4ff04490))

## [1.38.4](https://github.com/future-agi/future-agi/compare/v1.38.3...v1.38.4) (2026-09-17)


### Bug Fixes

* **eval-tasks:** gate errored/skipped requeue on terminal watermark; sniff URL type across chunks ([b40979c](https://github.com/future-agi/future-agi/commit/b40979c80e8428f853ebfa5538383aa83964edb5))
* **eval-tasks:** stop continuous tasks re-running converged failures every poll ([a113af7](https://github.com/future-agi/future-agi/commit/a113af7aa78c1fb8cf8e6aa19f7f983a28b51f52))
* **eval-tasks:** stop continuous tasks re-running converged failures every poll ([7c99959](https://github.com/future-agi/future-agi/commit/7c99959f98669372f8611764e83d09df4683d110))

## [1.38.3](https://github.com/future-agi/future-agi/compare/v1.38.2...v1.38.3) (2026-09-15)


### Bug Fixes

* **eval-tasks:** batch changed span identities below query size limit ([cea0869](https://github.com/future-agi/future-agi/commit/cea0869da412809eb89def3fbbaab7ad00a414f8))
* **eval-tasks:** bound remaining continuous candidate queries ([201282d](https://github.com/future-agi/future-agi/commit/201282d2d48417d2efca9c69da7a29393515d224))
* **eval-tasks:** hotfix dense continuous and sparse historical selection ([5d9bea6](https://github.com/future-agi/future-agi/commit/5d9bea61fb9a6cd2ca64a89810d7fb3a6c498276))
* **eval-tasks:** page dense continuous candidate windows with workflow budget ([6c27485](https://github.com/future-agi/future-agi/commit/6c274857080e651f9b285e72e75073ac1a42151c))
* **eval-tasks:** preserve historical selection window across budget escalation ([7d404f4](https://github.com/future-agi/future-agi/commit/7d404f4d889ebae295e03deef132be119d522bed))
* **tracer:** escalate small-limit eval task selection to the workflow budget ([6965153](https://github.com/future-agi/future-agi/commit/6965153ae9cd46e80c85572a078f386bb09d0931))

## [1.38.2](https://github.com/future-agi/future-agi/compare/v1.38.1...v1.38.2) (2026-09-14)


### Bug Fixes

* **dashboards:** apply Dataset and Eval Source filters to eval metric charts ([40d950d](https://github.com/future-agi/future-agi/commit/40d950d25851b1c7286d3e8ae302d33699af0e4e))
* **dashboards:** apply Dataset and Eval Source filters to eval metric charts (TH-7938) ([37d07d7](https://github.com/future-agi/future-agi/commit/37d07d766bac22afc8832854b72168b07460f440))
* **dashboards:** apply Dataset and Eval Source filters to eval metric charts (TH-7938) ([09046a8](https://github.com/future-agi/future-agi/commit/09046a89d629226f35d9dbba9e0b00dcc3fc4e4e))
* **evals:** preserve system eval binding config (TH-7897) ([2a7ced2](https://github.com/future-agi/future-agi/commit/2a7ced21559c242b6453420c549a274f8f09fb05))

## [1.38.1](https://github.com/future-agi/future-agi/compare/v1.38.0...v1.38.1) (2026-09-12)


### Bug Fixes

* **ci:** pull MinIO from quay.io; Docker Hub no longer serves minio/minio ([cfdaf41](https://github.com/future-agi/future-agi/commit/cfdaf41764ea5124358bd96ac1474d146c2a938c))
* **ci:** pull MinIO from quay.io; Docker Hub no longer serves minio/minio ([9a2b3bf](https://github.com/future-agi/future-agi/commit/9a2b3bfaf8c7ec42b7c591fab6f52daf2728f25a))

## [1.38.0](https://github.com/future-agi/future-agi/compare/v1.37.2...v1.38.0) (2026-09-11)


### Features

* **admin:** show Custom Tools to staff as read-only [TH-7898] ([6ddb301](https://github.com/future-agi/future-agi/commit/6ddb30100e4f500bb6926ed54e0cf8c3b2cc4814))
* **harness:** persist polled Daytona diagnostics ([85eb0d8](https://github.com/future-agi/future-agi/commit/85eb0d81c2ba5d3f708fe9f472116f36fe2f014a))
* **simulate:** let the guest's Observe collector be configured separately ([20c83fd](https://github.com/future-agi/future-agi/commit/20c83fdb49c4ccdb36265873cec0e723a368f213))
* **simulate:** merge Hosted Bundle V2 production flow into dev ([946fb1f](https://github.com/future-agi/future-agi/commit/946fb1f16e8b47f181442aa981830d6c6e136a16))
* **simulate:** pass Observe configuration to the harness guest and allow its collector ([2e6d8eb](https://github.com/future-agi/future-agi/commit/2e6d8eb7381c4d61bad88ef81a2f61aa0ae9c0b4))
* **simulate:** Retell outbound phone simulation on the hosted runner ([dc102c1](https://github.com/future-agi/future-agi/commit/dc102c10cbbe205ac7488340d1407791dc8aa1bb))
* **simulate:** send the harness job's tenancy context to the guest for tracing ([77dff97](https://github.com/future-agi/future-agi/commit/77dff97819bedfcf9b07c19cfd3d48d2cc21e767))


### Bug Fixes

* bound sampled eval task selection scans ([c024254](https://github.com/future-agi/future-agi/commit/c0242548361727027fa256b41d60148610f7038a))
* **contracts:** regenerate swagger for the admin invoice preview docstring ([#2721](https://github.com/future-agi/future-agi/issues/2721)) ([b2c38e8](https://github.com/future-agi/future-agi/commit/b2c38e8d64a2ff88b53bb68dcc51b34a610aa493))
* **falcon-ai:** create agent evals by default when no type is given ([bea4b4c](https://github.com/future-agi/future-agi/commit/bea4b4cf32cf2a66b4ca29138780a0b08bbe788d))
* **falcon-ai:** create agent evals by default when no type is given ([f62e77b](https://github.com/future-agi/future-agi/commit/f62e77b694aa58563af8268fc41f944514e829d8))
* **harness:** harden Daytona diagnostics capture ([643c851](https://github.com/future-agi/future-agi/commit/643c851810211c6cad6f954cac249e84b3a8c5ec))
* **harness:** normalize polled Daytona logs ([4ce6155](https://github.com/future-agi/future-agi/commit/4ce61559fbc5cf3e230e242deb2ede95688153f4))
* **harness:** redact arbitrary secret aliases ([1785a84](https://github.com/future-agi/future-agi/commit/1785a84be01099c3e47e964600deed03fef65a3d))
* **harness:** surface runtime validation cause ([b4457f3](https://github.com/future-agi/future-agi/commit/b4457f35fb85633e0d152310d532c13315dec129))
* **observe:** attributes search, project sharing, and eval-mapping UX ([#2718](https://github.com/future-agi/future-agi/issues/2718)) ([ceb8d40](https://github.com/future-agi/future-agi/commit/ceb8d401d49886712e559b9c4e3f0764f15daaea))
* **simulate:** align harness backend CI contracts ([04095c2](https://github.com/future-agi/future-agi/commit/04095c29dc1d8bb50d0c9aff45413aaeaf48e266))
* **simulate:** bound wall-clock for every hosted voice job ([186cbfa](https://github.com/future-agi/future-agi/commit/186cbfa602ab5d6bbf0abcf4e449546eb12be43e))
* **simulate:** declare resolved credential names to harness ([43be849](https://github.com/future-agi/future-agi/commit/43be84910efac548303ad2c3bfadd91d3af0494d))
* **simulate:** derive the Observe collector host only from an explicit base url ([3d089b5](https://github.com/future-agi/future-agi/commit/3d089b570cecf246f4a3a84ecff9bdcc7fc93348))
* **tests:** restore NLTK corpus initialization ([9b12fcf](https://github.com/future-agi/future-agi/commit/9b12fcf2812d9f80cf7ad927cf14d1732ac0cc30))

## [1.37.2](https://github.com/future-agi/future-agi/compare/v1.37.1...v1.37.2) (2026-09-10)


### Bug Fixes

* **marketplace:** make the consumer heartbeat, follow Google's state, and type usage per metric ([de70acf](https://github.com/future-agi/future-agi/commit/de70acfc87adf60030badfeb4864cf22b832beac))
* **marketplace:** make the consumer heartbeat, follow Google's state, and type usage per metric [TH-7731] ([ab66aea](https://github.com/future-agi/future-agi/commit/ab66aea398056db402f11489e5cbc4a9e98a9819))
* **tests:** give the marketplace reconcile subscriptions a tier ([32e5cc4](https://github.com/future-agi/future-agi/commit/32e5cc49e736c854e987facd31f47e9a60029660))

## [1.37.1](https://github.com/future-agi/future-agi/compare/v1.37.0...v1.37.1) (2026-09-09)


### Bug Fixes

* **accounts:** fix Marketplace runtime errors that escaped review ([cae3a2b](https://github.com/future-agi/future-agi/commit/cae3a2b58a39c97123fc36950ecccb97e4679a58))

## [1.37.0](https://github.com/future-agi/future-agi/compare/v1.36.1...v1.37.0) (2026-09-09)


### Features

* **accounts:** GCP Marketplace integration [TH-7731] ([c4157b7](https://github.com/future-agi/future-agi/commit/c4157b7647fd2aaaff78b544230e7eed34d388d4))


### Bug Fixes

* **accounts:** harden Marketplace failure paths [TH-7731] ([cb68f0b](https://github.com/future-agi/future-agi/commit/cb68f0b4f42dcd405b49c54e9a89e3732f5d50ad))
* **accounts:** resolve latest Marketplace review findings [TH-7731] ([b364723](https://github.com/future-agi/future-agi/commit/b364723f1aa6717941ebedd895237a92d38fa332))
* **deps:** repin restrictedpython and regenerate requirements.txt for linux/py3.11 ([c24443f](https://github.com/future-agi/future-agi/commit/c24443ff85308ba4bdd87df64eeee0786ff5eff1))
* **tracer:** apply ground truth to Observe simple evals (TH-7896) ([1f788ef](https://github.com/future-agi/future-agi/commit/1f788ef2a610a81f84916ec03c5c00af11a888ad))
* **tracer:** apply ground truth to Observe simple evals (TH-7896) ([4c0389d](https://github.com/future-agi/future-agi/commit/4c0389d9a7cba2f4410beb85d859294e99c5e175))
* **tracer:** unblock bin/test migrations and format the ground truth tests ([e21ff4a](https://github.com/future-agi/future-agi/commit/e21ff4ab3bba8cd62f79380328650e026f3d1842))

## [1.36.1](https://github.com/future-agi/future-agi/compare/v1.36.0...v1.36.1) (2026-09-08)


### Bug Fixes

* **observe:** consolidate filtering and query optimizations ([83ffe21](https://github.com/future-agi/future-agi/commit/83ffe21dbe9a692469597ebdc42e28493a271b83))

## [1.36.0](https://github.com/future-agi/future-agi/compare/v1.35.0...v1.36.0) (2026-09-08)


### Features

* **tracer:** poll Retell for voice observability instead of webhooks ([51d3edf](https://github.com/future-agi/future-agi/commit/51d3edfbec2c746a0a3e8974a995c894ceed77be))


### Bug Fixes

* **alerts:** carry the fired issue's window and filters into View Trace [TH-7792] ([aebed6c](https://github.com/future-agi/future-agi/commit/aebed6c41def527a8ac63918dc9aa488a5b298b2))
* **catalog:** recover snapshot startup and revision ordering ([#2593](https://github.com/future-agi/future-agi/issues/2593)) ([8bf5d70](https://github.com/future-agi/future-agi/commit/8bf5d7053502bb610cba51944a149bed38f67b09))
* **ci:** repair the disposable-domains refresh, and block two new domains ([#2584](https://github.com/future-agi/future-agi/issues/2584)) ([b269142](https://github.com/future-agi/future-agi/commit/b2691423ff699a7ea5167a2b167ec675f127a586))
* **gateway:** harden the provider dialog and show full session IDs ([#2595](https://github.com/future-agi/future-agi/issues/2595)) ([b5b10ec](https://github.com/future-agi/future-agi/commit/b5b10ecbbb0cdd86b2364138260650d214c48214))
* **models:** carry the region pin into the final fallback path ([ea61285](https://github.com/future-agi/future-agi/commit/ea6128560dc32c0d2397a0d801ff37c8e5b8fee5))
* **models:** pin gemini-3.5-flash to its serving region on the direct path ([874f419](https://github.com/future-agi/future-agi/commit/874f419831e77006624e85dd1c57c5bde5703dae))
* **tracer:** enforce the Retell deadline inside a page; never complete a bootstrap without coverage ([a61f41e](https://github.com/future-agi/future-agi/commit/a61f41e5794082f26f74882710dbf94ff32be0cb))
* **tracer:** page-level checkpointing and bounded hydration for the Retell poll ([9315485](https://github.com/future-agi/future-agi/commit/931548504cb2ff8436f55396bd54f0e1449d3900))
* **tracer:** poll Retell for voice observability instead of webhooks (cherry-pick of [#2556](https://github.com/future-agi/future-agi/issues/2556)) ([7de3803](https://github.com/future-agi/future-agi/commit/7de3803360339d54c9a93621878aed845f01c618))
* **tracer:** renumber the poll_state migration to follow 0097 on main ([0a7f04c](https://github.com/future-agi/future-agi/commit/0a7f04cf51c341551f05a7f972142c7f69e29731))
* **traces:** scope the deep-link guard to the link's own param [TH-7792] ([4f98c72](https://github.com/future-agi/future-agi/commit/4f98c72fbf12831a53a71e1c0a3be7cd5af35ce1))

## [1.35.0](https://github.com/future-agi/future-agi/compare/v1.34.1...v1.35.0) (2026-09-04)


### Features

* **error-feed:** add source identifier (Scanner/Eval) to Error Feed rows [TH-7813] ([76562ee](https://github.com/future-agi/future-agi/commit/76562ee5211b37c1ef739e3c487e946b2c223f07))


### Bug Fixes

* **catalog:** allow the production lifecycle controller past the startup guard ([054493a](https://github.com/future-agi/future-agi/commit/054493a1109df728e889429e1723cde6a68c1604))
* **catalog:** continue lifecycle from completed physical snapshots ([e1de057](https://github.com/future-agi/future-agi/commit/e1de057a6e9839acb6dc657e4b6bc9338b5d15d9))
* **catalog:** continue lifecycle from completed physical snapshots ([41c9ac3](https://github.com/future-agi/future-agi/commit/41c9ac334800da977207100779ab3af36fb24221))
* **catalog:** decode native UUID control fields ([45743a8](https://github.com/future-agi/future-agi/commit/45743a8cd4b6e14f9f3e5565e685d3ab87635709))
* **catalog:** give the consumer checkpoint inventory its own timeout ([64638d4](https://github.com/future-agi/future-agi/commit/64638d4239cee7eb894c13ad8dcded877722b5ce))
* **catalog:** restore runtime startup and completed backfill recovery ([e6edef3](https://github.com/future-agi/future-agi/commit/e6edef3d6aaa6e3bedddc76dce715540145cd2e7))
* **catalog:** validate replicated runtime and recover backfill checkpoints ([df235c1](https://github.com/future-agi/future-agi/commit/df235c19363b87cf28aa2e492d472b7fb4bb3be8))
* **error-feed:** stop mangling acronyms and duplicating eval chip labels ([552e5fb](https://github.com/future-agi/future-agi/commit/552e5fbd435cadae659130072fae01455d7462fb))
* **release:** allow deployment bump retry ([9b7423d](https://github.com/future-agi/future-agi/commit/9b7423d2d013a44150f1817ef1da8f91391baf18))

## [1.34.1](https://github.com/future-agi/future-agi/compare/v1.34.0...v1.34.1) (2026-09-03)


### Bug Fixes

* **catalog:** bind consumer to the configured production database ([91833ed](https://github.com/future-agi/future-agi/commit/91833ed2d3710fb8fa0b3b92a427d39e31e8464d))
* **catalog:** bind consumer to the configured production database ([b00ff52](https://github.com/future-agi/future-agi/commit/b00ff5220c7c9f1077428f49988f45253ef70d1d))

## [1.34.0](https://github.com/future-agi/future-agi/compare/v1.33.0...v1.34.0) (2026-09-03)


### Features

* **property-catalog:** add guarded production activation ([11b8626](https://github.com/future-agi/future-agi/commit/11b8626a0645d69db65d825a6a9b1908b8ba6a20))
* **property-catalog:** remove fixed workspace ingestion cap ([c387ca6](https://github.com/future-agi/future-agi/commit/c387ca64e211489d2cbe181b6f08d1d61c2e9bd1))
* **property-catalog:** support global production read scope ([e1ff488](https://github.com/future-agi/future-agi/commit/e1ff4884d64202621b7bcfe69328566a509e3fd1))


### Bug Fixes

* **alerts:** give the alert email CTA an absolute, region-correct URL ([63f51e9](https://github.com/future-agi/future-agi/commit/63f51e9650ce2dcaeb2cb04ca8f7c8895401c26c))
* **alerts:** give the alert email CTA an absolute, region-correct URL ([ec6a4f8](https://github.com/future-agi/future-agi/commit/ec6a4f84ca583ee9edaed94173c99e0d3a94ce2e))
* **alerts:** reopen a saved alert on its stored values, not the form defaults ([f06f3d6](https://github.com/future-agi/future-agi/commit/f06f3d670ce893e038a9b38d4c4e86cfff68ec97))
* **alerts:** reopen a saved alert on its stored values, not the form defaults ([e209d89](https://github.com/future-agi/future-agi/commit/e209d89e3c773a139255d189f7836a51b104916e))
* **alerts:** send a total notification payload so switching to email clears Slack ([7768c31](https://github.com/future-agi/future-agi/commit/7768c316f6ca51dde1664bc46b15b9d14a65eb2d))
* **catalog:** allow complete interactive property reads ([8c47f1e](https://github.com/future-agi/future-agi/commit/8c47f1ef08a632669de909219cac61e45dc5ebe6))
* **eval-task:** report the stored session id on usage log rows (TH-7761) ([a723cb2](https://github.com/future-agi/future-agi/commit/a723cb2a4c78c13bb067fd3d8fa2d534b1efdb5c))
* **eval-task:** report the stored session id on usage log rows (TH-7761) ([134f54d](https://github.com/future-agi/future-agi/commit/134f54d7662463df7a2d2eb102c8e33196581d6f))
* **evals:** surface Ground Truth not being applied on the Observe eval path (TH-7765) ([41a7af9](https://github.com/future-agi/future-agi/commit/41a7af902f0620615ce0c4698d742ac87867b42a))
* **filters:** serialize datetime filter values as true UTC instants ([#1339](https://github.com/future-agi/future-agi/issues/1339)) ([c37283f](https://github.com/future-agi/future-agi/commit/c37283f1db768038fab10939e98f2d8121f4fe67))
* **observe:** optimize filtered graphs and dashboard reads ([07ea766](https://github.com/future-agi/future-agi/commit/07ea76605ae18710d293f146024fca20d9499587))
* **observe:** optimize heavy graph and dashboard reads ([d368edc](https://github.com/future-agi/future-agi/commit/d368edc63d49379f2c533cbba64e64fc43f0cb52))
* **observe:** preserve exact empty graph contract ([ccb3904](https://github.com/future-agi/future-agi/commit/ccb3904dc36bfb471c7b3524ddc5d86432c9dca0))
* **observe:** say Error Feed, not agent compass, on the sampling rate copy [TH-7797] ([f97a6d1](https://github.com/future-agi/future-agi/commit/f97a6d1b1eb8d6293d0f2593811a6fa8a3b9338f))
* **observe:** say Error Feed, not agent compass, on the sampling rate copy [TH-7797] ([b2356f4](https://github.com/future-agi/future-agi/commit/b2356f4d9ed28a36157486923e4be6e4e051b6a7))
* **property-catalog:** honor bounded read settings ([467f611](https://github.com/future-agi/future-agi/commit/467f611852488a9d2e43cee1d0c8c69dcba402b5))
* reject duplicate saved-view names in observability ([bd23d56](https://github.com/future-agi/future-agi/commit/bd23d56ff78aad3ccdcfb56c253fe6580ccfe2b4))
* skip max cell value length check for media type uploads ([32e3ede](https://github.com/future-agi/future-agi/commit/32e3ede3afcb387eea7cec8f3fdae77168dcd3d3))
* skip max cell value length check for media type uploads ([fda8d2e](https://github.com/future-agi/future-agi/commit/fda8d2ed6fb9a921331c0cf889721eec675acbb4))
* **traces:** allow content hydration to use request wall ([23c4e03](https://github.com/future-agi/future-agi/commit/23c4e03d5f0899f080a937cd1d5331c5863d7b70))
* **tracing:** avoid full-history anchor bound scan ([b656db4](https://github.com/future-agi/future-agi/commit/b656db482d1ae73526c8ab4721c517ef3b6703ff))
* **tracing:** preserve short-window graph read budget ([91a26be](https://github.com/future-agi/future-agi/commit/91a26be213fd17291508d5c6181ab533765d145e))

## [1.33.0](https://github.com/future-agi/future-agi/compare/v1.32.0...v1.33.0) (2026-09-01)


### Features

* consolidate property catalog release and observe fixes ([2486591](https://github.com/future-agi/future-agi/commit/24865916e3e904ff9e19758253631400e6f6aca4))


### Bug Fixes

* **api:** refresh property catalog contract ([02e73fb](https://github.com/future-agi/future-agi/commit/02e73fbe92d3992d2b9d50fe0772eef07cb61b36))
* **api:** refresh property catalog contract ([de99ecb](https://github.com/future-agi/future-agi/commit/de99ecb35376a0de45694bd62dfd417fc9ae2202))
* **dashboards:** accelerate exact filtered queries ([d6c3664](https://github.com/future-agi/future-agi/commit/d6c3664fbf7c075efd22b9c6da97fde4ad88d667))
* **dashboards:** preserve catalog search loading state ([d99c6c9](https://github.com/future-agi/future-agi/commit/d99c6c98155da9a481c72dbe95f0b841ba9cc50f))
* filter + show Total Tokens column on the Sessions grid ([#2389](https://github.com/future-agi/future-agi/issues/2389)) ([0c96213](https://github.com/future-agi/future-agi/commit/0c96213e31ad6c910638c2f5ba1d8cc38fed0f8f))
* **filters:** normalize picker option values ([46d2c4f](https://github.com/future-agi/future-agi/commit/46d2c4f0df5aa851f56bd6241aafa8677dd9b6eb))
* harden property catalog observe and continuation flows ([63d410d](https://github.com/future-agi/future-agi/commit/63d410dcc7bcc6a88ef910453f5c866eac469374))
* **observe:** accelerate exact value filters ([b1ab435](https://github.com/future-agi/future-agi/commit/b1ab435fe40b2e6ac0ec5bf4ea1955119a4c3385))
* **observe:** execute exact analytics reads inline ([404e57e](https://github.com/future-agi/future-agi/commit/404e57e4edfe828864abca3e48f1f8ee403f7acb))
* **observe:** index exact unicode attribute filters ([480becd](https://github.com/future-agi/future-agi/commit/480becd0d98d38c402d3d94094405e3efd0b61ea))
* **observe:** route exact text filters through indexed anchor ([f05253d](https://github.com/future-agi/future-agi/commit/f05253dabfaf3ffec5ec1989191e280635706e39))
* **observe:** show filter loading without delay ([6bb5fcc](https://github.com/future-agi/future-agi/commit/6bb5fccf434403350181e7e21e5732d540ddf71e))
* **tracer:** bound optional witness fallback ([17b8cb1](https://github.com/future-agi/future-agi/commit/17b8cb1617af3f5a68c2bba6d8abdb186de6ecd5))
* **tracing:** honor authenticated project workspace scope ([08738a0](https://github.com/future-agi/future-agi/commit/08738a03a8fcbee8de70fa9293979a9f8916642c))

## [1.32.0](https://github.com/future-agi/future-agi/compare/v1.31.0...v1.32.0) (2026-08-31)


### Features

* **system-evals:** add seven insurance agent system evals ([ea2c238](https://github.com/future-agi/future-agi/commit/ea2c238f0ea79e194b725352a7d054d8db1f23f0))
* **system-evals:** add seven insurance agent system evals and bump seed version ([5520980](https://github.com/future-agi/future-agi/commit/5520980d0856f2a6232000d4a9ad320c8f344f82))

## [1.31.0](https://github.com/future-agi/future-agi/compare/v1.30.0...v1.31.0) (2026-08-27)


### Features

* group-only #tech nudges (drop owner DMs) ([bf7bad6](https://github.com/future-agi/future-agi/commit/bf7bad6c53cbc07328b13b3f83ca549c5d5cf2ac))
* group-only #tech nudges for shipped-but-open tickets ([968f0d6](https://github.com/future-agi/future-agi/commit/968f0d642cb2d19eb0a1d1aa2841e67a6b779dc4))
* nudge owners for in-flight tickets instead of force-closing ([aa99426](https://github.com/future-agi/future-agi/commit/aa9942650ab3c5dce0c2713c2259be550d3bb13b))
* reconcile release tickets by state + fix discovery ([f605cd5](https://github.com/future-agi/future-agi/commit/f605cd59b4a63b7ecc4694169c3d5a62d22207f7))


### Bug Fixes

* broaden release ticket discovery to all PRs in the tag range ([7b006c7](https://github.com/future-agi/future-agi/commit/7b006c73f8c2c7886423afde8645bc6c4580769c))
* **evals:** treat a non-string eval mapping value as invalid instead of crashing ([02ff5a9](https://github.com/future-agi/future-agi/commit/02ff5a9dd05761e3bed977c399ba4159ed239a16))
* **evals:** treat a non-string eval mapping value as invalid instead of crashing ([1fdd5ed](https://github.com/future-agi/future-agi/commit/1fdd5ed8f7a3a1cf7540e2097fbc47f65c43ff25))
* match only real merge formats when harvesting PR numbers ([a3d28ba](https://github.com/future-agi/future-agi/commit/a3d28bafcce0fe54a28a34bb5c9e27f1257bbf90))

## [1.30.0](https://github.com/future-agi/future-agi/compare/v1.29.1...v1.30.0) (2026-08-25)


### Features

* automating internal ticketing ([5e02f38](https://github.com/future-agi/future-agi/commit/5e02f38b9841ac3e079447e0341f91ba84621171))
* **gateway:** export caller metadata, body fields and headers as span attributes ([d9f36f2](https://github.com/future-agi/future-agi/commit/d9f36f256d7ba7ab89dfd059446fc43551d8fb88))
* **gateway:** support Anthropic server tools on the OpenAI-format endpoint ([3b42204](https://github.com/future-agi/future-agi/commit/3b42204c0abea18b5bb3f36b2a6ef3f287ff3745))


### Bug Fixes

* **gateway:** resolve provider endpoint paths through one builder ([8d4cba1](https://github.com/future-agi/future-agi/commit/8d4cba1894e6f313b15954cfdd784bf57f230ae1))
* key reasoning toggle by source_id, not sourceId ([#2321](https://github.com/future-agi/future-agi/issues/2321)) ([6ff2732](https://github.com/future-agi/future-agi/commit/6ff27322b49be7574a99aea4bfd443f6317d7c46))
* mock get_user_organization in post-registration tests ([937f4fb](https://github.com/future-agi/future-agi/commit/937f4fba643cea54d5057a79303f6ade73c79043))
* restore demo data seeding on new user signup ([f2d1e5a](https://github.com/future-agi/future-agi/commit/f2d1e5a208918ad50652e15044e06bb9e7ffae2e))
* restore demo data seeding on new user signup ([941ffff](https://github.com/future-agi/future-agi/commit/941ffff150c635d67953b424026ec3f60a1f445c))

## [1.29.1](https://github.com/future-agi/future-agi/compare/v1.29.0...v1.29.1) (2026-08-24)


### Bug Fixes

* **annotations:** route conversation traces to the voice UI in the queue ([5dc9ff2](https://github.com/future-agi/future-agi/commit/5dc9ff237fe076b218355d16352b37fe6c5f8c70))
* **annotations:** route conversation traces to the voice UI in the queue ([584f6db](https://github.com/future-agi/future-agi/commit/584f6db93c8f936758e0d093aa60ebcf72e8103e))
* **tracer:** make span attribute-key discovery exhaustive over its window [TH-7632] ([39f200a](https://github.com/future-agi/future-agi/commit/39f200aac9c599d3442c82f9627c7bf22e401aee))
* **tracer:** make span attribute-key discovery exhaustive over its window [TH-7632] ([374eb63](https://github.com/future-agi/future-agi/commit/374eb633b032242a2abb9e68b4b91d56b60d645e))
* **tracer:** stop the legacy sample lane inflating attribute key counts [TH-7632] ([ca8416d](https://github.com/future-agi/future-agi/commit/ca8416d6d3a1f085b1a5a4cb488e668a227aef3d))

## [1.28.0](https://github.com/future-agi/future-agi/compare/v1.27.4...v1.28.0) (2026-08-18)


### Features

* **gateway:** attach prompts and completions to exported spans ([9109beb](https://github.com/future-agi/future-agi/commit/9109beb905b360251d967e460b03dcd29031f3f3))
* **gateway:** authenticate OTLP export with configured headers ([c5f0663](https://github.com/future-agi/future-agi/commit/c5f0663d72ad7b19a14fbf26d27c55d0cf620f32))
* **gateway:** cover image, audio, embedding and retrieval endpoints ([be25beb](https://github.com/future-agi/future-agi/commit/be25beb2e2982422f405f5a0eb9e7a3cb313c9b5))
* **gateway:** emit flattened message attributes so traces render ([7ce1bbd](https://github.com/future-agi/future-agi/commit/7ce1bbd0bba83a587879b8ae86193a937775921b))
* **gateway:** export traces over OTLP/HTTP ([0bd97d9](https://github.com/future-agi/future-agi/commit/0bd97d99e251916a4c32f424c4a3059366c68b31))
* **gateway:** export traces over OTLP/HTTP with prompts and completions ([7cbf13c](https://github.com/future-agi/future-agi/commit/7cbf13ce75cfd7fafdbb3d04f333dd4d6fa5f5de))
* **tasks:** add a re-run button to the task detail header [TH-7298] ([#2119](https://github.com/future-agi/future-agi/issues/2119)) ([e780ceb](https://github.com/future-agi/future-agi/commit/e780cebac97c525f27a46e16765d1813fd2e94c7))


### Bug Fixes

* add INTEGRATION_ENCRYPTION_KEY to root .env.example and fix invalid docker-compose default ([#1059](https://github.com/future-agi/future-agi/issues/1059)) ([4247aff](https://github.com/future-agi/future-agi/commit/4247aff0b79ed0f4effd2cf0c0b58d22755ec0db))
* **annotations:** align annotation API response contracts with the serializers ([#2110](https://github.com/future-agi/future-agi/issues/2110)) ([724e3d2](https://github.com/future-agi/future-agi/commit/724e3d2505f8f567629980812446a19472103a1a))
* **annotations:** archive action visibility and settings-tab archive ([#2112](https://github.com/future-agi/future-agi/issues/2112)) ([727b284](https://github.com/future-agi/future-agi/commit/727b284e93b2683227eee47957caa87052abcef9))
* **annotations:** scope annotation label restore by the resolved organization ([#2115](https://github.com/future-agi/future-agi/issues/2115)) ([46dfd95](https://github.com/future-agi/future-agi/commit/46dfd95db96fad24c93428da089f71641366df17))
* dedup voice_call_detail spans with FINAL ([6876938](https://github.com/future-agi/future-agi/commit/6876938125b6902b45f5e92029efd82883ed6dd2))
* **frontend:** render one pie per metric and gate pie on breakdown [TH-6530] ([#2074](https://github.com/future-agi/future-agi/issues/2074)) ([f8af5f2](https://github.com/future-agi/future-agi/commit/f8af5f2ba7df3e58b2a90cd85295ab9bf08cd4c8))
* **gateway:** enforce MCP tool schema validation on empty arguments ([035e07d](https://github.com/future-agi/future-agi/commit/035e07dd568f80f746b50b7096b91f7da0ad5fed))
* **gateway:** retry rate-limited OTLP exports and count unencodable batches ([80cf9c2](https://github.com/future-agi/future-agi/commit/80cf9c27fd20137d7e86e53db3c785215488cc36))
* **gateway:** serialize the redactor cache with the config it caches ([e9fd390](https://github.com/future-agi/future-agi/commit/e9fd390c63156bf8b691171ac3a88a6da3d54997))
* **gateway:** stop post-parallel plugins racing on the request context ([96d0c16](https://github.com/future-agi/future-agi/commit/96d0c167e517f0567ef895f627ae9c4674e424db))
* **gateway:** support large MCP stdio messages ([ebe469c](https://github.com/future-agi/future-agi/commit/ebe469c4cba68de290e6a367f6f82fb97bba60f3))
* **gateway:** truncate span bodies on a rune boundary ([a21bef4](https://github.com/future-agi/future-agi/commit/a21bef40302a24bb08c676ad9e1cac37ad6c5b81))
* make dataset filter chips editable ([#1555](https://github.com/future-agi/future-agi/issues/1555)) ([d594858](https://github.com/future-agi/future-agi/commit/d5948586b69ef31dd9f9d58bee2cd773669e1f3d))
* **signup:** validate work email on the form and widen the domain list [TH-7579] ([#2178](https://github.com/future-agi/future-agi/issues/2178)) ([3bd83b6](https://github.com/future-agi/future-agi/commit/3bd83b6a7009aac2f9384b44311bb2f16f35832b))
* **theme:** make dark-mode checkboxes visible in every state ([#2129](https://github.com/future-agi/future-agi/issues/2129)) ([d46c1d7](https://github.com/future-agi/future-agi/commit/d46c1d7bbed62e8b1d378f4f8afcd7ea169469f9))
* **tracer:** materialize eval_score from structured eval outputs (TH-7492) ([b626ff0](https://github.com/future-agi/future-agi/commit/b626ff0f2c56988466b695806ca4e28c69ed6c0b))

## [1.27.4](https://github.com/future-agi/future-agi/compare/v1.27.3...v1.27.4) (2026-08-13)


### Bug Fixes

* **annotations:** allow clearing numeric label min and max [TH-6991] ([#2090](https://github.com/future-agi/future-agi/issues/2090)) ([d2f6489](https://github.com/future-agi/future-agi/commit/d2f64898eff0f794ccff3cc7497069d1cd8fefe5))
* **annotations:** numeric input bounds, text placeholder, add-items spacing, and badge colors ([#2109](https://github.com/future-agi/future-agi/issues/2109)) ([4e00926](https://github.com/future-agi/future-agi/commit/4e00926a1deb173bd73d31989ccb53ee327f46ab))
* **eval-tasks:** project FK-resolution span reads down to id/trace_id ([ccfe9d2](https://github.com/future-agi/future-agi/commit/ccfe9d2e280146d11900f1711f52d1a1bc980553))
* **eval-tasks:** project FK-resolution span reads down to id/trace_id ([6e22b45](https://github.com/future-agi/future-agi/commit/6e22b45ea9515f66b6db6df1411f439b01c69992))
* **falcon:** inline $ref/$defs in managed stream tool schemas ([140b327](https://github.com/future-agi/future-agi/commit/140b32795d6e155fa75a3457847c32dbfc861d0a))
* **falcon:** inline $ref/$defs in managed stream tool schemas ([e958a45](https://github.com/future-agi/future-agi/commit/e958a45fc1ff5a02248bb7a0b095d3d280018e2d))
* **falcon:** stream managed AI over native gateway SSE ([0c19a5f](https://github.com/future-agi/future-agi/commit/0c19a5f79ed8fb88ca27d69aea3f3c9af245fd4a))
* **falcon:** stream managed AI over native gateway SSE ([6659b92](https://github.com/future-agi/future-agi/commit/6659b92a544b11f426d1ae181e055518b2c41b69))
* **falcon:** stream managed AI over native gateway SSE ([55eba42](https://github.com/future-agi/future-agi/commit/55eba42855dc3d422aeb50e8b162c35968af40b1))
* **falcon:** stream managed AI over native gateway SSE ([e9cb400](https://github.com/future-agi/future-agi/commit/e9cb4008a2733b294a641aff260fd6b9d6c77942))

## [1.27.3](https://github.com/future-agi/future-agi/compare/v1.27.2...v1.27.3) (2026-08-12)


### Bug Fixes

* **temporal:** repoint usage/billing lookups to ee.cloud.temporal ([4f7aaf5](https://github.com/future-agi/future-agi/commit/4f7aaf5817c345c6f9db0de86c66952c7993ddfe))
* **temporal:** repoint usage/billing lookups to ee.cloud.temporal ([#2094](https://github.com/future-agi/future-agi/issues/2094)) ([34d97ac](https://github.com/future-agi/future-agi/commit/34d97ac304ee268a6e1fe62ba3dd7503c2f8aa75))

## [1.27.2](https://github.com/future-agi/future-agi/compare/v1.27.1...v1.27.2) (2026-08-12)


### Bug Fixes

* **eval-tasks:** scope runtime target loads by the task's project (hotfix) ([564181e](https://github.com/future-agi/future-agi/commit/564181e0f3c612e0b433fc622710bcc17a675c0a))

## [1.27.1](https://github.com/future-agi/future-agi/compare/v1.27.0...v1.27.1) (2026-08-12)


### Bug Fixes

* **agents:** clear API key and assistant ID when switching provider [TH-5841] ([#2066](https://github.com/future-agi/future-agi/issues/2066)) ([f777461](https://github.com/future-agi/future-agi/commit/f7774619dbf7d00345b6b12b26282df66d6e591b))
* **collector:** invalidate auth cache on project delete ([2fb25bf](https://github.com/future-agi/future-agi/commit/2fb25bf72ae6c04cd7801944711f8b4658c9dd7c))
* **dashboards:** persist widget series selection across save/reopen ([#1672](https://github.com/future-agi/future-agi/issues/1672)) ([364e6b7](https://github.com/future-agi/future-agi/commit/364e6b74b04641eef230e125d5a2d05c2ca538ac))
* **error-feed:** let the voice trace drawer resize [TH-7491] ([#2067](https://github.com/future-agi/future-agi/issues/2067)) ([42e3499](https://github.com/future-agi/future-agi/commit/42e3499ceaf0c118f54b4d6127aff478384b0e0a))
* **evals:** unblock composite eval model selection in OSS ([#2043](https://github.com/future-agi/future-agi/issues/2043)) ([e175ece](https://github.com/future-agi/future-agi/commit/e175ece17c39131d2150c698476d35cd7812db22))
* **evals:** use snake_case eval_template_id in duplicate eval dialog ([db10cb9](https://github.com/future-agi/future-agi/commit/db10cb9dda19ef3b5bff562a7111429ff5c6d14c))
* **frontend:** darken the yellow eval-score cell for dark theme [TH-7330] ([#2085](https://github.com/future-agi/future-agi/issues/2085)) ([cb14c16](https://github.com/future-agi/future-agi/commit/cb14c16b7d2772937079dcd2ea1f31a0b23226d0))
* **frontend:** move axis assignment above the axis config [TH-6575] ([#2087](https://github.com/future-agi/future-agi/issues/2087)) ([7fad869](https://github.com/future-agi/future-agi/commit/7fad8699502ca3d3c6dd6e6f23a59dfffb37507a))
* **frontend:** only invert black provider logos in dark mode [TH-7274] ([#2011](https://github.com/future-agi/future-agi/issues/2011)) ([4890927](https://github.com/future-agi/future-agi/commit/4890927bbba7a9421c293e777ca1e4738b994758))
* **licensing:** route managed AI through internal gateway on cloud ([5eeb22d](https://github.com/future-agi/future-agi/commit/5eeb22d658288fbbab2b904f4447c4d7c0889871))
* **licensing:** route managed AI through internal gateway on cloud ([8ff49d9](https://github.com/future-agi/future-agi/commit/8ff49d9f74ccd46a6de13857c1e6b2a254f76955))
* **licensing:** route managed AI through internal gateway on cloud ([da1a76b](https://github.com/future-agi/future-agi/commit/da1a76b250f5d5eb09ad48b8e9039c466fa4aad0))
* **licensing:** route managed AI through internal gateway on cloud ([107dedc](https://github.com/future-agi/future-agi/commit/107dedc7bf354631e5b1ec79908942ee17532f9e))
* **oss:** point the sidebar help link at the community Discord in OSS mode [TH-7171] ([#1921](https://github.com/future-agi/future-agi/issues/1921)) ([4bca7c4](https://github.com/future-agi/future-agi/commit/4bca7c4c682ba2f503f81b85deb3a8434f344ee3))
* **oss:** restore preview gate and reason-aware CTA for capability denials ([#2010](https://github.com/future-agi/future-agi/issues/2010)) ([74212fc](https://github.com/future-agi/future-agi/commit/74212fc4787d8019025f40a28f39a8877e2b61c6))
* raise fi-collector gRPC recv cap to 16MiB and log size rejections ([a8778bf](https://github.com/future-agi/future-agi/commit/a8778bf598f27d62ef1ce943a229e885f32f10ba))
* **workbench:** open prompts whose message content is a string [TH-7260] ([#2063](https://github.com/future-agi/future-agi/issues/2063)) ([2bf0d79](https://github.com/future-agi/future-agi/commit/2bf0d79b772486b4246f192c5a1ea81093d2563d))

## [1.27.0](https://github.com/future-agi/future-agi/compare/v1.26.0...v1.27.0) (2026-08-10)


### Features

* **error-feed:** port the ee scanner and cluster-RCA PRs, and make the RCA read path deterministic ([f9d312a](https://github.com/future-agi/future-agi/commit/f9d312ae8b5355bbed9877fcf3bca4f97934c4e2))
* guard experiment CSV downloads ([#1883](https://github.com/future-agi/future-agi/issues/1883)) ([d39098c](https://github.com/future-agi/future-agi/commit/d39098c5338f5b5d443bc34576d95d470dac2d82))


### Bug Fixes

* **evals:** use snake_case eval_template_id in duplicate eval dialog ([#1775](https://github.com/future-agi/future-agi/issues/1775)) ([3491a3e](https://github.com/future-agi/future-agi/commit/3491a3ef0fc73ab0589e950a24d3e0ecaff439ca))
* **feed:** address review — accurate merge docstring, unlocked migration, honest title tests ([59b733c](https://github.com/future-agi/future-agi/commit/59b733c46a9d290d7c7fb87609527da233f40301))
* **feed:** honest cluster status, and never retire a trace whose scan did not run ([8e619f9](https://github.com/future-agi/future-agi/commit/8e619f9d20b5b0b42138bf45f388f653c6577736))
* **feed:** make failed cluster-RCA runs visible, survive socket death, and stop the Fix tab bouncing ([0876873](https://github.com/future-agi/future-agi/commit/087687342ac1492d14c1a389f054d8f64e1458bb))
* **frontend:** fall back to native audio on CORS-blocked playback ([#2022](https://github.com/future-agi/future-agi/issues/2022)) ([12981a2](https://github.com/future-agi/future-agi/commit/12981a2faabd9dfcbcd2071190afd2c5e0759dab))
* **frontend:** omit time for date-only dataset values ([#1772](https://github.com/future-agi/future-agi/issues/1772)) ([c69b4fc](https://github.com/future-agi/future-agi/commit/c69b4fc90cd863c9aa2e3077e1bd8d199c842454))
* **licensing:** restore cloud guard in EEFeatureMiddleware ([9623809](https://github.com/future-agi/future-agi/commit/9623809f42d7de742e8bffc75a03b4610aceb2cf))
* **licensing:** restore cloud guard in EEFeatureMiddleware ([92fb9bb](https://github.com/future-agi/future-agi/commit/92fb9bb05859030f244e676efa523819d0f6531b))
* **model-hub:** address review — create guard key, tooltip show prop, runtime catalog check, boolean swagger contract ([97a50fc](https://github.com/future-agi/future-agi/commit/97a50fc21cb538fe6303850722cb81b03bf8a1bf))
* **model-hub:** cap dataset-optimization list page size at 100 ([ac905c1](https://github.com/future-agi/future-agi/commit/ac905c1a86ff51aec53dabe949326d74743a11a3))
* **model-hub:** handle unavailable models — deprecated flag + block re-runs (TH-7425) ([bbb9898](https://github.com/future-agi/future-agi/commit/bbb9898f327552e6c53a9ebbfb12e8649509ff23))
* **model-hub:** seed default prompt labels on migrate (TH-7261) ([06f003d](https://github.com/future-agi/future-agi/commit/06f003d8504b15f73d2909b5292fd704810315d0))
* **oss-setup:** gate Continue on pre-flight results and apply the new setup copy [TH-7467] ([#2023](https://github.com/future-agi/future-agi/issues/2023)) ([8742885](https://github.com/future-agi/future-agi/commit/874288577ed4a847c17450e459a0ff82bcce9c21))

## [1.26.0](https://github.com/future-agi/future-agi/compare/v1.25.0...v1.26.0) (2026-08-07)


### Features

* **ee:** ship EE code in-repo behind license gating (TH-7256) ([c62c6be](https://github.com/future-agi/future-agi/commit/c62c6be305c461bc1d77d469854760d519e49bf8))


### Bug Fixes

* **accounts:** skip activate_account IP rate limit in OSS mode and add OSS-skip test coverage ([ac12a50](https://github.com/future-agi/future-agi/commit/ac12a50b4a9b1a4f51ae1d423b4e44933d6103e2))
* **accounts:** skip IP rate limiting in OSS mode ([872487e](https://github.com/future-agi/future-agi/commit/872487e6492b9081e928aed20e2b8a424c579a7f))
* **accounts:** skip IP rate limiting in OSS mode ([2e5cf01](https://github.com/future-agi/future-agi/commit/2e5cf016534e21bc242ed7e81e575366e133aeb1))
* **frontend:** sync row highlight with drawer arrow navigation ([253d5df](https://github.com/future-agi/future-agi/commit/253d5df9e2815ddb30f8d38c41cb7307cbd390a0))
* **frontend:** use snake_case dataset_id in HuggingFace import redirect ([09b4f8a](https://github.com/future-agi/future-agi/commit/09b4f8a9ecbed234d57154911ca270887357966d))
* **frontend:** use snake_case dataset_id in HuggingFace import redirect ([82ba8a3](https://github.com/future-agi/future-agi/commit/82ba8a3477b859ae46d19b064d43f3b105d155e8))
* **gateway:** point org config provider links at the real dashboard route [TH-7271] ([#1998](https://github.com/future-agi/future-agi/issues/1998)) ([fa85eec](https://github.com/future-agi/future-agi/commit/fa85eec711a2c421954b95934c880ff5e7260d60))
* **gating:** KB patch stays oss_baseline; reconcile agent-eval block test ([76c7c9c](https://github.com/future-agi/future-agi/commit/76c7c9c834bfe1b7d296151f1cecb05bb32141d3))
* **gating:** restore lost view gates and reconcile tests with two-tier design ([3ed7ea9](https://github.com/future-agi/future-agi/commit/3ed7ea9208ba4be50528d241c0358953fd1fb596))
* **usage:** restore deployment_telemetry_schema wire contract (ee parity) ([ea2c95c](https://github.com/future-agi/future-agi/commit/ea2c95cc8329926f2f7fe0312763aa66041d9f10))

## [1.25.0](https://github.com/future-agi/future-agi/compare/v1.24.3...v1.25.0) (2026-08-07)


### Features

* **annotations:** add View session action for trace/span queue items ([5b7d1a0](https://github.com/future-agi/future-agi/commit/5b7d1a09a06a2778696bc98bf6d80c494de68fd1))
* **frontend:** branded loading screens + click-to-map variable mapping ([#1847](https://github.com/future-agi/future-agi/issues/1847)) ([158acc5](https://github.com/future-agi/future-agi/commit/158acc5665cb6454fab89f32b46da21eacd66136))
* optimized eval-usage backfill script + seed NodeTemplates on migrate (TH-7012, TH-6727) ([7e79aa1](https://github.com/future-agi/future-agi/commit/7e79aa142d460ba3ca1ad009009e7f5d9bd131c0))
* **oss:** self-hosted first-run setup, browser signup and invite links [TH-7217] ([#1919](https://github.com/future-agi/future-agi/issues/1919)) ([772575e](https://github.com/future-agi/future-agi/commit/772575e15b71d9794aea0b77e5877c41ffc92ab2))


### Bug Fixes

* **evals:** show entitlement errors in-cell for OSS agent eval denials ([f843300](https://github.com/future-agi/future-agi/commit/f843300e4b39d3847db82284ed31d985c0c76262))
* **gateway:** use guardrail label for the configure modal title [TH-3989] ([#1885](https://github.com/future-agi/future-agi/issues/1885)) ([0711d79](https://github.com/future-agi/future-agi/commit/0711d79bb171aa988c69c699e573e4ca66aee992))
* **oss:** add dark-theme assets for agent scenario help modal [TH-7273] ([#1927](https://github.com/future-agi/future-agi/issues/1927)) ([66228d2](https://github.com/future-agi/future-agi/commit/66228d274dccf547dac9867403d8239a4994fe6f))
* **oss:** disable Imagine button in detail drawers on OSS ([#1907](https://github.com/future-agi/future-agi/issues/1907)) ([d37b4fe](https://github.com/future-agi/future-agi/commit/d37b4fe5e20d92f40c409554e7700afbcd818c5a))
* **oss:** make trace selection Actions button a filled toolbar pill [TH-7265] ([#1928](https://github.com/future-agi/future-agi/issues/1928)) ([391db7d](https://github.com/future-agi/future-agi/commit/391db7d564bf750693fd3b5a7ea54b440cf7511e))
* **oss:** require a model on every eval save, test and add [TH-7258] ([#1941](https://github.com/future-agi/future-agi/issues/1941)) ([0789638](https://github.com/future-agi/future-agi/commit/07896386ba7e747b3845cf54255b33762d1d7ca3))
* **oss:** size gateway key dialog inputs and stop browser autofill highlight [TH-7272] ([#1925](https://github.com/future-agi/future-agi/issues/1925)) ([b381a13](https://github.com/future-agi/future-agi/commit/b381a132c17130c39f22853be5dcdd28df555b04))
* **oss:** tint annotation label-type chips for dark theme [TH-7263] ([#1942](https://github.com/future-agi/future-agi/issues/1942)) ([ce59eac](https://github.com/future-agi/future-agi/commit/ce59eac769f71c00c09e8497d0a9717ebf4bf62c))
* **oss:** upgrade-gate cropping, upload button label, numeric label zero [TH-7282, TH-7253, TH-7268] ([#1937](https://github.com/future-agi/future-agi/issues/1937)) ([2b6420a](https://github.com/future-agi/future-agi/commit/2b6420a611850f41e0dadd23b1157008f2e851d4))

## [1.24.3](https://github.com/future-agi/future-agi/compare/v1.24.2...v1.24.3) (2026-08-05)


### Bug Fixes

* make tracer tests green in OSS lane and against test CH database ([ca3b5dc](https://github.com/future-agi/future-agi/commit/ca3b5dc53feeb82451bdbc15c1b438ee3db24f78))
* preserve plaintext trace input/output in detail read path ([ff5cd21](https://github.com/future-agi/future-agi/commit/ff5cd219dd8d44bfd47a560d93a08994577d4d8a))
* trace-detail drawer eval score by type (pass/fail + choices) ([95bc9a3](https://github.com/future-agi/future-agi/commit/95bc9a39b711c0206c06e98a0021244f53b4c646))

## [1.24.2](https://github.com/future-agi/future-agi/compare/v1.24.1...v1.24.2) (2026-08-04)


### Bug Fixes

* **backfill:** drop CH optimize-mirror path, document full-table sweep ([511866f](https://github.com/future-agi/future-agi/commit/511866fb19a739dfb56c3bebb34d2833c87a34d2))
* **model_hub:** harden convert and backfill vector-table commands ([2f32706](https://github.com/future-agi/future-agi/commit/2f32706b14143d23681b403fcd999583012a953c))
* **tests:** use has_ee and requires_ee marker instead of hand-rolled path checks ([deef725](https://github.com/future-agi/future-agi/commit/deef725ab55b97984aa05ad1c58732d9253bf91c))
* **tracer:** address Retell PR review comments ([b18f3ca](https://github.com/future-agi/future-agi/commit/b18f3ca1906639d785e711a9fd66899fdd4883bf))
* **tracer:** backfill blank EvalLogger status for legacy successes ([e4ed615](https://github.com/future-agi/future-agi/commit/e4ed615a6049be063e99c04805955a0686e72827))
* **tracer:** clarify numeric parse and cover null watermark ([baef86e](https://github.com/future-agi/future-agi/commit/baef86eb4d27ff082d0184c828e2d8571bf48963))
* **tracer:** migrate retell list-calls to v3 api ([4eeefa9](https://github.com/future-agi/future-agi/commit/4eeefa9ab2e116b9083bff796224ae636cbc7c09))
* **tracer:** restore provider fetch success log ([6529f78](https://github.com/future-agi/future-agi/commit/6529f783908af6eed7d9f0f54b22d64e7b2af6e0))

## [1.24.1](https://github.com/future-agi/future-agi/compare/v1.24.0...v1.24.1) (2026-08-03)


### Bug Fixes

* **agents:** create observability provider for bland agents ([993804d](https://github.com/future-agi/future-agi/commit/993804d20c7f98998efa02d8c0819c4a6811cee1))
* **agents:** create observability provider for bland agents ([e50a83b](https://github.com/future-agi/future-agi/commit/e50a83bb57e19ec54ecbfec6ae7784e72cee2712))
* **annotations:** address submit review — duplicate labels, counts, comments ([8150104](https://github.com/future-agi/future-agi/commit/8150104b204202859a23c22c3f55f1737fee1823))
* **annotations:** de-flake the assign query-count test ([e61c101](https://github.com/future-agi/future-agi/commit/e61c10157488d10b574f238e28b5227bf662f793))
* **annotations:** keep assign's lowest-pk assigned_to, per review ([2588e78](https://github.com/future-agi/future-agi/commit/2588e78841ab63e353f09e741d218a729b3b33cb))
* **eval-tasks:** window continuous tasks on arrival time, not start time ([b6a5258](https://github.com/future-agi/future-agi/commit/b6a5258251537ff083fc3ef9a9679f2485728e13))
* **eval-tasks:** window continuous tasks on arrival time, not start time ([8d29a60](https://github.com/future-agi/future-agi/commit/8d29a602f87e27c33e6055ff7736024ecde17142))
* **observe:** guard unparseable dates so one bad row can't crash the whole page (TH-7181) ([7b6503c](https://github.com/future-agi/future-agi/commit/7b6503c7c9f4c4afcd2533c7e657f9f68e6b9d33))
* **theme:** make dark mode readable across evals, traces and error feed ([#1884](https://github.com/future-agi/future-agi/issues/1884)) ([a683923](https://github.com/future-agi/future-agi/commit/a68392382226003c5bf17bf6160edf00da72cefb))


### Performance Improvements

* **annotations:** batch submit's per-label label read and score upsert ([385a810](https://github.com/future-agi/future-agi/commit/385a8102119820ddc23e0b0294505c41b5142c74))
* **annotations:** batch submit's per-label label read and score upsert ([e2a214f](https://github.com/future-agi/future-agi/commit/e2a214f75391a04db1bc667dce7d32bd850b012e))
* **annotations:** resolve assign's legacy FK in one query instead of per item ([d62fc89](https://github.com/future-agi/future-agi/commit/d62fc89aeb4df99613bfea3998955eb46444cf92))
* **annotations:** resolve assign's legacy FK in one query instead of per item ([98875f5](https://github.com/future-agi/future-agi/commit/98875f5175d6427cdea1fbb16e1055a190cb0079))

## [1.24.0](https://github.com/future-agi/future-agi/compare/v1.23.1...v1.24.0) (2026-07-30)


### Features

* **oss:** ungate optimization and knowledge base, gate Falcon AI at route ([#1868](https://github.com/future-agi/future-agi/issues/1868)) ([79aa5dd](https://github.com/future-agi/future-agi/commit/79aa5ddbc0dcd311a98b98e9dbb3525aa279ddeb))


### Bug Fixes

* **agentcc:** return 404 for cross-tenant actions ([4bf9ae8](https://github.com/future-agi/future-agi/commit/4bf9ae8f7842677c34bfcf03b8308d836acc1f18))
* **agentcc:** return 404 for cross-tenant actions ([4bf9ae8](https://github.com/future-agi/future-agi/commit/4bf9ae8f7842677c34bfcf03b8308d836acc1f18))
* **annotations:** address review on the source_preview backfill ([5f9cab0](https://github.com/future-agi/future-agi/commit/5f9cab089c77933eecf18074dbb46708b15084d7))
* **annotations:** tie the dedup key to the live spans ORDER BY ([ed31aa9](https://github.com/future-agi/future-agi/commit/ed31aa912a5346084327e8b152f83fb22e9377fe))
* **oss:** gate Turing models and Error Localization ([#1870](https://github.com/future-agi/future-agi/issues/1870)) ([525c07a](https://github.com/future-agi/future-agi/commit/525c07a3fbeeef35dd059999dbc4831a6a375ead))
* repair observe test suite drift and drop legacy CH-infra tests ([2e46bf3](https://github.com/future-agi/future-agi/commit/2e46bf30b634df8855da5c124997bf7e08895b76))
* **simulate:** [TH-7080] green simulate test suite in OSS mode (with and without ee/) ([a06de4a](https://github.com/future-agi/future-agi/commit/a06de4a3f2ca591e118bfb51512d0d3c96335236))
* **simulate:** guard scored choice rendering ([494e033](https://github.com/future-agi/future-agi/commit/494e033e1b76a3338580d5fb2602cb242ef6436e))
* **simulate:** match categorical KPI labels ([0e72711](https://github.com/future-agi/future-agi/commit/0e72711f3d093c46f1ffb722695f8e03144bb6a0))
* **simulate:** preserve configured KPI labels ([9c6451f](https://github.com/future-agi/future-agi/commit/9c6451feedbb7f23ae4ed869561551a5473c0f5d))
* **simulate:** render drawer choice lists ([88f2fdd](https://github.com/future-agi/future-agi/commit/88f2fdd5b5a7d441e8aa187c1c5bd7b3cff36bb3))
* **simulate:** render scored choice outputs ([9cb1c80](https://github.com/future-agi/future-agi/commit/9cb1c80a3f9c7944ecffbe5b90ff2430445d82b2))
* **simulate:** restore categorical KPI labels ([7845ad6](https://github.com/future-agi/future-agi/commit/7845ad67b41c9d70b9b51d9584fb4ac89661d40f))
* **simulate:** reuse scored choice readers ([689e375](https://github.com/future-agi/future-agi/commit/689e375533d43d0fe2f23b2d14fefb307f621025))
* **simulate:** skip malformed score outputs ([16857ca](https://github.com/future-agi/future-agi/commit/16857caa19a936e02928fc34e95e7ff9a90b2f9c))
* **simulate:** surface scored-choices dict-output evals in the KPI eval metrics ([6be9fc2](https://github.com/future-agi/future-agi/commit/6be9fc296876a057d4ce348e3d0c847608be9f16))
* **simulate:** validate scored choice payloads ([49cdfaf](https://github.com/future-agi/future-agi/commit/49cdfaf15f078fcf8a9c122177fc0c125a04d754))
* **storage:** pass region for GCS MinIO client ([86502c0](https://github.com/future-agi/future-agi/commit/86502c09c85f31b9cdc85ef574719cbbfb9c7a46))
* **storage:** pass region for GCS MinIO client ([5e94f2e](https://github.com/future-agi/future-agi/commit/5e94f2e9479ca56ad37ccd7f9fe189cd1472d8c7))
* **tracer-tests:** address observe-suite review feedback ([46dc3ac](https://github.com/future-agi/future-agi/commit/46dc3ac812c265122be6e97e19b5b0e336869694))
* **tracer:** avoid shadowing django settings in filter_values ([d9eb5ed](https://github.com/future-agi/future-agi/commit/d9eb5ed97da8c32dca50d5314cf19b6490c216dd))
* **workspaces:** dedupe /accounts/workspace/list/ behind one query key ([#1867](https://github.com/future-agi/future-agi/issues/1867)) ([16a2f9d](https://github.com/future-agi/future-agi/commit/16a2f9d6c863e6ce87106dc1716826ecfd920481))


### Performance Improvements

* **annotations:** annotate the review-thread lookup so the items grid stops querying per row ([d7fcbc9](https://github.com/future-agi/future-agi/commit/d7fcbc9377b2bda56c52c1a9bcd0dd986385a7c4))
* **annotations:** annotate the review-thread lookup so the items grid stops querying per row ([5999f97](https://github.com/future-agi/future-agi/commit/5999f97bd59f0dd995d3ef8bd4ef19710457fe38))
* **annotations:** batch bulk-review's per-item validation and writes ([71039af](https://github.com/future-agi/future-agi/commit/71039aff60ec43235f6112ce60c35ab6205951d9))
* **annotations:** batch bulk-review's per-item validation and writes ([bf1e352](https://github.com/future-agi/future-agi/commit/bf1e3528efb742eaa5c4e7d5810c1b80bed449ed))
* **annotations:** capture the item source preview so the grid stops reading ClickHouse ([f320a11](https://github.com/future-agi/future-agi/commit/f320a11ae56a7bbd7deb0c302dbf6128a344cfce))
* **annotations:** dedup span reads with LIMIT 1 BY instead of FINAL ([15790be](https://github.com/future-agi/future-agi/commit/15790be9e4ebe8a246a3d1b40d44e31b49f2214b))
* **annotations:** dedup span reads with LIMIT 1 BY instead of FINAL ([d705864](https://github.com/future-agi/future-agi/commit/d7058640c723d6fe5c6c7318356a51c49bcf34f3))
* **annotations:** make bulk-review flat — 11 queries at any batch size ([c2fa866](https://github.com/future-agi/future-agi/commit/c2fa8667f9386eb514fcd977a7568e3a02ff53d0))
* **tracer:** filter_values — fixed 7-day window, never-400, indexed search ([506a083](https://github.com/future-agi/future-agi/commit/506a08347e0b6f932d779d0db729d78dfcc155a1))
* **tracer:** hook up filter-value search in the UI, drop redundant lookups ([ad01db3](https://github.com/future-agi/future-agi/commit/ad01db358369195c865d0fb5e1453c09119bfc74))

## [1.23.1](https://github.com/future-agi/future-agi/compare/v1.23.0...v1.23.1) (2026-07-29)


### Bug Fixes

* **ci:** exempt release-please branches from branch-name check ([8ff6658](https://github.com/future-agi/future-agi/commit/8ff6658d3b029adc13a6d92789db237a7c238ad7))
* **release:** bump only GCP regions in deployment, not us/aws ([9a2635a](https://github.com/future-agi/future-agi/commit/9a2635a71b712db6db26ee55e5f5bf4ceb5cb463))
* **release:** bump only the active GCP regions, not decommissioned us/aws ([83b8b30](https://github.com/future-agi/future-agi/commit/83b8b30291c371f72b1f8a0fb9d3139e69e46e45))
* **release:** include serving (embedding) in the deployment bump ([3e2b644](https://github.com/future-agi/future-agi/commit/3e2b6449551868598ff035d6859188365a5c40e5))
* **simulate:** render scored choices eval labels instead of [object Object] ([#1854](https://github.com/future-agi/future-agi/issues/1854)) ([fe2b579](https://github.com/future-agi/future-agi/commit/fe2b57997f60336a529784d90ada0b18b7a7acc5))

## [1.23.0](https://github.com/future-agi/future-agi/compare/v1.22.76...v1.23.0) (2026-07-28)


### Features

* **model-hub:** add claude 5 and gemini 3.x catalog entries ([306c52e](https://github.com/future-agi/future-agi/commit/306c52efebe15267248331816c0bf01090c6bb4e))
* **model-hub:** add claude 5 and gemini 3.x catalog entries ([9b92a96](https://github.com/future-agi/future-agi/commit/9b92a96259bfde159e3360c18e4eaf103224412f))
* **model-hub:** add gemini 3 pro/flash base and image-gen entries ([e439da4](https://github.com/future-agi/future-agi/commit/e439da44f8667054bd215a6c4e7d732b90136eda))
* **models:** register Gemini 3.6 Flash + add pricing for the new models [TH-7193/TH-7195] ([#1818](https://github.com/future-agi/future-agi/issues/1818)) ([be7cc72](https://github.com/future-agi/future-agi/commit/be7cc72a947baacca2dcae9347dbb9fda9ba9ad7))
* **simulate:** add Bland.ai as an inbound voice provider ([08b40f3](https://github.com/future-agi/future-agi/commit/08b40f32e84743cd122066f7236d074561aa5b0c))
* **simulate:** support Bland as an outbound customer provider ([dfa9c72](https://github.com/future-agi/future-agi/commit/dfa9c720c89c868e3e079ce78a612cfd3ee5cd1e))


### Bug Fixes

* **derived-variables:** gate tolerant JSON parsers on structural chars (TH-6975) ([91c8caf](https://github.com/future-agi/future-agi/commit/91c8cafc1dc3dbe2f0e8e8ae7bf87bd7d2417c3d))
* **evals:** derive provider from model in CustomPromptEvaluator, guard call_llm on None provider ([000120f](https://github.com/future-agi/future-agi/commit/000120f792852293631752f217c09555d7deec38))
* **evals:** derive provider from model in CustomPromptEvaluator; guard call_llm on None provider ([ed8cbf6](https://github.com/future-agi/future-agi/commit/ed8cbf6684cea98cdbe9163699a389f219c385ce))
* **evals:** preserve typed/pasted JSON in eval Test Data editor ([#1727](https://github.com/future-agi/future-agi/issues/1727)) ([49c9457](https://github.com/future-agi/future-agi/commit/49c94575bd87a3638623056bb535762d4d1a2821))
* **observe:** reduce list page_size to 25 and trim load-time over-fetch (TH-7155) ([#1747](https://github.com/future-agi/future-agi/issues/1747)) ([4106d33](https://github.com/future-agi/future-agi/commit/4106d33f79f867eb238f1c0dd2aa8e28275a8bea))
* **simulate:** play combined-only voice recordings instead of spinning forever ([4ce647f](https://github.com/future-agi/future-agi/commit/4ce647f7eeb7520ce8e1787839fb30feeddc41f3))
* **test:** drop eslint-disable for a rule this config does not define ([577e07d](https://github.com/future-agi/future-agi/commit/577e07d051b9df0c6ce6696263aba54c8a6feacb))
* **TH-7128:** dataset test suite cleanup — 4 code fixes, 17 failures resolved, 143→64 test consolidation, 10 renames ([8b2271a](https://github.com/future-agi/future-agi/commit/8b2271a81a38caa07104d666bed066a7d785185f))
* **tracer:** scope voice call detail to the request org, prefer rehosted Bland recording ([e52081f](https://github.com/future-agi/future-agi/commit/e52081f4d4a23cd2a6b4a82c7d5e4c6a79413b79))
* **voice:** scope call detail to request org, play combined-only recordings, prefer rehosted Bland URL ([8714d05](https://github.com/future-agi/future-agi/commit/8714d05d353a39ca1c40d5d38869c57c2ac65eea))


### Performance Improvements

* **tracer:** add mapValues bloom indexes for span-attribute filters ([1aa78e5](https://github.com/future-agi/future-agi/commit/1aa78e5ef141d6814119fb74ea069fc53331532e))
* **tracer:** bound attr-filter membership subqueries to project + window ([4f75d61](https://github.com/future-agi/future-agi/commit/4f75d61103993508d5244dae63e3dedcb1151c36))
* **tracer:** scope attr-filter subqueries + mapValues bloom indexes ([a1f4c44](https://github.com/future-agi/future-agi/commit/a1f4c4495711039dd2268c2bc6274aa3a0b41de4))
* **tracer:** serve case-insensitive text filters from a lowered value bloom ([90d5b1a](https://github.com/future-agi/future-agi/commit/90d5b1a0fa2f5719023165547688e17a23b1c265))
