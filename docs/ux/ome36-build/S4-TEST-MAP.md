# §4 id → test map (mechanical)

Generated from the passing vitest JSON results at the build tip (one file per run) and the Phase 0 smoke receipt. A row with no tests is not covered: its surface was not migrated because the build stopped at the Phase 2A gate.

## L001

- unit: `recovery.test.js :: L001 serializes canonical upgrade from 200 reason including normalized aliases`
- unit: `recovery.test.js :: L001 serializes canonical upgrade from 409 reason with a masked message`
- unit: `recovery.test.js :: L001 serializes canonical upgrade from 503 reason with matching canonical message`
- unit: `recovery.test.js :: L001 serializes canonical upgrade from 409 canonical message with absent reason`
- unit: `recovery.test.js :: L001 serializes canonical upgrade from 503 canonical message with stock reason`
- unit: `recovery.test.js :: L001 serializes canonical maintenance from 200 reason including normalized aliases`
- unit: `recovery.test.js :: L001 serializes canonical maintenance from 409 reason with a masked message`
- unit: `recovery.test.js :: L001 serializes canonical maintenance from 503 reason with matching canonical message`
- unit: `recovery.test.js :: L001 serializes canonical maintenance from 409 canonical message with absent reason`
- unit: `recovery.test.js :: L001 serializes canonical maintenance from 503 canonical message with stock reason`
- unit: `recovery.test.js :: L001 serializes canonical plan from 200 reason including normalized aliases`
- unit: `recovery.test.js :: L001 serializes canonical plan from 409 reason with a masked message`
- unit: `recovery.test.js :: L001 serializes canonical plan from 503 reason with matching canonical message`
- unit: `recovery.test.js :: L001 serializes canonical plan from 409 canonical message with absent reason`
- unit: `recovery.test.js :: L001 serializes canonical plan from 503 canonical message with stock reason`
- unit: `recovery.test.js :: L001 serializes canonical artifact_store from 200 reason including normalized aliases`
- unit: `recovery.test.js :: L001 serializes canonical artifact_store from 409 reason with a masked message`
- unit: `recovery.test.js :: L001 serializes canonical artifact_store from 503 reason with matching canonical message`
- unit: `recovery.test.js :: L001 serializes canonical artifact_store from 409 canonical message with absent reason`
- unit: `recovery.test.js :: L001 serializes canonical artifact_store from 503 canonical message with stock reason`
- unit: `sandboxesRecoveryWire.test.js :: L001 preserves the upgrade family on 200 without passing through wire prose`
- unit: `sandboxesRecoveryWire.test.js :: L001 preserves the upgrade family on 409 without passing through wire prose`
- unit: `sandboxesRecoveryWire.test.js :: L001 preserves the upgrade family on 503 without passing through wire prose`
- unit: `sandboxesRecoveryWire.test.js :: L001 preserves the maintenance family on 200 without passing through wire prose`
- unit: `sandboxesRecoveryWire.test.js :: L001 preserves the maintenance family on 409 without passing through wire prose`
- unit: `sandboxesRecoveryWire.test.js :: L001 preserves the maintenance family on 503 without passing through wire prose`
- unit: `sandboxesRecoveryWire.test.js :: L001 preserves the plan family on 200 without passing through wire prose`
- unit: `sandboxesRecoveryWire.test.js :: L001 preserves the plan family on 409 without passing through wire prose`
- unit: `sandboxesRecoveryWire.test.js :: L001 preserves the plan family on 503 without passing through wire prose`
- unit: `sandboxesRecoveryWire.test.js :: L001 preserves the artifact_store family on 200 without passing through wire prose`
- unit: `sandboxesRecoveryWire.test.js :: L001 preserves the artifact_store family on 409 without passing through wire prose`
- unit: `sandboxesRecoveryWire.test.js :: L001 preserves the artifact_store family on 503 without passing through wire prose`

## L002

- none

## L003

- none

## L004

- unit: `recovery.test.js :: L004 names the deployment admin and exact upgrade change`
- unit: `recovery.test.js :: L004 names the deployment admin and exact maintenance change`
- unit: `recovery.test.js :: L004 names the deployment admin and exact plan change`
- unit: `recovery.test.js :: L004 names the deployment admin and exact artifact_store change`

## L005

- none

## L006

- none

## L007

- none

## L008

- none

## L009

- unit: `recovery.test.js :: L009 defines the workspace role in the upgrade forwarding sentence`

## L010

- none

## L011

- unit: `recovery.test.js :: L011 pairs the host explainer with an immediately available named handoff`

## L012

- unit: `recovery.test.js :: L012 shows the canonical upgrade diagnosis rather than repeating the heading`
- unit: `sandboxesRecoveryWire.test.js :: L012 classifies the normalized upgrade sentence from Settings caps only`

## L013

- unit: `recovery.test.js :: L013 gives only the exact next step after rechecking upgrade`
- unit: `recovery.test.js :: L013 gives only the exact next step after rechecking maintenance`
- unit: `recovery.test.js :: L013 gives only the exact next step after rechecking plan`
- unit: `recovery.test.js :: L013 gives only the exact next step after rechecking artifact_store`

## L014

- unit: `recovery.test.js :: L014 copies the upgrade sentence and precise forwarding request`

## L015

- unit: `recovery.test.js :: L015 uses two lines without repeating the upgrade diagnosis`
- unit: `recovery.test.js :: L015 uses two lines without repeating the host diagnosis`
- unit: `recovery.test.js :: L015 uses two lines without repeating the unexplained service response diagnosis`

## L016

- none

## L017

- none

## L018

- none

## L019

- none

## L020

- none

## L021

- none

## L022

- none

## L023

- none

## L024

- unit: `recovery.test.js :: L024 uses accepted UTC seconds for the scoped result and supporting draft`
- unit: `recovery.test.js :: L024 records a passive answer only before the first manual activation`

## L025

- none

## L026

- unit: `recovery.test.js :: L026 projects a slot-only offline failure (null retry seconds) for admin and member`
- unit: `recovery.test.js :: L026 projects a slot-only network failure (null retry seconds) for admin and member`
- unit: `recovery.test.js :: L026 projects a slot-only timeout failure (null retry seconds) for admin and member`
- unit: `recovery.test.js :: L026 projects a slot-only http-504 failure (null retry seconds) for admin and member`
- unit: `recovery.test.js :: L026 projects a slot-only signed-out failure (null retry seconds) for admin and member`
- unit: `recovery.test.js :: L026 projects a slot-only session-refused failure (null retry seconds) for admin and member`
- unit: `recovery.test.js :: L026 projects a slot-only sign-in-unconfirmed failure (null retry seconds) for admin and member`
- unit: `recovery.test.js :: L026 projects a slot-only session-unavailable failure (null retry seconds) for admin and member`
- unit: `recovery.test.js :: L026 projects a slot-only session-invalid failure (null retry seconds) for admin and member`
- unit: `recovery.test.js :: L026 projects a slot-only session-throttled failure (7 retry seconds) for admin and member`
- unit: `recovery.test.js :: L026 projects a slot-only session-throttled failure (1 retry seconds) for admin and member`
- unit: `recovery.test.js :: L026 projects a slot-only session-throttled failure (null retry seconds) for admin and member`
- unit: `recovery.test.js :: L026 projects a slot-only other failure (null retry seconds) for admin and member`
- unit: `recovery.test.js :: L026 uses the workspace fallback in an undefined session-refused mention`
- unit: `recoveryRead.test.js :: L026 keeps a paused check pending and clears it without a result on observer cancellation`
- unit: `recoveryRead.test.js :: L026 preserves the held refusal and publishes network as a failed read only`
- unit: `recoveryRead.test.js :: L026 preserves the held refusal and publishes timeout as a failed read only`
- unit: `recoveryRead.test.js :: L026 preserves the held refusal and publishes http-504 as a failed read only`
- unit: `recoveryRead.test.js :: L026 preserves the held refusal and publishes signed-out as a failed read only`
- unit: `recoveryRead.test.js :: L026 preserves the held refusal and publishes session-refused as a failed read only`
- unit: `sandboxesRecoveryWire.test.js :: L026 normalizes pre-read signed-out without a Sandboxes answer`
- unit: `sandboxesRecoveryWire.test.js :: L026 normalizes pre-read session-unavailable without a Sandboxes answer`
- unit: `sandboxesRecoveryWire.test.js :: L026 normalizes pre-read network without a Sandboxes answer`
- unit: `sandboxesRecoveryWire.test.js :: L026 normalizes pre-read session-invalid without a Sandboxes answer`
- unit: `sandboxesRecoveryWire.test.js :: L026 normalizes pre-read session-throttled without a Sandboxes answer`
- unit: `sandboxesRecoveryWire.test.js :: L026 an answered 504 is a http-504 failure, not a deployment marker`
- unit: `sandboxesRecoveryWire.test.js :: L026 an answered 502 is a timeout failure, not a deployment marker`
- unit: `sandboxesRecoveryWire.test.js :: L026 an answered 401 is a sign-in-unconfirmed failure, not a deployment marker`
- unit: `sandboxesRecoveryWire.test.js :: L026 only an answered role denial can be a possible Settings join denial`

## L027

- unit: `recoveryRead.test.js :: L027 keeps matching passive evidence at the manual time and retires it on change`

## L028

- none

## L029

- none

## L030

- none

## L031

- unit: `recovery.test.js :: L031 shows the exact host next step for HTTP 200 and absent wording`
- unit: `recovery.test.js :: L031 shows the exact host next step for HTTP 200 and blank wording`
- unit: `recovery.test.js :: L031 shows the exact host next step for HTTP 200 and stock wording`
- unit: `recovery.test.js :: L031 shows the exact host next step for HTTP 409 and absent wording`
- unit: `recovery.test.js :: L031 shows the exact host next step for HTTP 409 and blank wording`
- unit: `recovery.test.js :: L031 shows the exact host next step for HTTP 409 and stock wording`
- unit: `recovery.test.js :: L031 keeps the distinct guide return cue above a same-answer slot`

## L032

- unit: `recovery.test.js :: L032 names the workspace admin for a named workspace`
- unit: `recovery.test.js :: L032 names the workspace admin for a missing workspace name`

## L033

- unit: `recovery.test.js :: L033 gives the same distinct host diagnosis to members`

## L034

- unit: `recovery.test.js :: L034 supplies a discovery cue without inventing a contact or protected link`

## L035

- unit: `recovery.test.js :: L035 binds the exact visible host diagnosis to the clipboard`

## L036

- unit: `recovery.test.js :: L036 keeps to named requests and Check again for unrecognized caps reason`
- unit: `recovery.test.js :: L036 keeps to named requests and Check again for proxy boilerplate`
- unit: `recovery.test.js :: L036 keeps to named requests and Check again for stock with masked substantive message`
- unit: `recovery.test.js :: L036 keeps to named requests and Check again for unreadable reason with canonical message`
- unit: `recovery.test.js :: L036 keeps to named requests and Check again for unrecognized reason with canonical message`
- unit: `recovery.test.js :: L036 keeps to named requests and Check again for conflicting families`
- unit: `recovery.test.js :: L036 keeps the member host check outlined even while busy`

## L037

- none

## L038

- none

## L039

- none

## L040

- none

## L041

- none

## L042

- none

## L043

- none

## L044

- none

## L045

- unit: `recovery.test.js :: L045 publishes the stock-response status once and omits the stock message`
- unit: `sandboxesRecoveryWire.test.js :: L045 a stock 503 supplies status but no redacted message presence`

## L046

- none

## L047

- none

## L048

- none

## L049

- none

## L050

- none

## L051

- none

## L052

- none

## L053

- unit: `recovery.test.js :: L053 holds a busy same-record check for admin and settles it in the detail slot`
- unit: `recovery.test.js :: L053 holds a busy same-record check for member and settles it in the detail slot`
- unit: `recoveryRead.test.js :: L053 s6m checks only the selected record and ignores ancillary role-list answers`
- unit: `queriesRecovery.test.jsx :: L053 emits record-open only for a settled response for the requested record`
- unit: `sandboxesRecoveryWire.test.js :: L053 obtains deployment-off facts from the owning record GET`

## L054

- none

## L055

- none

## L056

- none

## L057

- none

## L058

- unit: `recovery.test.js :: L058 asks the workspace admin to forward a host repair rather than perform it`

## L059

- none

## L060

- none

## L061

- none

## L062

- none

## L063

- none

## L064

- none

## L065

- none

## L066

- none

## L067

- none

## L068

- none

## L069

- none

## L070

- none

## L071

- none

## L072

- none

## L073

- none

## L074

- none

## L075

- unit: `recovery.test.js :: L075 supplies a visible size refusal reason on the list`
- unit: `recovery.test.js :: L075 supplies a visible size refusal reason on the banner`
- unit: `recovery.test.js :: L075 supplies a visible size refusal reason on the drawer`
- unit: `recovery.test.js :: L075 supplies a visible template refusal reason on the list`
- unit: `recovery.test.js :: L075 supplies a visible template refusal reason on the banner`
- unit: `recovery.test.js :: L075 supplies a visible template refusal reason on the drawer`
- unit: `ListEntryGuard.test.jsx :: L075 the banner reason for the empty-list entry is visible without hover`

## L076

- none

## L077

- none

## L078

- none

## L079

- unit: `recovery.test.js :: L079 only proposes a verified net removal from a saved and removable offer`
- unit: `recovery.test.js :: L079 only proposes a verified net removal from a saved and locked offer`

## L080

- none

## L081

- none

## L082

- unit: `recovery.test.js :: L082 projects a timed list refusal from caps-only evidence after expected Settings denial`
- unit: `recoveryRead.test.js :: L082 accepts caps-only expected Settings denial only if member at settlement: true`
- unit: `recoveryRead.test.js :: L082 accepts caps-only expected Settings denial only if member at settlement: false`
- unit: `queriesRecovery.test.jsx :: L082 emits possible role denial only from the confirmed Settings response`
- unit: `queriesRecovery.test.jsx :: L082 preserves the checked list when the paired Settings leg settles as a role denial`

## L083

- unit: `recovery.test.js :: L083 keeps the refusal authoritative when a separate cap is also reached`

## L084

- none

## L085

- unit: `recovery.test.js :: L085 shows the timed same size refusal and one next step in the drawer`
- unit: `recovery.test.js :: L085 shows the timed same template refusal and one next step in the drawer`

## L086

- unit: `recovery.test.js :: L086 keeps a drawer refusal with a distinct http-504 slot`
- unit: `recovery.test.js :: L086 keeps a drawer refusal with a distinct network slot`

## L087

- unit: `recovery.test.js :: L087 returns only the active drawer recovery primary before refusal`
- unit: `recovery.test.js :: L087 returns only the active drawer recovery primary after refusal`

## L088

- unit: `recoveryRead.test.js :: L088 drops older manual success after a newer passive confirmation with equal material identity`
- unit: `recoveryRead.test.js :: L088 drops older manual success after a newer passive confirmation with changed material identity`
- unit: `recoveryRead.test.js :: L088 drops older manual failure after a newer passive confirmation with equal material identity`
- unit: `recoveryRead.test.js :: L088 drops older manual failure after a newer passive confirmation with changed material identity`
- unit: `queriesRecovery.test.jsx :: L088 adopts an enabled observer's exact Settings leg and never substitutes cached data`
- unit: `queriesRecovery.test.jsx :: L088 preserves a same-key transport barrier after observer cancellation`
- unit: `queriesRecovery.test.jsx :: L088 sends exactly one fresh Settings read after a same-key remount drains`
- unit: `queriesRecovery.test.jsx :: L088 keeps legacy replacement reads independent of the recovery registry`
- unit: `queriesRecovery.test.jsx :: L088 gives the first post-refusal check the fresh fetch after a queued refetch drains`
- unit: `queriesRecovery.test.jsx :: L088 exposes a paused logical ticket and adopts it without a second send`
- unit: `queriesRecovery.test.jsx :: L088 does not create a delayed observer send when a retiring key drains offline`

## L089

- unit: `recovery.test.js :: L089 preserves the draft from before a paired timeout`
- unit: `recoveryRead.test.js :: L089 a successful paired list GET cannot hide the drawer Settings timeout`

## L090

- unit: `recovery.test.js :: L090 keeps distinct structured measurements with their items and out of the next step`

## L091

- unit: `recovery.test.js :: L091 binds an accepted paired failure when list confirms and Settings times out`
- unit: `recovery.test.js :: L091 binds an accepted paired failure when list fails and Settings is cancelled`
- unit: `recoveryRead.test.js :: L091 settles a paired attempt with list failure and Settings cancellation`
- unit: `recoveryRead.test.js :: L091 settles a paired attempt with Settings failure and list cancellation`
- unit: `recoveryRead.test.js :: L091 settles a paired attempt with two real failures with Settings first`
- unit: `recoveryRead.test.js :: L091 settles a paired attempt with cancellation of both legs`

## L092

- unit: `recovery.test.js :: L092 keeps a changed result visible while a proven Settings action becomes primary`

## L093

- unit: `recovery.test.js :: L093 retains a proven workspace-excluded repair without a saved offer or protected link`
- unit: `recovery.test.js :: L093 uses the permission-only body without claiming a workspace role`
- unit: `queriesRecovery.test.jsx :: L093 accepts a proven explicit exclusion but not a prose-only or incompatible candidate`

## L094

- none

## L095

- unit: `recovery.test.js :: L095 never describes unchecked Large and XL as the saved offer`

## L096

- unit: `ListEntryGuard.test.jsx :: L096 the banner reason for the nonempty member list entry is visible without hover`

## L097

- none

## L098

- none

## L099

- unit: `recovery.test.js :: L099 separates confirmed item facts from withheld saved membership`
- unit: `recovery.test.js :: L099 separates confirmed item facts from known empty saved membership`
- unit: `recovery.test.js :: L099 separates confirmed item facts from independently proven saved membership`
- unit: `queriesRecovery.test.jsx :: L099 preserves typed catalog findings without raw clauses or saved names`

## L100

- none

## L101

- unit: `recoveryRead.test.js :: L101 s7c keeps one paired result publication when the drawer stays open`
- unit: `recoveryRead.test.js :: L101 s7c keeps one paired result publication when the drawer closes before settlement`

## L102

- none

## L103

- none

## L104

- unit: `recovery.test.js :: L104 preserves the exact missing-image cause across admin and member projections`

## L105

- none

## L106

- none

## L107

- none

## L108

- none

## L109

- none

## L110

- none

## L111

- unit: `recovery.test.js :: L111 omits saved template names when no stored membership is proved`
- unit: `recovery.test.js :: L111 requires saved fit evidence before using workspace-offer wording: fitting Medium`
- unit: `recovery.test.js :: L111 requires saved fit evidence before using workspace-offer wording: unavailable Medium`
- unit: `recovery.test.js :: L111 requires saved fit evidence before using workspace-offer wording: Medium with unknown availability`
- unit: `recovery.test.js :: L111 requires saved fit evidence before using workspace-offer wording: an unchecked Medium`
- unit: `recovery.test.js :: L111 requires saved fit evidence before using workspace-offer wording: a checked size absent from the catalog`
- unit: `recovery.test.js :: L111 requires saved fit evidence before using workspace-offer wording: unreadable membership`
- unit: `recovery.test.js :: L111 proves the saved fit mismatch when every checked size is below the minimum`
- unit: `queriesRecovery.test.jsx :: L111 reads checked IDs separately from saved counts and withholds denied membership`

## L112

- none

## L113

- none

## L114

- none

## L115

- none

## L116

- none

## L117

- none

## L118

- none

## L119

- none

## L120

- none

## L121

- none

## L122

- none

## L123

- none

## L124

- unit: `recovery.test.js :: L124 offers the different fitting Base template and targets Templates`

## L125

- none

## L126

- unit: `recovery.test.js :: L126 asks for the independently proven size change without exposing a Settings link`

## L127

- unit: `recovery.test.js :: L127 preserves the missing-image fact when the changed drawer body visibility is false`
- unit: `recovery.test.js :: L127 preserves the missing-image fact when the changed drawer body visibility is true`

## L128

- unit: `recovery.test.js :: L128 offers both verified changes from the list and targets Sizes first`
- unit: `recovery.test.js :: L128 offers both verified changes from the settings and targets Sizes first`
- unit: `recovery.test.js :: L128 offers both verified changes from the drawer and targets Sizes first`
- unit: `recovery.test.js :: L128 does not recommend a two-card edit with no net change`
- unit: `recovery.test.js :: L128 does not recommend a two-card edit with unknown fit`
- unit: `recovery.test.js :: L128 does not recommend a two-card edit with incompatible pair`
- unit: `recovery.test.js :: L128 does not recommend a two-card edit with invalid form`
- unit: `recovery.test.js :: L128 does not recommend a two-card edit with rejected save`
- unit: `recovery.test.js :: L128 does not recommend a two-card edit with unproved save`
- unit: `queriesRecovery.test.jsx :: L128 requires verified compatibility and validates the combined Settings save`
- unit: `queriesRecovery.test.jsx :: L128 does not use a caps-only candidate to bypass a known Settings rejection`

## L129

- unit: `recovery.test.js :: L129 uses the offered image blocker rather than a different unoffered template fit issue`
- unit: `recovery.test.js :: L129 diagnoses a checked missing image without treating an unchecked policy row as its cause`
- unit: `queriesRecovery.test.jsx :: L129 excludes an explicitly unoffered template from a scoped image finding`
- unit: `queriesRecovery.test.jsx :: L129 scopes a full-block subtype to the verified checked templates`

## L130

- unit: `recovery.test.js :: L130 lets a scoped hard marker dominate fitting saved Base on the list`
- unit: `recovery.test.js :: L130 lets a scoped hard marker dominate fitting saved Base on the drawer`
- unit: `recovery.test.js :: L130 lets a incomplete proof of full template block dominate fitting saved Base on the list`
- unit: `recovery.test.js :: L130 lets a incomplete proof of full template block dominate fitting saved Base on the drawer`
- unit: `recovery.test.js :: L130 lets a unknown hard marker dominate fitting saved Base on the list`
- unit: `recovery.test.js :: L130 lets a unknown hard marker dominate fitting saved Base on the drawer`
- unit: `recovery.test.js :: L130 never treats unknown fit as an admitted mixed pair`
- unit: `recovery.test.js :: L130 never treats incompatible fit as an admitted mixed pair`
- unit: `recovery.test.js :: L130 never treats invalid form as an admitted mixed pair`
- unit: `recovery.test.js :: L130 never treats different but excluded template as an admitted mixed pair`
- unit: `recovery.test.js :: L130 never treats unavailable saved template as an admitted mixed pair`
- unit: `recovery.test.js :: L130 does not blend a current ordinary list answer with retained mixed membership`
- unit: `recovery.test.js :: L130 prefers the size diagnosis when both mixed dimensions are equally proven`
- unit: `recovery.test.js :: L130 does not call a configured size runnable when the ordinary form is unverified`
- unit: `recovery.test.js :: L130 does not call a configured template runnable when the ordinary form is unverified`
- unit: `ListEntryGuard.test.jsx :: L130 a hard marker with fitting caps and saved Base cannot open from the empty list`
- unit: `ListEntryGuard.test.jsx :: L130 a hard marker with fitting caps and saved Base cannot open from the nonempty list`
- unit: `ListEntryGuard.test.jsx :: L130 a hard marker with fitting caps and saved Base cannot open from the nonempty with an unknown marker list`
- unit: `ListEntryGuard.test.jsx :: L130 a list with a null row cannot open the ordinary form`
- unit: `ListEntryGuard.test.jsx :: L130 a list with a non-string pausedAt cannot open the ordinary form`
- unit: `ListEntryGuard.test.jsx :: L130 a list with a non-string state cannot open the ordinary form`
- unit: `ListEntryGuard.test.jsx :: L130 a list with a non-string origin cannot open the ordinary form`
- unit: `ListEntryGuard.test.jsx :: L130 marker-free caps open the ordinary form without a Settings read`
- unit: `ListEntryGuard.test.jsx :: L130 marker-free caps cannot open the form at the known running limit`
- unit: `ListEntryGuard.test.jsx :: L130 a hard marker arriving after a valid open disables submit and keeps the draft`
- unit: `ListEntryGuard.test.jsx :: L130 incomplete caps still support the legacy member handoff after a denied Settings read`
- unit: `ListEntryGuard.test.jsx :: L130 the empty list blocks unverified entry without current caps`
- unit: `ListEntryGuard.test.jsx :: L130 the empty list blocks unverified entry with incomplete caps`
- unit: `ListEntryGuard.test.jsx :: L130 the empty list blocks unverified entry without an admitted choice`
- unit: `queriesRecovery.test.jsx :: L130 keeps ordinary image entry when the curated choices cannot run`
- unit: `queriesRecovery.test.jsx :: L130 does not mistake a checked template or hard marker for a new offer or admission`
- unit: `queriesRecovery.test.jsx :: L130 counts visible running rows and keeps absent or invalid counts distinct from zero`
- unit: `queriesRecovery.test.jsx :: L130 rejects an ambiguous list answer with a null row`
- unit: `queriesRecovery.test.jsx :: L130 rejects an ambiguous list answer with a non-object row`
- unit: `queriesRecovery.test.jsx :: L130 rejects an ambiguous list answer with an invalid row object`
- unit: `queriesRecovery.test.jsx :: L130 rejects an ambiguous list answer with missing rows`
- unit: `queriesRecovery.test.jsx :: L130 proves ordinary entry with valid custom limits and Medium absent`
- unit: `queriesRecovery.test.jsx :: L130 proves ordinary entry with valid custom limits and Medium present but not offered`
- unit: `sandboxesRecoveryWire.test.js :: L130 preserves a hard template marker and the legacy caps payload`

## L131

- unit: `recovery.test.js :: L131 generates a complete installation request without a disclosure interaction`

## L132

- none

## L133

- unit: `recovery.test.js :: L133 does not treat a fitting-looking form as an image-policy bypass of the hard marker`

## L134

- unit: `recovery.test.js :: L134 confines the unconfirmed older-version possibility to one diagnostic row`

## L135

- none

## L136

- none

## L137

- none

## L138

- unit: `recovery.test.js :: L138 serializes the exposed status and disclosed rows in catalogue order`
- unit: `sandboxesRecoveryWire.test.js :: L138 scopes 503 diagnostics to Settings with missing version metadata`
- unit: `sandboxesRecoveryWire.test.js :: L138 scopes 503 diagnostics to Settings with valid version metadata`
- unit: `sandboxesRecoveryWire.test.js :: L138 scopes 503 diagnostics to Settings with rejected version metadata`

## L139

- none

## L140

- unit: `recovery.test.js :: L140 gives the member only the observed status inside a forwarding request`

## L141

- unit: `recovery.test.js :: L141 shows unshareable message presence rather than prose and retains eligible Updates`
- unit: `sandboxesRecoveryWire.test.js :: L141 distinguishes a masked 503 message from the stock client copy`

## L142

- unit: `recovery.test.js :: L142 serializes the list slot using its supporting list read`
- unit: `recovery.test.js :: L142 serializes the settings slot using its supporting settings read`
- unit: `recovery.test.js :: L142 serializes the record slot using its supporting record read`
- unit: `recovery.test.js :: L142 serializes the creation slot using its supporting list read`

## L143

- unit: `recovery.test.js :: L143 removes ineligible Updates and its help from the initial snapshot only`
- unit: `recovery.test.js :: L143 removes ineligible Updates and its help from the pending snapshot only`
- unit: `recovery.test.js :: L143 removes ineligible Updates and its help from the completed snapshot only`

## L144

- unit: `recovery.test.js :: L144 replaces the held host with the current diagnostic and the changed slot`
- unit: `recovery.test.js :: L144 replaces the held missing image with the current diagnostic and the changed slot`
- unit: `recovery.test.js :: L144 does not invent a changed outcome on a first confirmation`
- unit: `recoveryRead.test.js :: L144 replaces held no-host facts and publishes the answered 503 with its matching result`
- unit: `queriesRecovery.test.jsx :: L144 distinguishes a real off answer, an invalid success, and cancellation`
- unit: `queriesRecovery.test.jsx :: L144 settles only after the existing retry and does not publish a previous cached answer`
- unit: `sandboxesRecoveryWire.test.js :: L144 distinguishes an answered replacement 503 from the previous stock 200`

## L145

- unit: `recovery.test.js :: L145 distinguishes accepted completion 1 in the same second without changing the draft`
- unit: `recovery.test.js :: L145 distinguishes accepted completion 2 in the same second without changing the draft`
- unit: `recovery.test.js :: L145 distinguishes accepted completion 3 in the same second without changing the draft`
- unit: `recovery.test.js :: L145 also distinguishes an accepted same-second slot failure`

## L146

- none

## L147

- unit: `recovery.test.js :: L147 replaces only the failed slot above the held list diagnostic`
- unit: `recovery.test.js :: L147 replaces only the failed slot above the held settings diagnostic`
- unit: `recoveryRead.test.js :: L147 a still-current failed manual check preserves the passive diagnostic and draft time`
- unit: `sandboxesRecoveryWire.test.js :: L147 a failed replacement send supplies no answer or diagnostics`

## L148

- none

## L149

- unit: `recovery.test.js :: L149 projects only safe response facts for stock`
- unit: `recovery.test.js :: L149 projects only safe response facts for absent with client fallback`
- unit: `recovery.test.js :: L149 projects only safe response facts for proxy boilerplate`
- unit: `recovery.test.js :: L149 projects only safe response facts for nonshareable text`
- unit: `recovery.test.js :: L149 projects only safe response facts for obsolete region pause`
- unit: `recovery.test.js :: L149 projects only safe response facts for malformed reason with canonical message`
- unit: `recovery.test.js :: L149 projects only safe response facts for conflicting families`
- unit: `sandboxesRecoveryWire.test.js :: L149 records the actual message slot for omitted text`
- unit: `sandboxesRecoveryWire.test.js :: L149 records the actual message slot for actual text matching the client fallback`
- unit: `sandboxesRecoveryWire.test.js :: L149 records the actual message slot for proxy boilerplate on a coded answer`
- unit: `sandboxesRecoveryWire.test.js :: L149 records the actual message slot for obsolete regional wording`
- unit: `sandboxesRecoveryWire.test.js :: L149 records the actual message slot for object message`
- unit: `sandboxesRecoveryWire.test.js :: L149 preserves legacy read error fields and sandboxMessage`

## L150

- none

## L151

- none

## L152

- none

## L153

- none

## L154

- none

## L155

- none

## L156

- unit: `recovery.test.js :: L156 keeps the policy-restriction title on list (list scope, list check) for admin`
- unit: `recovery.test.js :: L156 keeps the policy-restriction title on list (list scope, list check) for member`
- unit: `recovery.test.js :: L156 keeps the policy-restriction title on Settings (settings scope, settings check) for admin`
- unit: `recovery.test.js :: L156 keeps the policy-restriction title on Settings (settings scope, settings check) for member`
- unit: `recovery.test.js :: L156 keeps the policy-restriction title on drawer (list scope, creation check) for admin`
- unit: `recovery.test.js :: L156 keeps the policy-restriction title on drawer (list scope, creation check) for member`
- unit: `recovery.test.js :: L156 does not promote one checked policy blocker to the cause of a broader offer`

## L157

- none

## R2-COPY-SCOPED-READY

- unit: `recovery.test.js :: R2-COPY-SCOPED-READY names only the confirmed list scope`
- unit: `recovery.test.js :: R2-COPY-SCOPED-READY names only the confirmed settings scope`
- unit: `recovery.test.js :: R2-COPY-SCOPED-READY names only the confirmed record scope`
- unit: `recovery.test.js :: R2-COPY-SCOPED-READY names only the confirmed creation scope`
- unit: `recovery.test.js :: R2-COPY-SCOPED-READY does not claim creation readiness from no admitted pair`
- unit: `recovery.test.js :: R2-COPY-SCOPED-READY does not claim creation readiness from known cap`
- unit: `recovery.test.js :: R2-COPY-SCOPED-READY does not claim creation readiness from visible count below limit`
- unit: `recovery.test.js :: R2-COPY-SCOPED-READY retains only the list check for a Settings return`

## R2-COPY-C6-TITLE

- unit: `recovery.test.js :: R2-COPY-C6-TITLE picks the exact image limit title on the list`
- unit: `recovery.test.js :: R2-COPY-C6-TITLE picks the exact size fit title on the list`
- unit: `recovery.test.js :: R2-COPY-C6-TITLE picks the exact ambiguous block title on the list`
- unit: `recovery.test.js :: R2-COPY-C6-TITLE picks the exact image limit title on the Settings`
- unit: `recovery.test.js :: R2-COPY-C6-TITLE picks the exact size fit title on the Settings`
- unit: `recovery.test.js :: R2-COPY-C6-TITLE picks the exact ambiguous block title on the Settings`
- unit: `recovery.test.js :: R2-COPY-C6-TITLE picks the exact image limit title on the drawer`
- unit: `recovery.test.js :: R2-COPY-C6-TITLE picks the exact size fit title on the drawer`
- unit: `recovery.test.js :: R2-COPY-C6-TITLE picks the exact ambiguous block title on the drawer`

## R2-COPY-SETTINGS-CHANGE

- none

## S1-OFF-ENTRY

- none

## S2-GUIDE-READ

- none

## S3-MEMBER-JOURNEY

- none

## S4-COPY-OUTCOMES

- none

## S5-ROUTE-TRANSITION

- none

## S6-RECORD-OUTCOMES

- unit: `recoveryRead.test.js :: S6-RECORD-OUTCOMES distinguishes not-found on a manual record read`
- unit: `recoveryRead.test.js :: S6-RECORD-OUTCOMES distinguishes private on a manual record read`
- unit: `recoveryRead.test.js :: S6-RECORD-OUTCOMES distinguishes http-504 on a manual record read`
- unit: `sandboxesRecoveryWire.test.js :: S6-RECORD-OUTCOMES classifies answered 404 on the actual record route`
- unit: `sandboxesRecoveryWire.test.js :: S6-RECORD-OUTCOMES classifies route missing on the actual record route`
- unit: `sandboxesRecoveryWire.test.js :: S6-RECORD-OUTCOMES classifies path refused on the actual record route`
- unit: `sandboxesRecoveryWire.test.js :: S6-RECORD-OUTCOMES classifies creator-only view on the actual record route`
- unit: `sandboxesRecoveryWire.test.js :: S6-RECORD-OUTCOMES classifies creator-only mutation on the actual record route`
- unit: `sandboxesRecoveryWire.test.js :: S6-RECORD-OUTCOMES classifies generic denial on the actual record route`
- unit: `sandboxesRecoveryWire.test.js :: S6-RECORD-OUTCOMES a pre-read 403 cannot retire the record as private`

## S7-CAP-TRANSITION

- unit: `recovery.test.js :: S7-CAP-TRANSITION keeps the sizes diagnosis and fix across arrival and clearance of the cap`
- unit: `recovery.test.js :: S7-CAP-TRANSITION keeps the templates diagnosis and fix across arrival and clearance of the cap`
- unit: `recovery.test.js :: S7-CAP-TRANSITION uses the known maximum rather than the larger visible count`

## S8-DRAWER-FOCUS-POST

- none

## S9-ADMIN-TO-MEMBER

- none

## R2-FOCUS-KBD

- none

## R2-CLIPBOARD-FALLBACK

- none

## R2-SIGNIN-RESULT

- unit: `recovery.test.js :: R2-SIGNIN-RESULT keeps Sign in slot-only on list for admin`
- unit: `recovery.test.js :: R2-SIGNIN-RESULT keeps Sign in slot-only on settings for admin`
- unit: `recovery.test.js :: R2-SIGNIN-RESULT keeps Sign in slot-only on record for admin`
- unit: `recovery.test.js :: R2-SIGNIN-RESULT keeps Sign in slot-only on record for member`
- unit: `recovery.test.js :: R2-SIGNIN-RESULT keeps Sign in slot-only on list for Updates viewer`
- unit: `recovery.test.js :: R2-SIGNIN-RESULT keeps Sign in slot-only on list for member`
- unit: `recovery.test.js :: R2-SIGNIN-RESULT leaves the ordinary shell when signed-out precedes any confirmation`
- unit: `recovery.test.js :: R2-SIGNIN-RESULT leaves the ordinary shell when sign-in-unconfirmed precedes any confirmation`
- unit: `recovery.test.js :: R2-SIGNIN-RESULT leaves the ordinary shell when other precedes any confirmation`

## R2-C1-ADMIN-LINE

- none

## BS-ADMISSION-GATE

- none

## BS-READ-PRECEDENCE

- unit: `recoveryRead.test.js :: BS-READ-PRECEDENCE s2a shares list and staged offer work with manual first`
- unit: `recoveryRead.test.js :: BS-READ-PRECEDENCE s2a shares list and staged offer work with poll first`
- unit: `recoveryRead.test.js :: BS-READ-PRECEDENCE s2a shares list and staged offer work with paused poll first`
- unit: `recoveryRead.test.js :: BS-READ-PRECEDENCE s1s manual Settings confirmation survives a later paused passive attempt`
- unit: `recoveryRead.test.js :: BS-READ-PRECEDENCE s1s manual Settings confirmation survives a later failed passive attempt`
- unit: `recoveryRead.test.js :: BS-READ-PRECEDENCE rejects old-generation completions on a workspace switch`
- unit: `recoveryRead.test.js :: BS-READ-PRECEDENCE rejects old-generation completions on a record switch`
- unit: `recoveryRead.test.js :: BS-READ-PRECEDENCE a same-key return drains observer-cancelled transport with a same owner`
- unit: `recoveryRead.test.js :: BS-READ-PRECEDENCE a same-key return drains observer-cancelled transport with a replacement owner`
- unit: `recoveryRead.test.js :: BS-READ-PRECEDENCE navigation during a promoted block drain drops the queued read`

## BS-AUTH-REVOKE

- unit: `recovery.test.js :: BS-AUTH-REVOKE immediately reprojects held C3 after edit revocation with stale Updates flag false`
- unit: `recovery.test.js :: BS-AUTH-REVOKE immediately reprojects held C3 after edit revocation with stale Updates flag true`
- unit: `recovery.test.js :: BS-AUTH-REVOKE removes privileged offer names and an unproven destination from held C4`
- unit: `recovery.test.js :: BS-AUTH-REVOKE recomputes the held C6 subtype without privileged checked templates`

## BS-HARNESS-SMOKE

- browser: `PASS BS-HARNESS-SMOKE s1h-shell-light-1440-admin`
- browser: `PASS BS-HARNESS-SMOKE s1s-light-390-admin`
- browser: `PASS BS-HARNESS-SMOKE s1h-shell-light-1440-member`
- browser: `PASS BS-HARNESS-SMOKE s1s-light-390-member`
- browser: `PASS BS-HARNESS-SMOKE s1h-shell-dark-1440-admin`
- browser: `PASS BS-HARNESS-SMOKE s1s-dark-390-admin`
- browser: `PASS BS-HARNESS-SMOKE s1h-shell-dark-1440-member`
- browser: `PASS BS-HARNESS-SMOKE s1s-dark-390-member`
- browser: `PASS BS-HARNESS-SMOKE s6a-light-1440-admin own record answer with no list substitution`
- browser: `PASS BS-HARNESS-SMOKE s6m-light-1440-member own record answer with no list substitution`
- browser: `PASS BS-HARNESS-SMOKE s7c-valid-open-light-1440-admin`
- browser: `PASS BS-HARNESS-SMOKE clock-before-load`

## BS-RESOLVER-FROZEN

- unit: `recovery.test.js :: BS-RESOLVER-FROZEN returns every K1 field for host admin`
- unit: `recovery.test.js :: BS-RESOLVER-FROZEN returns every K1 field for host member`
- unit: `recovery.test.js :: BS-RESOLVER-FROZEN returns every K1 field for upgrade`
- unit: `recovery.test.js :: BS-RESOLVER-FROZEN returns every K1 field for service with Updates`
- unit: `recovery.test.js :: BS-RESOLVER-FROZEN returns every K1 field for size repair`
- unit: `recovery.test.js :: BS-RESOLVER-FROZEN returns every K1 field for mixed sizes`
- unit: `recovery.test.js :: BS-RESOLVER-FROZEN returns every K1 field for neutral`
- unit: `recovery.test.js :: BS-RESOLVER-FROZEN returns every K1 field for no answer`
- unit: `recovery.test.js :: BS-RESOLVER-FROZEN does not mutate or use the clock or network`
- unit: `recovery.test.js :: BS-RESOLVER-FROZEN terminal record not-found retires held recovery and the slot`
- unit: `recovery.test.js :: BS-RESOLVER-FROZEN terminal record private retires held recovery and the slot`
- unit: `recovery.test.js :: BS-RESOLVER-FROZEN record readiness is not replaced by list refusal evidence`
- unit: `recovery.test.js :: BS-RESOLVER-FROZEN matches scope and generation by value without blending snapshots`
- unit: `recovery.test.js :: BS-RESOLVER-FROZEN does not reuse a previous record on a different record id`
- unit: `recovery.test.js :: BS-RESOLVER-FROZEN retains a matching result through a later same-identity passive answer`
- unit: `sandboxesRecoveryWire.test.js :: BS-RESOLVER-FROZEN keeps stock caps reason evidence distinct`
- unit: `sandboxesRecoveryWire.test.js :: BS-RESOLVER-FROZEN keeps omitted caps reason evidence distinct`
- unit: `sandboxesRecoveryWire.test.js :: BS-RESOLVER-FROZEN keeps null caps reason evidence distinct`
- unit: `sandboxesRecoveryWire.test.js :: BS-RESOLVER-FROZEN keeps blank caps reason evidence distinct`
- unit: `sandboxesRecoveryWire.test.js :: BS-RESOLVER-FROZEN keeps obsolete region caps reason evidence distinct`
- unit: `sandboxesRecoveryWire.test.js :: BS-RESOLVER-FROZEN keeps stock prefix with extra prose caps reason evidence distinct`
- unit: `sandboxesRecoveryWire.test.js :: BS-RESOLVER-FROZEN keeps unreadable caps reason evidence distinct`
- unit: `sandboxesRecoveryWire.test.js :: BS-RESOLVER-FROZEN a coded 409 with both slots absent retains only stock or absent authority`
- unit: `sandboxesRecoveryWire.test.js :: BS-RESOLVER-FROZEN discards an earlier real 503 when remint fails with the same status`
- unit: `sandboxesRecoveryWire.test.js :: BS-RESOLVER-FROZEN uses the final sent 503 when the same-status retry does answer`
- unit: `sandboxesRecoveryWire.test.js :: BS-RESOLVER-FROZEN an unreadable 503 body does not prove typed off or absent slots`
- unit: `sandboxesRecoveryWire.test.js :: BS-RESOLVER-FROZEN preserves legacy record and create return shapes`

## BS-POST-DRAWER

- unit: `recovery.test.js :: BS-POST-DRAWER promotes a proven deployment-wide reason for admin on HTTP 409`
- unit: `recovery.test.js :: BS-POST-DRAWER promotes a proven deployment-wide reason for member on HTTP 409`
- unit: `recovery.test.js :: BS-POST-DRAWER promotes a proven deployment-wide reason for admin on HTTP 503`
- unit: `recovery.test.js :: BS-POST-DRAWER promotes a proven deployment-wide reason for member on HTTP 503`
- unit: `recovery.test.js :: BS-POST-DRAWER does not project a shared block for a local bare 503`
- unit: `recovery.test.js :: BS-POST-DRAWER does not project a shared block for a local network-on restriction`
- unit: `recovery.test.js :: BS-POST-DRAWER does not project a shared block for a local selected source failure`
- unit: `recovery.test.js :: BS-POST-DRAWER does not project a shared block for a local quota failure`
- unit: `recovery.test.js :: BS-POST-DRAWER does not project a shared block for a local validation failure`
- unit: `recovery.test.js :: BS-POST-DRAWER does not project a shared block for a local mint failure`
- unit: `recovery.test.js :: BS-POST-DRAWER does not project a shared block for a local transport failure`
- unit: `sandboxesRecoveryWire.test.js :: BS-POST-DRAWER keeps canonical reason in its proven POST scope`
- unit: `sandboxesRecoveryWire.test.js :: BS-POST-DRAWER keeps canonical message in its proven POST scope`
- unit: `sandboxesRecoveryWire.test.js :: BS-POST-DRAWER keeps bare service error in its proven POST scope`
- unit: `sandboxesRecoveryWire.test.js :: BS-POST-DRAWER keeps typed 503 without a cause in its proven POST scope`
- unit: `sandboxesRecoveryWire.test.js :: BS-POST-DRAWER keeps typed 409 with a stock reason in its proven POST scope`
- unit: `sandboxesRecoveryWire.test.js :: BS-POST-DRAWER keeps typed 409 with conflicting reasons in its proven POST scope`
- unit: `sandboxesRecoveryWire.test.js :: BS-POST-DRAWER keeps network-on-only failure in its proven POST scope`
- unit: `sandboxesRecoveryWire.test.js :: BS-POST-DRAWER keeps selected template refusal in its proven POST scope`

## BS-IMPORT-BOUNDARY

- none

## BS-EXTERNAL-FILES

- none

## COV-L158

- none

## COV-L159

- none

## COV-L160

- none

## COV-L161

- none

## COV-L162

- none

## COV-L163

- none

## COV-L164

- none

## COV-L165

- none

## COV-PARTIAL-LAST-CHECKED

- none

## COV-PARTIAL-ADMIN-NAME

- none

## COV-PARTIAL-DARK-CONTRAST

- none

## COV-PARTIAL-STATUS-503

- none

## COV-PARTIAL-UPDATES

- none

## COV-PARTIAL-SPINNER

- none

## COV-PARTIAL-FALCON

- none

## R3-B1-NO-CAP-PROOF

- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF scopes list readiness at a visible count of zero and max 1`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF scopes list readiness at a visible count of zero and max 10`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF permits admitted sizes at visible count zero and max 1 without claiming capacity`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF permits admitted sizes at visible count zero and max 10 without claiming capacity`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF permits admitted templates at visible count zero and max 1 without claiming capacity`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF permits admitted templates at visible count zero and max 10 without claiming capacity`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF keeps ordinary readiness for a member without independent sizes offer evidence`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF keeps ordinary readiness for a member without independent templates offer evidence`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF gives the same entry and timed result for independently proven sizes`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF gives the same entry and timed result for independently proven templates`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF disables mixed sizes entry when the count is unknown`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF disables mixed sizes entry when the limit is unknown`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF disables mixed sizes entry when the count and limit is unknown`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF disables mixed templates entry when the count is unknown`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF disables mixed templates entry when the limit is unknown`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF disables mixed templates entry when the count and limit is unknown`
- unit: `recovery.test.js :: R3-B1-NO-CAP-PROOF keeps ordinary list entry closed without a known visible count`
- unit: `queriesRecovery.test.jsx :: R3-B1-NO-CAP-PROOF keeps the visible count unknown with a non-object row`
- unit: `queriesRecovery.test.jsx :: R3-B1-NO-CAP-PROOF keeps the visible count unknown with a non-string state`
- unit: `queriesRecovery.test.jsx :: R3-B1-NO-CAP-PROOF keeps the visible count unknown with a non-string origin`
- unit: `queriesRecovery.test.jsx :: R3-B1-NO-CAP-PROOF keeps the visible count unknown with a missing origin`
- unit: `queriesRecovery.test.jsx :: R3-B1-NO-CAP-PROOF keeps the visible count unknown with an object pause timestamp`
- unit: `queriesRecovery.test.jsx :: R3-B1-NO-CAP-PROOF keeps the visible count unknown with a numeric pause timestamp`
- unit: `queriesRecovery.test.jsx :: R3-B1-NO-CAP-PROOF keeps the visible count unknown with an undefined pause timestamp`

## R3-B3-POST-CHECK

- unit: `recoveryRead.test.js :: R3-B3-POST-CHECK issues one fresh list GET after the promoted block drain (member: false, abort: false)`
- unit: `recoveryRead.test.js :: R3-B3-POST-CHECK issues one fresh list GET after the promoted block drain (member: true, abort: true)`

## R3-B4-CONFLICT

- unit: `sandboxesRecoveryWire.test.js :: R3-B4-CONFLICT keeps competing canonical families unconfirmed on 409`
- unit: `sandboxesRecoveryWire.test.js :: R3-B4-CONFLICT keeps competing canonical families unconfirmed on 503`

## R3-B4-STOCK-SUBSTANTIVE

- unit: `sandboxesRecoveryWire.test.js :: R3-B4-STOCK-SUBSTANTIVE declines stock inference on 409 with regional text`
- unit: `sandboxesRecoveryWire.test.js :: R3-B4-STOCK-SUBSTANTIVE declines stock inference on 503 with regional text`

## R3-B4-MESSAGE-FALLBACK

- unit: `sandboxesRecoveryWire.test.js :: R3-B4-MESSAGE-FALLBACK classifies 409 message with absent reason`
- unit: `sandboxesRecoveryWire.test.js :: R3-B4-MESSAGE-FALLBACK classifies 409 message with blank reason`
- unit: `sandboxesRecoveryWire.test.js :: R3-B4-MESSAGE-FALLBACK classifies 409 message with stock reason`
- unit: `sandboxesRecoveryWire.test.js :: R3-B4-MESSAGE-FALLBACK classifies 409 message behind a substantive reason`
- unit: `sandboxesRecoveryWire.test.js :: R3-B4-MESSAGE-FALLBACK classifies 409 message behind a nested reason object`
- unit: `sandboxesRecoveryWire.test.js :: R3-B4-MESSAGE-FALLBACK classifies 503 message with absent reason`
- unit: `sandboxesRecoveryWire.test.js :: R3-B4-MESSAGE-FALLBACK classifies 503 message with blank reason`
- unit: `sandboxesRecoveryWire.test.js :: R3-B4-MESSAGE-FALLBACK classifies 503 message with stock reason`
- unit: `sandboxesRecoveryWire.test.js :: R3-B4-MESSAGE-FALLBACK classifies 503 message behind a substantive reason`
- unit: `sandboxesRecoveryWire.test.js :: R3-B4-MESSAGE-FALLBACK classifies 503 message behind a nested reason object`
- unit: `sandboxesRecoveryWire.test.js :: R3-B4-MESSAGE-FALLBACK prefers a canonical reason to regional prose on 409`
- unit: `sandboxesRecoveryWire.test.js :: R3-B4-MESSAGE-FALLBACK prefers a canonical reason to regional prose on 503`

## R3-B5-REVOKED-BEFORE

- none

## R3-B5-REVOKED-PENDING

- none

## R3-B5-SWITCH-BEFORE

- none

## R3-B5-SWITCH-PENDING

- none

## R3-COPY-S8-TOO-BIG

- unit: `recovery.test.js :: R3-COPY-S8-TOO-BIG gives distinct same-answer guidance for size fit`
- unit: `recovery.test.js :: R3-COPY-S8-TOO-BIG gives distinct same-answer guidance for image limit`

## R3-GAP-S1-WIRE-CONFLICT

- unit: `sandboxesRecoveryWire.test.js :: R3-GAP-S1-WIRE-CONFLICT preserves conflict versus stock control on the list GET`
- unit: `sandboxesRecoveryWire.test.js :: R3-GAP-S1-WIRE-CONFLICT preserves conflict versus stock control on the settings GET`
- unit: `sandboxesRecoveryWire.test.js :: R3-GAP-S1-WIRE-CONFLICT preserves conflict versus stock control on the record GET`

## R3-GAP-S4-COPY-PAYLOAD-REPLACEMENT

- none

## R3-GAP-S5-READY-WITH-REFUSAL

- unit: `recovery.test.js :: R3-GAP-S5-READY-WITH-REFUSAL keeps the scoped Settings result alongside C4`

## R3-GAP-S6-OPENS-UNDER-HARD-REFUSAL

- none

## R3-GAP-S6-PASSIVE-TERMINAL-RETIREMENT

- unit: `recoveryRead.test.js :: R3-GAP-S6-PASSIVE-TERMINAL-RETIREMENT handles not-found without fabricating a timed result`
- unit: `recoveryRead.test.js :: R3-GAP-S6-PASSIVE-TERMINAL-RETIREMENT handles private without fabricating a timed result`
- unit: `recoveryRead.test.js :: R3-GAP-S6-PASSIVE-TERMINAL-RETIREMENT handles http-504 without fabricating a timed result`

## R3-GAP-S7-1

- none

## R3-GAP-S7-2

- none

## R3-GAP-S8-1

- unit: `recoveryRead.test.js :: R3-GAP-S8-1 rejects repeated activation during the drain and accepts only fresh readiness in the drawer`

## R3-GAP-S8-2

- none

## R3-GAP-S8-3

- none

## R3-GAP-S9-1

- unit: `recovery.test.js :: R3-GAP-S9-1 selects the diagnostic version variant for absent`
- unit: `recovery.test.js :: R3-GAP-S9-1 selects the diagnostic version variant for validated v1.2.3`
- unit: `recovery.test.js :: R3-GAP-S9-1 selects the diagnostic version variant for not/a/version rejected before projection`
