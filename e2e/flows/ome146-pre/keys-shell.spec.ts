import {
  request,
  type BrowserContext,
  type Locator,
  type Page,
} from "@playwright/test";
import { authInitScript } from "../../lib/auth";
import { E2E } from "../../lib/env";
import { test } from "../../lib/fixtures";
import { flowAnnotation } from "../../lib/flow-meta";
import { createPersonalKey } from "../../lib/personal-key";
import { provisionActor } from "../../lib/provisioning";
import {
  WALK_VIEWPORTS,
  areaRecorder,
  vpLabel,
  walkStep,
  type WalkViewport,
} from "./walk-kit";

// routes/sections/dashboard.jsx: the dashboard index redirects to Datasets;
// the Settings route renders DevKeysPage, not the legacy `api_keys` grid.
const DASHBOARD = "/dashboard";
const SETTINGS = "/dashboard/settings";
const KEYS = `${SETTINGS}/keys`;
const UNKNOWN = `${DASHBOARD}/ome146-pre-not-found`;
// sections/keys/view/KeysEmptyState.jsx
const EMPTY =
  "No API keys yet. Create a personal key to use the SDK, CLI or OTLP.";
// sections/oss-first-run/ossFlowState.js and flows/auth/logout-clears-previous-account.spec.ts
const OSS_VALIDATION_DONE = "oss_validation_done";
const UI_READY = 20_000;

type Walk = Parameters<Parameters<typeof walkStep>[4]>[0];
const phone = (viewport: WalkViewport) => viewport.width === 390;
const go = (page: Page, path: string) =>
  page.goto(path, { waitUntil: "domcontentloaded" });
const button = (scope: Page | Locator, name: string) =>
  scope.getByRole("button", { name, exact: true });
const heading = (page: Page, name: string) =>
  page.getByRole("heading", { name, exact: true });
const dialog = (page: Page, name: string) => page.getByRole("dialog", { name });
const keyActions = (page: Page, name: string) =>
  button(page, `Actions for ${name}`);
const hidden = async (locator: Locator) =>
  locator.waitFor({ state: "hidden", timeout: UI_READY }).then(
    () => true,
    () => false,
  );

async function openNavigation(w: Walk, viewport: WalkViewport) {
  return (
    !phone(viewport) ||
    (await w.click(button(w.page, "Open navigation"), "open phone navigation"))
  );
}

async function openSwitcher(w: Walk, viewport: WalkViewport) {
  const menu = dialog(w.page, "Workspace and account");
  return (
    (await openNavigation(w, viewport)) &&
    (await w.click(
      button(w.page, "Switch workspace"),
      "open workspace and account menu",
    )) &&
    (await w.wait(menu, "workspace and account menu"))
  );
}

// CreateApiKey.jsx uses read-only multiline fields for the API key, secret,
// and shell snippet. Hide their pixels (not their layout) before submitting
// so even walkStep's error screenshots cannot capture those values.
// Opacity also keeps the clipboard fallback's temporary textarea focusable.
async function protectRevealShots(page: Page) {
  const style = await page.addStyleTag({
    content: '[role="dialog"] textarea[readonly] { opacity: 0 !important; }',
  });
  return style.evaluate(() => {
    const probe = document.createElement("div");
    probe.setAttribute("role", "dialog");
    const field = document.createElement("textarea");
    field.readOnly = true;
    probe.append(field);
    document.body.append(probe);
    const hidden = getComputedStyle(field).opacity === "0";
    probe.remove();
    return hidden;
  });
}

// Match the existing Settings personal-key flow: show-once values must not
// enter Playwright traces, videos, or automatic failure screenshots.
test.use({ trace: "off", screenshot: "off", video: "off" });

test(
  "OME146-PRE-KEYS-SHELL: walk API keys and the authenticated app shell",
  {
    tag: ["@flow", "@experiments-serial"],
    annotation: flowAnnotation({
      id: "OME146-PRE-KEYS-SHELL",
      area: "ome146-pre",
      userGoal:
        "Find API keys through Settings, create and save a personal key, and understand the shell, delete, empty, and not-found states.",
      steps: [
        "land on the dashboard and inspect the navigation shell",
        "collapse and expand the desktop rail, or open and close the phone drawer",
        "inspect the combined workspace and account menu and its appearance choices",
        "open Settings and follow the Organization API keys link",
        "inspect the masked personal key list",
        "inspect form validation and create, copy, and dismiss a personal key per viewport",
        "inspect the delete dialog, cancel it, then reopen and delete only that viewport's key",
        "inspect the empty list with a fresh identity and cancel the form opened from its call to action",
        "open an unknown dashboard URL and use the not-found recovery link",
      ],
      browserChecks: [
        "Record-only screenshot and fact collection at all three walk viewports; no product assertions.",
      ],
    }),
  },
  async ({ browser, context, actor }) => {
    test.setTimeout(1_200_000);
    const rec = areaRecorder("keys-shell", process.env.E2E_ARM ?? "base");
    const suffix = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 7)}`;
    const seededName = `e2e-pre-seed-${suffix}`;
    const createdName = (viewport: WalkViewport) =>
      `e2e-pre-${vpLabel(viewport)}-${suffix}`;

    try {
      const seeded = await createPersonalKey(actor.api, seededName);
      if (!seeded?.key_id) throw new Error("issuer did not return a key ID");
      rec.seeds.seededKey = { id: seeded.key_id, name: seededName };
    } catch (error) {
      rec.issues.push(
        `personal-key seed failed (${error instanceof Error ? error.name : "unknown error"})`,
      );
    }
    rec.save();

    const eachViewport = async (
      step: string,
      fn: (w: Walk, viewport: WalkViewport) => Promise<void>,
      walkContext: BrowserContext = context,
    ) => {
      for (const viewport of WALK_VIEWPORTS) {
        await walkStep(walkContext, rec, step, viewport, (w) =>
          fn(w, viewport),
        );
      }
    };

    await eachViewport("01-dashboard-landing", async ({ page, shot, wait }) => {
      await go(page, DASHBOARD);
      await wait(
        heading(page, "Datasets"),
        "dashboard index resolves to Datasets",
        UI_READY,
      );
      await shot("landing");
    });

    await eachViewport(
      "02-navigation-shell",
      async ({ page, shot, wait, click, note }, viewport) => {
        await go(page, DASHBOARD);
        const collapse = button(page, "Collapse sidebar");
        const expand = button(page, "Expand sidebar");
        if (phone(viewport)) {
          await wait(
            button(page, "Open navigation"),
            "mobile navigation bar",
            UI_READY,
          );
          note("desktop sidebar controls do not apply on phone");
          await shot("mobile-bar");
          return;
        }
        await wait(collapse, "expanded desktop navigation", UI_READY);
        await shot("nav-expanded");
        if (await click(collapse, "collapse sidebar")) {
          await wait(expand, "collapsed desktop navigation");
          await shot("nav-collapsed");
          if (await click(expand, "expand sidebar")) {
            await wait(collapse, "expanded desktop navigation restored");
            await shot("nav-expanded-again");
          }
        }
      },
    );

    await eachViewport("03-phone-nav-drawer", async (w, viewport) => {
      const { page, shot, click, wait, note } = w;
      await go(page, DASHBOARD);
      if (!phone(viewport)) {
        await wait(
          button(page, "Collapse sidebar"),
          "desktop navigation",
          UI_READY,
        );
        note("phone drawer does not apply on desktop");
        await shot("desktop-no-drawer");
        return;
      }
      const nav = page.getByRole("navigation", {
        name: "Main navigation",
        exact: true,
      });
      await wait(
        button(page, "Open navigation"),
        "mobile navigation bar",
        UI_READY,
      );
      await shot("before-open");
      if (await openNavigation(w, viewport)) {
        await wait(nav, "open phone navigation drawer");
        await shot("drawer-open");
        if (
          await click(button(nav, "Close navigation"), "close phone navigation")
        ) {
          if (!(await hidden(nav)))
            note("phone navigation drawer did not close");
          await shot("after-close");
        }
      }
    });

    await eachViewport("04-account-workspace-menu", async (w, viewport) => {
      const { page, shot, wait, click } = w;
      await go(page, DASHBOARD);
      await wait(
        phone(viewport)
          ? button(page, "Open navigation")
          : button(page, "Switch workspace"),
        "shell menu entry point",
        UI_READY,
      );
      await shot("shell-menu-entry");
      if (!(await openSwitcher(w, viewport))) return;
      const menu = dialog(page, "Workspace and account");
      await wait(
        menu.getByText("Account", { exact: true }),
        "Account section of the shared menu",
      );
      await shot("workspace-account-menu");
      if (
        await click(button(menu, "Theme"), "open account appearance submenu")
      ) {
        await wait(
          menu.getByRole("group", { name: "Appearance", exact: true }),
          "appearance choices",
        );
        await shot("appearance-choices");
      }
    });

    await eachViewport("05-settings-sidebar", async (w, viewport) => {
      const { page, shot, click, wait, note } = w;
      await go(page, DASHBOARD);
      await wait(
        phone(viewport)
          ? button(page, "Open navigation")
          : button(page, "Switch workspace"),
        "shell menu entry point",
        UI_READY,
      );
      const orgSettings = button(
        dialog(page, "Workspace and account"),
        "Organization settings",
      );
      if (
        !(await openSwitcher(w, viewport)) ||
        !(await click(orgSettings, "open Organization settings"))
      ) {
        note(
          "using the Settings index because the Organization settings control was unavailable",
        );
        await go(page, SETTINGS);
      }
      await page
        .waitForURL(/\/dashboard\/settings\//, { timeout: UI_READY })
        .catch(() => note("Settings route was not reached"));
      if (phone(viewport)) {
        // The app closes the drawer on navigation; wait for the bar to be exposed again.
        await wait(
          button(page, "Open navigation"),
          "Settings mobile navigation bar",
          UI_READY,
        );
        await openNavigation(w, viewport);
      }
      const apiKeys = page.getByRole("link", { name: "API keys", exact: true });
      await wait(apiKeys, "Organization API keys link", UI_READY);
      await shot("settings-sidebar");
      if (!(await click(apiKeys, "follow Organization API keys link"))) return;
      await wait(heading(page, "Keys"), "Settings Keys page", UI_READY);
      await shot("keys-from-settings");
      if (await openNavigation(w, viewport)) {
        await wait(
          apiKeys.and(page.locator('[aria-current="page"]')),
          "API keys current in Settings",
        );
        await shot("settings-api-keys-selected");
      }
    });

    await eachViewport("06-keys-list", async ({ page, shot, wait }) => {
      await go(page, KEYS);
      await wait(heading(page, "Keys"), "keys heading", UI_READY);
      const seededRow = keyActions(page, seededName);
      await wait(seededRow, "seeded row in masked list", UI_READY);
      await shot("list-masked");
    });

    await eachViewport(
      "07-create-reveal-copy",
      async ({ page, shot, click, wait, note, reach }, viewport) => {
        const name = createdName(viewport);
        await go(page, KEYS);
        await wait(heading(page, "Keys"), "keys heading", UI_READY);
        await shot("before-create");
        if (!(await click(button(page, "Add API Key"), "open create key form")))
          return;
        const form = dialog(page, "Create a personal key");
        if (!(await wait(form, "create key form"))) return;
        await shot("create-form");
        const field = form.getByRole("textbox", {
          name: "Key name",
          exact: true,
        });
        const submit = button(form, "Create a key");
        await field.fill("");
        if (await submit.isDisabled())
          reach("blank key name disables submission");
        else
          note(
            "blank key name did not disable submission; no blank form was submitted",
          );
        await shot("blank-name");
        await field.fill(name);
        if (!(await protectRevealShots(page))) {
          note("redaction stylesheet failed; key not submitted");
          return;
        }
        if (!(await click(submit, "create personal key"))) return;
        const reveal = dialog(page, "Save your personal key");
        if (!(await wait(reveal, "one-time key reveal", UI_READY))) {
          await shot("create-result-unavailable");
          return;
        }
        rec.seeds[`browserKey-${vpLabel(viewport)}`] = { name };
        note(
          "Raw key, secret and shell snippet are hidden in screenshots only.",
        );
        await shot("reveal-redacted");
        const copy = button(reveal, "Copy API key");
        if (await click(copy, "copy API key")) {
          // The accessible label stays 'Copy API key'; the visible text flashes briefly.
          await wait(
            copy.filter({ hasText: /^Copied$/ }),
            "copy feedback",
            2_000,
          );
          await shot("after-copy-redacted");
          await page
            .evaluate(() => navigator.clipboard.writeText(""))
            .catch(() => undefined);
        }
        if (
          await click(button(reveal, "I saved it"), "dismiss one-time reveal")
        ) {
          if (!(await hidden(reveal))) note("reveal dialog did not close");
          await wait(
            keyActions(page, name),
            "created key in masked list",
            UI_READY,
          );
          await shot("after-save");
        }
      },
    );

    await eachViewport(
      "08-delete-confirmation",
      async ({ page, shot, click, wait, note, reach }, viewport) => {
        await go(page, KEYS);
        const action = keyActions(page, createdName(viewport));
        const deleteItem = page.getByRole("menuitem", {
          name: "Delete key",
          exact: true,
        });
        const confirm = dialog(page, "Delete key?");
        if (!(await wait(action, "this viewport's created key", UI_READY))) {
          await shot("delete-target-missing");
          return;
        }
        await shot("before-delete");
        if (!(await click(action, "open created key actions"))) return;
        await shot("actions-menu");
        if (
          !(await click(deleteItem, "open delete confirmation")) ||
          !(await wait(confirm, "delete confirmation"))
        )
          return;
        await shot("delete-confirmation");
        if (!(await click(button(confirm, "Cancel"), "cancel delete"))) return;
        if (!(await hidden(confirm)))
          note("delete confirmation did not close after cancel");
        await wait(action, "key still listed after cancel");
        await shot("after-cancel");
        if (
          (await click(action, "reopen created key actions")) &&
          (await click(deleteItem, "reopen delete confirmation")) &&
          (await click(button(confirm, "Delete key"), "confirm delete"))
        ) {
          if (!(await hidden(confirm)))
            note("delete confirmation stayed open after submit");
          if (await hidden(action)) reach("deleted key no longer listed");
          else note("deleted key action remained visible");
          await shot("after-delete");
        }
      },
    );

    // The worker actor's fixture key (and any rows from sibling specs) must not
    // be revoked. Use the proven before-key provisioning hook, as in the
    // Settings personal-key flow, to see a genuinely empty organization.
    const emptyWalk = async ({ page, shot, click, wait, note }: Walk) => {
      await go(page, KEYS);
      if (
        !(await wait(
          page.getByText(EMPTY, { exact: true }),
          "empty API keys state",
          UI_READY,
        ))
      ) {
        await shot("empty-state-unavailable");
        return;
      }
      await shot("empty");
      if (
        !(await click(
          button(page, "Create a key"),
          "open form from empty state",
        ))
      )
        return;
      const form = dialog(page, "Create a personal key");
      if (!(await wait(form, "create form from empty state"))) return;
      await shot("create-from-empty");
      if (
        await click(button(form, "Cancel"), "cancel without creating a key")
      ) {
        if (!(await hidden(form)))
          note("create form did not close after cancel");
        await shot("empty-after-cancel");
      }
    };
    let recordedEmptyWalk = false;
    try {
      const apiRequest = await request.newContext({
        baseURL: E2E.apiUrl,
        timeout: UI_READY,
      });
      try {
        await provisionActor(
          apiRequest,
          `keys-empty-${suffix}`,
          async (fresh) => {
            const emptyContext = await browser.newContext({
              baseURL: E2E.appUrl,
            });
            try {
              await emptyContext.addInitScript(authInitScript, {
                ...fresh.tokens,
                organizationId: fresh.organizationId,
                workspaceId: fresh.workspaceId,
              });
              await eachViewport("09-empty-state", emptyWalk, emptyContext);
              recordedEmptyWalk = true;
            } finally {
              await emptyContext.close();
            }
          },
        );
      } finally {
        await apiRequest.dispose();
      }
    } catch (error) {
      rec.issues.push(
        `empty-state provisioning failed (${error instanceof Error ? error.name : "unknown error"})`,
      );
    }
    if (!recordedEmptyWalk) {
      await eachViewport(
        "09-empty-state",
        async ({ page, shot, wait, note }) => {
          note(
            "empty actor was unavailable; retaining all existing keys and recording the current list instead",
          );
          await go(page, KEYS);
          await wait(heading(page, "Keys"), "keys heading", UI_READY);
          await shot("empty-actor-unavailable");
        },
      );
    }

    await eachViewport(
      "10-not-found",
      async ({ page, shot, click, wait, note }) => {
        await go(page, UNKNOWN);
        const title = heading(page, "Page not found");
        await wait(title, "app-wide not-found heading", UI_READY);
        await shot("not-found");
        if (
          await click(
            page.getByRole("link", { name: "Back to home", exact: true }),
            "recover via Back to home",
          )
        ) {
          if (!(await hidden(title)))
            note("not-found view persisted after recovery link");
          await wait(
            page.getByRole("main"),
            "home shell after recovery",
            UI_READY,
          );
          await shot("after-recovery");
        }
      },
    );

    await eachViewport(
      "11-oss-validation-done",
      async ({ page, shot, click, wait }) => {
        await go(page, UNKNOWN);
        await page.evaluate(
          (key) => localStorage.setItem(key, "true"),
          OSS_VALIDATION_DONE,
        );
        // Recompute the root redirect with validation done before retrying recovery.
        await page.reload({ waitUntil: "domcontentloaded" });
        if (
          (await wait(
            heading(page, "Page not found"),
            "not-found heading with validation done",
            UI_READY,
          )) &&
          (await click(
            page.getByRole("link", { name: "Back to home", exact: true }),
            "recover via Back to home with validation done",
          ))
        ) {
          await wait(
            page.getByRole("main"),
            "home shell after recovery with validation done",
            UI_READY,
          );
        }
        await shot("oss-validation-done");
      },
    );

    rec.save();
  },
);
