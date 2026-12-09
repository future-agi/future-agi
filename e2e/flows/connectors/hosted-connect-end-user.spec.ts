import pg from "pg";
import {
  chromium,
  request,
  type Browser,
  type BrowserContext,
  type Page,
  type TestInfo,
} from "@playwright/test";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import { test, expect } from "../../lib/fixtures";
import { E2E } from "../../lib/env";
import { flowAnnotation } from "../../lib/flow-meta";
import { profileTag } from "../../lib/profile";
import { MCP_MOCK } from "../../lib/public-network";
import { POLL } from "../../lib/state-probe";
import {
  APP_NAME,
  APP_SITE_HOST,
  APP_WEBSITE,
  BROWSER_ARGS,
  MOCK_HOST,
  appProfile,
  callTool,
  mintEndUsersGatewayKey,
  referenceOf,
  startDeveloperApp,
  upstreamToolCalls,
  type DeveloperApp,
} from "../../lib/hosted-connect";

// Hosted connect for an app's own end users (futureagi/agentcc/docs/HOSTED-CONNECT-END-USERS.md),
// walked in a real browser the way an end user of a developer's app meets it:
//   the developer's backend mints a link for its user and the end user opens it;
//   the browser carries the proof to the developer's app, whose backend confirms it;
//   the end user signs in at the upstream and lands on the success page;
//   the app's backend then calls the server through the gateway for that end user;
//   the organization lists and revokes the end user's accounts.
// Runs on the Standalone mcp stack with the upstream sign-in selection and the hosted connect
// overlay (E2E_HOSTED_CONNECT=1, e2e/stack/docker-compose.hosted-connect-e2e.yml):
//   E2E_HOSTED_CONNECT=1 E2E_STACK=standalone E2E_GATEWAY_PROFILE=mcp \
//     bash e2e/stack/with-mcp-subfeatures.sh W08 bin/e2e up
// The upstream is agentcc-mcpmock in OAuth mode, reached by the browser through a host
// mapping of its test name; the "developer app" is a local HTTPS page the test serves.
const ENABLED = process.env.E2E_HOSTED_CONNECT === "1";
const PREVIEW_OFF = process.env.E2E_HOSTED_CONNECT_PREVIEW === "false";
// Round 12's walk: every step's page at 1440 and 390, light and dark, beside its STEPS.md.
const SHOTS =
  process.env.E2E_UX_SHOTS ??
  fileURLToPath(
    new URL(
      "../../../docs/ux/hosted-connect-end-user-walk-r12/",
      import.meta.url,
    ),
  );
const UPDATE_CONFIG = "/agentcc/gateways/default/update-config/";
// The vendor is the fixture catalog's sign-in app over the same mock
// (e2e/stack/mcp-mock/catalog/apps/e2e-echo-oauth, mounted by docker-compose.mcp-e2e.yml):
// added from the catalog, a server is named by its catalog card everywhere an end user looks.
const SERVER_ID = "e2e-echo-oauth";
const VENDOR = "E2E Echo Sign-in";
const OAUTH_APP = `/agentcc/connectors/apps/${SERVER_ID}/oauth/`;
// The identity row every Future AGI page opens with (hosted_connect._ident): the app, a separator
// and the vendor, each its own span; on a narrow card the app and the vendor take a line each.
const IDENT = `${APP_NAME} · ${VENDOR}`;
const escapeRe = (value: string) =>
  value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
/** A day as Future AGI's pages write it, in UTC: "November 25, 2026" (hosted_connect._day). */
const dayOf = (at: number) =>
  new Date(at).toLocaleDateString("en-US", {
    timeZone: "UTC",
    month: "long",
    day: "numeric",
    year: "numeric",
  });
// A link CON-E2E-001 opens and leaves for CON-E2E-002, which opens it again once the preview is
// stopped (on a restarted stack): {"url": ..., "vendor": ...}.
const STOPPED_LINK =
  process.env.E2E_HC_STOPPED_LINK ??
  join(tmpdir(), "hosted-connect-stopped-link.json");
// A run that names the file keeps the connector, so the stopped page can still name the vendor by
// its catalog card; any other run removes it at the end, as the catalog walks expect.
const KEEP_CONNECTOR = process.env.E2E_HC_STOPPED_LINK !== undefined;
// The continue page's heading and button (hosted_connect.hosted_connect_continue).
const CONTINUE_HEADING = `${APP_NAME} uses Future AGI to connect your ${VENDOR} account`;
// The vendor's name already ends in "Sign-in", so the button does not say it twice.
const CONTINUE_BUTTON = `Continue to ${VENDOR}`;

interface Envelope<T> {
  result: T;
}
interface Timing {
  screen: string;
  ms: number;
}

// Every walk page and every page the end user meets when it goes wrong opens on this screen.
const DESKTOP = { width: 1440, height: 900 };
// Each step's page is captured on the same page at four screens: `<NN>-<slug>-<variant>.png`.
const VARIANTS = [
  { name: "1440-light", viewport: DESKTOP, colorScheme: "light" },
  {
    name: "390-light",
    viewport: { width: 390, height: 844 },
    colorScheme: "light",
  },
  { name: "1440-dark", viewport: DESKTOP, colorScheme: "dark" },
  {
    name: "390-dark",
    viewport: { width: 390, height: 844 },
    colorScheme: "dark",
  },
] as const;

async function shot(page: Page, testInfo: TestInfo, name: string) {
  mkdirSync(SHOTS, { recursive: true });
  const path = join(SHOTS, `${name}.png`);
  await page.screenshot({ path, fullPage: true });
  await testInfo.attach(name, { path, contentType: "image/png" });
}

/** The page as it is now, at the four screens, then back to the desktop light screen. `prepare`
 * runs on each screen before its capture (a page that reloads by itself is opened afresh there). */
async function shots(
  page: Page,
  testInfo: TestInfo,
  step: string,
  prepare?: () => Promise<void>,
) {
  for (const v of VARIANTS) {
    await page.setViewportSize(v.viewport);
    await page.emulateMedia({ colorScheme: v.colorScheme });
    if (prepare) await prepare();
    await shot(page, testInfo, `${step}-${v.name}`);
  }
  await page.setViewportSize(DESKTOP);
  await page.emulateMedia({ colorScheme: "light" });
}

/** The value cell of a labelled row on the vendor's consent page (a `dt`/`dd` or `th`/`td` pair). */
const consentRow = (page: Page, label: string) =>
  page.locator(
    `xpath=//*[self::dt or self::th][normalize-space()='${label}']/following-sibling::*[1]`,
  );

// The Copy chip is small to look at, with an invisible tap area (its ::after) about 8px wider on
// every side: a point just outside the drawn chip still lands on the button.
async function expectSmallCopyChip(page: Page) {
  const copy = page.getByRole("button", { name: "Copy reference ID" });
  await expect(copy).toBeVisible();
  await expect(copy).toHaveCSS("font-size", "13px");
  // elementFromPoint sees only the viewport.
  await copy.scrollIntoViewIfNeeded();
  const chip = await copy.boundingBox();
  expect(chip?.height ?? 99).toBeLessThan(32);
  const reach = await copy.evaluate((b) => {
    const r = b.getBoundingClientRect();
    const x = r.left + r.width / 2;
    return [
      document.elementFromPoint(x, r.top - 6),
      document.elementFromPoint(x, r.bottom + 6),
      document.elementFromPoint(r.right + 6, r.top + r.height / 2),
    ].every((e) => e === b);
  });
  expect(reach, "the Copy chip's tap area reaches past its edge").toBe(true);
}

/** Whether any element on the page is drawn in the developer app's old teal (#0f766e, #2dd4bf). */
const usesTeal = (page: Page) =>
  page.evaluate(() => {
    const teal = ["rgb(15, 118, 110)", "rgb(45, 212, 191)"];
    return [...document.querySelectorAll("*")].some((el) => {
      const s = getComputedStyle(el);
      return [
        s.color,
        s.backgroundColor,
        s.borderTopColor,
        s.borderRightColor,
        s.borderBottomColor,
        s.borderLeftColor,
        s.outlineColor,
      ].some((c) => teal.includes(c));
    });
  });

/** Every Future AGI page an end user sees opens with who is asking for which vendor and ends
 * with who runs it, linking the product's own privacy and terms pages. Its title is semibold. */
async function expectFrame(page: Page, ident = IDENT) {
  await expect(page.locator("main .ident-name")).toHaveText(ident);
  await expect(page.getByRole("heading", { level: 1 })).toHaveCSS(
    "font-weight",
    "600",
  );
  const footer = page.locator("footer");
  await expect(footer).toContainText("Secured by Future AGI");
  await expect(footer.getByRole("link", { name: "Privacy" })).toHaveAttribute(
    "href",
    "https://futureagi.com/privacy",
  );
  await expect(footer.getByRole("link", { name: "Terms" })).toHaveAttribute(
    "href",
    "https://futureagi.com/terms",
  );
}

// The unconfirmed continue waits about a minute for its final page.
test.describe.configure({ timeout: 600_000 });

test.skip(
  !ENABLED,
  "needs the hosted connect stack option (E2E_HOSTED_CONNECT=1)",
);

test(
  "CON-E2E-001: an app's end user connects an upstream account through a hosted link, the app uses it, and the organization revokes it",
  {
    tag: ["@flow", profileTag("mcp")],
    annotation: flowAnnotation({
      id: "CON-E2E-001",
      area: "connectors",
      userGoal:
        "A developer's end user connects their own upstream account to the developer's app through a hosted page, the app acts as that user through the gateway, and the organization can see and revoke the connection",
      steps: [
        "the developer registers the app's return origin, website and logo, and mints a link for one of its end users",
        "the end user opens the link and continues",
        "the end user's browser reaches the developer's app with a proof in the URL fragment, and the app's backend confirms it",
        "the end user continues to the upstream, sees the app named on its consent page, approves, and lands on the success page",
        "the app's backend calls a tool through the gateway for that end user",
        "the organization lists the end user's accounts and revokes them",
        "the same call now needs a new connection while another end user and the key's person still work",
        "an expired link, a reused link (connected or not), a wrong proof, an unconfirmed link, a declined sign-in and a stopped preview are each shown to the end user",
      ],
      backendChecks: [
        "the app's website and logo are kept beside its return origin, and reading them back returns no logo bytes",
        "a call for an end user reaches the upstream with that end user's own credential, not the person's",
        "a confirm with another proof is refused and the connection is not completed",
        "revoking one end user leaves another end user and the person connected",
        "after revoke the gateway answers auth_required with connect_required end_user and no link",
      ],
      browserChecks: [
        "the vendor's consent names the app by its own name with its logo served by the stack (not initials), the host of the app's website \"via Future AGI\" and the permissions in words, and returns to /connect/callback/",
        'the start and continue pages say what the app will be able to do (the vendor\'s tools, as the end user); the continue page says the vendor will ask to approve "<App> (via Future AGI)" and that this is expected; the start page says neither the app nor Future AGI sees the password; the success page says the app can now use the account and to disconnect later from the app',
        "the success page names the masked account that was connected",
        "a reused link says whether this end user is already connected and since when, else gives a reference ID to copy",
        "the app's proof-failed page is on the same card as Future AGI's, with a way to start over in the app and a reference to copy",
        "an unconfirmed continue checks by itself with a way back to the app, says it is still waiting with Return to the app first and Keep waiting second, says the app confirmed once it does, and ends in a clear final page after about a minute",
        "a declined sign-in says the end user chose not to let the app access the account, mutes the connector, returns to the app first and offers Try again while the link is still open",
        "each page the end user sees is captured value-free at 1440x900 and 390x844, light and dark",
      ],
    }),
  },
  async ({ actor }, testInfo) => {
    test.skip(
      PREVIEW_OFF,
      "the preview is stopped on this stack: CON-E2E-002 covers it",
    );
    const suffix = `${testInfo.workerIndex}-${Date.now().toString(36)}`;
    const serverId = SERVER_ID;
    const timings: Timing[] = [];
    const browser: Browser = await chromium.launch({ args: BROWSER_ARGS });
    // The developer's app knows the server it connects and what its users call it.
    const dev: DeveloperApp = await startDeveloperApp(
      {
        apiKey: actor.apiKey,
        secretKey: actor.secretKey,
        id: actor.organizationId,
      },
      { serverId, vendor: VENDOR },
    );
    const org = await request.newContext({
      baseURL: E2E.apiUrl,
      extraHTTPHeaders: {
        "X-Api-Key": actor.apiKey,
        "X-Secret-Key": actor.secretKey,
      },
    });
    const gw = await request.newContext();
    const open: BrowserContext[] = [];
    try {
      await test.step("API: seed the catalog's sign-in app over the upstream mock as a per-user connector", async () => {
        // Added the way an organization adds a catalog sign-in app (the Integrations drawer's
        // "Configure OAuth": discovery, then a confirmed dynamic registration, per-user accounts,
        // components/MCPOAuthApp.jsx), not by update-mcp-server: only Connectors may give a server
        // a catalog_ref (serializers/org_config.py connector_catalog_ref_reserved). The sign-in does
        // not change: the record is mcp_oauth with no scopes, so no org or platform client is
        // chosen and the same Future AGI client registers with the mock (choose_client), asking
        // for what the mock's metadata lists. The connector's server serves only through its own
        // virtual server (connector_server_not_own_virtual_server), so the app's backend calls
        // /mcp/v/<server id>, the path a catalog connector's tools have.
        await actor.api.post(UPDATE_CONFIG, { mcp: { enabled: true } });
        const target = {
          provider: "mcp",
          discovery_url: MCP_MOCK.url,
          url_variables: {},
        };
        const found = await actor.api.post<
          Envelope<{ dcr_supported: boolean; registration_host: string | null }>
        >(`${OAUTH_APP}discovery/`, target);
        expect(found.result.dcr_supported).toBe(true);
        const saved = await actor.api.post<
          Envelope<{ configured: boolean; mode: string; registration: string }>
        >(OAUTH_APP, {
          ...target,
          mode: "per_user",
          registration: "dcr",
          confirm_registration: true,
          registration_host: found.result.registration_host,
        });
        expect(saved.result).toMatchObject({
          configured: true,
          mode: "per_user",
          registration: "dcr",
        });
      });
      const info = await actor.api.get<{ id: string }>("/accounts/user-info/");
      const userId = (info as any).id ?? (info as any).result?.id;
      const key = await mintEndUsersGatewayKey(
        actor.organizationId,
        userId,
        `e2e-hc-${suffix}`,
      );
      const path = `/mcp/v/${serverId}`;

      await test.step("developer: register the return origin and the app's website and logo", async () => {
        // One PUT: the origins a link may return to and the app's profile (its website and logo),
        // which the vendor's consent page shows for the app's own client.
        const profile = appProfile();
        const res = await org.put("/agentcc/hosted-connect-settings/", {
          data: { return_origins: [dev.origin], app: profile },
        });
        expect(res.status(), await res.text()).toBe(200);
        // Read back: the origins as sent, the website and that a logo is kept, never the logo's bytes.
        const read = await org.get("/agentcc/hosted-connect-settings/");
        expect(read.status()).toBe(200);
        const body = await read.text();
        expect(body).not.toContain(profile.logo_png.slice(0, 64));
        const saved = (
          JSON.parse(body) as Envelope<{
            return_origins: string[];
            app: { website?: string; has_logo?: boolean };
          }>
        ).result;
        expect(saved.return_origins).toEqual([dev.origin]);
        expect(saved.app).toMatchObject({
          website: APP_WEBSITE,
          has_logo: true,
        });
        // No product path sets the allow-list of success redirects yet (a gap): the control plane's
        // table is written the way its tests write it.
        const seed = new pg.Client({ connectionString: E2E.pgUrl });
        await seed.connect();
        try {
          // The organization shows its own display name to end users, as a real one would.
          await seed.query(
            "UPDATE accounts_organization SET display_name = $1 WHERE id = $2",
            [APP_NAME, actor.organizationId],
          );
          await seed.query(
            "UPDATE agentcc_hosted_connect_settings SET success_redirect_uris = $1::jsonb WHERE organization_id = $2",
            [JSON.stringify([`${dev.origin}/done`]), actor.organizationId],
          );
        } finally {
          await seed.end();
        }
      });

      const mint = async (user: string, successRedirect?: string) => {
        const res = await org.post("/agentcc/connect-links/", {
          data: {
            external_user_id: user,
            server_id: serverId,
            return_url: `${dev.origin}/return`,
            ...(successRedirect
              ? { success_redirect_uri: successRedirect }
              : {}),
          },
        });
        expect(res.status(), await res.text()).toBe(201);
        return (
          (await res.json()) as Envelope<{ url: string; link_id: string }>
        ).result;
      };

      // ---- the end user's walk -------------------------------------------------------------------
      // Only the main walk (`steps`) captures the step pages; the others check the same behaviour
      // on their own screens.
      const walk = async (
        user: string,
        options: {
          viewport?: { width: number; height: number };
          colorScheme?: "dark" | "light";
          subject: string;
          successRedirect?: string;
          steps?: boolean;
        },
      ) => {
        const {
          successRedirect,
          subject,
          steps = false,
          ...contextOptions
        } = options;
        const capture = async (page: Page, step: string) => {
          if (steps) await shots(page, testInfo, step);
        };
        const label = `${user} ${contextOptions.viewport?.width ?? DESKTOP.width} ${contextOptions.colorScheme ?? "light"}`;
        const link = await mint(user, successRedirect);
        const context = await browser.newContext({
          ignoreHTTPSErrors: true,
          viewport: DESKTOP,
          colorScheme: "light",
          ...contextOptions,
        });
        open.push(context);
        await context.addCookies([
          { name: "dev_user", value: user, url: dev.origin },
        ]);
        const page = await context.newPage();
        const t0 = Date.now();
        await page.goto(link.url);
        // 1 Start: the app and the vendor by its catalog name, never its host, and the access in plain points.
        await expectFrame(page);
        const start = page.getByRole("heading", { level: 1 });
        await expect(start).toHaveText(
          `${APP_NAME} uses Future AGI to connect your ${VENDOR} account`,
        );
        await expect(start).not.toContainText(MOCK_HOST);
        // "Sign-in" never breaks at its hyphen.
        await expect(
          start.locator(".nobr", { hasText: /^Sign-in$/ }),
        ).toHaveCount(1);
        await expect(page.locator("main p.able")).toHaveText(
          `${APP_NAME} will be able to:`,
        );
        await expect(page.locator("main").getByRole("listitem")).toHaveText([
          `Use ${VENDOR}'s tools as you`,
          `You sign in with ${VENDOR} directly, so neither ${APP_NAME} nor Future AGI sees your password.`,
          `You can disconnect anytime from ${APP_NAME}.`,
        ]);
        // The button says where it goes: the vendor's own sign-in.
        await expect(
          page.getByRole("button", { name: CONTINUE_BUTTON, exact: true }),
        ).toHaveClass(/primary/);
        await capture(page, "01-start");
        await page.getByRole("button", { name: /continue/i }).click();
        await page.waitForURL(/\/agentcc\/hosted-connect\/.*\/continue\//, {
          timeout: 30_000,
        });
        // 2 Continue: what the app will be able to do, and the name the vendor will ask to approve, before it does.
        await expectFrame(page);
        await expect(page.getByRole("heading", { level: 1 })).toHaveText(
          CONTINUE_HEADING,
        );
        await expect(page.locator("main p.able")).toHaveText(
          `${APP_NAME} will be able to:`,
        );
        await expect(page.locator("main ul.able li")).toHaveText([
          `Use ${VENDOR}'s tools as you`,
        ]);
        await expect(page.locator("main")).toContainText(
          `Next, ${VENDOR} will ask you to approve “${APP_NAME} (via Future AGI)”. That is expected.`,
        );
        await expect(
          page.locator("main p.muted", {
            hasText: `You can disconnect anytime from ${APP_NAME}.`,
          }),
        ).toHaveText(
          `Then you'll return to ${APP_NAME}. You can disconnect anytime from ${APP_NAME}.`,
        );
        await expect(page.locator("main")).not.toContainText(
          "is asking to connect",
        );
        await expect(page.locator("main")).not.toContainText("connects it for");
        await expect(
          page.getByRole("button", { name: CONTINUE_BUTTON, exact: true }),
        ).toHaveClass(/primary/);
        await capture(page, "02-continue");
        // The consent page shows the app's logo, which the stack serves for the app's own client: the
        // first image the browser loads from anywhere but the vendor.
        const logo = page.waitForResponse(
          (r) =>
            r.request().resourceType() === "image" &&
            new URL(r.url()).hostname !== MOCK_HOST,
          { timeout: 30_000 },
        );
        void logo.catch(() => undefined); // awaited below; a failure before then is reported there
        await page.getByRole("button", { name: /continue/i }).click();
        await page.waitForURL(new RegExp(`${MOCK_HOST}`), { timeout: 30_000 });
        // 3 The vendor's consent page names the app's own client, registered for it by Future AGI
        // under the app's name alone, not the id the vendor generated; one line under it with the
        // site it is from (its client_uri's host: the app's own website, never the stack's or a
        // return origin) and "via" the publisher its software statement names (agentcc-mcpmock
        // authorize.go); the app's logo; the permissions in words; and a callback without "agentcc".
        const consent = page.getByRole("heading", { level: 1 });
        await expect(consent).toHaveText(`Authorize ${APP_NAME}`);
        await expect(consent).not.toContainText("mcpmock-client-");
        await expect(consent).not.toContainText("Future AGI");
        await expect(page.locator("p.from")).toHaveText(
          `${APP_SITE_HOST} · via Future AGI`,
        );
        await expect(page.locator("p.from")).not.toContainText("localhost");
        // The logo is an image, not initials, served by the host that serves the callback (the stack).
        const img = page.locator("main header img");
        await expect(img).toBeVisible();
        const src = (await img.getAttribute("src")) ?? "";
        const callback = await page
          .locator("input[name=redirect_uri]")
          .inputValue();
        expect(new URL(src).origin, `${label}: the logo's host`).toBe(
          new URL(callback).origin,
        );
        await expect
          .poll(
            () =>
              img.evaluate(
                (el: HTMLImageElement) => el.complete && el.naturalWidth > 0,
              ),
            { message: `${label}: the logo loads` },
          )
          .toBe(true);
        const served = await logo;
        expect(served.url(), `${label}: the image loaded is the logo`).toBe(
          src,
        );
        expect(served.status(), `${label}: the app's logo`).toBe(200);
        expect(served.headers()["content-type"] ?? "").toMatch(/^image\/png/);
        await expect(consentRow(page, "Permissions")).toContainText(
          "Use this server's tools as you",
        );
        const returnsTo = consentRow(page, "Returns to");
        await expect(returnsTo).toContainText("/connect/callback/");
        await expect(returnsTo).not.toContainText("agentcc");
        await capture(page, "03-vendor-consent");
        // The mock's account chooser is its login_hint field: it names the subject this end user is.
        await page.evaluate((s) => {
          (
            document.querySelector("input[name=login_hint]") as HTMLInputElement
          ).value = s;
        }, subject);
        await page.getByRole("button", { name: "Approve" }).click();
        await page.waitForURL(/\/connect\/callback\//, { timeout: 30_000 });
        expect(
          new URL(page.url()).pathname,
          `${label}: the end user's callback`,
        ).toBe("/connect/callback/");
        // 4 Success: who is connected to what, as which account, how to undo it, and one way back.
        await expectFrame(page);
        await expect(page.getByRole("heading", { level: 1 })).toHaveText(
          `${APP_NAME} is connected to ${VENDOR}`,
        );
        // The mock's id_token names <subject>@example.test; the page shows it masked.
        await expect(page.locator("main")).toContainText(
          "Connected as s***@example.test.",
        );
        await expect(
          page.locator("main strong", { hasText: "s***@example.test" }),
        ).toHaveCount(1);
        await expect(page.locator("main")).not.toContainText(
          `${subject}@example.test`,
        );
        await expect(page.locator("main")).toContainText(
          `${APP_NAME} can now use your ${VENDOR} account. To disconnect later, go to ${APP_NAME}.`,
        );
        await expect(page.locator("main")).not.toContainText(
          "keeps the access",
        );
        await expect(
          page.locator("main p.muted", { hasText: "You can close this tab." }),
        ).toHaveCount(1);
        await expect(page.locator("main")).not.toContainText(
          "You can close this window",
        );
        // An end user has no console: the page names the organization and never sends them there.
        await expect(page.locator("body")).not.toContainText(/Integrations/);
        await expect(page.locator("main a")).toHaveCount(1);
        await expect(
          page.getByRole("link", { name: `Return to ${APP_NAME}` }),
        ).toHaveClass(/primary/);
        if (successRedirect)
          await expect(
            page.getByRole("link", { name: /^Return to/ }),
          ).toHaveAttribute("href", successRedirect);
        else
          await expect(
            page.getByRole("link", { name: /^Return to/ }),
          ).toHaveAttribute("href", `${dev.origin}/`);
        await capture(page, "04-success");
        if (successRedirect) {
          await page.getByRole("link", { name: /^Return to/ }).click();
          await expect(page).toHaveURL(successRedirect);
        }
        timings.push({ screen: label, ms: Date.now() - t0 });
        return { link, page, context };
      };

      const accounts = async (user: string) => {
        const res = await org.get(`/agentcc/end-users/${user}/accounts/`);
        expect(res.status()).toBe(200);
        const json = (await res.json()) as Envelope<any>;
        return (json.result.connections ??
          json.result.results ??
          json.result) as Array<{ server_id: string; status: string }>;
      };
      const echo = (user: string | null, text: string) =>
        callTool(gw, path, key, user, `${serverId}__echo`, { text });
      const answered = (r: { body: any }) =>
        (r.body?.result?.content?.[0]?.text ?? "") as string;
      const denialOf = (r: { body: any }) =>
        r.body?.result?._meta?.["io.futureagi/error"];

      // The mock keeps every call it ever received: this run reads only what comes after this point.
      const seen = (await upstreamToolCalls()).length;
      const upstreamNow = async () => (await upstreamToolCalls()).slice(seen);

      // ---- a: desktop, light ------------------------------------------------------------------
      const beforeA = Date.now();
      const a = await walk("end-user-a", {
        subject: "subject-a",
        successRedirect: `${dev.origin}/done`,
        steps: true,
      });
      await test.step("developer: its backend confirmed the proof the browser brought", async () => {
        expect(dev.confirms.get(a.link.link_id)?.status).toBe(200);
      });
      // While A is connected (before the revoke below), A's spent link says so, in a new browser.
      await test.step("end user: A opens the link again while connected", async () => {
        const context = await browser.newContext({
          ignoreHTTPSErrors: true,
          viewport: DESKTOP,
          colorScheme: "light",
        });
        open.push(context);
        const page = await context.newPage();
        const r = await page.goto(a.link.url);
        expect(r?.status()).toBe(403);
        await expectFrame(page);
        await expect(page.getByRole("heading", { level: 1 })).toHaveText(
          "You're already connected",
        );
        await expect(page.locator("main .status.ok")).toBeVisible();
        await expect(page.locator("main")).toContainText(
          `Your ${VENDOR} account is connected to ${APP_NAME}. This link was already used, so there's nothing more to do.`,
        );
        // And since when: the day A's account was connected, as people write it (UTC).
        const days = [...new Set([dayOf(beforeA), dayOf(Date.now())])]
          .map(escapeRe)
          .join("|");
        await expect(page.locator("main p.muted")).toHaveText(
          new RegExp(`^Connected since (${days})\\.$`),
        );
        await expect(page.locator("main")).not.toContainText(
          "If you just connected",
        );
        await expect(page.locator("main a")).toHaveCount(1);
        const back = page.getByRole("link", { name: `Return to ${APP_NAME}` });
        await expect(back).toHaveClass(/primary/);
        await expect(back).toHaveAttribute("href", `${dev.origin}/done`);
        await shots(page, testInfo, "07-reused-link-connected");
      });

      // ---- c: use ----------------------------------------------------------------------------
      await test.step("use: the app's call for end user A reaches the upstream as A, not the key's person", async () => {
        await expect
          .poll(
            async () => denialOf(await echo("end-user-a", "hello-a")),
            POLL.GATEWAY_SYNC,
          )
          .toBeUndefined();
        const ok = await echo("end-user-a", "hello-a");
        expect(answered(ok)).toContain("hello-a");
        const calls = (await upstreamNow()).filter((c) => c.principal !== "");
        expect(calls.length).toBeGreaterThan(0);
        expect(new Set(calls.map((c) => c.principal))).toEqual(
          new Set(["subject-a"]),
        );
        // The key's own person has no account here, so the same key without the header is refused.
        const person = denialOf(await echo(null, "as-person"));
        expect(person?.code).toBe("auth_required");
        expect(person?.metadata?.connect_required).toBeUndefined();
      });

      // ---- b: a second end user, 390px ---------------------------------------------------------
      const b = await walk("end-user-b", {
        subject: "subject-b",
        viewport: { width: 390, height: 760 },
      });
      expect(dev.confirms.get(b.link.link_id)?.status).toBe(200);
      await test.step("use: end user B has their own account, apart from A's", async () => {
        expect(answered(await echo("end-user-b", "hello-b"))).toContain(
          "hello-b",
        );
        const calls = await upstreamNow();
        const forB = calls.filter((c) => c.principal === "subject-b");
        const forA = calls.filter((c) => c.principal === "subject-a");
        expect(forB.length).toBeGreaterThan(0);
        expect(forA.length).toBeGreaterThan(0);
        expect(new Set([...forA, ...forB].map((c) => c.credential)).size).toBe(
          2,
        );
      });

      // ---- c: a third end user, 390px and dark ---------------------------------------------------
      const c = await walk("end-user-h", {
        subject: "subject-h",
        colorScheme: "dark",
        viewport: { width: 390, height: 760 },
      });
      expect(dev.confirms.get(c.link.link_id)?.status).toBe(200);

      // ---- the key's own person connects too, through the console's own flow ---------------------
      await test.step("person: the key's owner connects their own account on the same server", async () => {
        const person = await request.newContext({
          baseURL: E2E.apiUrl,
          extraHTTPHeaders: {
            Authorization: `Bearer ${actor.tokens.access}`,
            "X-Organization-Id": actor.organizationId,
            "X-Workspace-Id": actor.workspaceId,
          },
        });
        try {
          const start = await person.post(
            `/agentcc/mcp/connect/${serverId}/start/`,
            { data: {} },
          );
          expect(start.status()).toBe(200);
          const cookies = start
            .headersArray()
            .filter((h) => h.name.toLowerCase() === "set-cookie")
            .map((h) => /^([^=]+)=([^;]*)/.exec(h.value)!)
            .map((m) => ({
              name: m[1],
              value: m[2],
              url: E2E.apiUrl.replace("http:", "https:"),
              httpOnly: true,
              sameSite: "Lax" as const,
            }));
          const authorize = (
            (await start.json()) as Envelope<{ authorize_url: string }>
          ).result.authorize_url;
          const context = await browser.newContext({ ignoreHTTPSErrors: true });
          open.push(context);
          await context.addCookies(cookies);
          const page = await context.newPage();
          await page.goto(authorize);
          await page.evaluate(() => {
            (
              document.querySelector(
                "input[name=login_hint]",
              ) as HTMLInputElement
            ).value = "subject-owner";
          });
          await page.getByRole("button", { name: "Approve" }).click();
          await page.waitForURL(/\/agentcc\/mcp\/connect\/callback\//, {
            timeout: 30_000,
          });
          // The console's own callback page, not an end user's: its title and its sentence, which
          // names a catalog connector by its catalog name (mcp_connect._app_name).
          await expect(page.getByRole("heading", { level: 1 })).toHaveText(
            "Connected",
          );
          await expect(page.locator("body")).toContainText(
            `${VENDOR} is connected.`,
          );
        } finally {
          await person.dispose();
        }
        await expect
          .poll(
            async () => denialOf(await echo(null, "as-person")),
            POLL.GATEWAY_SYNC,
          )
          .toBeUndefined();
        expect(answered(await echo(null, "as-person"))).toContain("as-person");
        const mine = (await upstreamNow()).filter(
          (c) => c.principal === "subject-owner",
        );
        expect(mine.length).toBeGreaterThan(0);
      });

      // ---- d: list and revoke -----------------------------------------------------------------
      await test.step("organization: lists A's accounts, revokes A", async () => {
        const rows = await accounts("end-user-a");
        expect(rows.map((r) => [r.server_id, r.status])).toEqual([
          [serverId, "active"],
        ]);
        const gone = await org.delete(
          "/agentcc/end-users/end-user-a/accounts/",
        );
        expect(gone.status()).toBe(200);
        expect(
          ((await gone.json()) as Envelope<{ revoked: number }>).result.revoked,
        ).toBe(1);
        expect(
          (await accounts("end-user-a")).filter((r) => r.status === "active"),
        ).toEqual([]);
      });
      await test.step("use: A now needs a new connection and gets no link; B still works", async () => {
        await expect
          .poll(
            async () =>
              denialOf(await echo("end-user-a", "after-revoke"))?.code,
            POLL.GATEWAY_SYNC,
          )
          .toBe("auth_required");
        const refused = denialOf(await echo("end-user-a", "after-revoke"));
        expect(refused.metadata.connect_required).toBe("end_user");
        expect(refused.metadata.connect_url).toBeUndefined();
        expect(answered(await echo("end-user-b", "still-b"))).toContain(
          "still-b",
        );
        // Revoking an end user leaves the key's own person connected (the purge reaches one slot only).
        expect(answered(await echo(null, "person-still"))).toContain(
          "person-still",
        );
      });

      // ---- e: what the end user sees when it goes wrong -----------------------------------------
      // Each on the desktop light screen, then captured at the four screens as its step.
      const negative = async (
        step: string,
        user: string,
        prepare: (link: { url: string; link_id: string }) => Promise<void>,
        act: (
          page: Page,
          link: { url: string; link_id: string },
        ) => Promise<void>,
      ) => {
        const link = await mint(user);
        await prepare(link);
        const context = await browser.newContext({
          ignoreHTTPSErrors: true,
          viewport: DESKTOP,
          colorScheme: "light",
        });
        open.push(context);
        await context.addCookies([
          { name: "dev_user", value: user, url: dev.origin },
        ]);
        const page = await context.newPage();
        await act(page, link);
        await shots(page, testInfo, step);
        return { page, link };
      };
      const db = new pg.Client({ connectionString: E2E.pgUrl });
      await db.connect();
      try {
        await test.step("end user: an expired link", async () => {
          await negative(
            "06-expired-link",
            "end-user-c",
            async (l) => {
              await db.query(
                "UPDATE agentcc_end_user_connect_link SET expires_at = now() - interval '1 minute' WHERE id = $1",
                [l.link_id],
              );
            },
            async (page, l) => {
              const r = await page.goto(l.url);
              expect(r?.status()).toBe(403);
              await expectFrame(page);
              await expect(page.getByRole("heading", { level: 1 })).toHaveText(
                "This link has expired",
              );
              await expect(page.locator("main .status.clock")).toBeVisible();
              // One full-contrast paragraph: what happened, why, and what to do.
              await expect(page.locator("main > p")).toHaveText([
                `Nothing was connected. For your security, sign-in links expire after a few minutes. Go back to ${APP_NAME} to get a new one.`,
              ]);
              await expect(page.locator("main p.muted")).toHaveCount(0);
              await expect(page.locator("main a")).toHaveCount(1);
              await expect(
                page.getByRole("link", { name: `Return to ${APP_NAME}` }),
              ).toHaveClass(/primary/);
            },
          );
        });
        await test.step("end user: a link that was already used, never connected", async () => {
          await negative(
            "07-reused-link",
            "end-user-d",
            async () => {},
            async (page, l) => {
              await page.goto(l.url);
              await page.getByRole("button", { name: /continue/i }).click();
              await page.waitForURL(/\/continue\//, { timeout: 30_000 });
              // The same link, opened again (a forward, a back button, a second tab). D never
              // signed in, so the page says the one state it is in: the link is spent.
              const r = await page.goto(l.url);
              expect(r?.status()).toBe(403);
              await expectFrame(page);
              await expect(page.getByRole("heading", { level: 1 })).toHaveText(
                "This link was already used",
              );
              await expect(page.locator("main .status.used svg")).toBeVisible();
              await expect(page.locator("main")).toContainText(
                `Your ${VENDOR} account isn't connected yet. Sign-in links work only once, so go back to ${APP_NAME} to get a new link.`,
              );
              await expect(page.locator("main")).not.toContainText(
                "If you just connected",
              );
              await expect(page.locator("main")).not.toContainText(
                "already connected",
              );
              await expect(page.locator("main a")).toHaveCount(1);
              await expect(
                page.getByRole("link", { name: `Return to ${APP_NAME}` }),
              ).toHaveClass(/primary/);
              // A reference to quote (the same one the app's own pages show), saying what it is for,
              // with a small Copy chip that is still easy to tap; no support line.
              await expect(page.locator("main p.ref")).toContainText(
                `If you contact ${APP_NAME} for help, quote this reference ID: ${referenceOf(l.link_id)}`,
              );
              const ref = page.locator("main .ref code");
              await expect(ref).toHaveText(referenceOf(l.link_id));
              await expect(ref).toHaveCSS("user-select", "all");
              await expectSmallCopyChip(page);
              await expect(page.locator("main")).not.toContainText(/support/i);
            },
          );
        });
        // The proof-refused link and the browser that opened it, for the unconfirmed continue's final page.
        let refusedPage: Page | undefined;
        let refusedLinkId = "";
        await test.step("end user: the app's backend refuses the proof", async () => {
          dev.tamperNextProof();
          const confirmsAfterRefusal = dev.confirms.size + 1;
          const { page, link: refused } = await negative(
            "08-proof-failed",
            "end-user-e",
            async () => {},
            async (page, l) => {
              await page.goto(l.url);
              await page.getByRole("button", { name: /continue/i }).click();
              // The app's own page on the same card as Future AGI's: who is asking for which vendor,
              // an error mark, the vendor by name, the likely cause, one way on (start over in the
              // app), a reference to quote, where to get help, and Future AGI's trust line under the card.
              await expect(page.getByRole("heading", { level: 1 })).toHaveText(
                `We could not connect your ${VENDOR} account`,
                { timeout: 30_000 },
              );
              await expectFrame(page);
              // The identity row as Future AGI's: the app and the vendor apart, a line each on a narrow card.
              await expect(page.locator("main .ident-app")).toHaveText(
                APP_NAME,
              );
              await expect(page.locator("main .ident-vendor")).toHaveText(
                VENDOR,
              );
              await expect(page.locator("main .ident-sep")).toBeVisible();
              await page.setViewportSize({ width: 390, height: 844 });
              await expect(page.locator("main .ident-sep")).toBeHidden();
              await page.setViewportSize(DESKTOP);
              await expect(page.locator("header")).toHaveCount(0);
              await expect(
                page
                  .locator("main .status.error")
                  .getByRole("img", { name: "Error" }),
              ).toBeVisible();
              // The error mark's "!" is drawn heavier than Future AGI's other marks.
              await expect(page.locator("main .status.error svg")).toHaveCSS(
                "stroke-width",
                "3px",
              );
              await expect(page.locator("main")).toContainText(
                "We couldn't confirm this sign-in, so nothing was connected.",
              );
              await expect(page.locator("main")).not.toContainText(
                "started by you",
              );
              // The advice names the page's one button.
              await expect(
                page.locator("main p.muted", { hasText: "This can happen" }),
              ).toHaveText(
                `This can happen if the link was opened in a different browser. Select Start over in ${APP_NAME} to get a new link.`,
              );
              await expect(page.locator("main")).not.toContainText(
                "did not pass",
              );
              // Two buttons (start over, copy the reference) and one link (support): no second way
              // back beside Start over.
              await expect(
                page.locator("main").getByRole("button"),
              ).toHaveCount(2);
              await expect(
                page.getByRole("button", { name: `Start over in ${APP_NAME}` }),
              ).toHaveClass(/primary/);
              await expect(
                page.getByRole("link", { name: `Back to ${APP_NAME}` }),
              ).toHaveCount(0);
              await expect(page.locator("main .actions > *")).toHaveCount(1);
              await expect(
                page.locator("main .actions > form"),
              ).toHaveAttribute("action", "/retry");
              const ref = page.locator("main .ref code");
              await expect(ref).toHaveText(/^HC-[0-9A-F]{8}$/);
              await expect(ref).toHaveText(referenceOf(l.link_id));
              await expect(ref).toHaveCSS("user-select", "all");
              await expect(page.locator("main p.ref")).toContainText(
                `If you contact ${APP_NAME} for help, quote this reference ID: ${referenceOf(l.link_id)}`,
              );
              // The Copy chip is the same small chip as Future AGI's, as easy to tap.
              await expectSmallCopyChip(page);
              await expect(
                page.locator("main p.muted", { hasText: "Still stuck?" }),
              ).toHaveText(`Still stuck? Contact ${APP_NAME} support`);
              await expect(page.locator("main a")).toHaveCount(1);
              await expect(
                page.getByRole("link", { name: `Contact ${APP_NAME} support` }),
              ).toHaveAttribute("href", "/support");
              expect(
                (await page.request.get(`${dev.origin}/support`)).status(),
              ).toBe(200);
              // Future AGI's lavender in both themes, its error tone in each; nothing in the app's old teal.
              expect(await page.content()).not.toMatch(/#0f766e|#2dd4bf/i);
              const tone = {
                light: "rgb(145, 32, 24)",
                dark: "rgb(255, 180, 171)",
              };
              for (const colorScheme of ["dark", "light"] as const) {
                await page.emulateMedia({ colorScheme });
                expect(await usesTeal(page), colorScheme).toBe(false);
                await expect(
                  page.locator("main .status.error"),
                  colorScheme,
                ).toHaveCSS("color", tone[colorScheme]);
              }
            },
          );
          // Following on by hand does not start a sign-in: the page waits for the app's confirmation.
          const link = [...dev.confirms.entries()].pop()!;
          expect(link[0]).toBe(refused.link_id);
          expect(link[1].status).toBe(404);
          // Starting over here gets a new link from the app's backend and opens Future AGI's start
          // page for it; the refused link is left as it was for the unconfirmed continue below.
          await page
            .getByRole("button", { name: `Start over in ${APP_NAME}` })
            .click();
          await page.waitForURL(
            /\/agentcc\/hosted-connect\/[^/]+\/start\/\?link=/,
            { timeout: 30_000 },
          );
          expect(page.url()).not.toBe(refused.url);
          await expectFrame(page);
          await expect(page.getByRole("heading", { level: 1 })).toHaveText(
            CONTINUE_HEADING,
          );
          expect(dev.confirms.size).toBe(confirmsAfterRefusal);
          refusedPage = page;
          refusedLinkId = link[0];
        });
        await test.step("end user: the continue page waits for the app, checking by itself, and moves on", async () => {
          // The app's backend has the proof but has not confirmed yet when its page sends the browser on.
          dev.holdNextConfirm();
          const link = await mint("end-user-i");
          const context = await browser.newContext({
            ignoreHTTPSErrors: true,
            viewport: DESKTOP,
            colorScheme: "light",
          });
          open.push(context);
          await context.addCookies([
            { name: "dev_user", value: "end-user-i", url: dev.origin },
          ]);
          const page = await context.newPage();
          await page.goto(link.url);
          await page.getByRole("button", { name: /continue/i }).click();
          await page.waitForURL(/\/continue\//, { timeout: 30_000 });
          const continueUrl = page.url().split("?")[0];
          // Waiting: what for, how long it usually takes, that it checks by itself, a way to look now
          // and a way back to the app meanwhile. Nothing more is said while the wait is short.
          const waiting = `Waiting for ${APP_NAME} to finish connecting…`;
          const slowHeading = `Still waiting for ${APP_NAME}`;
          const slow = `${APP_NAME} hasn't confirmed yet. You can wait here or go back; nothing has been connected.`;
          await expectFrame(page);
          await expect(page.getByRole("heading", { level: 1 })).toHaveText(
            waiting,
          );
          await expect(
            page.locator("main .status.wait .spinner"),
          ).toBeVisible();
          await expect(page.locator("main")).toContainText(
            "This usually takes a few seconds. This page checks automatically and moves on by itself.",
          );
          await expect(page.getByRole("status")).toHaveCount(0);
          await expect(page.locator("main")).not.toContainText(
            "Checking automatically",
          );
          await expect(page.locator("main .actions > *")).toHaveText([
            "Check again",
            `Return to ${APP_NAME}`,
          ]);
          const again = page.getByRole("link", { name: "Check again" });
          await expect(again).toHaveClass(/secondary/);
          await expect(again).toHaveAttribute("href", /\/continue\/\?n=1$/);
          const leave = page.getByRole("link", {
            name: `Return to ${APP_NAME}`,
          });
          await expect(leave).toHaveClass(/secondary/);
          await expect(leave).toHaveAttribute("href", `${dev.origin}/`);
          expect((await page.request.get(`${dev.origin}/`)).status()).toBe(200);
          await expect(page.locator("main")).not.toContainText(
            "its own server",
          );
          // The check is a meta refresh (no script runs on this page); nothing is clicked.
          const refresh = page.locator('head meta[http-equiv="refresh"]');
          await expect(refresh).toHaveAttribute(
            "content",
            /^2;\s*url=\/agentcc\/hosted-connect\/.+\/continue\/\?n=1$/,
          );
          await page.waitForURL(/\/continue\/\?n=[1-9]\d*$/, {
            timeout: 15_000,
          });
          await expect(page.getByRole("heading", { level: 1 })).toHaveText(
            waiting,
          );
          // ?n=3 is the last look before the wait runs long (about 7 s in); its refresh waits 3 s, so
          // each screen opens it afresh and is captured before it looks again.
          await shots(page, testInfo, "09-unconfirmed-continue", async () => {
            await page.goto(`${continueUrl}?n=3`);
            await expect(refresh).toHaveAttribute(
              "content",
              /^3;\s*url=.+\/continue\/\?n=4$/,
            );
            await expect(page.getByRole("heading", { level: 1 })).toHaveText(
              waiting,
            );
            await expect(page.getByRole("status")).toHaveCount(0);
          });
          // About ten seconds in (?n=4 on) the page says it is still waiting and that nothing has
          // been connected, leads with the way back to the app and offers to keep waiting, still
          // checking by itself. A later check waits 8 s, time for the four screens.
          await page.goto(`${continueUrl}?n=7`);
          await expect(refresh).toHaveAttribute(
            "content",
            /^8;\s*url=.+\/continue\/\?n=8$/,
          );
          await expect(page.getByRole("heading", { level: 1 })).toHaveText(
            slowHeading,
          );
          await expect(page.getByRole("status")).toHaveText(slow);
          await expect(
            page.locator("main p.muted", {
              hasText: "This page keeps checking by itself.",
            }),
          ).toHaveCount(1);
          await expect(page.locator("main")).not.toContainText(
            "taking longer than usual",
          );
          await expect(
            page.locator("main .status.wait .spinner"),
          ).toBeVisible();
          await expect(page.locator("main .actions > *")).toHaveText([
            `Return to ${APP_NAME}`,
            "Keep waiting",
          ]);
          await expect(
            page.getByRole("link", { name: `Return to ${APP_NAME}` }),
          ).toHaveClass(/(^|\s)primary(\s|$)/);
          const keep = page.getByRole("link", { name: "Keep waiting" });
          await expect(keep).toHaveClass(/(^|\s)secondary(\s|$)/);
          await expect(keep).toHaveAttribute("href", /\/continue\/\?n=8$/);
          await shots(page, testInfo, "09-unconfirmed-slow");
          // The app confirms: the page's next check lands on a page that says so by itself, which
          // still waits for a click before the vendor's sign-in.
          expect(await dev.release()).toBe(200);
          await expect(page.getByRole("heading", { level: 1 })).toHaveText(
            `${APP_NAME} confirmed: continuing to ${VENDOR}`,
            { timeout: 30_000 },
          );
          await expectFrame(page);
          await expect(page.locator("main .status.ok svg")).toBeVisible();
          await expect(page.locator("main")).toContainText(
            `Next, ${VENDOR} will ask you to approve “${APP_NAME} (via Future AGI)”. That is expected.`,
          );
          await expect(page.locator("main").getByRole("button")).toHaveCount(1);
          await expect(
            page.getByRole("button", { name: CONTINUE_BUTTON, exact: true }),
          ).toHaveClass(/primary/);
          await expect(page.getByRole("link", { name: "Cancel" })).toHaveClass(
            /secondary/,
          );
          await expect(refresh).toHaveCount(0);
          expect(new URL(page.url()).hostname).not.toBe(MOCK_HOST);
          await shots(page, testInfo, "09-unconfirmed-advanced");
        });
        await test.step("end user: the app never confirms, so the continue page ends after about a minute", async () => {
          // The proof-refused link of 08, in the browser that opened it: never confirmed.
          const page = refusedPage!;
          await page.goto(
            `${E2E.apiUrl}/agentcc/hosted-connect/${actor.organizationId}/${refusedLinkId}/continue/`,
          );
          await expect(page.getByRole("heading", { level: 1 })).toHaveText(
            `Waiting for ${APP_NAME} to finish connecting…`,
          );
          // The page gets there by itself.
          await expect(page.getByRole("heading", { level: 1 })).toHaveText(
            `${APP_NAME} didn't finish connecting`,
            { timeout: 120_000 },
          );
          await expectFrame(page);
          await expect(page.locator("main .status.error")).toBeVisible();
          await expect(page.locator("main")).toContainText(
            `${APP_NAME} didn't confirm this connection, so nothing was connected. Go back to ${APP_NAME} and start again, or try again here.`,
          );
          const back = page.getByRole("link", {
            name: `Return to ${APP_NAME}`,
          });
          await expect(back).toHaveClass(/primary/);
          await expect(back).toHaveAttribute("href", `${dev.origin}/`);
          // Trying again starts the wait over (no ?n=).
          const again = page.getByRole("link", {
            name: "Try again",
            exact: true,
          });
          await expect(again).toHaveClass(/secondary/);
          await expect(again).toHaveAttribute(
            "href",
            new RegExp(
              `/agentcc/hosted-connect/${actor.organizationId}/${refusedLinkId}/continue/$`,
            ),
          );
          expect(
            await page
              .locator("main .actions > *")
              .evaluateAll((els) => els.map((e) => e.textContent?.trim())),
          ).toEqual([`Return to ${APP_NAME}`, "Try again"]);
          await expect(
            page.locator('head meta[http-equiv="refresh"]'),
          ).toHaveCount(0);
          await shots(page, testInfo, "09-unconfirmed-final");
          const rows = await db.query(
            "SELECT count(*)::int AS n FROM agentcc_mcp_credential c JOIN agentcc_end_user u ON u.id = c.end_user_id WHERE u.external_user_id = $1",
            ["end-user-e"],
          );
          expect(rows.rows[0].n).toBe(0);
        });
        await test.step("end user: declines at the upstream", async () => {
          const link = await mint("end-user-f");
          const context = await browser.newContext({
            ignoreHTTPSErrors: true,
            viewport: DESKTOP,
            colorScheme: "light",
          });
          open.push(context);
          await context.addCookies([
            { name: "dev_user", value: "end-user-f", url: dev.origin },
          ]);
          const page = await context.newPage();
          await page.goto(link.url);
          await page.getByRole("button", { name: /continue/i }).click();
          await page.waitForURL(/\/continue\//, { timeout: 30_000 });
          await page.getByRole("button", { name: /continue/i }).click();
          await page.waitForURL(new RegExp(MOCK_HOST), { timeout: 30_000 });
          await page.getByRole("button", { name: "Deny" }).click();
          await page.waitForURL(/\/connect\/callback\//, { timeout: 30_000 });
          expect(new URL(page.url()).pathname).toBe("/connect/callback/");
          await expectFrame(page);
          // Nothing is connected, so the connector between the two marks is muted.
          await expect(page.locator("main .ident")).toHaveClass(
            /(^|\s)off(\s|$)/,
          );
          await expect(page.getByRole("heading", { level: 1 })).toHaveText(
            "Not connected",
          );
          // What the end user chose and what it means for the app, in one line; the buttons say
          // what to do, so no line repeats them.
          await expect(page.locator("main > p")).toHaveText([
            `You chose not to let ${APP_NAME} access your ${VENDOR} account.`,
          ]);
          await expect(page.locator("main p.muted")).toHaveCount(0);
          await expect(page.locator("main")).not.toContainText("declined");
          await expect(page.locator("main")).not.toContainText(
            "To connect later",
          );
          // After a refusal the way back leads; the link is still open, so Try again is offered
          // second.
          const back = page.getByRole("link", {
            name: `Return to ${APP_NAME}`,
          });
          await expect(back).toHaveAttribute("href", `${dev.origin}/`);
          await expect(back).toHaveClass(/primary/);
          const again = page.getByRole("button", {
            name: "Try again",
            exact: true,
          });
          await expect(again).toHaveClass(/secondary/);
          const retry = page.locator("main form", { has: again });
          await expect(retry).toHaveAttribute("method", /^post$/i);
          await expect(retry).toHaveAttribute(
            "action",
            new RegExp(
              `/agentcc/hosted-connect/${actor.organizationId}/${link.link_id}/continue/$`,
            ),
          );
          expect(
            await page
              .locator("main .actions > *")
              .evaluateAll((els) => els.map((e) => e.tagName)),
          ).toEqual(["A", "FORM"]);
          await expect(page.locator("main a")).toHaveCount(1);
          await expect(
            page.getByRole("link", { name: "Connect again" }),
          ).toHaveCount(0);
          await expect(page.locator("body")).not.toContainText(/Integrations/);
          await shots(page, testInfo, "10-declined");
          // Trying again goes straight back to the vendor's consent for the same app.
          await again.click();
          await page.waitForURL(new RegExp(MOCK_HOST), { timeout: 30_000 });
          await expect(page.getByRole("heading", { level: 1 })).toHaveText(
            `Authorize ${APP_NAME}`,
          );
        });
      } finally {
        await db.end();
      }
      await test.step("end user: a link for CON-E2E-002 to open once the preview is stopped", async () => {
        // Opened here, so it is spent: once the preview is stopped it still proves its app,
        // however long the stack takes to come back.
        const stopped = await mint("end-user-g");
        const start = new URL(stopped.url);
        const spent = await gw.post(`${start.origin}${start.pathname}`, {
          form: { link: start.searchParams.get("link") ?? "" },
          maxRedirects: 0,
        });
        expect(spent.status()).toBe(303);
        mkdirSync(dirname(STOPPED_LINK), { recursive: true });
        // The connector names the vendor while it stays; removed, the page shows the server's id.
        writeFileSync(
          STOPPED_LINK,
          JSON.stringify({
            url: stopped.url,
            vendor: KEEP_CONNECTOR ? VENDOR : SERVER_ID,
          }),
        );
      });
      await testInfo.attach("timings", {
        contentType: "application/json",
        body: JSON.stringify(timings),
      });
      console.log("HOSTED-CONNECT-TIMINGS", JSON.stringify(timings));
    } finally {
      for (const c of open) await c.close();
      await browser.close();
      // Leave the worker's organization without the connector, as the catalog walks expect to find it,
      // unless this run keeps the stopped link's vendor named for CON-E2E-002 (KEEP_CONNECTOR).
      if (!KEEP_CONNECTOR)
        await actor.api
          .delete(`/agentcc/connectors/apps/${SERVER_ID}/add/`)
          .catch(() => undefined);
      await dev.close();
      await org.dispose();
      await gw.dispose();
    }
  },
);

test(
  "CON-E2E-002: with the hosted connect preview stopped, an end user who opens a link is told the page is not available",
  {
    tag: ["@flow", profileTag("mcp")],
    annotation: flowAnnotation({
      id: "CON-E2E-002",
      area: "connectors",
      userGoal:
        "When an organization or the deployment has stopped hosted connect, an end user who opens an old link is told so plainly",
      steps: [
        "the app's backend cannot mint a link while the preview is stopped",
        "an end user opens a link minted before the preview was stopped and sees that the app has paused account connections, with a way back to it",
        "an end user opens a link that proves no app and sees that account connections are paused, with a way to close the page",
      ],
      backendChecks: [
        "the mint and the hosted page both answer 404 and write nothing",
      ],
      browserChecks: [
        "the page is captured at 1440x900 and 390x844, light and dark",
      ],
    }),
  },
  async ({ actor }, testInfo) => {
    test.skip(
      !PREVIEW_OFF,
      "needs the stack started with E2E_HOSTED_CONNECT_PREVIEW=false",
    );
    const org = await request.newContext({
      baseURL: E2E.apiUrl,
      extraHTTPHeaders: {
        "X-Api-Key": actor.apiKey,
        "X-Secret-Key": actor.secretKey,
      },
    });
    const browser = await chromium.launch();
    try {
      const minted = await org.post("/agentcc/connect-links/", {
        data: {
          external_user_id: "end-user-g",
          server_id: "x",
          return_url: "https://localhost:1/return",
        },
      });
      expect(minted.status()).toBe(404);
      const context = await browser.newContext({
        viewport: DESKTOP,
        colorScheme: "light",
      });
      const page = await context.newPage();
      // A real link, minted and opened by CON-E2E-001 before the preview was stopped: it proves its
      // app, so the page names the app and the vendor, says the app has paused account connections
      // and sends the person back to the app.
      const stopped = existsSync(STOPPED_LINK)
        ? (JSON.parse(readFileSync(STOPPED_LINK, "utf8")) as {
            url: string;
            vendor: string;
          })
        : null;
      if (stopped) {
        const named = await page.goto(stopped.url);
        expect(named?.status()).toBe(404);
        await expectFrame(page, `${APP_NAME} · ${stopped.vendor}`);
        await expect(page.getByRole("heading", { level: 1 })).toHaveText(
          `${APP_NAME} has paused account connections`,
        );
        await expect(page.locator("main .status.pause")).toBeVisible();
        await expect(page.locator("main")).toContainText(
          `Connecting your ${stopped.vendor} account to ${APP_NAME} is paused for now. Nothing was connected, and nothing was changed.`,
        );
        await expect(page.locator("main a")).toHaveCount(1);
        await expect(
          page.getByRole("link", { name: `Return to ${APP_NAME}` }),
        ).toHaveClass(/primary/);
        await shots(page, testInfo, "11-preview-stopped");
      }
      const res = await page.goto(
        `${E2E.apiUrl}/agentcc/hosted-connect/${actor.organizationId}/start/?link=stopped`,
      );
      expect(res?.status()).toBe(404);
      // This link proves no app (no link can be minted while the preview is stopped), so the row
      // names none and the page says what is paused without one, with nowhere to send the person:
      // its one action closes the page (shown by its script; without one a line says so).
      await expectFrame(page, "Account connection");
      await expect(page.getByRole("heading", { level: 1 })).toHaveText(
        "Account connections are paused",
      );
      await expect(page.locator("main")).toContainText(
        "Connecting accounts here is paused for now. Nothing was connected, and nothing was changed.",
      );
      await expect(
        page.locator("main p.muted", {
          hasText:
            "Future AGI runs this sign-in page for the app you came from. Go back to that app and try again later.",
        }),
      ).toHaveCount(1);
      await expect(page.locator("main")).not.toContainText("sent you here");
      await expect(page.locator("main a")).toHaveCount(0);
      await expect(page.locator("main button")).toHaveCount(1);
      await expect(
        page.getByRole("button", { name: "Close this page", exact: true }),
      ).toBeVisible();
      await expect(
        page.getByRole("button", { name: "Close this page", exact: true }),
      ).toHaveClass(/primary/);
      await expect(page.locator("main #close-hint")).toBeHidden();
      await shots(
        page,
        testInfo,
        stopped ? "11-preview-stopped-unnamed" : "11-preview-stopped",
      );
    } finally {
      await browser.close();
      await org.dispose();
    }
  },
);
