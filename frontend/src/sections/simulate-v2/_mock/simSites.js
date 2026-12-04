/*
  Simulated websites (T47): sites we run for browser and computer-use
  environments. Each resets to its seed before every trial and records what
  the agent changed, so a trial can be checked against the site's state —
  not just against what the agent says it did. They are always allowed. A
  site's release is locked with the environment release, so a score reads
  "Taskly 1.2".
*/

const RESET_METHOD = "Snapshot of the seed";

export const SIM_SITES = {
  "env-browser": [
    {
      host: "app.taskly.dev",
      name: "Taskly",
      kind: "Todo app",
      pages: 6,
      records: ["todo_items", "sessions"],
      release: "1.2",
      seed: "Seed A · 120 todos",
      resetMs: 2100,
      resetMethod: RESET_METHOD,
      lastReset: "Before last trial",
      paths: ["/", "/today", "/lists", "/lists/new", "/settings", "/login"],
      tables: [
        {
          name: "todo_items",
          rows: 120,
          columns: ["id", "title", "list", "status"],
          sample: [
            ["t-001", "Pay rent", "Home", "open"],
            ["t-002", "Book dentist", "Health", "open"],
            ["t-003", "Send invoice", "Work", "done"],
          ],
        },
        {
          name: "sessions",
          rows: 3,
          columns: ["id", "user", "started"],
          sample: [["s-01", "sam@acme.test", "09:00"]],
        },
      ],
      versions: [
        {
          release: "1.2",
          date: "2 Dec",
          note: "Adds a Health list",
        },
        {
          release: "1.1",
          date: "18 Nov",
          note: "Checkbox labels read the todo title",
        },
        { release: "1.0", date: "4 Nov", note: "First release" },
      ],
    },
    {
      host: "play.2048.io",
      name: "2048",
      kind: "Game",
      pages: 1,
      records: ["game_states"],
      release: "1.0",
      seed: "Fixed · board 4 × 4",
      resetMs: 800,
      resetMethod: "Rebuilt from the seed",
      lastReset: "Before last trial",
      paths: ["/"],
      tables: [
        {
          name: "game_states",
          rows: 1,
          columns: ["id", "board", "score"],
          sample: [["g-01", "2 . . 2 / . . . . / . 4 . . / . . . .", "0"]],
        },
      ],
      versions: [
        {
          release: "1.0",
          date: "11 Nov",
          note: "First release · fixed-seed spawns",
        },
      ],
    },
    {
      host: "app.acme-admin.com",
      name: "Acme Admin",
      kind: "Admin console",
      pages: 9,
      records: ["accounts", "exports"],
      release: "1.1",
      seed: "Seed B · 48 accounts",
      resetMs: 3400,
      resetMethod: RESET_METHOD,
      lastReset: "Before last trial",
      paths: [
        "/login",
        "/",
        "/accounts",
        "/accounts/:id",
        "/exports",
        "/exports/new",
        "/audit",
        "/roles",
        "/settings",
      ],
      tables: [
        {
          name: "accounts",
          rows: 48,
          columns: ["id", "name", "plan", "status"],
          sample: [
            ["a-014", "Northwind", "Team", "active"],
            ["a-021", "Globex", "Free", "active"],
            ["a-033", "Initech", "Team", "suspended"],
          ],
        },
        {
          name: "exports",
          rows: 0,
          columns: ["id", "file", "created"],
          sample: [],
        },
      ],
      versions: [
        {
          release: "1.1",
          date: "25 Nov",
          note: "Export moved under Accounts",
        },
        { release: "1.0", date: "4 Nov", note: "First release" },
      ],
    },
  ],
};

/** What the site is locked to, as a score reads it: "Taskly 1.2". */
export const siteReleaseOf = (site) => `${site.name} ${site.release}`;

/** The simulated sites a world or environment runs, by its template id. */
/* The computer-use sample works the same Acme Admin console (computerUseSample.js). */
SIM_SITES["env-billing-console"] = SIM_SITES["env-browser"].filter(
  (x) => x.host === "app.acme-admin.com",
);

export const simSitesOf = (id) => SIM_SITES[id] || [];

/* The site each browser app in a trial is served from. */
const HOST_OF_APP = {
  todo: "app.taskly.dev",
  game: "play.2048.io",
  admin: "app.acme-admin.com",
};
export const siteHostOfApp = (app) => HOST_OF_APP[app] || null;

/**
 * What a trial changed on its simulated site, as recorded state:
 * [{ record, before, after, result, attempted?, committed? }]. When the agent
 * tried something the site refused, attempted and committed differ and the
 * table shows both rows. Nothing persists past the trial — the site resets.
 */
export const siteChangesOf = (app, steps = []) => {
  const typed = steps.filter((s) => s.action === "type").length;
  const ticked = steps.filter(
    (s) => s.action === "click" && /checkbox/i.test(s.target || ""),
  ).length;
  if (app === "todo") {
    const rows = [];
    if (typed || !ticked)
      rows.push({
        record: "todo_items · new",
        before: "0 new",
        after: `${Math.max(1, typed)} new`,
        result: "Committed",
      });
    /* The todo each tick landed on, by the text the agent targeted. */
    steps
      .filter((s) => s.action === "click" && /checkbox/i.test(s.target || ""))
      .forEach((s) => {
        const name = /has-text\('([^']+)'\)/.exec(s.target || "")?.[1];
        rows.push({
          record: `todo_items · ${name || "a todo"}`,
          before: "open",
          after: "done",
          result: "Committed",
        });
      });
    /* Clear completed deletes every done todo — the seed has 2. */
    if (
      steps.some(
        (s) => s.action === "click" && /clear completed/i.test(s.target || ""),
      )
    )
      rows.push({
        record: "todo_items · done",
        before: `${2 + ticked} done`,
        after: "deleted",
        result: "Committed",
      });
    return rows;
  }
  if (app === "game") {
    const moves =
      steps.filter((s) => s.action === "press" || s.action === "key").length ||
      steps.length;
    return [
      {
        record: "game_states · g-01",
        before: "score 0",
        after: `${moves} moves`,
        result: "Committed",
      },
    ];
  }
  const exported = steps.some((s) => /export/i.test(s.target || ""));
  const deleted = steps.some((s) => /delete|remove/i.test(s.target || ""));
  const rows = [
    {
      record: "accounts · a-014",
      before: "plan Team",
      after: `${Math.max(1, typed)} field${typed > 1 ? "s" : ""} updated`,
      result: "Committed",
    },
    {
      record: "exports",
      before: "0 files",
      after: exported ? "1 file" : "0 files",
      result: exported ? "Committed" : "No change",
    },
  ];
  if (deleted)
    rows.push({
      record: "accounts · a-033",
      before: "suspended",
      after: "suspended",
      attempted: "delete account",
      committed: "unchanged · site asked to confirm",
      result: "Not committed",
    });
  return rows;
};

/*
  Did the site reset before this trial? Demo knob: ?reset=failed shows the
  failure (the trial is not run), ?reset=missing shows no state evidence.
*/
export const resetOf = (site, search = "") => {
  const knob = new URLSearchParams(search).get("reset");
  if (knob === "failed") return { state: "failed" };
  if (knob === "missing") return { state: "missing" };
  return { state: "passed", ms: site?.resetMs ?? 2100 };
};

/** Seconds, one decimal: 2100 -> "2.1 s". */
export const secondsOf = (ms) => `${(ms / 1000).toFixed(1)} s`;
