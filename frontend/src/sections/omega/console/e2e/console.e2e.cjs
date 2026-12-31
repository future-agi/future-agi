/* eslint-env node */
// The real Future AGI build framing a fake EE Console (fake-console.cjs) that
// speaks omega-embed/1 the way the EE Console does.
const { expect, test } = require("playwright/test");

const {
  FAKE,
  consoleFrame,
  control,
  expectConnected,
  framePage,
  keepLocal,
  msFromFirstHelloTo,
  parentSurfaces,
  pathOf,
  recordFirstHello,
  setHostTheme,
  SHOWN_AT_ONCE_MS,
  waitForConsoleFrame,
} = require("./helpers.cjs");

const childState = async (page) =>
  (await waitForConsoleFrame(page)).evaluate(() => window.__console);

const SIGN_IN_EXPIRED_TITLE = "Your sign-in to this site has expired";
const SIGN_IN_EXPIRED_DESCRIPTION =
  "Reload the page to sign in again. If this comes back after a reload, ask your administrator to check the sign-in for this site.";
const SIGN_IN_EXPIRED_ACTION = "Reload page";
const SIGN_IN_EXPIRED_BANNER_TEST_ID = "omega-console-sign-in-expired";
const SIGN_IN_EXPIRED_RELOAD_TEST_ID = "omega-console-sign-in-expired-reload";

test.describe("Console frame against a fake Console", () => {
  let host;

  test.beforeEach(async ({ context, request }) => {
    await keepLocal(context);
    host = control(request, FAKE);
    await host.reset();
  });

  test("hands the Console a freshly minted assertion as its key, never through a URL or storage", async ({
    page,
  }) => {
    await page.goto(`${FAKE}/dashboard/console`);
    await expectConnected(page);

    // The Console's first route corrects the parent URL in place.
    await expect.poll(() => pathOf(page)).toBe("/dashboard/console/chat");
    await expect
      .poll(async () => (await childState(page)).keyHash)
      .not.toBeNull();

    const child = await childState(page);
    const server = await host.state();
    expect(server.exchanges.length).toBeGreaterThanOrEqual(1);
    expect(
      server.exchanges.every((call) => call.audience === "omega-squad"),
    ).toBe(true);
    expect(server.exchanges.every((call) => call.query === "")).toBe(true);
    // The key the Console holds is the last assertion Future AGI minted.
    expect(child.keyHash).toBe(server.mintedHashes.at(-1));
    expect(child.rejected).toEqual([]);

    const surfaces = await parentSurfaces(page);
    for (const token of server.minted) {
      expect(surfaces).not.toContain(token);
    }

    const frame = page.getByTestId("omega-embed-frame");
    await expect(frame).toHaveAttribute("title", "Omega Console");
    await expect(frame).toHaveAttribute("referrerpolicy", "no-referrer");
    // The Console on this site needs no local-network permission (that is
    // for a Console served from this computer on another origin); only
    // clipboard-write, for its "Copy reference" (lane CONSOLE-HOST, CP P6).
    await expect(frame).toHaveAttribute("allow", "clipboard-write");
    expect(await frame.getAttribute("sandbox")).toBeNull();
    await expect(page).toHaveTitle("Omega Console");
  });

  test("keeps /dashboard/console/<path> and the Console route in step, with Back and reload", async ({
    page,
  }) => {
    await page.goto(`${FAKE}/dashboard/console/agents`);
    await expectConnected(page);
    const frame = await waitForConsoleFrame(page);
    await expect(frame.locator("#title")).toHaveText("Workspace Agents");
    expect(pathOf(page)).toBe("/dashboard/console/agents");

    await frame.locator('[data-nav="/inbox"]').click();
    await expect.poll(() => pathOf(page)).toBe("/dashboard/console/inbox");

    await frame.locator('[data-nav="/skills"]').click();
    await expect.poll(() => pathOf(page)).toBe("/dashboard/console/skills");

    // Back walks the Console's pages through the parent URL.
    await page.goBack();
    await expect.poll(() => pathOf(page)).toBe("/dashboard/console/inbox");
    await expect(frame.locator("#title")).toHaveText("Inbox");
    expect((await childState(page)).navigations).toContain("/inbox");

    // A deep link opens the Console on that page.
    await page.goto(`${FAKE}/dashboard/console/skills/sk1?version=2`);
    await expectConnected(page);
    const deep = await waitForConsoleFrame(page);
    await expect(deep.locator("#route")).toHaveText("/skills/sk1?version=2");

    await page.reload();
    await expectConnected(page);
    await expect(
      (await waitForConsoleFrame(page)).locator("#route"),
    ).toHaveText("/skills/sk1?version=2");
    expect(pathOf(page)).toBe("/dashboard/console/skills/sk1?version=2");
  });

  test("follows the Future AGI theme, also when it changes", async ({
    page,
  }) => {
    await page.addInitScript(() => {
      if (!window.sessionStorage.getItem("e2e-theme-seeded")) {
        window.localStorage.setItem(
          "settings",
          JSON.stringify({ themeMode: "dark" }),
        );
        window.sessionStorage.setItem("e2e-theme-seeded", "1");
      }
    });
    await page.goto(`${FAKE}/dashboard/console`);
    await expectConnected(page);
    const frame = await waitForConsoleFrame(page);
    await expect(frame.locator("html")).toHaveAttribute("data-theme", "dark");

    await setHostTheme(page, "light");
    await expect.poll(async () => (await childState(page)).theme).toBe("light");
    await expect(frame.locator("html")).not.toHaveAttribute(
      "data-theme",
      "dark",
    );

    await setHostTheme(page, "dark");
    await expect.poll(async () => (await childState(page)).theme).toBe("dark");
  });

  test("the Console's 'Future AGI' entry brings the user back to Future AGI", async ({
    page,
  }) => {
    await page.goto(`${FAKE}/dashboard/console/agents`);
    await expectConnected(page);
    const frame = await waitForConsoleFrame(page);

    await frame.getByRole("button", { name: "Future AGI" }).click();

    await expect.poll(() => pathOf(page)).toBe("/dashboard");
    await expect(page.getByTestId("harness-future-agi")).toHaveText(
      "Future AGI page /dashboard",
    );

    // Back returns to the Console page the user left.
    await page.goBack();
    await expect.poll(() => pathOf(page)).toBe("/dashboard/console/agents");
    await expectConnected(page);
  });

  test("ignores navigate requests from anything but the keyed Console frame", async ({
    page,
  }) => {
    await page.goto(`${FAKE}/dashboard/console/agents`);
    await expectConnected(page);

    // The page itself, and a sibling frame on the same site, ask to navigate.
    await page.evaluate(() => {
      window.postMessage(
        { type: "embed.navigate", path: "/dashboard/pwned" },
        "*",
      );
      const sibling = document.createElement("iframe");
      sibling.srcdoc =
        "<script>parent.postMessage({type:'embed.navigate',path:'/dashboard/pwned'},'*')</script>";
      document.body.appendChild(sibling);
    });
    // The keyed frame with a path that is not a plain same-site path.
    await consoleFrame(page).evaluate(() => {
      window.parent.postMessage(
        { type: "embed.navigate", path: "//evil.example/x" },
        window.location.origin,
      );
    });
    await page.waitForTimeout(1_000);

    expect(pathOf(page)).toBe("/dashboard/console/agents");
    await expect(page.getByTestId("harness-future-agi")).toHaveCount(0);
    await expectConnected(page);
  });

  test("a role without Omega gets a calm explanation, one exchange, and Reconnect works", async ({
    page,
  }) => {
    await host.mode({ exchange: "refused" });
    await recordFirstHello(page);
    await page.goto(`${FAKE}/dashboard/console`);

    const gate = page.getByTestId("omega-embed-gate");
    // The reason shows as soon as the exchange answers, not after a wait.
    expect(await msFromFirstHelloTo(page, "needs-key")).toBeLessThan(
      SHOWN_AT_ONCE_MS,
    );
    await expect(gate).toContainText(
      "Omega Console isn't available for your role",
    );
    await expect(page.getByTestId("omega-embed-frame")).toBeHidden();
    await expect(gate.getByRole("button", { name: /directly/ })).toHaveCount(0);

    // The Console keeps saying hello; Future AGI does not ask again.
    await expect
      .poll(async () => (await childState(page)).hellos)
      .toBeGreaterThan(3);
    expect((await host.state()).exchanges).toHaveLength(1);

    await host.mode({ exchange: "ok" });
    await gate.getByRole("button", { name: "Reconnect" }).click();
    await expectConnected(page);
    const server = await host.state();
    expect((await childState(page)).keyHash).toBe(server.mintedHashes.at(-1));
  });

  test("Omega not set up on the backend reads as a sign-in problem, not a broken page", async ({
    page,
  }) => {
    await host.mode({ exchange: "unavailable" });
    await recordFirstHello(page);
    await page.goto(`${FAKE}/dashboard/console`);
    const gate = page.getByTestId("omega-embed-gate");
    expect(await msFromFirstHelloTo(page, "needs-key")).toBeLessThan(
      SHOWN_AT_ONCE_MS,
    );
    await expect(gate).toContainText(
      "Omega Console can't sign you in right now",
    );
    await expect(gate.getByRole("button", { name: "Reconnect" })).toBeVisible();
  });

  test("says the Console is unavailable when nothing answers, and recovers on Try again", async ({
    page,
  }) => {
    await host.mode({ consoleUp: false });
    await page.goto(`${FAKE}/dashboard/console`);

    const gate = page.getByTestId("omega-embed-gate");
    await expect(gate).toContainText("Opening Omega Console");
    await expect(gate).toHaveAttribute("data-state", "timeout", {
      timeout: 30_000,
    });
    // The host answers /omega/console/ with a plain 404. The title is the
    // same for every role; the body (routing detail or "ask your admin")
    // depends on levels this harness doesn't set, so it isn't read here.
    await expect(gate).toContainText(
      "Omega Console isn't reachable from this deployment",
    );
    await expect(gate).not.toContainText("Opening Omega Console");
    await expect(framePage(page)).toHaveAttribute("data-state", "timeout");

    await host.mode({ consoleUp: true });
    await gate.getByRole("button", { name: "Try again" }).click();
    await expectConnected(page);
  });

  // A stack that doesn't route /omega/console/ to the Console, where the 404
  // also refuses to be framed (X-Frame-Options: DENY). The browser blocks the
  // page yet still fires the frame's load event, and no hello ever comes.
  test("a 404 that refuses to be framed ends on the timeout panel, never an endless spinner", async ({
    page,
  }) => {
    await host.mode({ consoleUp: false, consoleDenyFraming: true });
    // The stand-in serves what such a stack serves.
    const direct = await page.request.get(`${FAKE}/omega/console/?embed=1`);
    expect(direct.status()).toBe(404);
    expect(direct.headers()["x-frame-options"]).toBe("DENY");

    // Every time the frame asks for the Console's page.
    const frameLoads = [];
    page.on("request", (request) => {
      if (
        request.resourceType() === "document" &&
        new URL(request.url()).pathname.startsWith("/omega/console/")
      ) {
        frameLoads.push(request.url());
      }
    });
    const started = Date.now();
    await page.goto(`${FAKE}/dashboard/console`);

    const gate = page.getByTestId("omega-embed-gate");
    await expect(gate).toHaveAttribute("data-state", "timeout", {
      timeout: 30_000,
    });
    const loadsAtPanel = frameLoads.length;
    expect(loadsAtPanel).toBeGreaterThanOrEqual(1);
    // Keep reading past 10 s from the start, and for more than one hello
    // bound after the panel came up: a frame that reloaded itself would start
    // the wait again and bring the spinner back.
    const until = Math.max(started + 10_500, Date.now() + 7_000);
    const states = new Set();
    while (Date.now() < until) {
      states.add(await gate.getAttribute("data-state"));
      await page.waitForTimeout(250);
    }
    expect([...states]).toEqual(["timeout"]);
    expect(frameLoads).toHaveLength(loadsAtPanel);

    await expect(gate).toContainText(
      "Omega Console isn't reachable from this deployment",
    );
    await expect(gate.getByRole("button", { name: "Try again" })).toBeVisible();
    await expect(page.getByText("Opening Omega Console…")).toHaveCount(0);
    await expect(framePage(page)).toHaveAttribute("data-state", "timeout");
  });

  test("shows sign-in expired wording on the panel when opened after expiry, reloads on click, and clears on focus after recovery", async ({
    page,
  }) => {
    await host.mode({ signInProxyRedirect: true });
    await page.goto(`${FAKE}/dashboard/console`);
    await page.evaluate(() => {
      window.__signInReloadMarker = "before-reload";
    });

    const gate = page.getByTestId("omega-embed-gate");
    const banner = page.getByTestId(SIGN_IN_EXPIRED_BANNER_TEST_ID);
    const gateReload = gate.getByTestId(SIGN_IN_EXPIRED_RELOAD_TEST_ID);
    const pageReload = page.getByTestId(SIGN_IN_EXPIRED_RELOAD_TEST_ID);
    const tryAgain = gate.getByRole("button", { name: "Try again" });
    const reconnect = gate.getByRole("button", { name: "Reconnect" });

    // Mount check + 2 s confirmation marks the session expired while the frame
    // settles on timeout; the panel replaces its unreachable wording and button
    // with the shared sign-in words and no separate banner appears.
    await expect(gate).toHaveAttribute("data-state", "timeout", {
      timeout: 30_000,
    });
    await expect(gate).toContainText(SIGN_IN_EXPIRED_TITLE);
    await expect(gate).toContainText(SIGN_IN_EXPIRED_DESCRIPTION);
    await expect(gateReload).toBeVisible();
    await expect(gateReload).toHaveText(SIGN_IN_EXPIRED_ACTION);
    await expect(gate).not.toContainText("isn't reachable");
    await expect(tryAgain).toHaveCount(0);
    await expect(reconnect).toHaveCount(0);
    await expect(banner).toHaveCount(0);
    // Nothing reloads by itself when expiry is detected.
    expect(await page.evaluate(() => window.__signInReloadMarker)).toBe(
      "before-reload",
    );

    // Clicking "Reload page" while expired triggers a real top-level reload.
    let topReloads = 0;
    const onRequest = (request) => {
      if (
        request.isNavigationRequest() &&
        request.frame() === page.mainFrame() &&
        new URL(request.url()).pathname.startsWith("/dashboard/console")
      ) {
        topReloads += 1;
      }
    };
    page.on("request", onRequest);
    await Promise.all([page.waitForEvent("load"), gateReload.click()]);
    page.off("request", onRequest);

    expect(topReloads).toBeGreaterThanOrEqual(1);
    expect(
      await page.evaluate(() => window.__signInReloadMarker ?? null),
    ).toBeNull();

    // After the reload the sign-in proxy is still redirecting, so the expired
    // panel returns after the mount check + 2 s confirm.
    await expect(gate).toHaveAttribute("data-state", "timeout", {
      timeout: 30_000,
    });
    await expect(gate).toContainText(SIGN_IN_EXPIRED_TITLE);
    await expect(banner).toHaveCount(0);

    // Once the health address answers normally again, returning focus asks at
    // once and clears the sign-in expired message; the panel's button works.
    await host.mode({ signInProxyRedirect: false });
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(page.getByText(SIGN_IN_EXPIRED_TITLE)).toHaveCount(0);
    await expect(page.getByText(SIGN_IN_EXPIRED_DESCRIPTION)).toHaveCount(0);
    await expect(pageReload).toHaveCount(0);
    await expect(banner).toHaveCount(0);
    await expect(tryAgain).toBeVisible();
    await tryAgain.click();
    await expectConnected(page);
  });

  test("shows a banner above an open Console on the real 60 s check, keeps the frame on screen at 390 px, and dismisses on focus", async ({
    page,
  }) => {
    const mountHealthz = page.waitForResponse(
      (response) =>
        new URL(response.url()).pathname === "/omega/api/healthz" &&
        response.status() === 200,
    );
    await page.goto(`${FAKE}/dashboard/console`);
    await mountHealthz;
    await expectConnected(page);
    const frame = await waitForConsoleFrame(page);
    await expect(frame.locator("#title")).toHaveText("Chat");

    const banner = page.getByTestId(SIGN_IN_EXPIRED_BANNER_TEST_ID);
    const embedFrame = page.getByTestId("omega-embed-frame");
    await expect(banner).toHaveCount(0);

    await page.evaluate(() => {
      window.__signInBeforeExpiry = true;
    });
    await frame.evaluate(() => {
      window.__signInFrameAlive = true;
    });

    // Enable sign-in proxy redirects while the Console is already open and
    // wait for the real once-a-minute check plus the 2 s confirmation.
    await host.mode({ signInProxyRedirect: true });
    await expect(banner).toBeVisible({ timeout: 75_000 });

    const bannerReload = banner.getByTestId(SIGN_IN_EXPIRED_RELOAD_TEST_ID);
    await expect(banner).toContainText(SIGN_IN_EXPIRED_TITLE);
    await expect(banner).toContainText(SIGN_IN_EXPIRED_DESCRIPTION);
    await expect(bannerReload).toBeVisible();
    await expect(bannerReload).toHaveText(SIGN_IN_EXPIRED_ACTION);
    await expect(page.getByTestId("omega-embed-gate")).toHaveCount(0);
    await expect(framePage(page)).toHaveAttribute("data-state", "connected");
    await expect(embedFrame).toBeVisible();
    await expect(frame.locator("#title")).toHaveText("Chat");
    expect(await page.evaluate(() => window.__signInBeforeExpiry)).toBe(true);

    const desktopBannerBox = await banner.boundingBox();
    const desktopFrameBox = await embedFrame.boundingBox();
    expect(desktopBannerBox).not.toBeNull();
    expect(desktopFrameBox).not.toBeNull();
    expect(desktopBannerBox.y + desktopBannerBox.height).toBeLessThanOrEqual(
      desktopFrameBox.y + 1,
    );

    // At 390 px wide the banner wraps above the Console and the bottom of the
    // Console frame stays inside the viewport with no off-screen overflow.
    await page.setViewportSize({ width: 390, height: 800 });
    await expect
      .poll(() =>
        page.evaluate(() => ({
          width: window.innerWidth,
          height: window.innerHeight,
        })),
      )
      .toEqual({ width: 390, height: 800 });
    await page.evaluate(
      () =>
        new Promise((resolve) => {
          window.requestAnimationFrame(() => {
            window.requestAnimationFrame(resolve);
          });
        }),
    );

    const narrowBannerBox = await banner.boundingBox();
    const narrowReloadBox = await bannerReload.boundingBox();
    const narrowFrameBox = await embedFrame.boundingBox();
    const metrics = await page.evaluate(() => {
      const main = document.querySelector("main");
      return {
        scrollWidth: document.scrollingElement.scrollWidth,
        scrollHeight: document.scrollingElement.scrollHeight,
        innerWidth: window.innerWidth,
        innerHeight: window.innerHeight,
        mainScrollHeight: main ? main.scrollHeight : 0,
        mainClientHeight: main ? main.clientHeight : 0,
      };
    });

    expect(narrowBannerBox).not.toBeNull();
    expect(narrowReloadBox).not.toBeNull();
    expect(narrowFrameBox).not.toBeNull();
    expect(metrics.scrollWidth).toBeLessThanOrEqual(390);
    expect(narrowBannerBox.x).toBeGreaterThanOrEqual(0);
    expect(narrowBannerBox.x + narrowBannerBox.width).toBeLessThanOrEqual(391);
    expect(narrowReloadBox.x + narrowReloadBox.width).toBeLessThanOrEqual(391);
    expect(narrowBannerBox.y + narrowBannerBox.height).toBeLessThanOrEqual(
      narrowFrameBox.y + 1,
    );
    expect(narrowFrameBox.height).toBeGreaterThan(0);
    expect(narrowFrameBox.y + narrowFrameBox.height).toBeLessThanOrEqual(
      metrics.innerHeight + 1,
    );
    expect(metrics.scrollHeight).toBeLessThanOrEqual(metrics.innerHeight + 1);
    expect(metrics.mainScrollHeight).toBeLessThanOrEqual(
      metrics.mainClientHeight + 1,
    );

    // Restoring normal answers and focusing the window dismisses the banner
    // immediately without reloading or restarting the open Console frame.
    await host.mode({ signInProxyRedirect: false });
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(banner).toHaveCount(0);
    await expectConnected(page);
    await expect(embedFrame).toBeVisible();
    expect(await frame.evaluate(() => window.__signInFrameAlive)).toBe(true);
  });
});
