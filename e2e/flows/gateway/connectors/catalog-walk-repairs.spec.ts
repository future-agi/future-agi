import { test, expect } from "../../../lib/fixtures";
import { flowAnnotation } from "../../../lib/flow-meta";
import { walkShot } from "../../../lib/walk-shots";
import { profileTag } from "../../../lib/profile";
import { MCP_MOCK } from "../../../lib/public-network";
import { inspectMcpCatalog, readCatalogOAuthRequestCounts } from "../../../lib/mcp-catalog";
import { CATALOG_OAUTH_VENDOR, REGISTRATION_HOST, catalogOAuthFixture, catalogOAuthRequestDelta } from "../../../lib/catalog-oauth-fixture.mjs";
import { CONNECTORS, CONNECTORS_ALIAS, MCP_STATUS, WALK_LAYOUTS, browseFromEmptyConnected, connectorRow, connectorRowFocus, oauthReleased, openConnectorMenu, setConnectorLayout } from "../../../lib/connector-walk-ui";

// The managed mcp-upstream fixture supplies an independent vendor and an
// independently addressed registration endpoint; never substitute MCP_HOST.
const CATALOG_PATH = "/agentcc/connectors/catalog/";
const APP_ID = "e2e-echo-oauth";
const APP_NAME = "E2E Echo Sign-in";
const UI_READY = 60_000;
const OAUTH_PATH = `/agentcc/connectors/apps/${APP_ID}/oauth/`;
const DISCOVERY_FAILURE = "We couldn't find the sign-in settings. Check the server address and try again. If someone else manages this deployment, ask them to check certificate trust.";
// The wording guard parses this literal; repairs only mocks the switch read.
const OFF_LINE = /^Connectors are off for this organization\.( Connecting an app turns them on\.)?( Turning connectors on also activates the \d+ servers? already saved\.)?$/;

test(
  "GW-E2E-042: an admin reviews OAuth registration before any write and can keep or discard a draft on Back",
  {
    tag: ["@flow", profileTag("mcp"), "@mcp-subfeature-mcp-upstream"],
    annotation: flowAnnotation({
      id: "GW-E2E-042",
      area: "gateway",
      userGoal: "An admin can inspect sign-in setup and safely leave without creating a vendor registration.",
      steps: [
        "open the catalog, select Sign in in Auth, and enter setup from the app overview",
        "read the default own-app setup, then expand Advanced and test discovery",
        "choose automatic registration, review the independent vendor and distinct registration host and cancel",
        "try browser Back with a draft, keep the draft, then discard it and return to the scrolled row",
        "open an alias deep link and return to its filtered catalog; check a bad app link and an empty Connected view with the switch read as off",
      ],
      backendChecks: [
        "review and Cancel send no OAuth save or vendor registration and do not change the upstream-client count or the app's catalog servers",
      ],
      browserChecks: [
        "1440 light, 390 light and 1440 dark exercise the menus, setup, review, draft interlock and address recovery",
        "the default own-app fields and Advanced are readable; registration review names Vendor and Registration host separately and discloses turn-on only when applicable",
        "the browser-only off read shows one page notice, with no card Connect controls and no notice replay on reload",
      ],
    }),
  },
  async ({ page, actor, probe }, testInfo) => {
    test.setTimeout(480_000);
    const { result } = await actor.api.get<{ result: { features?: Record<string, boolean> } }>(MCP_STATUS);
    test.skip(!oauthReleased(result.features), "Not applicable: the §5.4 Console OAuth gate is withheld");
    test.skip(catalogOAuthFixture()?.trust !== "trusted", "Blocked: §5.6 requires the managed trusted private-CA and distinct registration host profile");
    await testInfo.attach("mcp-profile", { body: JSON.stringify(inspectMcpCatalog()), contentType: "application/json" });
    await testInfo.attach("seeded", { body: JSON.stringify({ appId: APP_ID, organizationId: actor.organizationId }), contentType: "application/json" });

    const catalogApp = async () => {
      const body = await actor.api.get<{ results: { id: string; servers: unknown[] }[] }>(CATALOG_PATH, { limit: 200 });
      return body.results.find((app) => app.id === APP_ID);
    };
    const upstreamClients = async () => (await probe.pg<{ n: number }>(
      "SELECT count(*)::int AS n FROM agentcc_mcp_upstream_client",
    ))[0].n;
    expect((await catalogApp())?.servers, "the worker org starts without the app").toEqual([]);
    let oauthPosts = 0;
    page.on("request", (request) => {
      if (request.method() === "POST" && new URL(request.url()).pathname === OAUTH_PATH) oauthPosts++;
    });
    const grid = page.getByTestId("integrations-grid");
    const row = connectorRow(page, APP_ID);
    const drawer = page.getByRole("dialog", { name: APP_NAME, exact: true });
    const search = page.getByRole("textbox", { name: "Search apps" });
    const setup = drawer.getByRole("button", { name: "Set up sign-in", exact: true });
    const advanced = drawer.getByRole("button", { name: "Advanced", exact: true });
    const manual = drawer.getByRole("radio", { name: "Use your organization's own OAuth app", exact: true });
    const automatic = drawer.getByRole("radio", { name: `Register Future AGI with ${CATALOG_OAUTH_VENDOR} automatically`, exact: true });
    const reviewAction = drawer.getByRole("button", { name: "Review registration", exact: true });
    const review = page.getByRole("dialog", { name: "Review automatic registration", exact: true });
    const discard = page.getByRole("dialog", { name: "Discard your unsaved OAuth changes?", exact: true });
    const publicAddress = new URLSearchParams({ q: APP_NAME, auth: "oauth" });

    // No other registration walk should run on the isolated mock during this
    // read-only check: probe the global DB count and value-free fixture counts.
    const clientsBefore = await upstreamClients();
    const requestsBefore = readCatalogOAuthRequestCounts();
    const verifyNoWrite = async () => {
      expect(oauthPosts, "no save reached Django").toBe(0);
      expect(await upstreamClients(), "no upstream client row was registered").toBe(clientsBefore);
      expect(catalogOAuthRequestDelta(requestsBefore, readCatalogOAuthRequestCounts()).filter(({ method, path }) => method === "POST" && path === "/register")).toEqual([]);
      expect((await catalogApp())?.servers).toEqual([]);
    };

    for (const layout of WALK_LAYOUTS) {
      const tag = `${layout.viewport}-${layout.theme}`;
      const shot = (name: string) => walkShot(page, testInfo, "042", name, [layout], { reportName: `${tag}-${name}`, colorScheme: layout.theme });
      await setConnectorLayout(page, layout);
      await test.step(`${tag}: open and read the default own-app setup and Advanced`, async () => {
        await page.goto(`${CONNECTORS}?q=${encodeURIComponent(APP_NAME)}`, { waitUntil: "domcontentloaded" });
        await expect(page.getByRole("heading", { level: 1, name: "Connectors" })).toBeVisible({ timeout: UI_READY });
        const auth = await openConnectorMenu(page, "Auth");
        await auth.getByRole("option", { name: "Sign in", exact: true }).press("Enter");
        await expect(auth).toBeHidden();
        const rowAction = row.locator('[data-app-action]').first();
        await rowAction.scrollIntoViewIfNeeded();
        await expect(row).toBeInViewport();
        const rowTop = (await row.boundingBox())!.y;
        await rowAction.press("Enter");
        await expect(drawer).toBeVisible({ timeout: UI_READY });
        await expect(page).toHaveURL((url) => url.searchParams.get("app") === APP_ID);
        await setup.press("Enter");
        await expect(manual).toBeChecked({ timeout: UI_READY });
        await expect(automatic).not.toBeChecked();
        await expect(drawer.getByLabel("Client ID", { exact: true })).toBeVisible();
        await expect(drawer.getByLabel("Client secret", { exact: true })).toBeVisible();
        await expect(drawer.getByRole("textbox", { name: "Redirect URI" })).toBeVisible();
        const manualSave = drawer.getByRole("button", { name: /^Save (OAuth app|and turn on connectors)$/ });
        await expect(manualSave).toBeDisabled();
        await expect(advanced).toHaveAttribute("aria-expanded", "false");
        await advanced.press("Enter");
        await expect(advanced).toHaveAttribute("aria-expanded", "true");
        await expect(drawer.getByLabel("Discovery URL")).toHaveValue(MCP_MOCK.catalogUrl);
        await drawer.getByRole("button", { name: "Test discovery", exact: true }).press("Enter");
        await expect(drawer.getByText("We found the sign-in settings. Automatic registration is available.", { exact: true })).toBeVisible({ timeout: UI_READY });
        await shot("42-1-own-client-selected");

        await manual.press("ArrowDown");
        await expect(automatic).toBeChecked();
        await expect(drawer.getByText(`Check whether ${CATALOG_OAUTH_VENDOR} supports automatic registration. Nothing is registered until you confirm.`, { exact: true })).toBeVisible();
        await expect(reviewAction).toBeEnabled();
        await reviewAction.press("Enter");
        await expect(review).toBeVisible({ timeout: UI_READY });
        await expect(review.locator("dt")).toHaveText(["Vendor", "Registration host"]);
        await expect(review.locator("dd")).toHaveText([CATALOG_OAUTH_VENDOR, REGISTRATION_HOST]);
        expect(REGISTRATION_HOST).not.toBe(new URL(MCP_MOCK.catalogUrl).hostname);
        const register = review.getByRole("button", { name: /^Register( and turn on connectors)?$/, exact: true });
        await expect(review.getByText(/^Future AGI will register as an OAuth app with this vendor and save the setup for your organization\./)).toBeVisible();
        const switchOn = (await actor.api.get<{ result: { mcp?: { enabled?: boolean } } }>("/agentcc/gateways/default/config/")).result.mcp?.enabled === true;
        await expect(register).toHaveText(switchOn ? "Register" : "Register and turn on connectors");
        await expect(review.getByText(/This also turns on connectors for your organization\./)).toHaveCount(switchOn ? 0 : 1);
        const cancel = review.getByRole("button", { name: "Cancel", exact: true });
        await expect(cancel).toBeFocused();
        if (layout.viewport === "390") {
          for (const target of [review.getByText(CATALOG_OAUTH_VENDOR, { exact: true }), review.getByText(REGISTRATION_HOST, { exact: true }), register, cancel]) {
            await target.scrollIntoViewIfNeeded();
            await expect(target).toBeInViewport({ ratio: 0.99 });
          }
        }
        await shot("42-2-review-registration");
        await verifyNoWrite();
        await cancel.press(layout.viewport === "390" ? "Escape" : "Enter");
        await expect(review).toBeHidden();
        await verifyNoWrite();

        // Switching modes is not the draft anchor; a specific Client ID is.
        await automatic.press("ArrowUp");
        const draft = `unsaved-client-${tag}`;
        const clientId = drawer.getByLabel("Client ID", { exact: true });
        await clientId.fill(draft);
        await page.goBack();
        await expect(discard).toBeVisible();
        await discard.getByRole("button", { name: "Keep editing", exact: true }).press("Enter");
        await expect(discard).toBeHidden();
        await expect(clientId).toHaveValue(draft);
        expect(await page.evaluate(() => JSON.stringify(history.state))).not.toContain(draft);
        await drawer.getByRole("button", { name: "Back to overview", exact: true }).press("Enter");
        await expect(discard).toBeVisible();
        await discard.getByRole("button", { name: "Discard changes", exact: true }).press("Enter");
        await expect(setup).toBeVisible();
        await page.goBack();
        await expect(drawer).toBeHidden();
        await expect(connectorRowFocus(page, APP_ID)).toBeFocused();
        await expect(row).toBeInViewport();
        await expect.poll(async () => Math.abs(((await row.boundingBox())?.y ?? Infinity) - rowTop)).toBeLessThanOrEqual(3);
        await expect(search).toHaveValue(APP_NAME);
        await shot("42-3-after-back");
        await page.goForward();
        await expect(drawer).toBeVisible({ timeout: UI_READY });
        await page.reload({ waitUntil: "domcontentloaded" });
        await expect(drawer).toBeVisible({ timeout: UI_READY });
        await setup.click();
        await expect(drawer.getByLabel("Client ID", { exact: true })).toHaveValue("");
      });

      await test.step(`${tag}: cold alias, invalid direct address and one off notice`, async () => {
        await page.goto(`/dashboard/gateway/mcp?tab=servers`, { waitUntil: "domcontentloaded" });
        await page.goto(`${CONNECTORS_ALIAS}?app=${APP_ID}&${publicAddress}`, { waitUntil: "domcontentloaded" });
        await expect(drawer).toBeVisible({ timeout: UI_READY });
        await expect(page).toHaveURL((url) => url.pathname === CONNECTORS && url.searchParams.get("app") === APP_ID);
        await page.goBack();
        await expect(drawer).toBeHidden();
        await expect(page).toHaveURL((url) => url.pathname === CONNECTORS && !url.searchParams.has("app") && url.searchParams.get("q") === APP_NAME && url.searchParams.get("auth") === "oauth");
        await expect(search).toBeFocused();
        await page.goto(`${CONNECTORS}?app=e2e-not-in-the-catalog`, { waitUntil: "domcontentloaded" });
        const missing = page.getByRole("dialog", { name: "App not found", exact: true });
        await expect(missing.getByText("This app is not in the connector catalog you can see.", { exact: true })).toBeVisible({ timeout: UI_READY });
        await expect(missing.getByRole("button", { name: /^(Connect|Sign in|Set up sign-in)/ })).toHaveCount(0);
        await page.route(/\/agentcc\/gateways\/[^/]+\/config\/?(\?.*)?$/, async (route) => {
          if (route.request().method() !== "GET") return route.continue();
          const response = await route.fetch();
          const body = await response.json();
          body.result.mcp = { ...body.result.mcp, enabled: false };
          return route.fulfill({ response, json: body });
        });
        await page.goto(`${CONNECTORS}?${publicAddress}`, { waitUntil: "domcontentloaded" });
        await expect(page.getByText(OFF_LINE)).toHaveCount(1, { timeout: UI_READY });
        await expect(grid.getByRole("button", { name: /^Connect / })).toHaveCount(0);
        await page.reload({ waitUntil: "domcontentloaded" });
        await expect(page.getByText(OFF_LINE)).toHaveCount(1, { timeout: UI_READY });
        const browse = await browseFromEmptyConnected(page);
        await expect(page.getByText(OFF_LINE)).toHaveCount(1);
        await browse.click();
        await expect(search).toHaveValue(APP_NAME);
        await expect(page.getByRole("combobox", { name: "Auth" })).toHaveText("Auth: Sign in");
        await shot("42-4-connectors-off");
        await page.unrouteAll({ behavior: "ignoreErrors" });
      });
    }
    await verifyNoWrite();
  },
);

// Separate negative fixture leg; this cannot satisfy a trusted DCR/consent run.
test("AT-L-137: untrusted private CA prevents discovery before a vendor request", {
  tag: [profileTag("mcp"), "@mcp-subfeature-mcp-upstream"],
}, async ({ page, actor }) => {
  const { result } = await actor.api.get<{ result: { features?: Record<string, boolean> } }>(MCP_STATUS);
  test.skip(!oauthReleased(result.features), "Not applicable: the §5.4 Console OAuth gate is withheld");
  test.skip(catalogOAuthFixture()?.trust !== "untrusted", "Requires the managed untrusted private-CA variant");
  expect(inspectMcpCatalog().catalogOAuthTrust).toBe("untrusted");
  const before = readCatalogOAuthRequestCounts();
  await page.goto(`${CONNECTORS}?app=${APP_ID}`, { waitUntil: "domcontentloaded" });
  const drawer = page.getByRole("dialog", { name: APP_NAME, exact: true });
  await drawer.getByRole("button", { name: "Set up sign-in", exact: true }).click();
  await drawer.getByRole("button", { name: "Advanced", exact: true }).click();
  await drawer.getByRole("button", { name: "Test discovery", exact: true }).click();
  await expect(drawer.getByText(DISCOVERY_FAILURE, { exact: true })).toBeVisible({ timeout: UI_READY });
  expect(catalogOAuthRequestDelta(before, readCatalogOAuthRequestCounts())).toEqual([]);
});
