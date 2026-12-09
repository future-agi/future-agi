# OME-29 UX r7 walk (r8 harness, egress fence on)

- Product frontend: `729088038ea1743d80f359efa22f5ed324b51bd2` (items 1–5) on images built by `e2e/walks/rest/build-images.sh` from the r8 walk branch `283341a7` with that frontend checked out. The later commit `e2dd60c7` (email previews keep counts with extra fields; literal exact arguments; two more result-redaction cases) is not in these shots.
- Harness: r8 (`e2e/walks/rest/`), adapted only for the new wording, selectors and shot folder; the intercepted changed-arguments probe was removed. Delta: `walk-spec-delta.diff`. No fence, overlay, browser routing or Chromium flag was changed.
- Captures: 1440 light, 390 light and 1440 dark for each state (70 each, 210 PNGs; per-PNG sha256 in `SHA256SUMS.txt`). Synthetic values and loopback mock hosts only.
- Specs: steps 5, 6, 7, 8, 9, 10 and 11 passed. Steps 3–4 (`s34`) captured every state but failed its unchanged credential audit: each connected Connection summary shows the masked **API key** label with a last-four hint where the spec expects none — the same discrepancy r8 recorded; no unmasked value was detected.

## Egress fence (re-proved on this stack)

```text
$ docker exec futureagi-e2e-standalone-app-1 timeout 5 bash -c '</dev/tcp/192.0.2.1/443'
bash: connect: Network is unreachable
bash: line 1: /dev/tcp/192.0.2.1/443: Network is unreachable
probe_exit=1
walk-rest-egress-fence health=healthy
futureagi-e2e-standalone_walk-rest internal=true
```

## approval_mismatch, live

The live changed-arguments retry returned HTTP 200 with `approval_mismatch`, 0 vendor POSTs and 0 decision POSTs; the original request stayed pending. **The original card cannot show the mismatch**: neither the approvals API nor the tool-call API returns anything that links the refused retry to the original approval (the gateway does not persist the approval id on the refused call). `step06-mailgun-send-changed-retry-original-card-*` shows the real original card after the refusal; no response was intercepted or altered.

## A1 checks run live

- Two rapid Run presses: one browser POST to `test-mcp-tool`, one correlated mock GET (step 5).
- The gated send in Try a tool: Run disabled, 0 `test-mcp-tool` POSTs; Approve produced 0 vendor sends before the agent's ordinary retry and exactly 1 after it (step 6).
- The replay with an added `approved`/`decision` field was **not run** in this walk.

## OME-29 UX r7 walk notes: steps 3–4, Mailgun wrong/right key and replacement

Spec: e2e/walks/rest/specs/s34-mailgun-wrong-right-replace.spec.ts

Product frontend 729088038 on r8 harness 283341a7. Run started 2026-11-28T07:05:52.035Z.

- Step 3 / mailgun-wrong-key-typed: no readable drawer result view audited; credential-like field COUNT not applicable (not measured as zero).
- Step 3 wrong key: browser POST response HTTP **400** (connector_credential_rejected).
- Step 3 wrong key: visible refusal "Mailgun did not accept this API key. Check the key, or switch Region if your account is in the other one, and connect again. Switch to EU (api.eu.mailgun.net)".
- Step 3 / mailgun-wrong-key-refused, drawer alert 1: credential-like field COUNT **0** (expected 0); `API key` field label present: no; masked last-four hints 0; unmasked credential-like value detected: no.
- Step 3 after the wrong key: catalog server count 0 (expected 0).
- Step 4 right key: browser POST response HTTP **201**.
- Step 4 right key: visible connected alert "Connected to Mailgun. US region.".
- Step 4 / mailgun-connected, Connection summary: credential-like field COUNT **1** (expected 0); `API key` field label present: yes; masked last-four hints 1; unmasked credential-like value detected: no.
- Step 4 / mailgun-connected, drawer alert 1: credential-like field COUNT **0** (expected 0); `API key` field label present: no; masked last-four hints 0; unmasked credential-like value detected: no.
- Step 4 Replace form wording: "Replace credentials" / "The new key is checked with Mailgun before it replaces the stored one. The server and its tools stay as they are."; text buttons "Replace key" / "Cancel".
- Step 4 Replace form: US region prefilled yes.
- Step 4 / mailgun-replace-credentials, Connection summary: credential-like field COUNT **1** (expected 0); `API key` field label present: yes; masked last-four hints 1; unmasked credential-like value detected: no.
- Step 4 / mailgun-replace-credentials, drawer alert 1: credential-like field COUNT **0** (expected 0); `API key` field label present: no; masked last-four hints 0; unmasked credential-like value detected: no.
- Step 4 / mailgun-drawer-header-after-scroll, Connection summary: credential-like field COUNT **1** (expected 0); `API key` field label present: yes; masked last-four hints 1; unmasked credential-like value detected: no.
- Step 4 / mailgun-drawer-header-after-scroll, drawer alert 1: credential-like field COUNT **0** (expected 0); `API key` field label present: no; masked last-four hints 0; unmasked credential-like value detected: no.
- Step 4 pinned header (1440-light): drawer body scrollTop 0 → 1957 px; header bounding-box top 0.00 → 0.00 px (Δ 0.00 px). Pinned within 1 px: yes.
- Step 4 pinned header (390): drawer body scrollTop 0 → 2315 px; header bounding-box top 0.00 → 0.00 px (Δ 0.00 px). Pinned within 1 px: yes.
- Step 4 pinned header (dark): drawer body scrollTop 0 → 1957 px; header bounding-box top 0.00 → 0.00 px (Δ 0.00 px). Pinned within 1 px: yes.
- Step 4 wrong replacement key: browser PUT response HTTP **400** (connector_credential_rejected).
- Step 4 wrong replacement key: visible refusal "Mailgun did not accept this API key. Try another key, or switch Region if your account is in the other one. Switch to EU (api.eu.mailgun.net)".
- Step 4 / mailgun-replace-wrong-key-refused, Connection summary: credential-like field COUNT **1** (expected 0); `API key` field label present: yes; masked last-four hints 1; unmasked credential-like value detected: no.
- Step 4 / mailgun-replace-wrong-key-refused, drawer alert 1: credential-like field COUNT **0** (expected 0); `API key` field label present: no; masked last-four hints 0; unmasked credential-like value detected: no.
- Step 4 / mailgun-replace-wrong-key-refused, drawer alert 2: credential-like field COUNT **0** (expected 0); `API key` field label present: no; masked last-four hints 0; unmasked credential-like value detected: no.
- Step 4 after the wrong replacement key: catalog server count 1 (expected 1).
- Step 4 edit before retry: refusal visible before edit yes; alert copy after edit (none); aria-invalid false; clearing demonstrated yes.
- Step 4 / mailgun-replace-key-typed, Connection summary: credential-like field COUNT **1** (expected 0); `API key` field label present: yes; masked last-four hints 1; unmasked credential-like value detected: no.
- Step 4 / mailgun-replace-key-typed, drawer alert 1: credential-like field COUNT **0** (expected 0); `API key` field label present: no; masked last-four hints 0; unmasked credential-like value detected: no.
- Step 4 replacement retry: browser PUT response HTTP **200**.
- Step 4 replacement retry: visible success copy "Key replaced. Now ••••0000.".
- Step 4 / mailgun-key-replaced, Connection summary: credential-like field COUNT **1** (expected 0); `API key` field label present: yes; masked last-four hints 1; unmasked credential-like value detected: no.
- Step 4 / mailgun-key-replaced, drawer alert 1: credential-like field COUNT **0** (expected 0); `API key` field label present: no; masked last-four hints 1; unmasked credential-like value detected: no.

## OME-29 UX r7 walk notes: Step 5: Run a read tool

Spec: e2e/walks/rest/specs/s56-mailgun-read-tool.spec.ts

Product frontend 729088038 on r8 harness 283341a7. Run started 2026-11-28T07:06:48.894Z.

- list_domains: HTTP 200; see step05-mailgun-list-domains-result.
- list_domains desktop preview: credential-like fields shown = 0 (inspected 4 fields).
- list_domains mobile preview: credential-like fields shown = 0 (inspected 4 fields).
- list_domains raw result payload: credential-like fields shown = 0 (inspected 9 fields).
- list_domains raw result metadata: credential-like fields shown = 0 (inspected 6 fields).
- list_domains: Credential: None rows = 0.
- list_domains rapid double press (loopback response held until both clicks were dispatched): browser POSTs to test-mcp-tool = 1; vendor-mock GET entries for /v4/domains = 1 (matching this run’s unique search query); successful vendor responses with right synthetic auth = 1.
- get_domain: HTTP 200; see step05-mailgun-get-domain-result.
  - Domain and both DNS groups expanded; each DNS group had 1 item. Created at label keeps the created_at tooltip. See step05-mailgun-get-domain-expanded-groups.
- get_domain desktop preview: credential-like fields shown = 0 (inspected 20 fields).
- get_domain mobile preview: credential-like fields shown = 0 (inspected 20 fields).
- get_domain raw result payload: credential-like fields shown = 0 (inspected 17 fields).
- get_domain raw result metadata: credential-like fields shown = 0 (inspected 6 fields).
- get_domain: Credential: None rows = 0.
- get_domain single press: browser POSTs to test-mcp-tool = 1; vendor-mock GET entries for /v4/domains/mg.walk.example.test = 1; successful vendor responses with right synthetic auth = 1.
- Agent list_domains: offered=true; HTTP 200; isError=false; code=none; correlated vendor-mock GETs=1.

## OME-29 UX r7 walk notes: Step 6: Send asks before sending

Spec: e2e/walks/rest/specs/g3-approvals.spec.ts

Product frontend 729088038 on r8 harness 283341a7. Run started 2026-11-28T07:00:57.589Z.

- get_template (get_template): schema has exactly 1 optional argument (active); Active inline=true; Filters buttons=0; text fields=3. See step06-mailgun-single-optional.
- list_domains (list_domains): schema has 7 optional arguments; toggle=Filters (7); aria-expanded=false; Search visible before opening=false. See step06-mailgun-multiple-optional.
- Mailgun send gate: Needs approval=true; Run disabled=true; Go to Approvals href=/dashboard/gateway/mcp?tab=approvals. See step06-mailgun-send-try-a-tool.
- Followed the drawer link: landed at /dashboard/gateway/mcp?tab=approvals; approvals=0. Empty-state guidance links to Virtual servers. See step06-mailgun-send-approvals-link-landing.
- Disabled drawer send: 0 browser POSTs to test-mcp-tool during the click/link probe.
- decline case: mailgun/send_message HTTP 200; code=approval_required; approval=pending.
- Mailgun pending/decline: API leaves=["body.from","body.subject","body.text","body.to[0]","domain_name"]; reason=recorded.
- Mailgun decline action preview: credential-like fields shown = 0 (inspected 7 fields).
- Mailgun decline pending review: credential-like fields shown = 0 (inspected 5 fields).
- Mailgun deny action preview: credential-like fields shown = 0 (inspected 7 fields).
- Mailgun deny confirmation: credential-like fields shown = 0 (inspected 5 fields).
- Deny decision POST: HTTP 200.
- Mailgun denied arguments: credential-like fields shown = 0 (inspected 5 fields).
- Mailgun denied retry: HTTP 200; code=approval_mismatch; mock POSTs=0.
- approve case: mailgun/send_message HTTP 200; code=approval_required; approval=pending.
- Mailgun approve action preview: credential-like fields shown = 0 (inspected 7 fields).
- Mailgun approve pending review: credential-like fields shown = 0 (inspected 5 fields).
- Mailgun approve confirmation action preview: credential-like fields shown = 0 (inspected 7 fields).
- Mailgun approve confirmation: credential-like fields shown = 0 (inspected 5 fields).
- Approve decision POST: HTTP 200.
- Mailgun approved send summary: credential-like fields shown = 0 (inspected 5 fields).
- Approved card: argument rows=5; Approve buttons=0; vendor sends before agent retry=0. See step06-mailgun-send-2-approved.
- Approved Mailgun send retry: HTTP 200; mock POSTs=1.
- Used approval: {"outcome":"success","call_id":4,"has_mid":true}.
- Mailgun Used card: credential-like fields shown = 0 (inspected 6 fields).
- Tool calls approved send readable result: credential-like fields shown = 0 (inspected 4 fields).
- Tool calls approved send raw result: credential-like fields shown = 0 (inspected 2 fields).
- Tool calls approved send raw metadata: credential-like fields shown = 0 (inspected 7 fields).
- Original agent send(s) show Held for approval in MCP tools > Tool calls (2 rows visible). This is a call-approval state, not tool-definition quarantine.
- two-recipient case: mailjet/send_email HTTP 200; code=approval_required; approval=pending.
- Mailjet two-recipient request: API leaves=["body.Messages[0].From.Email","body.Messages[0].Subject","body.Messages[0].TextPart","body.Messages[0].To[0].Email","body.Messages[0].To[1].Email"]; see step06-mailjet-send-two-recipients.
- Mailjet two-recipient action preview: credential-like fields shown = 0 (inspected 6 fields).
  - Mailjet card rendered 5 leaves: ["body.Messages[0].From.Email","body.Messages[0].Subject","body.Messages[0].TextPart","body.Messages[0].To[0].Email","body.Messages[0].To[1].Email"].
- Mailjet two-recipient review: credential-like fields shown = 0 (inspected 5 fields).
- over-cap case: mailgun/send_message HTTP 200; code=approval_required; approval=pending.
- Over-cap send (3200 bytes in one field): {"reason":"recorded","over_limit":true,"approvable":false}.
  - Visible over-cap explanation=true; Approve buttons=0; Deny enabled=true. See step06-mailgun-send-over-cap.
- U+200B case: mailgun/send_message HTTP 200; code=approval_required; approval=pending.
- U+200B subject displayed as "\"a\\u200bb\""; raw U+200B in rendered summary=false. See step06-mailgun-send-zero-width.
- Mailgun escaped-value review: credential-like fields shown = 0 (inspected 5 fields).
- changed binding case: mailgun/send_message HTTP 200; code=approval_required; approval=pending.
- Mailgun opened change probe: credential-like fields shown = 0 (inspected 5 fields).
- Changed-arguments retry (live gateway): HTTP 200; code=approval_mismatch; original request status=pending; vendor POSTs=0.
- Mailgun original card after changed retry: credential-like fields shown = 0 (inspected 7 fields).
- The live mismatch cannot be shown on the original approval card: the APIs do not link the refused retry to the original row. The shot shows the real original pending card after the refusal; no responses were intercepted or altered.
  - Approval decision POSTs during challenge=0.
- concurrent decision case: mailgun/send_message HTTP 200; code=approval_required; approval=pending.
- Live concurrent decision while the dialog was open: returned status=denied; warning visible=true; Approve confirmation disabled=true; vendor sends=0. See step06-mailgun-send-concurrent-decision.
- Definition changes stay held for MCP tools > Tool revisions > Pending review under enforcing pinning. The fixed REST catalog + loopback vendor replay cannot change a tool definition. Observed: Pending review | No pending tool revisions.; no held definition fabricated or unpinned. See step06-tool-definition-review.

## OME-29 UX r7 walk notes: steps 7–8, Mailjet and ActiveCampaign

Spec: e2e/walks/rest/specs/s79-mailjet-activecampaign.spec.ts

Product frontend 729088038 on r8 harness 283341a7. Run started 2026-11-28T07:07:37.594Z.

## Step 7: mailjet-two-parts-asked

- Did: Opened Mailjet’s drawer without entering credentials.
- Saw: API key: {"shown":true,"type":"password","empty":true}; Secret key: {"shown":true,"type":"password","empty":true}; Connect disabled: true.
- Shot: step07-mailjet-two-parts-asked-1440-light.png, step07-mailjet-two-parts-asked-390.png, step07-mailjet-two-parts-asked-dark.png

## Step 7: mailjet-two-parts-filled

- Did: Entered the synthetic API key and Secret key without revealing either.
- Saw: Field types after filling: password, password; Connect enabled: true.
- Shot: step07-mailjet-two-parts-filled-1440-light.png, step07-mailjet-two-parts-filled-390.png, step07-mailjet-two-parts-filled-dark.png

## Step 7: mailjet-connected

- Did: Clicked Connect with both synthetic parts filled.
- Saw: Add HTTP 201; drawer alert: “Connected to Mailjet.”. Expected pair sent: true; authenticated loopback calls: 1/1.
- Shot: step07-mailjet-connected-1440-light.png, step07-mailjet-connected-390.png, step07-mailjet-connected-dark.png

## Step 7: mailjet-get-my-profile-result

- Did: Ran get_my_profile (Get the account profile) from Try a tool.
- Saw: Test tool HTTP 200; result status: “Result get_my_profile · 1 item Ran 3ms”; alert: “(not shown)”. Loopback GET /v3/REST/myprofile with matching synthetic credentials: HTTP 200. Expected preview values shown: Testville, NL, 0000, 1 Walk Street. Credential-like field count in the displayed result (name or value; raw/JSON disclosures closed): 1440-light: 0; 390: 0; dark: 0.
- Shot: step07-mailjet-get-my-profile-result-1440-light.png, step07-mailjet-get-my-profile-result-390.png, step07-mailjet-get-my-profile-result-dark.png

## Step 8: activecampaign-host-asked

- Did: Opened ActiveCampaign’s drawer and looked for the account’s API URL.
- Saw: API URL placeholder: “https://youraccount.api-us1.com”; help: “Your account's API URL from Settings, Developer, for example https://youraccount.api-us1.com. Only api-us1.com addresses are accepted.”.
- Shot: step08-activecampaign-host-asked-1440-light.png, step08-activecampaign-host-asked-390.png, step08-activecampaign-host-asked-dark.png

## Step 8: activecampaign-host-refused

- Did: Entered a synthetic key and https://walkco.example.test; tried Connect if enabled.
- Saw: aria-invalid=true; inline text: “Enter your own address under api-us1.com, such as https://youraccount.api-us1.com.”; Connect enabled and clicked; no add POST; catalog servers: 0.
- Shot: step08-activecampaign-host-refused-1440-light.png, step08-activecampaign-host-refused-390.png, step08-activecampaign-host-refused-dark.png

## Step 8: activecampaign-host-typed

- Did: Replaced the invalid host with the loopback-replayed ActiveCampaign account URL.
- Saw: https://walkco.api-us1.com; aria-invalid=false; help: “Your account's API URL from Settings, Developer, for example https://youraccount.api-us1.com. Only api-us1.com addresses are accepted.”; Connect enabled: true.
- Shot: step08-activecampaign-host-typed-1440-light.png, step08-activecampaign-host-typed-390.png, step08-activecampaign-host-typed-dark.png

## Step 8: activecampaign-connected

- Did: Clicked Connect with the valid account URL.
- Saw: Add HTTP 201; drawer alert: “Connected to ActiveCampaign. walkco.api-us1.com.”. Expected URL sent: true; authenticated loopback calls: 1/1.
- Shot: step08-activecampaign-connected-1440-light.png, step08-activecampaign-connected-390.png, step08-activecampaign-connected-dark.png

## Step 8: activecampaign-list-contacts-result

- Did: Ran List contacts from Try a tool.
- Saw: Test tool HTTP 200; result status: “Result list_contacts · 2 items Ran 3ms”; alert: “(not shown)”. Loopback GET /api/3/contacts with matching synthetic credentials: HTTP 200. Expected preview values shown: carol@walk.example.test, dave@walk.example.test. Credential-like field count in the displayed result (name or value; raw/JSON disclosures closed): 1440-light: 0; 390: 0; dark: 0.
- Shot: step08-activecampaign-list-contacts-result-1440-light.png, step08-activecampaign-list-contacts-result-390.png, step08-activecampaign-list-contacts-result-dark.png

## OME-29 UX r7 walk notes: step 9, Shopify shop host, GraphQL results and mutation approval

Spec: e2e/walks/rest/specs/s79-shopify.spec.ts

Product frontend 729088038 on r8 harness 283341a7. Run started 2026-11-28T07:08:40.620Z.

## Step 9: shopify-shop-host-asked

- Did: Opened Shopify’s drawer and looked at its required inputs.
- Saw: Shop domain placeholder: “https://your-store.myshopify.com”; token input type: password.
- Shot: step09-shopify-shop-host-asked-1440-light.png, step09-shopify-shop-host-asked-390.png, step09-shopify-shop-host-asked-dark.png

## Step 9: shopify-shop-host-refused

- Did: Entered a synthetic token and https://walk-store.example.test; tried Connect if enabled.
- Saw: aria-invalid=true; inline text: “Enter your own address under myshopify.com, such as https://your-store.myshopify.com.”; Connect enabled and clicked; no add POST; catalog servers: 0.
- Shot: step09-shopify-shop-host-refused-1440-light.png, step09-shopify-shop-host-refused-390.png, step09-shopify-shop-host-refused-dark.png

## Step 9: shopify-shop-host-typed

- Did: Replaced the invalid host with the loopback-replayed Shopify shop domain.
- Saw: https://walk-store.myshopify.com; aria-invalid=false; help: “your-store.myshopify.com, written as https://your-store.myshopify.com. Only myshopify.com addresses are accepted.”; Connect enabled: true.
- Shot: step09-shopify-shop-host-typed-1440-light.png, step09-shopify-shop-host-typed-390.png, step09-shopify-shop-host-typed-dark.png

## Step 9: shopify-connected

- Did: Clicked Connect with the valid shop domain.
- Saw: Add HTTP 201; drawer alert: “Connected to Shopify. walk-store.myshopify.com.”. Expected shop domain sent: true.
- Shot: step09-shopify-connected-1440-light.png, step09-shopify-connected-390.png, step09-shopify-connected-dark.png

## Step 9: shopify-query-try-a-tool

- Did: Selected Run a GraphQL query and entered a products-only read in the JSON arguments.
- Saw: JSON editor shown; Run enabled: true.
- Shot: step09-shopify-query-try-a-tool-1440-light.png, step09-shopify-query-try-a-tool-390.png, step09-shopify-query-try-a-tool-dark.png

## Step 9: shopify-query-result

- Did: Ran the products-only GraphQL query.
- Saw: Test tool HTTP 200; result status: “Result shopify_graphql_query · 2 items Ran 4ms”; alert: “(not shown)”. Mock GraphQL HTTP 200. “Ran” badge shown: true; readable items: Walk Hat=true, Walk Scarf=true. Credential-like field count in the displayed result (name or value; raw/JSON disclosures closed): 1440-light: 0; 390: 0; dark: 0.
- Shot: step09-shopify-query-result-1440-light.png, step09-shopify-query-result-390.png, step09-shopify-query-result-dark.png

## Step 9: shopify-query-partial-errors

- Did: Ran a GraphQL query for products and out-of-scope orders together.
- Saw: Test tool HTTP 200; result status: “Result shopify_graphql_query · 2 items Partly failed 4ms”; alert: “The query partly failed: Access denied for orders field. Required access: `read_orders` access scope. Grant the required scope in the app, then use Replace credentials to save an access token with that scope and run the query again.”. Mock GraphQL HTTP 200. “Partly failed” badge shown: true; readable items: Walk Hat=true, Walk Scarf=true. Mock GraphQL errors: 1. Gateway result preserved products + null orders + ACCESS_DENIED: true. Readable orders warning shown: true; warning and both rows visible in the same result: true. Next step: “Grant the required scope in the app, then use Replace credentials to save an access token with that scope and run the query again.”. Credential-like field count in the displayed result (name or value; raw/JSON disclosures closed): 1440-light: 0; 390: 0; dark: 0.
- Shot: step09-shopify-query-partial-errors-1440-light.png, step09-shopify-query-partial-errors-390.png, step09-shopify-query-partial-errors-dark.png

## Step 9: shopify-mutation-asks

- Did: Selected Run a GraphQL mutation in Try a tool; did not submit it here.
- Saw: Needs approval badge: true; Run disabled: true; Go to Approvals link: true; note: “This tool needs approval before it runs, so it can't be run from here. When an agent calls it, the call waits in Approvals. Go to Approvals”.
- Shot: step09-shopify-mutation-asks-1440-light.png, step09-shopify-mutation-asks-390.png, step09-shopify-mutation-asks-dark.png

- Shopify action preview: credential-like fields shown = 0 (inspected 1 fields).
- Shopify exact arguments: credential-like fields shown = 0 (inspected 1 fields).

## Step 9: shopify-mutation-pending-approval

- Did: Requested the mutation through the Shopify virtual server as an agent; opened Approvals without approving or denying.
- Saw: Gateway listed both tools: true; agent HTTP 200, code approval_required, approval pending. Loopback mutation count: 0. Card pending: true; review copy shown: true; exact body.query shown: true; Approve and Deny shown: true. Argument summary: “Create product 'Walk Mug' GraphQL document mutation { productCreate(product: {title: "Walk Mug"}) { product { id title } userErrors { message } } } Exact arguments See the full arguments in Tool calls”.
- Shot: step09-shopify-mutation-pending-approval-1440-light.png, step09-shopify-mutation-pending-approval-390.png, step09-shopify-mutation-pending-approval-dark.png

## OME-29 UX r7 walk notes: step 10, Mailgun disconnect

Spec: e2e/walks/rest/specs/s1011-mailgun-disconnect.spec.ts

Product frontend 729088038 on r8 harness 283341a7. Run started 2026-11-28T07:03:57.918Z.

- Before disconnect, the connection summary showed Mailgun connected in the US region.
- Before disconnect, the agent was offered mailgun\_\_list_domains.
- Disconnect DELETE: HTTP 200.
- The drawer showed Mailgun is not connected; DELETE removed the mailgun server.
- After disconnect attempt, the list filter showed Connected (0).
- Readable result views: not applicable to the disconnect dialog, drawer, or list (no tool result shown).
- After disconnect, agent discovery no longer offered mailgun\_\_list_domains.
- After disconnect, tools/call list_domains answered HTTP 404, isError true, refusal "-32600".

## OME-29 UX r7 walk notes: step 11, mobile and dark

Spec: e2e/walks/rest/specs/s1011-mobile-dark.spec.ts

Product frontend 729088038 on r8 harness 283341a7. Run started 2026-11-28T07:04:23.270Z.

- API connections successful: mailgun, mailjet, shopify, activecampaign.
- Connected list filter showed Connected (4).
- step11-connected-list-overview at 390x844: document scrollWidth 390px; drawer controls outside 0..390: none.
- step11-mailgun-connected-drawer: connection summary visible.
- step11-mailgun-connected-drawer at 390x844: document scrollWidth 390px; drawer controls outside 0..390: none.
- step11-mailjet-connected-drawer: connection summary visible.
- step11-mailjet-connected-drawer at 390x844: document scrollWidth 390px; drawer controls outside 0..390: none.
- step11-shopify-connected-drawer: connection summary visible.
- step11-shopify-connected-drawer at 390x844: document scrollWidth 390px; drawer controls outside 0..390: none.
- step11-activecampaign-connected-drawer: connection summary visible.
- step11-activecampaign-connected-drawer at 390x844: document scrollWidth 390px; drawer controls outside 0..390: none.
- Mailgun list_domains: HTTP 200; isError false; refusal none.
- shopify/shopify_graphql_mutation approval request: HTTP 200; refusal approval_required; approval status pending.
- shopify/shopify_graphql_mutation pending approval: recorded call 13, reason recorded.
- step11-approvals-tab: Pending approval card visible.
- Approvals action preview: credential-like field count = 0 (expected 0; 2 rendered fields/text entries inspected).
- Approvals readable arguments: credential-like field count = 0 (expected 0; 1 rendered fields/text entries inspected).
- step11-approvals-tab at 390x844: document scrollWidth 390px; drawer controls outside 0..390: none.
- step11-mobile-section-picker at 390x844: menu open, Approvals option Approvals (1 pending), displayed pending count 1. Expected a non-zero count.
- step11-mobile-section-picker at 1440: light and dark show the corresponding desktop tabs; the Section picker is mobile-only.
- step11-tool-calls-tab: 2 calls shown.
- step11-tool-calls-tab: 1440px light, Outcome column width = 160px (expected >= 160px).
- step11-tool-calls-tab at 390x844: document scrollWidth 390px; drawer controls outside 0..390: none.
- step11-tool-call-detail: Held for approval - not run chip visible; Developer details collapsed; live record shows 0 Review approval links.
- step11-tool-call-detail stored Arguments: credential-like field count = 0 (expected 0; 1 rendered fields/text entries inspected).
- step11-tool-call-detail readable Result: No result was recorded.; credential-like field count not applicable.
- step11-tool-call-mailgun-read-result stored Arguments: credential-like field count = 0 (expected 0; 1 rendered fields/text entries inspected).
- step11-tool-call-mailgun-read-result readable Result: credential-like field count = 0 (expected 0; 2 rendered fields/text entries inspected).
