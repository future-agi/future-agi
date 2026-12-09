import { mkdir, writeFile } from "node:fs/promises";
import {
  getBrowser,
  FAKE_JWT,
  PORTS,
} from "/srv/fleet/work/r14a/harness/grade14/harness/lib.mjs";

const root = "/srv/fleet/work/r14a";
const build = process.argv[2];
if (!["before", "after", "tip"].includes(build)) {
  console.error(`Usage: node ${root}/proof/webhooks.mjs <before|after|tip>`);
  process.exit(2);
}
process.env.PLAYWRIGHT_BROWSERS_PATH ??= "/opt/pw-browsers";
const viewports = [
  { width: 1440, height: 900 },
  { width: 390, height: 844 },
  { width: 360, height: 780 },
];
const webhookApi = "http://localhost:8100/agentcc/webhooks/";
const initialName = "prod-alerts";
const renamedName = "g14-renamed";
const createdName = "g14-first-hook";
const editedDescription = "Only the description changes in this edit.";
const emptyCopy = "No webhooks yet";
const id = "00000000-0000-4000-8000-000000000401";
const stamp = "2025-10-20T03:12:00Z";
const seed = {
  id,
  name: initialName,
  description: "Synthetic alert receiver",
  url: "https://hooks.example.com/gateway/prod-alerts",
  events: ["error.occurred"],
  is_active: true,
  created_at: stamp,
  updated_at: stamp,
};

function deferred() {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
async function reached(test, timeout = 6000) {
  const deadline = Date.now() + timeout;
  do {
    if (await test()) return true;
    await sleep(35);
  } while (Date.now() < deadline);
  return false;
}
async function requireState(test, message, timeout) {
  if (!(await reached(test, timeout))) throw new Error(message);
}

// Allowlist only the fields needed for the proof; preserve absence of `name`
// so a description-only PATCH can pass without echoing the current Name.
function publicFields(payload) {
  return Object.fromEntries(
    ["name", "description", "url", "events", "is_active"]
      .filter((key) => Object.hasOwn(payload, key))
      .map((key) => [key, payload[key]]),
  );
}

async function mock(page, startEmpty) {
  let rows = startEmpty ? [] : [structuredClone(seed)];
  const writes = [];
  const reads = [];
  const readGate = deferred();
  const postGate = deferred();
  let heldRead;
  let released = false;
  let holdTaken = false;

  async function send(route, result, status = 200) {
    await route.fulfill({
      status,
      headers: {
        "access-control-allow-origin": `http://127.0.0.1:${PORTS[build]}`,
        "access-control-allow-credentials": "true",
        "access-control-allow-headers":
          route.request().headers()["access-control-request-headers"] ||
          "authorization, content-type",
        "access-control-allow-methods": "GET, POST, PATCH, OPTIONS",
      },
      ...(status === 204 ? {} : { json: { status: status === 200, result } }),
    });
  }

  await page.route(
    "http://localhost:8100/agentcc/webhook-events/**",
    (route) =>
      route.request().method() === "OPTIONS"
        ? send(route, null, 204)
        : send(route, []),
  );
  await page.route(`${webhookApi}**`, async (route) => {
    const req = route.request();
    const method = req.method();
    const pathname = new URL(req.url()).pathname;
    const list = pathname === "/agentcc/webhooks/";
    if (method === "OPTIONS") return send(route, null, 204);
    if (method === "GET" && list) {
      const entry = {
        afterWriteCount: writes.length,
        names: rows.map(({ name }) => name),
        held: false,
        status: null,
      };
      const response = structuredClone(rows);
      reads.push(entry);
      // Hold exactly the first invalidation after the mutation has replied.
      // As in the grade replay, return the correct post-mutation list when released.
      if (writes[0]?.status === 200 && !holdTaken && !released) {
        holdTaken = true;
        heldRead = entry;
        entry.held = true;
        await readGate.promise;
      }
      entry.status = 200;
      return send(route, response);
    }
    if (method === "GET") return send(route, rows[0] ?? null);
    if (method === "POST" || method === "PATCH") {
      const body = publicFields(req.postDataJSON() ?? {});
      const write = { method, body, status: null, acknowledgedName: null };
      writes.push(write);
      if (method === "POST") await postGate.promise;
      rows =
        method === "POST"
          ? [{ id, created_at: stamp, updated_at: stamp, ...body }]
          : rows.map((row) => ({ ...row, ...body }));
      write.status = 200;
      write.acknowledgedName = rows[0].name;
      return send(route, structuredClone(rows[0]));
    }
    return send(route, null, 405);
  });
  return {
    writes,
    reads,
    currentName: () => rows[0]?.name ?? null,
    heldRead: () => heldRead,
    releaseRead: () => {
      released = true;
      readGate.resolve();
    },
    releasePost: postGate.resolve,
  };
}

const dialog = (page) => page.getByRole("dialog", { name: /webhook/i });
const nameField = (page) =>
  dialog(page).getByRole("textbox", { name: /^name\b/i });
const exact = (page, text) => page.getByText(text, { exact: true });
const row = (page, name) => exact(page, name).first();
const actionName = (name, mobile) =>
  mobile ? `Actions for ${name}` : `Edit ${name}`;
const action = (page, name, mobile) =>
  page.getByRole("button", { name: actionName(name, mobile), exact: true });
const createEntry = (page) =>
  page.getByRole("button", { name: "Create webhook", exact: true });
const savingLabel = /^(saving|creating|updating)(\s|…|\.|$)/i;
const successText =
  /webhook(?: [\w-]+)? (?:saved|created|updated)|(?:successfully )?(?:saved|created|updated)(?: successfully)?\b/i;
const refreshText =
  /^(?:(?:refreshing|loading|updating)\b.{0,65}|.{0,45}\b(?:refreshing|loading)(?:…|\.\.\.)?)$/i;

async function press(locator, mobile) {
  await (mobile
    ? locator.tap({ timeout: 5500 })
    : locator.click({ timeout: 5500 }));
}
async function openEdit(page, name, mobile) {
  await press(action(page, name, mobile), mobile);
  if (mobile)
    await press(
      page.getByRole("menuitem", { name: "Edit", exact: true }),
      mobile,
    );
  await nameField(page).waitFor({ state: "visible" });
  await requireState(
    () => nameField(page).inputValue().then(Boolean),
    "Edit Name did not populate",
  );
}
async function canEdit(page, name, mobile) {
  const button = action(page, name, mobile);
  return (await button.isVisible()) && (await button.isEnabled());
}

// Collect text and rendered geometry rather than inferring placement from the
// screenshot. The empty-state text can remain mounted behind MUI's modal.
async function snapshot(page, phase, names, mobile) {
  const selectors = {
    dialog: dialog(page),
    primary: dialog(page).getByRole("button", {
      name: /^(save|create|try again|saving|creating|updating)(\s|…|\.|$)/i,
    }),
    emptyState: exact(page, emptyCopy),
    createWebhook: page.getByRole("button", {
      name: "Create webhook",
      exact: true,
      includeHidden: true,
    }),
    nameField: nameField(page),
    ...Object.fromEntries(
      names.flatMap((name) => [
        [`row:${name}`, row(page, name)],
        [
          `action:${name}`,
          page.getByRole("button", {
            name: actionName(name, mobile),
            exact: true,
            includeHidden: true,
          }),
        ],
      ]),
    ),
  };
  const boxes = {};
  for (const [key, locator] of Object.entries(selectors)) {
    const first = locator.first();
    boxes[key] = (await first.isVisible())
      ? await first.boundingBox({ timeout: 1000 })
      : null;
  }
  const visibleNotes = await page.evaluate(
    ({ success, refresh }) => {
      const successRe = new RegExp(success, "i");
      const refreshRe = new RegExp(refresh, "i");
      const candidates = Array.from(
        document.querySelectorAll(
          '[role="alert"], [role="status"], [aria-live="polite"], [aria-live="assertive"], .notistack-MuiContent, main p, main h2, main h3',
        ),
      );
      const items = [];
      for (const element of candidates) {
        if (
          element.closest('[aria-hidden="true"]') &&
          !element.closest(".notistack-MuiContent")
        )
          continue;
        const text = element.innerText?.trim();
        if (
          !text ||
          text.length > 110 ||
          (!successRe.test(text) && !refreshRe.test(text))
        )
          continue;
        if (
          candidates.some(
            (child) =>
              child !== element &&
              element.contains(child) &&
              child.innerText?.trim() === text,
          )
        )
          continue;
        const b = element.getBoundingClientRect();
        const css = getComputedStyle(element);
        if (
          !b.width ||
          !b.height ||
          css.visibility === "hidden" ||
          css.display === "none"
        )
          continue;
        items.push({
          text,
          kind: element.closest(".notistack-MuiContent") ? "toast" : "inline",
          box: { x: b.x, y: b.y, width: b.width, height: b.height },
        });
      }
      return items;
    },
    { success: successText.source, refresh: refreshText.source },
  );
  const feedback = visibleNotes.map((note) => ({
    ...note,
    overlaps: Object.fromEntries(
      Object.entries(boxes).map(([label, box]) => [
        label,
        box ? intersection(note.box, box) : null,
      ]),
    ),
  }));
  const primary = selectors.primary.first();
  const emptyHeading = page.getByRole("heading", {
    name: emptyCopy,
    exact: true,
  });
  const create = createEntry(page).first();
  return {
    phase,
    dialogOpen: Boolean(boxes.dialog),
    dialogTitle: boxes.dialog
      ? await dialog(page).getByRole("heading").first().textContent()
      : null,
    formName: boxes.nameField ? await nameField(page).inputValue() : null,
    primaryLabel: boxes.primary ? (await primary.textContent())?.trim() : null,
    primaryDisabled: boxes.primary ? await primary.isDisabled() : null,
    saving: await dialog(page)
      .getByRole("button", { name: savingLabel })
      .first()
      .isVisible(),
    emptyStateText: boxes.emptyState ? emptyCopy : null,
    emptyStateExposed:
      (await emptyHeading.isVisible()) ||
      Boolean(boxes.emptyState && !boxes.dialog),
    createActionAccessible: await create.isVisible(),
    createActionEnabled:
      (await create.isVisible()) && (await create.isEnabled()),
    rowNamesRendered: names.filter((name) => boxes[`row:${name}`]),
    editControlsAccessible: Object.fromEntries(
      await Promise.all(
        names.map(async (name) => [name, await canEdit(page, name, mobile)]),
      ),
    ),
    loadingIndicator:
      (await page.getByTestId("webhooks-loading").isVisible()) ||
      (await page.getByRole("progressbar").first().isVisible()),
    feedback,
    controlBoxes: boxes,
  };
}

function intersection(a, b) {
  const width = Math.max(
    0,
    Math.min(a.x + a.width, b.x + b.width) - Math.max(a.x, b.x),
  );
  const height = Math.max(
    0,
    Math.min(a.y + a.height, b.y + b.height) - Math.max(a.y, b.y),
  );
  return {
    overlaps: width > 0 && height > 0,
    area: Math.round(width * height * 100) / 100,
  };
}

async function paint(page) {
  // Let the acknowledgement update commit and the dialog/toast transitions settle.
  await page.evaluate(
    () =>
      new Promise((done) =>
        requestAnimationFrame(() => requestAnimationFrame(done)),
      ),
  );
  await sleep(240);
}

async function capture(page, result, mobile, phase, names, shot) {
  const state = await snapshot(page, phase, names, mobile);
  result.observed.states.push(state);
  if (shot) {
    const file = `${root}/shots/i${result.item}-${shot}-${build}-${result.width}.png`;
    await page.screenshot({
      path: file,
      animations: "disabled",
      timeout: 9000,
    });
    result.observed.shots.push(file);
  }
  return state;
}

async function rename(page, api, result, mobile) {
  const observation = result.observed;
  const names = [initialName, renamedName];
  await action(page, initialName, mobile).waitFor({ state: "visible" });
  await openEdit(page, initialName, mobile);
  await nameField(page).fill(renamedName);
  await press(
    dialog(page).getByRole("button", { name: "Save", exact: true }),
    mobile,
  );
  await requireState(
    () => api.writes[0]?.status === 200,
    "First PATCH was not acknowledged",
  );
  observation.refreshHeldAtAck = await reached(
    () => api.heldRead()?.status === null,
    2500,
  );
  await paint(page);
  const ack = await capture(
    page,
    result,
    mobile,
    "rename-acknowledged-before-readback",
    names,
    "rename-ack",
  );

  // On AFTER the stale row is actionable. On a fixed build it may already be
  // renamed, or Edit may be temporarily unavailable until the read finishes.
  let openedDuringHold = false;
  for (const name of names) {
    if (!ack.dialogOpen && (await canEdit(page, name, mobile))) {
      await openEdit(page, name, mobile);
      observation.editOpenedViaRowName = name;
      openedDuringHold = api.heldRead()?.status === null;
      break;
    }
  }
  observation.editReopenedWhileReadHeld = openedDuringHold;
  observation.reopenedNameBeforeReadback = openedDuringHold
    ? await nameField(page).inputValue()
    : null;
  api.releaseRead();
  if (observation.refreshHeldAtAck)
    await requireState(
      () => api.heldRead()?.status === 200,
      "Held rename readback did not release",
    );
  if (ack.dialogOpen)
    await dialog(page).waitFor({ state: "hidden", timeout: 5500 });
  await row(page, renamedName).waitFor({ state: "visible", timeout: 5500 });
  if (!(await dialog(page).isVisible())) {
    await openEdit(page, renamedName, mobile);
    observation.editOpenedViaRowName = renamedName;
  }
  await paint(page);
  const reopened = await capture(
    page,
    result,
    mobile,
    "second-edit-after-readback",
    names,
    "rename-reopen",
  );
  await dialog(page)
    .getByRole("textbox", { name: "Description", exact: true })
    .fill(editedDescription);
  await press(
    dialog(page).getByRole("button", { name: "Save", exact: true }),
    mobile,
  );
  await requireState(
    () => api.writes[1]?.status === 200,
    "Second PATCH was not acknowledged",
  );
  await dialog(page).waitFor({ state: "hidden", timeout: 5500 });
  await row(page, api.currentName()).waitFor({
    state: "visible",
    timeout: 5500,
  });
  await paint(page);
  const final = await capture(
    page,
    result,
    mobile,
    "description-save-acknowledged",
    names,
    "rename-result",
  );
  observation.secondPatchCarriesOldName =
    api.writes[1].body.name === initialName;
  observation.secondPatchHasDescription =
    api.writes[1].body.description === editedDescription;
  observation.acknowledgedNamePreserved =
    api.currentName() === renamedName &&
    final.rowNamesRendered.includes(renamedName) &&
    !final.rowNamesRendered.includes(initialName);
  if (
    observation.secondPatchCarriesOldName &&
    !observation.acknowledgedNamePreserved
  ) {
    return "regression: description-only PATCH carried the stale name and reverted the rename";
  }
  if (
    observation.acknowledgedNamePreserved &&
    reopened.formName === renamedName &&
    !observation.secondPatchCarriesOldName
  ) {
    return ack.dialogOpen
      ? "baseline: pending dialog prevents stale reopen; rename preserved"
      : "rename preserved without waiting in the original dialog";
  }
  return "check: form, request, or final list does not consistently preserve the acknowledged rename";
}

async function create(page, api, result, mobile) {
  const observation = result.observed;
  const names = [createdName];
  await exact(page, emptyCopy).waitFor({ state: "visible" });
  await capture(page, result, mobile, "initial-empty-list", names);
  await press(createEntry(page), mobile);
  await nameField(page).fill(createdName);
  await dialog(page)
    .getByRole("textbox", { name: /^url\b/i })
    .fill("https://hooks.example.com/gateway/first");
  await press(
    dialog(page).getByRole("checkbox", { name: /^Request completed\b/ }),
    mobile,
  );
  await press(
    dialog(page).getByRole("button", { name: "Create", exact: true }),
    mobile,
  );
  await requireState(
    () => api.writes[0]?.method === "POST",
    "Create did not send POST",
  );
  await paint(page);
  const pending = await capture(
    page,
    result,
    mobile,
    "create-post-in-flight",
    names,
    "first-create-pending",
  );
  api.releasePost();
  await requireState(
    () => api.writes[0]?.status === 200,
    "Create POST was not acknowledged",
  );
  observation.refreshHeldAtAck = await reached(
    () => api.heldRead()?.status === null,
    2500,
  );
  await paint(page);
  const ack = await capture(
    page,
    result,
    mobile,
    "create-acknowledged-before-readback",
    names,
    "first-create-ack",
  );
  observation.emptyCopyRenderedDuringPost = Boolean(pending.emptyStateText);
  observation.emptyCopyRenderedAfterAck = Boolean(ack.emptyStateText);
  observation.emptyCopyExposedAfterAck = ack.emptyStateExposed;
  observation.successAndExposedEmptyStateAfterAck =
    ack.emptyStateExposed &&
    ack.feedback.some(({ text }) => successText.test(text));
  observation.createdRowRenderedBeforeReadback =
    ack.rowNamesRendered.includes(createdName);
  api.releaseRead();
  if (observation.refreshHeldAtAck)
    await requireState(
      () => api.heldRead()?.status === 200,
      "Held create readback did not release",
    );
  await row(page, createdName).waitFor({ state: "visible", timeout: 5500 });
  await dialog(page).waitFor({ state: "hidden", timeout: 5500 });
  await paint(page);
  await capture(
    page,
    result,
    mobile,
    "created-row-after-readback",
    names,
    "first-create-result",
  );
  if (observation.successAndExposedEmptyStateAfterAck)
    return "regression: success and the actionable empty tile coexist before readback";
  if (ack.dialogOpen && ack.saving && !ack.emptyStateExposed)
    return "baseline: Saving… dialog gates the empty tile until readback";
  if (!pending.emptyStateText && !ack.emptyStateText)
    return "empty-state copy absent during POST and after acknowledgement";
  return "check: empty-state copy remains rendered during POST or during readback";
}

const flows = [
  { item: 1, scenario: "acknowledged-rename-stale-edit", fn: rename },
  { item: 5, scenario: "first-create-false-empty", fn: create },
];
await mkdir(`${root}/proof`, { recursive: true });
await mkdir(`${root}/shots`, { recursive: true });
const browser = await getBrowser();
const results = [];
try {
  for (const viewport of viewports) {
    for (const { item, scenario, fn } of flows) {
      const { width } = viewport;
      const mobile = width < 640;
      const observed = { states: [], shots: [] };
      const result = {
        item,
        scenario,
        build,
        width,
        observed,
        verdict_hint: null,
      };
      results.push(result);
      const context = await browser.newContext({
        viewport,
        isMobile: mobile,
        hasTouch: mobile,
        deviceScaleFactor: 1,
        colorScheme: "light",
        timezoneId: "UTC",
      });
      const page = await context.newPage();
      page.setDefaultTimeout(8000);
      const api = await mock(page, item === 5);
      try {
        await context.addInitScript((jwt) => {
          try {
            localStorage.setItem("accessToken", jwt);
            localStorage.setItem("refreshToken", jwt);
            localStorage.setItem("rememberMe", "true");
            localStorage.setItem("initial-render", "done");
          } catch {
            /* cross-origin frame without storage */
          }
        }, FAKE_JWT);
        const response = await page.goto(
          `http://127.0.0.1:${PORTS[build]}/dashboard/gateway/webhooks`,
          { waitUntil: "domcontentloaded", timeout: 30000 },
        );
        observed.previewStatus = response?.status() ?? null;
        await requireState(
          () => api.reads.some(({ status }) => status === 200),
          "Preview did not request the webhook list",
          35000,
        );
        result.verdict_hint = await fn(page, api, result, mobile);
      } catch (error) {
        observed.runError = String(error.message).split("\n")[0];
        observed.pathAtError = new URL(page.url()).pathname;
        result.verdict_hint = "inconclusive: scenario did not complete";
      } finally {
        api.releasePost();
        api.releaseRead();
        observed.patchCount = api.writes.filter(
          ({ method }) => method === "PATCH",
        ).length;
        observed.postCount = api.writes.filter(
          ({ method }) => method === "POST",
        ).length;
        observed.writes = api.writes;
        observed.listReads = api.reads;
        observed.finalServerName = api.currentName();
        await context.close();
      }
      console.log(
        `${build} ${width} item ${item}: ${result.verdict_hint}${observed.runError ? ` (${observed.runError})` : ""}`,
      );
    }
  }
} finally {
  await browser.close();
  await writeFile(
    `${root}/proof/results-webhooks-${build}.json`,
    `${JSON.stringify(results, null, 2)}\n`,
  );
}
