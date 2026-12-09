// OME-36 merged finish: the browser walk of the Sandboxes recovery screen on the
// Standalone stack (published futureagi/standalone:latest, UI root replaced by the
// merged production build, nginx config from deploy/standalone/nginx.conf).
//
// Re-run (from the repo root):
//   PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers node docs/ux/ome36-merged/walk.mjs
// Env:
//   WALK_BASE      app URL                      (default http://localhost:3000)
//   WALK_CREDS     owner creds file, KEY=VALUE  OWNER_EMAIL, OWNER_PASSWORD
//   WALK_MEMBER    member creds file, KEY=VALUE MEMBER_EMAIL, MEMBER_PASSWORD
//   WALK_STATE     scratch dir for signed-in storage states (outside the repo)
//   WALK_OUT       output dir for screenshots + walk.json (default: this file's dir)
//   WALK_ONLY      optional filter, e.g. "s3" or "s3-member"
// Credentials are read from the files and never printed.
//
// S1 is real: only the Omega console switch (config.js) and the Sandboxes product
// admission (/api/capabilities) are added in the browser, exactly as
// e2e/flows/walks/sandboxes-unavailable.spec.ts answerOmega does. S2-S6 also
// script the Omega answers (session exchange, readyz, the sandbox list, and the
// sandbox settings read if the page asks) with the bodies of
// frontend/src/sections/omega/sandboxes/__tests__/ListRecoveryWire.test.jsx.
import { createRequire } from "node:module";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const repo = path.resolve(here, "../../..");
const require = createRequire(path.join(repo, "e2e/package.json"));
const { chromium } = require("playwright");

const BASE = process.env.WALK_BASE ?? "http://localhost:3000";
const CREDS = process.env.WALK_CREDS ?? "/srv/fleet/work/o36proof/creds";
const MEMBER =
  process.env.WALK_MEMBER ?? "/srv/fleet/work/o36proof/member-creds";
const STATE = process.env.WALK_STATE ?? "/srv/fleet/work/o36proof/walk-state";
const OUT = process.env.WALK_OUT ?? here;
const ONLY = process.env.WALK_ONLY ?? "";
const UI_READY = 60_000;
const SETTLE_MS = 3_000;

const readKv = (file) =>
  Object.fromEntries(
    fs
      .readFileSync(file, "utf8")
      .split("\n")
      .map((l) => l.trim())
      .filter((l) => l && !l.startsWith("#") && l.includes("="))
      .map((l) => {
        const i = l.indexOf("=");
        return [
          l.slice(0, i).trim(),
          l
            .slice(i + 1)
            .trim()
            .replace(/^['"]|['"]$/g, ""),
        ];
      }),
  );

const SCHEMA = "omega-workspace-sandboxes/v1";
const OFF = "sandboxes_unavailable";
const offList = (canEdit, reason) => ({
  schemaVersion: SCHEMA,
  sandboxes: [],
  caps: {
    sizes: [],
    templates: [],
    settings: { canEdit },
    createRefusal: {
      field: "deployment",
      code: OFF,
      ...(reason === undefined ? {} : { reason }),
    },
  },
});

const SCENES = [
  {
    id: "s1",
    name: "Standalone install without Omega (real)",
    cause: "HOST",
    title: "Sandboxes are off on this deployment",
    real: true,
  },
  {
    id: "s2",
    name: "off by admin (not enabled on this deployment)",
    cause: "HOST",
    title: "Sandboxes are off on this deployment",
    answer: (canEdit) => ({
      status: 200,
      json: offList(canEdit, "Sandboxes are not enabled on this deployment."),
    }),
  },
  {
    id: "s3",
    name: "off by deployment (file storage and account services)",
    cause: "REASON",
    title: "Sandboxes are unavailable on this deployment",
    answer: () => ({
      status: 409,
      json: {
        code: OFF,
        reason:
          "Sandboxes need file storage and account services, and neither is connected.",
      },
    }),
  },
  {
    id: "s4",
    name: "not available on this install (no host, no reason)",
    cause: "HOST",
    title: "Sandboxes are off on this deployment",
    answer: (canEdit) => ({ status: 200, json: offList(canEdit) }),
  },
  {
    id: "s5",
    name: "recovering (upgrade in progress)",
    cause: "REASON",
    title: "Sandboxes are unavailable on this deployment",
    answer: (canEdit) => ({
      status: 200,
      json: offList(canEdit, "Sandboxes are paused during an upgrade."),
    }),
  },
  {
    id: "s6",
    name: "unknown (answered 503, no reason)",
    cause: "SERVICE",
    title: "Sandboxes are unavailable",
    answer: () => ({ status: 503, json: { code: OFF } }),
  },
];
const VARIANTS = [
  {
    id: "1440-light",
    viewport: { width: 1440, height: 900 },
    colorScheme: "light",
    checked: true,
  },
  {
    id: "390-light",
    viewport: { width: 390, height: 844 },
    colorScheme: "light",
    isMobile: true,
  },
  {
    id: "1440-dark",
    viewport: { width: 1440, height: 900 },
    colorScheme: "dark",
  },
];
const LEGACY_TEXT = "Couldn't show sandbox recovery.";
const GENERIC_TEXT = "Omega can't complete this request right now.";
// synthetic test value: a made-up one-use Omega sign-in, only ever answered by this page's own routes
const SIGN_IN = {
  tokenType: "Bearer",
  accessToken: "omega_delegate_walk.synthetic.value",
  expiresIn: 45,
};

// Installed before any page script: records every appearance of the legacy
// fallback text / legacy screen, the generic session panel, and the first
// appearance of the redesigned recovery screen, with performance.now() stamps.
function flashProbe([legacyText, genericText]) {
  const log = {
    legacy: [],
    generic: [],
    recoveryFirst: null,
    recoveryCauses: [],
    focusLoss: [],
    href: location.href,
  };
  window.__walkFlash = log;
  let legacyOn = false;
  let genericOn = false;
  let lastCause = null;
  let hadFocusInside = false;
  const scan = () => {
    const body = document.body;
    if (!body) return;
    const t = Math.round(performance.now());
    const text = body.innerText || "";
    const legacyEl = document.querySelector(
      '[data-testid="sandboxes-unavailable"]',
    );
    const legacyNow = Boolean(legacyEl) || text.includes(legacyText);
    if (legacyNow && !legacyOn)
      log.legacy.push({
        t,
        testid: Boolean(legacyEl),
        text: text.includes(legacyText),
      });
    legacyOn = legacyNow;
    const genericNow = text.includes(genericText);
    if (genericNow && !genericOn) log.generic.push({ t });
    genericOn = genericNow;
    const rec = document.querySelector('[data-testid="sandboxes-recovery"]');
    if (rec && log.recoveryFirst === null)
      log.recoveryFirst = { t, cause: rec.getAttribute("data-cause") };
    const cause = rec ? rec.getAttribute("data-cause") : null;
    if (cause !== lastCause) {
      log.recoveryCauses.push({ t, cause });
      lastCause = cause;
    }
    const active = document.activeElement;
    const inside =
      active && active !== body && active !== document.documentElement;
    // Focus moves pass through <body> between focusout and focusin; only a loss
    // that is still there 150 ms later counts.
    if (hadFocusInside && !inside) {
      setTimeout(() => {
        const a = document.activeElement;
        if (!a || a === document.body)
          log.focusLoss.push({ t, confirmedAt: Math.round(performance.now()) });
      }, 150);
    }
    hadFocusInside = Boolean(inside);
  };
  new MutationObserver(scan).observe(document, {
    childList: true,
    subtree: true,
    characterData: true,
    attributes: true,
  });
  document.addEventListener("focusout", () => setTimeout(scan, 0), true);
  document.addEventListener("focusin", () => setTimeout(scan, 0), true);
}

const corsFor = (route) => {
  const origin = route.request().headers()["origin"];
  return origin
    ? {
        "access-control-allow-origin": origin,
        "access-control-allow-credentials": "true",
        vary: "Origin",
      }
    : {};
};

/** The console switch and product admission, as answerOmega does (every scene, S1 included). */
async function admit(context) {
  await context.route(/\/config\.js(\?.*)?$/, async (route) => {
    const response = await route.fetch();
    const body = `${await response.text()}\n;window.__FUTURE_AGI_CONFIG__ = Object.assign(window.__FUTURE_AGI_CONFIG__ || {}, { VITE_OMEGA_CONSOLE: "1" });\n`;
    await route.fulfill({ response, body });
  });
  await context.route(/\/api\/capabilities\/?(\?.*)?$/, async (route) => {
    const response = await route.fetch();
    const body = await response.json();
    const add = (bag) => {
      if (bag && typeof bag === "object")
        bag.features = {
          ...(bag.features ?? {}),
          omega_sandboxes: { allowed: true },
        };
    };
    add(body);
    add(body?.result);
    await route.fulfill({ response, json: body });
  });
}

/** S2-S6: only the Omega answers. */
async function answerOmega(context, scene, canEdit, ledger) {
  await context.route(
    /\/accounts\/omega\/session-exchange\/?(\?.*)?$/,
    async (route) => {
      const request = route.request();
      if (request.method() === "OPTIONS") {
        await route.fulfill({
          status: 204,
          headers: {
            ...corsFor(route),
            "access-control-allow-methods": "POST, OPTIONS",
            "access-control-allow-headers":
              request.headers()["access-control-request-headers"] ?? "*",
          },
        });
        return;
      }
      ledger.push("POST session-exchange");
      await route.fulfill({
        status: 200,
        headers: corsFor(route),
        json: SIGN_IN,
      });
    },
  );
  await context.route(/\/omega\/api\/readyz(\?.*)?$/, (route) => {
    ledger.push("GET readyz");
    return route.fulfill({ status: 200, json: { status: "ok" } });
  });
  await context.route(
    /\/omega\/api\/workspace\/sandboxes\/settings\/?(\?.*)?$/,
    async (route) => {
      if (route.request().method() !== "GET") return route.fallback();
      ledger.push("GET settings");
      const a = scene.answer(canEdit);
      // The settings read on an off deployment refuses with the same cause as the list.
      const reason = a.json?.caps?.createRefusal?.reason ?? a.json?.reason;
      await route.fulfill({
        status: a.status === 200 ? 409 : a.status,
        json: { code: OFF, ...(reason ? { reason } : {}) },
      });
    },
  );
  await context.route(
    /\/omega\/api\/workspace\/sandboxes\/?(\?.*)?$/,
    async (route) => {
      if (route.request().method() !== "GET") return route.fallback();
      ledger.push("GET list");
      const reads = ledger.filter((x) => x === "GET list").length;
      await route.fulfill(
        (scene.then && reads > 1 ? scene.then : scene.answer)(canEdit),
      );
    },
  );
}

async function signIn(browser, role, email, password) {
  const file = path.join(STATE, `${role}.json`);
  const context = await browser.newContext({
    viewport: { width: 1440, height: 900 },
  });
  const page = await context.newPage();
  await page.goto(`${BASE}/auth/jwt/login`);
  await page.locator('input[name="email"]').fill(email);
  await page.locator('input[name="password"]').fill(password);
  await page.locator('button[type="submit"]').first().click();
  await page.waitForURL((u) => !u.pathname.startsWith("/auth/jwt/login"), {
    timeout: UI_READY,
  });
  // After sign-in the app passes through /auth/jwt/setup-org while it reads the
  // onboarding state; a finished onboarding then moves on to the dashboard.
  await page
    .waitForURL((u) => !u.pathname.startsWith("/auth/"), { timeout: 30_000 })
    .catch(() => {});
  await page.waitForLoadState("networkidle").catch(() => {});
  await page.waitForTimeout(2_000);
  const landed = new URL(page.url()).pathname;
  await context.storageState({ path: file });
  await context.close();
  return { file, landed };
}

async function readScreen(page) {
  return page.evaluate(
    ([legacyText, genericText]) => {
      const rec = document.querySelector('[data-testid="sandboxes-recovery"]');
      const h2 = rec?.querySelector("h2");
      const text = document.body.innerText || "";
      return {
        cause: rec?.getAttribute("data-cause") ?? null,
        title: h2?.textContent?.trim() ?? null,
        legacyPresent:
          Boolean(
            document.querySelector('[data-testid="sandboxes-unavailable"]'),
          ) || text.includes(legacyText),
        genericPresent: text.includes(genericText),
      };
    },
    [LEGACY_TEXT, GENERIC_TEXT],
  );
}

const flashOf = (page) => page.evaluate(() => window.__walkFlash ?? null);

async function waitScreen(page) {
  await page.waitForFunction(
    ([legacyText, genericText]) => {
      const t = document.body?.innerText || "";
      return (
        document.querySelector('[data-testid="sandboxes-recovery"] h2') ||
        document.querySelector('[data-testid="sandboxes-unavailable"]') ||
        t.includes(legacyText) ||
        t.includes(genericText)
      );
    },
    [LEGACY_TEXT, GENERIC_TEXT],
    { timeout: UI_READY },
  );
  await page.waitForTimeout(SETTLE_MS);
}

async function runOne(browser, { scene, role, variant, stateFile }) {
  const context = await browser.newContext({
    viewport: variant.viewport,
    colorScheme: variant.colorScheme,
    isMobile: Boolean(variant.isMobile),
    hasTouch: Boolean(variant.isMobile),
    storageState: stateFile,
    serviceWorkers: "block",
    permissions: ["clipboard-read", "clipboard-write"],
  });
  await context.addInitScript(flashProbe, [LEGACY_TEXT, GENERIC_TEXT]);
  const ledger = [];
  const consoleErrors = [];
  const failed = new Set();
  await admit(context);
  if (!scene.real) await answerOmega(context, scene, role === "admin", ledger);
  context.on("request", (r) => {
    const u = new URL(r.url());
    if (
      scene.real &&
      (u.pathname.startsWith("/omega/") ||
        u.pathname.includes("/accounts/omega/"))
    )
      ledger.push(`${r.method()} ${u.pathname} (real)`);
  });
  const page = await context.newPage();
  page.on("console", (m) => {
    if (m.type() === "error" && !m.text().startsWith("Failed to load resource"))
      consoleErrors.push(m.text().slice(0, 200));
  });
  page.on("response", (r) => {
    if (r.status() >= 400)
      failed.add(
        `${r.status()} ${r.request().method()} ${new URL(r.url()).pathname}`,
      );
  });
  const file = `${scene.id}-${role}-${variant.id}.png`; // swap probes: swap-<a>-<b>-<role>-1440-light.png
  const entry = {
    scene: scene.id,
    name: scene.name,
    role,
    variant: variant.id,
    expectedCause: scene.cause,
  };
  const flash = {
    load: null,
    checkAgain: null,
    afterPreview: null,
    reload: null,
  };
  try {
    await page.goto(`${BASE}/dashboard/sandboxes`);
    await waitScreen(page);
    Object.assign(entry, await readScreen(page));
    flash.load = await flashOf(page);
    await page.screenshot({ path: path.join(OUT, file), fullPage: true });
    entry.file = file;
    entry.url = new URL(page.url()).pathname;

    if (variant.checked && entry.cause) {
      const rec = page.getByTestId("sandboxes-recovery");
      const check = rec.getByTestId("recovery-action-check-again");
      await check.focus();
      const before = await page.evaluate(() => performance.now());
      await check.click();
      await page
        .waitForFunction(
          () => {
            const r = document.querySelector(
              '[data-testid="recovery-check-result"]',
            );
            const b = document.querySelector(
              '[data-testid="recovery-action-check-again"]',
            );
            return (
              r &&
              r.innerText.trim() &&
              !(b && b.getAttribute("aria-busy") === "true")
            );
          },
          null,
          { timeout: 30_000 },
        )
        .catch(() => {});
      await page.waitForTimeout(SETTLE_MS);
      entry.checkResult = (
        await rec
          .getByTestId("recovery-check-result")
          .innerText()
          .catch(() => "")
      ).trim();
      entry.checkOutcome = await rec
        .getByTestId("recovery-check-result")
        .getAttribute("data-outcome")
        .catch(() => null);
      entry.focusAfterCheck = await page.evaluate(() => {
        const a = document.activeElement;
        if (!a || a === document.body) return "body";
        return (
          a.getAttribute("data-testid") ||
          `${a.tagName.toLowerCase()}${a.id ? `#${a.id}` : ""}`
        );
      });
      const f = await flashOf(page);
      flash.checkAgain = {
        sinceMs: Math.round(before),
        legacy: f.legacy.filter((x) => x.t >= before),
        generic: f.generic.filter((x) => x.t >= before),
        causes: f.recoveryCauses.filter((x) => x.t >= before),
        focusLoss: f.focusLoss.filter((x) => x.t >= before),
      };
      const toggle = rec.getByTestId("recovery-preview-toggle");
      if (await toggle.count()) {
        await toggle.click();
        await rec
          .getByTestId("recovery-preview")
          .waitFor({ timeout: 5_000 })
          .catch(() => {});
      }
      entry.previewOpen =
        (await rec.getByTestId("recovery-preview").count()) > 0;
      const after = await readScreen(page);
      entry.causeAfterCheck = after.cause;
      entry.titleAfterCheck = after.title;
      entry.legacyAfterCheck = after.legacyPresent;
      entry.genericAfterCheck = after.genericPresent;
      const g = await flashOf(page);
      flash.afterPreview = {
        legacy: g.legacy.filter((x) => x.t >= before),
        generic: g.generic.filter((x) => x.t >= before),
      };
      await page.mouse.move(0, 0);
      await page.waitForTimeout(600); // let the toggle's ripple fade
      entry.checkedFile = `${scene.id}-${role}-${variant.id}-checked.png`;
      await page.screenshot({
        path: path.join(OUT, entry.checkedFile),
        fullPage: true,
      });
    }

    // A reload: the probe re-installs on the new document.
    await page.reload();
    await waitScreen(page);
    flash.reload = await flashOf(page);
    const r = await readScreen(page);
    entry.causeAfterReload = r.cause;
    entry.legacyAfterReload = r.legacyPresent;
  } catch (error) {
    entry.error = String(error.message ?? error).slice(0, 400);
    await page
      .screenshot({ path: path.join(OUT, `ERR-${file}`), fullPage: true })
      .catch(() => {});
  }
  const seen = (f) => Boolean(f && f.legacy && f.legacy.length);
  entry.flashSeen =
    seen(flash.load) ||
    seen(flash.checkAgain) ||
    seen(flash.afterPreview) ||
    seen(flash.reload);
  entry.genericSeen = [
    flash.load,
    flash.checkAgain,
    flash.afterPreview,
    flash.reload,
  ].some((f) => f && f.generic && f.generic.length);
  entry.flash = flash;
  entry.focusLost =
    Boolean(flash.checkAgain?.focusLoss?.length) ||
    entry.focusAfterCheck === "body";
  entry.omegaRequests = [...new Set(ledger)];
  entry.consoleErrors = consoleErrors.slice(0, 5);
  entry.failedResponses = [...failed];
  if (scene.swapCheck) {
    entry.ok =
      !entry.error &&
      entry.causeAfterCheck === scene.cause &&
      !entry.legacyAfterCheck &&
      !entry.genericAfterCheck &&
      !entry.flashSeen &&
      !entry.focusLost;
    await context.close();
    return entry;
  }
  entry.ok =
    !entry.error &&
    entry.cause === scene.cause &&
    entry.title === scene.title &&
    !entry.legacyPresent &&
    !entry.genericPresent &&
    !entry.flashSeen &&
    (!variant.checked ||
      (entry.causeAfterCheck === scene.cause &&
        !entry.legacyAfterCheck &&
        !entry.genericAfterCheck)) &&
    entry.causeAfterReload === scene.cause;
  await context.close();
  return entry;
}

async function main() {
  fs.mkdirSync(STATE, { recursive: true, mode: 0o700 });
  fs.mkdirSync(OUT, { recursive: true });
  const owner = readKv(CREDS);
  const member = readKv(MEMBER);
  const browser = await chromium.launch();
  const roles = [
    {
      role: "admin",
      ...(await signIn(
        browser,
        "admin",
        owner.OWNER_EMAIL,
        owner.OWNER_PASSWORD,
      )),
    },
    {
      role: "member",
      ...(await signIn(
        browser,
        "member",
        member.MEMBER_EMAIL,
        member.MEMBER_PASSWORD,
      )),
    },
  ];
  console.log(
    "signed in:",
    roles.map((r) => `${r.role} -> ${r.landed}`).join(", "),
  );
  const out = [];
  for (const { role, file } of roles) {
    for (const variant of VARIANTS) {
      for (const scene of SCENES) {
        if (ONLY === "swap") break;
        const key = `${scene.id}-${role}-${variant.id}`;
        if (ONLY && !key.startsWith(ONLY)) continue;
        const entry = await runOne(browser, {
          scene,
          role,
          variant,
          stateFile: file,
        });
        out.push(entry);
        console.log(
          `${key}: ok=${entry.ok} cause=${entry.cause} flash=${entry.flashSeen} focus=${entry.focusAfterCheck ?? "-"}${entry.error ? ` ERROR ${entry.error}` : ""}`,
        );
      }
    }
  }
  // Swap probes (1440 light): Check again gets a different answer than the first
  // read, so the screen swaps under a focused Check again. Records where focus
  // lands, and whether the legacy fallback ever flashed during the swap.
  const swaps = [];
  if (!ONLY || ONLY === "swap") {
    const by = Object.fromEntries(SCENES.map((x) => [x.id, x]));
    const pairs = [
      ["s2", "s6"],
      ["s3", "s5"],
      ["s6", "s3"],
    ];
    for (const { role, file } of roles) {
      for (const [a, b] of pairs) {
        const scene = {
          ...by[a],
          id: `swap-${a}-${b}`,
          name: `${by[a].name} -> ${by[b].name}`,
          cause: by[b].cause,
          title: by[b].title,
          answer: by[a].answer,
          then: by[b].answer,
          swapCheck: true,
        };
        const entry = await runOne(browser, {
          scene,
          role,
          variant: VARIANTS[0],
          stateFile: file,
        });
        swaps.push(entry);
        console.log(
          `${scene.id}-${role}: cause ${entry.cause} -> ${entry.causeAfterCheck} flash=${entry.flashSeen} focus=${entry.focusAfterCheck} focusLost=${entry.focusLost}`,
        );
      }
    }
  }
  await browser.close();
  if (swaps.length)
    fs.writeFileSync(
      path.join(OUT, "walk-swaps.json"),
      `${JSON.stringify(swaps, null, 1)}\n`,
    );
  if (ONLY === "swap") return;
  const receiptFile = path.join(OUT, ONLY ? `walk-${ONLY}.json` : "walk.json");
  fs.writeFileSync(receiptFile, `${JSON.stringify(out, null, 1)}\n`);
  const ok = out.filter((e) => e.ok).length;
  const checked = out.filter((e) => e.checkedFile && e.ok).length;
  console.log(
    `screens ok ${ok}/${out.length}; checked ok ${checked}; flash ever seen: ${out.some((e) => e.flashSeen)}; generic ever seen: ${out.some((e) => e.genericSeen)}; focus lost: ${
      out
        .filter((e) => e.focusLost)
        .map((e) => `${e.scene}-${e.role}`)
        .join(",") || "none"
    }`,
  );
}

main().catch((error) => {
  console.error(error);
  process.exit(1);
});
