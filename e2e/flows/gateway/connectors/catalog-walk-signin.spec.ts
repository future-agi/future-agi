import { createHash, X509Certificate } from "node:crypto";
import { existsSync, readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { request, type Page } from "@playwright/test";
import { test, expect } from "../../../lib/fixtures";
import { flowAnnotation } from "../../../lib/flow-meta";
import { walkShot, type ShotVariant } from "../../../lib/walk-shots";
import { E2E } from "../../../lib/env";
import { profileTag } from "../../../lib/profile";
import { inviteOrgMember } from "../../../lib/org-member";
import { withSecondMemberSession } from "../../../lib/second-member-session.mjs";
import { inspectMcpCatalog, readCatalogOAuthRequestCounts } from "../../../lib/mcp-catalog";
import { CATALOG_OAUTH_VENDOR, REGISTRATION_HOST, catalogOAuthFixture, catalogOAuthRequestDelta } from "../../../lib/catalog-oauth-fixture.mjs";
import { CONNECTORS, CONNECTORS_ALIAS, MCP_STATUS, WALK_LAYOUTS, browseFromEmptyConnected, connectorRow, oauthReleased, openConnectorMenu, setConnectorLayout } from "../../../lib/connector-walk-ui";

// The sign-in half of the connector catalog walked as an organization admin
// would: find the MCP OAuth app, register it by dynamic client registration,
// decline the sign-in once, sign in, run its tool, disconnect. Running its tool
// goes through the gateway-to-console token channel, which Standalone wires by
// default (deploy/standalone/bin/start, supervisord.conf).
// MCPOAuthApp.jsx separates the registration review, write receipt and viewer
// state. The v2 mcp_connect callback reports saved custody, not readiness.
// api-gateway execution and the separately authenticated Member are independent
// observations, not inputs to the Console readiness predicate.
const CATALOG_PATH = "/agentcc/connectors/catalog/";
const APP_ID = "e2e-echo-oauth";
const APP_NAME = "E2E Echo Sign-in";
const MOCK_HOST = "mcp.e2e-public.test";
const MOCK_ADDRESS = "11.88.0.13";
const UI_READY = 60_000;
const GATEWAY_SYNC = 75_000;
const DENIED = `You declined access to ${APP_NAME}. This sign-in did not connect a new account.`;
const SAVED_DETAIL = "We haven't checked whether agents can use this account.";
const RETURN_UNCHECKED = "We couldn't check whether your sign-in was saved.";
const REMOVED = `The organization's saved setup for ${APP_NAME} was removed.`;
const ACCESS_UNCHECKED = "Agents may still have access. This page can't check whether that access stopped.";
const FRESH_SETUP = "Connecting again starts a fresh setup. Removed sign-ins and tool rules are not restored.";
const START_PATH = `/agentcc/mcp/connect/${APP_ID}/start/`;
const OAUTH_PATH = `/agentcc/connectors/apps/${APP_ID}/oauth/`;

const caPath = fileURLToPath(new URL("../../../.mcp/ca.pem", import.meta.url));
const mockSpki = existsSync(caPath)
  ? createHash("sha256")
      .update(
        new X509Certificate(readFileSync(caPath)).publicKey.export({
          type: "spki",
          format: "der",
        }),
      )
      .digest("base64")
  : "";
test.use({
  launchOptions: {
    args: [
      `--host-resolver-rules=MAP ${MOCK_HOST} ${MOCK_ADDRESS}`,
      ...(mockSpki
        ? [`--ignore-certificate-errors-spki-list=${mockSpki}`]
        : []),
    ],
  },
});

interface CatalogApp {
  id: string;
  servers: { server_id: string; connected: boolean }[];
}

test(
  "GW-E2E-040: an admin registers a sign-in app by dynamic registration, declines once, signs in and disconnects it",
  {
    tag: ["@flow", profileTag("mcp"), "@mcp-subfeature-mcp-upstream"],
    annotation: flowAnnotation({
      id: "GW-E2E-040",
      area: "gateway",
      userGoal:
        "An organization admin registers an MCP app that needs a sign-in, signs in to it through the app's own authorization server and disconnects it",
      steps: [
        "open Gateway Connectors, search for the sign-in app and open it",
        "read the organization's own OAuth app setup, then opt in to automatic registration and confirm it",
        "sign in, and deny on the authorization server's consent page",
        "return automatically to Connectors, sign in again, and approve",
        "come back to the console by itself, distinguish Account saved from readiness, and view the account’s tools",
        "sign in independently as a Member and execute the read-only echo through Standalone with each reader’s personal key",
        "review the organization-wide scope and confirm Disconnect for everyone",
      ],
      backendChecks: [
        "the OAuth save answers 201 with dynamic registration and per-user mode",
        "a declined sign-in stores no account: the catalog lists the app's server as not connected",
        "an approved sign-in stores one active per-user OAuth credential",
        "the tool run answers the minted marker through the gateway with the signed-in account",
        "the disconnect answers 200 naming the removed server and leaves no active credential",
      ],
      browserChecks: [
        "the consent page is the mock authorization server's, reached in the same tab",
        "both callbacks return on the same three-second timer without the fallback link being clicked; the focused inline outcome is consumed once",
        "after decline the drawer offers one sign-in and Remove setup, without an active grant",
        "the drawer starts on the organization's own OAuth app with Save disabled until a Client ID is entered",
        "the saved grant remains Account saved, not Connected; each reader sees only their own read-only account tools",
        "organization removal names the affected scope, distinguishes gateway and vendor outcomes, and never offers Connect again while unsettled",
      ],
    }),
  },
  async ({ page, actor, probe, browser }, testInfo) => {
    test.setTimeout(840_000);
    const { result: status } = await actor.api.get<{ result: { features?: Record<string, boolean> } }>(MCP_STATUS);
    test.skip(!oauthReleased(status.features), "Not applicable: the §5.4 Console OAuth gate is withheld (approval and denial not run)");
    test.skip(catalogOAuthFixture()?.trust !== "trusted", "Blocked: §5.6 requires the managed trusted private-CA and distinct registration host profile");
    test.skip(!mockSpki, "Blocked: bin/e2e build mcpmock must export the reviewed mock certificate");
    const mockBefore = readCatalogOAuthRequestCounts();
    expect(mockBefore.filter(({ method, path }) => method === "POST" && ["/register", "/token"].includes(path)), "start this happy path on a fresh isolated mock; do not retry it against stale registration state").toEqual([]);
    await testInfo.attach("mcp-profile", {
      body: JSON.stringify(inspectMcpCatalog()),
      contentType: "application/json",
    });
    const marker = `e2e-gw40-${testInfo.workerIndex}-${Date.now().toString(36)}`;
    await testInfo.attach("seeded", {
      contentType: "application/json",
      body: JSON.stringify({
        appId: APP_ID,
        marker,
        organizationId: actor.organizationId,
      }),
    });

    const catalogApp = async () => {
      const body = await actor.api.get<{ results: CatalogApp[] }>(
        CATALOG_PATH,
        { limit: 200 },
      );
      return body.results.find((app) => app.id === APP_ID);
    };
    const activeOAuthRows = async () =>
      probe.pg<{ scope: string; kind: string }>(
        `SELECT scope, kind FROM agentcc_mcp_credential
      WHERE organization_id = $1 AND server_id = $2 AND status = 'active' ORDER BY scope`,
        [actor.organizationId, APP_ID],
      );
    expect(
      (await catalogApp())?.servers,
      "the worker org starts without the app",
    ).toEqual([]);

    const row = connectorRow(page, APP_ID);
    const drawer = page.getByRole("dialog", { name: APP_NAME, exact: true });
    const automaticRegistration = drawer.getByRole("radio", { name: `Register Future AGI with ${CATALOG_OAUTH_VENDOR} automatically`, exact: true });
    const signInButtons = drawer.getByRole("button", { name: `Sign in to ${APP_NAME}`, exact: true });
    const signIn = signInButtons.first();
    let oauthPosts = 0;
    let starts = 0;
    page.on("request", (request) => {
      if (request.method() !== "POST") return;
      const path = new URL(request.url()).pathname;
      if (path === OAUTH_PATH) oauthPosts++;
      if (path === START_PATH) starts++;
    });
    const startURL = (url: URL) => url.host === `${MOCK_HOST}:8443` && url.pathname === "/authorize";
    const shot = (tab: Page, name: string, layout: ShotVariant, copy = false) =>
      walkShot(tab, testInfo, "040", name, [layout], { reportName: `${layout.viewport}-${layout.theme}-${name}`, colorScheme: layout.theme, copy });
    const noticeOf = (tab: Page) => tab.getByRole("dialog", { name: APP_NAME, exact: true }).getByTestId("drawer-notice");

    async function followAutomaticReturn(tab: Page, outcome: "access_denied" | "saved", layout: ShotVariant, name: string) {
      await tab.waitForURL((url) => url.pathname === "/agentcc/mcp/connect/callback/", { timeout: UI_READY });
      const fallback = tab.getByRole("link", { name: "Return to Connectors", exact: true });
      const href = await fallback.getAttribute("href");
      expect(href).toBeTruthy();
      const destination = new URL(href!, tab.url());
      expect(destination.origin).toBe(new URL(E2E.appUrl).origin);
      expect([CONNECTORS, CONNECTORS_ALIAS]).toContain(destination.pathname);
      expect([...destination.searchParams.entries()]).toEqual([["app", APP_ID], ["signin", outcome]]);
      await expect(tab.locator('meta[http-equiv="refresh"]')).toHaveAttribute("content", `3;url=${href}`);
      await expect(tab.getByRole("heading", { level: 1, name: outcome === "saved" ? "Account saved" : "Sign-in did not finish", exact: true })).toBeVisible();
      const detail = tab.getByText(outcome === "saved" ? SAVED_DETAIL : DENIED, { exact: true });
      await expect(detail).toBeVisible();
      if (layout.viewport === "390") await expect(detail).toBeInViewport({ ratio: 0.99 });
      await shot(tab, name, layout, true);
      // Do not click the fallback link. The timer must land on this app.
      await tab.waitForURL((url) => url.pathname === CONNECTORS && url.searchParams.get("app") === APP_ID, { timeout: UI_READY });
      const notice = noticeOf(tab);
      const message = outcome === "saved" ? RETURN_UNCHECKED : DENIED;
      await expect(notice).toHaveText(message, { timeout: UI_READY });
      await expect(notice).toBeFocused();
      await expect(tab.getByText(message, { exact: true })).toHaveCount(1);
      await expect(tab.locator(".notistack-SnackbarContainer").getByText(message, { exact: true })).toHaveCount(0);
      await expect(tab).toHaveURL((url) => !url.searchParams.has("signin") && url.searchParams.get("app") === APP_ID);
    }

    const search = page.getByRole("textbox", { name: "Search apps" });
    const setup = drawer.getByRole("button", { name: "Set up sign-in", exact: true });
    const manual = drawer.getByRole("radio", { name: "Use your organization's own OAuth app", exact: true });
    const advanced = drawer.getByRole("button", { name: "Advanced", exact: true });
    const review = page.getByRole("dialog", { name: "Review automatic registration", exact: true });
    for (const layout of WALK_LAYOUTS) {
      await test.step(`${layout.viewport}-${layout.theme}: browse, open and read own-app setup`, async () => {
        await setConnectorLayout(page, layout);
        await page.goto(`${CONNECTORS}?q=${encodeURIComponent(APP_NAME)}`, { waitUntil: "domcontentloaded" });
        await expect(page.getByRole("heading", { level: 1, name: "Connectors" })).toBeVisible({ timeout: UI_READY });
        const menu = await openConnectorMenu(page, "Auth");
        await menu.getByRole("option", { name: "Sign in", exact: true }).press("Enter");
        await expect(menu).toBeHidden();
        const browse = await browseFromEmptyConnected(page);
        await browse.click();
        await expect(search).toHaveValue(APP_NAME);
        await expect(page.getByRole("combobox", { name: "Auth" })).toHaveText("Auth: Sign in");
        await expect(row).toHaveCount(1, { timeout: UI_READY });
        const url = new URL(page.url());
        url.searchParams.set("app", APP_ID);
        await page.goto(url.href, { waitUntil: "domcontentloaded" });
        await expect(drawer).toBeVisible();
        await page.goBack();
        await expect(drawer).toBeHidden();
        await expect(search).toBeFocused();
        await row.click();
        await expect(drawer).toBeVisible({ timeout: UI_READY });
        await setup.press("Enter");
        await expect(manual).toBeChecked({ timeout: UI_READY });
        await expect(automaticRegistration).not.toBeChecked();
        await expect(drawer.getByLabel("Client ID", { exact: true })).toBeVisible();
        await expect(drawer.getByLabel("Client secret", { exact: true })).toBeVisible();
        await expect(drawer.getByRole("textbox", { name: "Redirect URI", exact: true })).toBeVisible();
        await expect(drawer.getByRole("button", { name: /^Save (OAuth app|and turn on connectors)$/ })).toBeDisabled();
        await expect(drawer.getByText("Enter the Client ID to save.", { exact: true })).toBeVisible();
        await expect(drawer.getByRole("radio", { name: "Per-user accounts" })).toBeChecked();
        await expect(advanced).toHaveAttribute("aria-expanded", "false");
        await advanced.press("Enter");
        await expect(advanced).toHaveAttribute("aria-expanded", "true");
        await expect(drawer.getByLabel("Discovery URL")).toHaveValue(`https://${MOCK_HOST}:8443/mcp`);
        await shot(page, "12-detail", layout);
      });
    }

    await test.step("UI and API: review and confirm one dynamic registration", async () => {
      await setConnectorLayout(page, WALK_LAYOUTS[0]);
      await manual.press("ArrowDown");
      await expect(automaticRegistration).toBeChecked();
      await drawer.getByRole("button", { name: "Review registration", exact: true }).press("Enter");
      await expect(review.locator("dt")).toHaveText(["Vendor", "Registration host"]);
      await expect(review.locator("dd")).toHaveText([CATALOG_OAUTH_VENDOR, REGISTRATION_HOST]);
      expect(oauthPosts).toBe(0);
      await shot(page, "12b-confirm-registration", WALK_LAYOUTS[0]);
      const saved = page.waitForResponse((r) => r.request().method() === "POST" && new URL(r.url()).pathname === OAUTH_PATH, { timeout: UI_READY });
      await review.getByRole("button", { name: /^Register( and turn on connectors)?$/ }).press("Enter");
      const response = await saved;
      expect(response.request().postDataJSON()).toMatchObject({ registration: "dcr", confirm_registration: true, registration_host: REGISTRATION_HOST });
      expect(response.status()).toBe(201);
      const { result } = await response.json();
      expect({ registration: result.registration, mode: result.mode }).toEqual({ registration: "dcr", mode: "per_user" });
      const receipt = drawer.getByRole("heading", { name: "Organization setup: OAuth app configured", exact: true });
      await expect(receipt).toBeVisible({ timeout: UI_READY });
      await expect(receipt).toBeFocused();
      await expect(drawer.getByText("Your sign-in: Not signed in", { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(signInButtons).toHaveCount(1, { timeout: GATEWAY_SYNC });
      await advanced.press("Enter");
      await expect(drawer.getByText(new RegExp(`^Registered Future AGI with ${CATALOG_OAUTH_VENDOR}(?: at ${REGISTRATION_HOST.replaceAll(".", "\\.")})?\\.$`))).toBeVisible();
      await advanced.press("Enter");
      await shot(page, "13-configured", WALK_LAYOUTS[0]);
    });

    await test.step("UI and API: decline the sign-in at the authorization server", async () => {
      await setConnectorLayout(page, WALK_LAYOUTS[1]);
      await signIn.press("Enter");
      await page.waitForURL(startURL, { timeout: UI_READY });
      await expect(page).toHaveTitle("mcpmock consent");
      await test.step("Consent keeps only reported values under Technical details", async () => {
        const details = page.locator("details");
        const clientID = new URL(page.url()).searchParams.get("client_id");
        expect(clientID).toBeTruthy();
        const technical = details.getByText("Technical details", {
          exact: true,
        });
        const clientLabel = details.getByText("Client ID", { exact: true });
        const scopeLabel = details.getByText("Scope", { exact: true });
        await expect(clientLabel).toBeHidden();
        await expect(scopeLabel).toBeHidden();
        await expect(
          details.getByText(clientID!, { exact: true }),
        ).toBeHidden();
        await expect(details.getByText("mcp", { exact: true })).toBeHidden();
        await technical.click();
        await expect(clientLabel).toBeVisible();
        await expect(scopeLabel).toBeVisible();
        await expect(
          details.getByText(clientID!, { exact: true }),
        ).toBeVisible();
        await expect(details.getByText("mcp", { exact: true })).toBeVisible();
        await technical.click();

        // The mock accepts a valid registered request without an optional
        // scope. Unexpected callback fields are not part of consent data.
        const noScope = new URL(page.url());
        const code = "synthetic-consent-code-sentinel";
        const token = "synthetic-consent-token-sentinel";
        noScope.searchParams.delete("scope");
        noScope.searchParams.set("code", code);
        noScope.searchParams.set("access_token", token);
        const emptyScope = await page.context().newPage();
        try {
          await emptyScope.goto(noScope.href);
          const emptyDetails = emptyScope.locator("details");
          await expect(
            emptyDetails.getByText("Not specified", { exact: true }),
          ).toBeHidden();
          await expect(emptyScope.locator("body")).not.toContainText(code);
          await expect(emptyScope.locator("body")).not.toContainText(token);
          await emptyDetails
            .getByText("Technical details", { exact: true })
            .click();
          await expect(
            emptyDetails.getByText("Scope", { exact: true }),
          ).toBeVisible();
          await expect(
            emptyDetails.getByText("Not specified", { exact: true }),
          ).toBeVisible();
          await expect(emptyScope.locator("body")).not.toContainText(code);
          await expect(emptyScope.locator("body")).not.toContainText(token);
          await expect(
            emptyScope.locator(
              `input[value="${code}"], input[value="${token}"]`,
            ),
          ).toHaveCount(0);
        } finally {
          await emptyScope.close();
        }
      });
      await shot(page, "14-consent", WALK_LAYOUTS[1]);
      await page.getByRole("button", { name: "Deny", exact: true }).press("Enter");
      await followAutomaticReturn(page, "access_denied", WALK_LAYOUTS[1], "15-declined");
      expect(await activeOAuthRows()).toEqual([]);
      expect((await catalogApp())?.servers.map((s) => ({ id: s.server_id, connected: s.connected }))).toEqual([{ id: APP_ID, connected: false }]);
      await expect(drawer.getByRole("button", { name: "Remove setup", exact: true })).toBeVisible();
      await expect(drawer.getByRole("button", { name: "Connect again", exact: true })).toHaveCount(0);
      await expect(signInButtons).toHaveCount(1, { timeout: UI_READY });
      expect(starts).toBe(1);
      await shot(page, "16-returned", WALK_LAYOUTS[1]);
      await page.reload({ waitUntil: "domcontentloaded" });
      await expect(signIn).toBeEnabled({ timeout: UI_READY });
      await expect(drawer.getByText(DENIED, { exact: true })).toHaveCount(0);
    });

    async function checkSavedAndTools(tab: Page, layout: ShotVariant, name: string) {
      const detail = tab.getByRole("dialog", { name: APP_NAME, exact: true });
      await expect(detail.getByText("Account saved", { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(detail.getByText(SAVED_DETAIL, { exact: true })).toBeVisible();
      await expect(detail.getByText("Connected", { exact: true })).toHaveCount(0);
      await expect(detail.getByRole("button", { name: `Sign in to ${APP_NAME}`, exact: true })).toHaveCount(0);
      const tools = detail.getByRole("region", { name: "Your account's tools", exact: true });
      const view = tools.getByRole("button", { name: "View your account's tools", exact: true });
      await view.press("Enter");
      const list = tools.getByRole("list", { name: "Tools on your account", exact: true });
      const echo = list.getByRole("listitem").filter({ has: tab.getByText(/^echo$/i) });
      await expect(echo.getByText("Read", { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(detail.getByRole("button", { name: "Try a tool", exact: true })).toHaveCount(0);
      await expect(tools.getByRole("button", { name: "Run", exact: true })).toHaveCount(0);
      await expect(tools.getByRole("combobox", { name: "Tool" })).toHaveCount(0);
      await shot(tab, name, layout);
    }

    await test.step("UI and API: approve once and read a saved, not confirmed, account", async () => {
      await setConnectorLayout(page, WALK_LAYOUTS[2]);
      await signIn.press("Enter");
      await page.waitForURL(startURL, { timeout: UI_READY });
      await page.getByRole("button", { name: "Approve", exact: true }).press("Enter");
      await followAutomaticReturn(page, "saved", WALK_LAYOUTS[2], "17-saved-callback");
      expect(await activeOAuthRows()).toEqual([{ scope: "user", kind: "oauth" }]);
      expect(oauthPosts).toBe(1);
      expect(starts).toBe(2);
      const writes = catalogOAuthRequestDelta(mockBefore, readCatalogOAuthRequestCounts());
      expect(writes.filter(({ method, path }) => method === "POST" && path === "/register")).toEqual([
        { method: "POST", path: "/register", authority: `${REGISTRATION_HOST}:8443`, count: 1 },
      ]);
      expect(writes.filter(({ method, path }) => method === "POST" && path === "/token")).toEqual([
        { method: "POST", path: "/token", authority: `${MOCK_HOST}:8443`, count: 1 },
      ]);
      await page.reload({ waitUntil: "domcontentloaded" });
      await expect(drawer.getByText("Account saved", { exact: true })).toBeVisible({ timeout: UI_READY });
      await expect(noticeOf(page)).toHaveCount(0);
      for (const layout of WALK_LAYOUTS) {
        await setConnectorLayout(page, layout);
        await checkSavedAndTools(page, layout, "18b-account-tools");
        await drawer.getByRole("button", { name: "Hide tools", exact: true }).press("Enter");
      }
    });

    async function runOwnEcho(api: typeof actor.api, suffix: string) {
      const ownMarker = `${marker}-${suffix}`;
      // A per-user app acts as the person whose key calls it, so the run is an
      // agent's call, on the app's own virtual server, with a key its owner marked
      // personal (the console's tool runner carries no user). The gateway fetches
      // the account's token from the API over the token channel Standalone now
      // wires, and lists the app's tools with it.
      const tool = `${APP_ID}__echo`;
      const made = await api.post<{
        result: { key: string; id: string };
      }>("/agentcc/api-keys/", { name: `e2e-gw40-${ownMarker}` });
      const marked = await api.post<{ result: { personal: boolean } }>(
        `/agentcc/mcp/keys/${made.result.id}/personal/`,
        { personal: true },
      );
      expect(marked.result.personal).toBe(true);
      const req = await request.newContext();
      try {
        const rpc = async (session: string | undefined, message: object) => {
          const res = await req.post(`${E2E.gatewayUrl}/mcp/v/${APP_ID}`, {
            headers: {
              Authorization: `Bearer ${made.result.key}`,
              "Content-Type": "application/json",
              Accept: "application/json, text/event-stream",
              ...(session ? { "Mcp-Session-Id": session } : {}),
            },
            data: message,
          });
          const text = await res.text();
          const sse = (res.headers()["content-type"] ?? "").includes(
            "text/event-stream",
          );
          const payload = sse
            ? text
                .split("\n")
                .filter((line) => line.startsWith("data:"))
                .map((line) => line.slice(5).trim())
                .pop() ?? ""
            : text;
          return {
            status: res.status(),
            session: res.headers()["mcp-session-id"],
            body: payload ? JSON.parse(payload) : null,
          };
        };
        let session: string | undefined;
        let seen = "";
        // The key's personal mark reaches the gateway with its next key sync.
        try {
          await expect
            .poll(
              async () => {
                const init = await rpc(undefined, {
                  jsonrpc: "2.0",
                  id: 1,
                  method: "initialize",
                  params: {
                    protocolVersion: "2025-06-18",
                    capabilities: {},
                    clientInfo: { name: "e2e-gw40", version: "1" },
                  },
                });
                if (init.status !== 200) {
                  seen = `initialize ${init.status}`;
                  return false;
                }
                await rpc(init.session, {
                  jsonrpc: "2.0",
                  method: "notifications/initialized",
                });
                session = init.session;
                const probe = await rpc(session, {
                  jsonrpc: "2.0",
                  id: 2,
                  method: "tools/call",
                  params: { name: tool, arguments: { text: ownMarker } },
                });
                seen = JSON.stringify(probe.body).slice(0, 500);
                return probe.status === 200 && probe.body?.result?.isError !== true && seen.includes(ownMarker);
              },
              { timeout: GATEWAY_SYNC, intervals: [3_000] },
            )
            .toBe(true);
        } catch (err) {
          throw new Error(`last call answer: ${seen}`, { cause: err });
        }
        const call = await rpc(session, {
          jsonrpc: "2.0",
          id: 3,
          method: "tools/call",
          params: { name: tool, arguments: { text: ownMarker } },
        });
        expect(call.status, JSON.stringify(call.body)).toBe(200);
        expect(
          call.body?.result?.isError ?? false,
          JSON.stringify(call.body),
        ).toBe(false);
        expect(JSON.stringify(call.body)).toContain(
          `echo ok: {\\"text\\":\\"${ownMarker}\\"}`,
        );
      } finally {
        await req.dispose();
      }
    }

    await test.step("API: Admin executes the read-only Echo through Standalone", async () => {
      await runOwnEcho(actor.api, "admin");
      // External execution does not supply a UI readiness receipt.
      await expect(drawer.getByText("Connected", { exact: true })).toHaveCount(0);
      const back = drawer.getByRole("button", { name: "Back to Connectors", exact: true });
      await back.press("Enter");
      const browse = await browseFromEmptyConnected(page);
      await expect(page.getByText("Connectors are on for this organization.", { exact: true })).toBeVisible();
      await browse.click();
    });

    await test.step("Member: independent login, own grant and actual gateway execution", async () => {
      await withSecondMemberSession(browser,
        () => inviteOrgMember(actor, `gw40-member-${testInfo.workerIndex}-${Date.now().toString(36)}`, 3, { separateLogin: true }),
        async ({ member, page: memberPage }) => {
          const ownRows = async () => (await member.api.get<{ result: { connections: { server_id: string; status: string | null }[] } }>("/agentcc/mcp/connect/", { server_id: APP_ID })).result.connections;
          await testInfo.attach("member-scope", { contentType: "application/json", body: JSON.stringify({ organizationId: member.organizationId, workspaceId: member.workspaceId, role: "Member" }) });
          expect((await ownRows()).filter(({ status }) => status === "active")).toHaveLength(0);
          await setConnectorLayout(memberPage, WALK_LAYOUTS[1]);
          await memberPage.goto(`${CONNECTORS}?app=${APP_ID}`, { waitUntil: "domcontentloaded" });
          const memberDrawer = memberPage.getByRole("dialog", { name: APP_NAME, exact: true });
          const memberSignIn = memberDrawer.getByRole("button", { name: `Sign in to ${APP_NAME}`, exact: true });
          await expect(memberSignIn).toBeEnabled({ timeout: UI_READY });
          await expect(memberDrawer.getByRole("button", { name: "Disconnect for everyone", exact: true })).toHaveCount(0);
          await expect(memberDrawer.getByRole("region", { name: "Your account's tools", exact: true })).toHaveCount(0);
          await memberSignIn.press("Enter");
          await memberPage.waitForURL(startURL, { timeout: UI_READY });
          await memberPage.getByRole("button", { name: "Approve", exact: true }).press("Enter");
          await followAutomaticReturn(memberPage, "saved", WALK_LAYOUTS[1], "19-member-saved-callback");
          expect((await ownRows()).filter(({ status }) => status === "active").map(({ server_id }) => server_id)).toEqual([APP_ID]);
          expect(await activeOAuthRows()).toEqual([{ scope: "user", kind: "oauth" }, { scope: "user", kind: "oauth" }]);
          for (const layout of WALK_LAYOUTS) {
            await setConnectorLayout(memberPage, layout);
            await checkSavedAndTools(memberPage, layout, "19-member-account-tools");
            await memberDrawer.getByRole("button", { name: "Hide tools", exact: true }).press("Enter");
          }
          await runOwnEcho(member.api, "member");
        },
      );
    });

    await test.step("UI and API: review and remove the organization setup", async () => {
      const removal = drawer.getByRole("button", { name: "Disconnect for everyone", exact: true });
      const confirm = page.getByRole("dialog", { name: `Disconnect ${APP_NAME} for everyone?`, exact: true });
      const loss = `Everyone’s gateway sign-ins for ${APP_NAME}, including yours.`;
      for (const layout of WALK_LAYOUTS) {
        await setConnectorLayout(page, layout);
        await page.goto(`${CONNECTORS}?app=${APP_ID}`, { waitUntil: "domcontentloaded" });
        await removal.press("Enter");
        await expect(confirm.getByText(loss, { exact: true })).toBeVisible({ timeout: UI_READY });
        await expect(confirm.getByText(`The organization's OAuth setup for ${APP_NAME}.`, { exact: true })).toBeVisible();
        await expect(confirm.getByText(`This requests removal of agents’ gateway access to ${APP_NAME}. Agents may still have access until the gateway confirms the change.`, { exact: true })).toBeVisible();
        await expect(confirm.getByText("Vendor accounts and data will not be deleted.", { exact: true })).toBeVisible();
        await expect(confirm.getByText(FRESH_SETUP, { exact: true })).toBeVisible();
        await shot(page, "20-disconnect-confirm", layout);
        if (layout !== WALK_LAYOUTS[2]) {
          await confirm.getByRole("button", { name: "Cancel", exact: true }).press("Enter");
          await expect(confirm).toBeHidden();
        }
      }
      const removed = page.waitForResponse((r) => r.request().method() === "DELETE" && new URL(r.url()).pathname === `/agentcc/connectors/apps/${APP_ID}/add/`, { timeout: UI_READY });
      await confirm.getByRole("button", { name: "Disconnect for everyone", exact: true }).press("Enter");
      const response = await removed;
      expect(response.status()).toBe(200);
      const { result } = await response.json();
      expect(result.removed_servers).toEqual([APP_ID]);
      expect(result.revoked_credentials).toHaveLength(2);
      const notice = noticeOf(page);
      await expect(notice.getByText(REMOVED, { exact: true })).toHaveCount(1, { timeout: UI_READY });
      expect(await activeOAuthRows()).toEqual([]);
      expect((await catalogApp())?.servers).toEqual([]);
      const connectAgain = drawer.getByRole("button", { name: "Connect again", exact: true });
      const settled = notice.getByTestId("drawer-disconnect-state");
      const checkRemoval = notice.getByRole("button", { name: "Check removal status", exact: true });
      if (result.gateway_synced === true && Number.isFinite(result.version)) {
        await expect(notice.getByText("The gateway confirmed the configuration update.", { exact: true })).toBeVisible();
      } else {
        await expect(notice.getByText(ACCESS_UNCHECKED, { exact: true })).toBeVisible();
        await expect(checkRemoval).toBeVisible();
        await expect(connectAgain).toHaveCount(0);
        await expect(settled).toHaveCount(0);
      }
      const { result: own } = await actor.api.get<{ result: { connections: { upstream_revocation?: string; cleanup_pending?: boolean }[] } }>("/agentcc/mcp/connect/", { server_id: APP_ID });
      if (own.connections.some((row) => ["pending", "unconfirmed"].includes(row.upstream_revocation ?? ""))) {
        await expect(notice.getByText(`${CATALOG_OAUTH_VENDOR} has not confirmed that it removed Future AGI's access. You can check access in your ${CATALOG_OAUTH_VENDOR} account settings.`, { exact: true })).toBeVisible();
      }
      if (own.connections.some((row) => row.cleanup_pending === true)) {
        await expect(checkRemoval).toBeVisible();
        await expect(connectAgain).toHaveCount(0);
        await expect(settled).toHaveCount(0);
      } else if (result.gateway_synced === true && Number.isFinite(result.version)) {
        await expect(settled).toHaveText("No connection shown", { timeout: UI_READY });
        await expect(connectAgain).toBeVisible();
        await expect(connectAgain.locator("..").getByText(FRESH_SETUP, { exact: true })).toBeVisible();
        await expect(checkRemoval).toHaveCount(0);
      }
      await expect(page.locator(".notistack-SnackbarContainer").getByText(REMOVED, { exact: true })).toHaveCount(0);
      // The old removalResult sentence is not the scoped hold receipt.
      await expect(drawer.getByText(`Disconnected. Agents can no longer use ${APP_NAME}.`, { exact: true })).toHaveCount(0);
      await shot(page, "21-disconnected", WALK_LAYOUTS[2]);
    });
  },
);
