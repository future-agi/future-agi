import { randomUUID } from "node:crypto";
import { test, expect } from "../../lib/scope-actors";
import type { ScopeActor } from "../../lib/scope-actors";
import { E2E } from "../../lib/env";
import { flowAnnotation } from "../../lib/flow-meta";

// Harness gap (outbound-webhook-receiver): the stack has no receiver the
// backend may send to. Registration and every send resolve the host and refuse
// any non-public address (tfc/utils/webhook_delivery.py:_destination, through
// tfc/utils/ssrf_guard.py:_resolve_pinned_ip), and nothing in
// model_hub/services/skills_hub/events or e2e/stack overrides that. So receipt,
// the signature and the body a receiver sees are not asserted here;
// model_hub/tests/skills_hub/test_webhooks_delivery.py covers signing and
// sending against a patched transport. The flow stops at the delivery row the
// label move records.
//
// Residual egress, acknowledged and owned by this harness gap until the stack
// has a receiver the SSRF guard accepts: the endpoint must be on when the label
// moves, and the deliver-skills-webhooks schedule
// (tfc/temporal/schedules/model_hub.py, every 15 s on tasks_l, which the E2E
// worker serves) can claim the row before the flow turns the endpoint off. The
// flow keeps that window to one API read between the label PUT and the
// disabling PATCH. A send inside it opens TCP and TLS to ORIGIN, and
// tfc/utils/ssrf_guard.py:_open_pinned_pool requires a certificate valid for
// the IP literal (CERT_REQUIRED, assert_hostname), so the signed body leaves
// only if that host presents one. If it then answers 2xx the delivery ends
// succeeded and the cancelled check fails: that failure is this gap, not a
// product fault.
//
// Integration-only: the page renders only once the generated API contract
// (api_contracts/openapi/swagger.json, frontend api-surface.generated.js) lists
// the webhook routes (frontend/src/api/skills/webhooks.js:webhooksReady).

// frontend/src/routes/paths.js:paths.dashboard.skills.webhooks
const WEBHOOKS_PAGE = "/dashboard/skills/webhooks";
// frontend/src/routes/paths.js:paths.dashboard.skills.root
const LIBRARY = "/dashboard/skills";
// model_hub/urls_skills_hub.py (mounted at /model-hub/skills/).
const SKILLS = "/model-hub/skills/";
// model_hub/urls_skills_webhooks.py:skills-webhooks; skills-webhook and
// skills-webhook-deliveries are <endpoint_id>/ and <endpoint_id>/deliveries/.
const WEBHOOKS = "/model-hub/skills/webhooks/";
// model_hub/services/skills_hub/events/outbox.py:LABEL_MOVED
const LABEL_MOVED = "skill.label.moved";
// model_hub/services/skills_hub/events/signing.py:SECRET_PREFIX
const SECRET_PREFIX = "whsec_";
// tfc/utils/webhook_delivery.py:validate_webhook_url resolves the host while
// registering. An IP literal needs no DNS in the stack, and this public address
// is the one e2e/flows/alerts/webhook-configuration.spec.ts already configures.
// See the residual egress note above for the send it can receive.
const ORIGIN = "https://93.184.216.34";
// model_hub/serializers/skills_hub_webhooks.py:DELIVERY_STATUSES an enabled
// endpoint's row holds before an outcome; a failed attempt that will be retried
// goes back to pending (delivery.py:_record_failure). failed is terminal after
// MAX_ATTEMPTS and is never cancelled (endpoints.py:_update_endpoint_locked),
// so it is not accepted here.
const RECORDED = ["pending", "in_flight"];
// model_hub/services/skills_hub/events/endpoints.py:require_webhook_admin
const FORBIDDEN = "webhook_operation_forbidden";
// SkillsWebhooksPage.jsx:AdminOnlyNotice and the contract-gated notice.
const ADMIN_ONLY = "Only workspace or organization admins can manage webhooks";
const UNAVAILABLE = "Webhooks aren't available in this workspace yet";
// SkillsWorkspaceLayout.jsx:SkillsNavigation `more`; the allowance entry needs
// only an enabled scope and the contracted spend-policy route, not a role.
const ALLOWANCE = "Workspace allowance";
// e2e/README.md UI_READY: one browser action's (or one short chain on one page
// load's) first-paint budget, used for both the expects and the step. Not CDC:
// every write below is acknowledged before it is read.
const UI_READY = 60_000;

type Envelope<T> = { status: boolean; result: T };
// model_hub/serializers/skills_hub_webhooks.py:WebhookEndpointOut
type Endpoint = {
  id: string;
  url_display: string;
  url_redacted: boolean;
  description: string;
  event_types: string[];
  enabled: boolean;
  disabled_at: string | null;
  revision: number;
  secret_hint: string;
};
// model_hub/serializers/skills_hub_webhooks.py:WebhookEndpointCreated
type Created = {
  endpoint: Endpoint;
  secret: string | null;
  secret_available: boolean;
};
// model_hub/serializers/skills_hub_webhooks.py:WebhookDeliveryOut
type Delivery = {
  id: string;
  event_type: string;
  skill_id: string | null;
  label: string | null;
  status: string;
  attempts: number;
};
type Page<T> = { results: T[]; count: number };
// model_hub/serializers/skills_hub.py:LabelSummary
type Label = { name: string; version: number };
type Detail = { id: string; release_revision: number };
type Refusal = { code?: string };

test(
  "SKILLS-E2E-121: a workspace admin manages skill webhook endpoints and a label move records a delivery",
  {
    tag: ["@flow"],
    annotation: flowAnnotation({
      id: "SKILLS-E2E-121",
      area: "skills",
      userGoal:
        "A workspace admin adds an HTTPS webhook endpoint in Skills settings, sees its signing secret once, sees a label move recorded as a delivery and turns the endpoint off, while a workspace member can neither open nor call the settings. Receipt by a real receiver is not claimed: the stack has no outbound webhook receiver",
      steps: [
        "publish a skill without labels as the admin",
        "open Skills, then More, then Webhooks, in an empty workspace",
        "fill the add-webhook form with an HTTPS URL and a description",
        "add the endpoint and read the signing secret the dialog shows once",
        "see the endpoint listed by origin, on, with its secret hint and no secret",
        "open a new add dialog and find no secret in it",
        "move a minted label on the skill through the API",
        "turn the endpoint off and see it off",
        "open Recent deliveries and see the label-move row cancelled",
        "as a workspace member, see only the admin notice on the webhooks page",
        "as a workspace member, find no Webhooks entry under More",
      ],
      backendChecks: [
        "create returns 201 with a one-time whsec_ secret, private no-store caching, the origin only and revision 1",
        "after create, the endpoint list and the page carry the secret hint but never the secret or the URL path",
        "the label move records exactly one skill.label.moved delivery for the endpoint with the minted label and skill, pending or in flight while the endpoint is on",
        "turning the endpoint off sends the loaded revision, stores enabled=false at revision 2 with disabled_at, and the delivery ends cancelled",
        "a workspace member gets 403 on list, create, update and deliveries, and the endpoint is unchanged",
      ],
    }),
  },
  async ({ browser, request, scopeActors }, testInfo) => {
    // Thirteen 60 s steps, one 120 s step, and 60 s for provisioning and the
    // seed publish.
    test.setTimeout(13 * UI_READY + 2 * UI_READY + UI_READY);
    const admin = scopeActors.ownerA;
    const member = scopeActors.member;
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const name = `e2e-webhooks-${suffix}`;
    // model_hub/services/skills_hub/limits.py:LABEL_RE; not a protected label.
    const label = `moved-${Date.now().toString(36)}`;
    // A token that appears nowhere else, so a rendered or returned path is
    // caught; the description is `name`, not this.
    const pathToken = randomUUID();
    const receiverPath = `/hook-${pathToken}`;
    const leaks = (text: string) =>
      [SECRET_PREFIX, pathToken].filter((value) => text.includes(value));
    const deliveriesPath = (id: string) => `${WEBHOOKS}${id}/deliveries/`;
    const api = async <T>(
      actor: ScopeActor,
      method: string,
      path: string,
      data?: unknown,
    ): Promise<T> => {
      const response = await request.fetch(`${E2E.apiUrl}${path}`, {
        method,
        data,
        headers: {
          ...scopeActors.headers(actor),
          "Idempotency-Key": randomUUID(),
        },
      });
      expect(response.ok(), `${method} ${path}: ${response.status()}`).toBe(
        true,
      );
      return ((await response.json()) as Envelope<T>).result;
    };

    // PushRequest: the skill exists before any endpoint, so its publish
    // enqueues nothing.
    const seeded = await api<{
      skill: { id: string };
      version: { number: number };
    }>(admin, "POST", `${SKILLS}publish/`, {
      files: [
        {
          path: "SKILL.md",
          content: `---\nname: ${name}\ndescription: Use when answering a synthetic refund question for the webhook settings flow.\n---\nRefund policy v1.\n`,
        },
      ],
      labels: [],
      expected_release_revision: 0,
      acknowledge_warnings: true,
    });
    const skillId = seeded.skill.id;
    expect(seeded.version.number).toBe(1);
    await testInfo.attach("webhook-fixture", {
      contentType: "application/json",
      body: JSON.stringify({
        skillId,
        name,
        label,
        origin: ORIGIN,
        organizationId: admin.organizationId,
        workspaceId: admin.workspaceId,
      }),
    });

    const context = await scopeActors.openContext(browser, admin);
    const page = await context.newPage();
    await page.setViewportSize({ width: 1440, height: 900 });
    page.setDefaultTimeout(UI_READY);
    const toggle = page.getByLabel(`Send events to ${ORIGIN}`, { exact: true });
    const dialog = page.getByRole("dialog");
    const submit = dialog.getByRole("button", {
      name: "Add webhook",
      exact: true,
    });
    let endpoint: Endpoint | undefined;
    let secret = "";

    try {
      await test.step(
        "Open Skills in an empty workspace",
        async () => {
          const before = await api<Page<Endpoint>>(admin, "GET", WEBHOOKS);
          expect(before.count).toBe(0);
          await page.goto(LIBRARY, { waitUntil: "domcontentloaded" });
          await expect(
            page.getByRole("heading", { name: "Skills", exact: true }),
          ).toBeVisible({ timeout: UI_READY });
        },
        { timeout: UI_READY },
      );

      await test.step(
        "Open Webhooks from the More menu",
        async () => {
          await page
            .getByRole("button", { name: "More Skills pages", exact: true })
            .click();
          await page
            .getByRole("menuitem", { name: "Webhooks", exact: true })
            .click();
          await expect(page).toHaveURL(new RegExp(`${WEBHOOKS_PAGE}$`), {
            timeout: UI_READY,
          });
          await expect(
            page.getByRole("heading", { name: "Webhooks", exact: true }),
          ).toBeVisible({ timeout: UI_READY });
          const empty = page.getByText(
            "No webhooks yet. Add one to receive skill events.",
            { exact: true },
          );
          const unavailable = page.getByRole("heading", { name: UNAVAILABLE });
          await expect(empty.or(unavailable)).toBeVisible({
            timeout: UI_READY,
          });
          await expect(
            unavailable,
            "the generated API contract lists the webhook routes",
          ).toHaveCount(0);
          await expect(empty).toBeVisible();
        },
        { timeout: UI_READY },
      );

      await test.step(
        "Fill the add-webhook form",
        async () => {
          await page
            .getByRole("button", { name: "Add webhook", exact: true })
            .click();
          await expect(submit).toBeDisabled({ timeout: UI_READY });
          await dialog
            .getByRole("textbox", { name: /^Endpoint URL/ })
            .fill(`${ORIGIN}${receiverPath}`);
          await dialog
            .getByRole("textbox", { name: "Description", exact: true })
            .fill(name);
          await expect(dialog.getByRole("checkbox", { name: "Label moved" })).toBeChecked();
          const versions = dialog.getByRole("checkbox", { name: "Version created" });
          await expect(versions).not.toBeChecked();
          await versions.check();
          await expect(submit).toBeEnabled();
        },
        { timeout: UI_READY },
      );

      await test.step(
        "Add the endpoint and see its signing secret once",
        async () => {
          const created = page.waitForResponse(
            (response) =>
              new URL(response.url()).pathname === WEBHOOKS &&
              response.request().method() === "POST",
          );
          await submit.click();
          const response = await created;
          expect(response.status()).toBe(201);
          expect(response.headers()["cache-control"]).toBe("private, no-store");
          // api/skills/testing.js:idempotencyHeaders
          expect(response.request().headers()["idempotency-key"]).toMatch(
            /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i,
          );
          // api/skills/webhooks.js:webhookInput
          expect(response.request().postDataJSON()).toEqual({
            url: `${ORIGIN}${receiverPath}`,
            description: name,
            event_types: [LABEL_MOVED, "skill.version.created"],
          });
          const body = ((await response.json()) as Envelope<Created>).result;
          expect(body.secret_available).toBe(true);
          expect(body.secret?.startsWith(SECRET_PREFIX)).toBe(true);
          secret = body.secret ?? "";
          endpoint = body.endpoint;
          expect(endpoint).toMatchObject({
            url_display: ORIGIN,
            url_redacted: true,
            description: name,
            event_types: [LABEL_MOVED, "skill.version.created"],
            enabled: true,
            disabled_at: null,
            revision: 1,
            secret_hint: secret.slice(-4),
          });
          await expect(
            dialog.getByRole("heading", { name: "Webhook added", exact: true }),
          ).toBeVisible({ timeout: UI_READY });
          const shownSecret = dialog.getByRole("textbox", {
            name: "Signing secret",
          });
          await expect(shownSecret).toBeVisible();
          // A boolean, so a failure never prints the secret.
          expect(
            (await shownSecret.inputValue()) === secret,
            "the dialog shows the created secret",
          ).toBe(true);
          await expect(
            dialog.getByText(
              "Copy this signing secret now. It won't be shown again.",
              { exact: true },
            ),
          ).toBeVisible();
          await dialog
            .getByRole("button", { name: "Done", exact: true })
            .click();
          await expect(dialog).toBeHidden();
        },
        { timeout: UI_READY },
      );

      await test.step(
        "See the endpoint listed as on, without the secret or the path",
        async () => {
          await expect(
            page.getByText(`${ORIGIN}/…`, { exact: true }),
          ).toBeVisible({ timeout: UI_READY });
          await expect(page.getByText(name, { exact: true })).toBeVisible();
          await expect(
            page.getByText(LABEL_MOVED, { exact: true }),
          ).toBeVisible();
          await expect(
            page.getByText(`Secret ends ${secret.slice(-4)}`, {
              exact: true,
            }),
          ).toBeVisible();
          await expect(toggle).toBeChecked();
          await expect(
            page.getByRole("textbox", { name: "Signing secret" }),
          ).toHaveCount(0);
          expect(leaks(await page.locator("body").innerText())).toEqual([]);
        },
        { timeout: UI_READY },
      );

      await test.step(
        "Open a new add dialog and find no secret in it",
        async () => {
          // A new dialog is a new form: the secret is not kept for it.
          await page
            .getByRole("button", { name: "Add webhook", exact: true })
            .click();
          await expect(
            dialog.getByRole("textbox", { name: /^Endpoint URL/ }),
          ).toHaveValue("", { timeout: UI_READY });
          await expect(
            dialog.getByRole("textbox", { name: "Signing secret" }),
          ).toHaveCount(0);
          await dialog
            .getByRole("button", { name: "Cancel", exact: true })
            .click();
          await expect(dialog).toBeHidden();
        },
        { timeout: UI_READY },
      );

      await test.step(
        "The endpoint list carries the hint, never the secret or the path",
        async () => {
          if (!endpoint) throw new Error("The endpoint was not created.");
          const listed = await api<Page<Endpoint>>(admin, "GET", WEBHOOKS);
          expect(
            listed.results.map((row) => [
              row.id,
              row.url_display,
              row.enabled,
              row.revision,
              row.secret_hint,
            ]),
          ).toEqual([[endpoint.id, ORIGIN, true, 1, secret.slice(-4)]]);
          expect(leaks(JSON.stringify(listed))).toEqual([]);
          const none = await api<Page<Delivery>>(
            admin,
            "GET",
            deliveriesPath(endpoint.id),
          );
          expect(none.count).toBe(0);
        },
        { timeout: UI_READY },
      );

      // From the label PUT to the disabling PATCH the endpoint is on; these
      // two steps keep only one API read between them (see the egress note).
      await test.step(
        "Move a skill label and read the recorded delivery",
        async () => {
          if (!endpoint) throw new Error("The endpoint was not created.");
          const detail = await api<Detail>(
            admin,
            "GET",
            `${SKILLS}${skillId}/`,
          );
          // SetLabelRequest: null expected_version is the first assignment.
          const moved = await api<Label>(
            admin,
            "PUT",
            `${SKILLS}${skillId}/labels/${label}/`,
            {
              version: 1,
              expected_version: null,
              expected_release_revision: detail.release_revision,
            },
          );
          // outbox.py:enqueue_skill_event writes the row in the move's own
          // transaction, so it exists once the acknowledged PUT returns.
          const recorded = await api<Page<Delivery>>(
            admin,
            "GET",
            deliveriesPath(endpoint.id),
          );
          expect([moved.name, moved.version]).toEqual([label, 1]);
          await testInfo.attach("recorded-delivery", {
            contentType: "application/json",
            body: JSON.stringify(recorded.results),
          });
          expect(recorded.count).toBe(1);
          expect(recorded.results[0]).toMatchObject({
            event_type: LABEL_MOVED,
            skill_id: skillId,
            label,
          });
          expect(RECORDED).toContain(recorded.results[0].status);
        },
        { timeout: UI_READY },
      );

      await test.step(
        "Turn the endpoint off and see the disabled state",
        async () => {
          if (!endpoint) throw new Error("The endpoint was not created.");
          const patched = page.waitForResponse(
            (response) =>
              new URL(response.url()).pathname ===
                `${WEBHOOKS}${endpoint?.id}/` &&
              response.request().method() === "PATCH",
          );
          await toggle.click();
          const response = await patched;
          expect(response.status()).toBe(200);
          expect(response.request().postDataJSON()).toEqual({
            enabled: false,
            revision: 1,
          });
          await expect(toggle).not.toBeChecked({ timeout: UI_READY });
          await expect(page.getByText("Off", { exact: true })).toBeVisible();
        },
        { timeout: UI_READY },
      );

      await test.step(
        "The endpoint is stored off and the delivery ends cancelled",
        async () => {
          if (!endpoint) throw new Error("The endpoint was not created.");
          const listed = await api<Page<Endpoint>>(admin, "GET", WEBHOOKS);
          expect(
            listed.results.map((row) => [row.id, row.enabled, row.revision]),
          ).toEqual([[endpoint.id, false, 2]]);
          expect(listed.results[0].disabled_at).not.toBeNull();
          const labels = await api<Label[]>(
            admin,
            "GET",
            `${SKILLS}${skillId}/labels/`,
          );
          expect(labels.map((row) => [row.name, row.version])).toEqual([
            [label, 1],
          ]);
          // endpoints.py:_update_endpoint_locked cancels unsent rows; a send
          // already started ends cancelled when it records its outcome
          // (delivery.py:_finish_failure), within SEND_TIMEOUT_SECONDS.
          const id = endpoint.id;
          await expect
            .poll(
              async () =>
                (
                  await api<Page<Delivery>>(admin, "GET", deliveriesPath(id))
                ).results.map((row) => row.status),
              { timeout: UI_READY },
            )
            .toEqual(["cancelled"]);
        },
        { timeout: 2 * UI_READY },
      );

      await test.step(
        "Open Recent deliveries and see the cancelled label-move row",
        async () => {
          await page
            .getByRole("button", { name: "Recent deliveries", exact: true })
            .click();
          const table = page.getByRole("table", { name: "Recent deliveries" });
          await expect(table.getByRole("row")).toHaveCount(2, {
            timeout: UI_READY,
          });
          await expect(
            table.getByRole("cell", { name: LABEL_MOVED, exact: true }),
          ).toBeVisible();
          await expect(
            table.getByRole("cell", { name: label, exact: true }),
          ).toBeVisible();
          await expect(
            table.getByRole("cell", { name: "cancelled", exact: true }),
          ).toBeVisible();
        },
        { timeout: UI_READY },
      );

      await test.step(
        "A workspace member cannot call the webhook settings",
        async () => {
          if (!endpoint) throw new Error("The endpoint was not created.");
          const attempts = [
            await scopeActors.send<Refusal>(member, "GET", WEBHOOKS),
            await scopeActors.send<Refusal>(member, "POST", WEBHOOKS, {
              url: `${ORIGIN}/hook-${randomUUID()}`,
            }),
            await scopeActors.send<Refusal>(
              member,
              "PATCH",
              `${WEBHOOKS}${endpoint.id}/`,
              { enabled: true, revision: 2 },
            ),
            await scopeActors.send<Refusal>(
              member,
              "GET",
              deliveriesPath(endpoint.id),
            ),
          ];
          await testInfo.attach("member-refusals", {
            contentType: "application/json",
            body: JSON.stringify(attempts),
          });
          expect(attempts.map((attempt) => attempt.status)).toEqual([
            403, 403, 403, 403,
          ]);
          // model_hub/tests/skills_hub/test_webhooks_api.py pins the code for
          // a member's list, create and deliveries calls.
          expect(
            [attempts[0], attempts[1], attempts[3]].map(
              (attempt) => attempt.body.code,
            ),
          ).toEqual([FORBIDDEN, FORBIDDEN, FORBIDDEN]);
          const after = await api<Page<Endpoint>>(admin, "GET", WEBHOOKS);
          expect(
            after.results.map((row) => [row.id, row.enabled, row.revision]),
          ).toEqual([[endpoint.id, false, 2]]);
        },
        { timeout: UI_READY },
      );

      const memberContext = await scopeActors.openContext(browser, member);
      try {
        const memberPage = await memberContext.newPage();
        memberPage.setDefaultTimeout(UI_READY);

        await test.step(
          "A workspace member sees only the admin notice on the webhooks page",
          async () => {
            await memberPage.goto(WEBHOOKS_PAGE, {
              waitUntil: "domcontentloaded",
            });
            // Shown only once the role has settled (SkillsWebhooksPage.jsx:
            // ready && !canAdmin), which the navigation reads too.
            await expect(
              memberPage.getByRole("heading", { name: ADMIN_ONLY }),
            ).toBeVisible({ timeout: UI_READY });
            await expect(
              memberPage.getByRole("button", { name: "Add webhook" }),
            ).toHaveCount(0);
            await expect(
              memberPage.getByLabel(`Send events to ${ORIGIN}`),
            ).toHaveCount(0);
            await expect(memberPage.getByText(`${ORIGIN}/…`)).toHaveCount(0);
          },
          { timeout: UI_READY },
        );

        await test.step(
          "A workspace member finds no Webhooks entry under More",
          async () => {
            await memberPage
              .getByRole("button", { name: "More Skills pages", exact: true })
              .click();
            // Positive control: the menu is open and populated.
            await expect(
              memberPage.getByRole("menuitem", {
                name: ALLOWANCE,
                exact: true,
              }),
            ).toBeVisible({ timeout: UI_READY });
            await expect(
              memberPage.getByRole("menuitem", { name: "Webhooks" }),
            ).toHaveCount(0);
          },
          { timeout: UI_READY },
        );
      } finally {
        await memberContext.close();
      }
    } finally {
      // Closed here so no failure screenshot catches the create dialog, which
      // can be showing the signing secret when a step fails. Outside the
      // Skills cohort a retained failure trace (playwright.config.ts
      // use.trace) can still hold the secret: it records the create response
      // and the dialog's DOM.
      await context.close();
    }
  },
);
