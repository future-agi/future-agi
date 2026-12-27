// What the gateway enforces from an org's stored budgets section, read the
// way Django pushes it (agentcc/services/config_push.py _transform_budgets):
// one definition shared by the Budgets page and Org Config > Budgets.

// The Budgets page's Set Budget dialog stores these two org-level entries.
export const ORG_DIALOG_KEYS = ["org_limit", "hard_limit"];

export const ORG_LEVEL_LABELS = {
  org_limit: "Organization",
  hard_limit: "Hard limit",
  organization: "Organization",
  org: "Organization",
};

const LEVEL_GROUPS = [
  { key: "teams", label: "Team" },
  { key: "users", label: "User" },
  { key: "keys", label: "Key" },
  { key: "tags", label: "Tag" },
];

// How a budget period reads, the same on the Budgets page and in the raise
// cap dialog. An unknown period never shows as its lowercase API value.
export const PERIOD_LABEL = {
  daily: "Daily",
  weekly: "Weekly",
  monthly: "Monthly",
  total: "All time",
};

export function periodLabel(period) {
  if (PERIOD_LABEL[period]) return PERIOD_LABEL[period];
  if (typeof period !== "string" || !period.trim()) return "Not set";
  const text = period.trim().replace(/_/g, " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
}

const ISO_DATE_TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}/;

// When a level's period starts again, as the gateway counts it
// (internal/budget PeriodStart): days from 00:00 UTC, weeks from Monday
// 00:00 UTC, months from the 1st at 00:00 UTC; a total never resets.
export const PERIOD_RESET = {
  daily: "Resets at 00:00 UTC",
  weekly: "Resets Monday 00:00 UTC",
  monthly: "Resets on the 1st, 00:00 UTC",
  total: "Never resets",
};

const isEntry = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

const isPositive = (value) =>
  typeof value === "number" && Number.isFinite(value) && value > 0;

// When a Set Budget save was made (ms), or null for an entry saved before
// saves were stamped or with an unreadable stamp.
export function savedAtMs(entry) {
  const value = isEntry(entry) ? entry.saved_at : undefined;
  if (typeof value !== "string" || !ISO_DATE_TIME.test(value)) return null;
  const ms = Date.parse(value);
  return Number.isNaN(ms) ? null : ms;
}

// The server marks the dialog entry it saved last beside another org-level
// budget (agentcc/services/org_budget.py); the push reads the same mark.
const isMarkedInForce = (entry) => isEntry(entry) && entry.in_force === true;

// Of the two dialog entries, the one the gateway enforces: the marked one,
// else Organization over Hard limit. saved_at does not decide it: entries
// saved before the server marked them have one, and Organization is enforced.
export function orgEntryInForce(budgets) {
  const b = isEntry(budgets) ? budgets : {};
  const marked = ORG_DIALOG_KEYS.find((key) => isMarkedInForce(b[key]));
  if (marked) return marked;
  if (b.org_limit !== undefined && b.org_limit !== null) return "org_limit";
  if (isEntry(b.hard_limit)) return "hard_limit";
  return null;
}

// The org-level limit the gateway enforces (0 when none).
export function effectiveOrgLimit(budgets) {
  const b = isEntry(budgets) ? budgets : {};
  const key = orgEntryInForce(b);
  if (key) {
    const limit = isEntry(b[key]) ? b[key].limit : b[key];
    return isPositive(limit) ? limit : 0;
  }
  for (const orgKey of ["organization", "org"]) {
    if (isEntry(b[orgKey]) && isPositive(b[orgKey].limit)) {
      return b[orgKey].limit;
    }
  }
  return 0;
}

// Whether the org's budgets are on: as stored when the org chose, else on
// exactly when some level has a limit above 0.
export function budgetsEnabled(budgets) {
  const b = isEntry(budgets) ? budgets : {};
  if (b.enabled !== undefined && b.enabled !== null) return Boolean(b.enabled);
  if (effectiveOrgLimit(b) > 0) return true;
  return LEVEL_GROUPS.some(
    ({ key }) =>
      isEntry(b[key]) &&
      Object.values(b[key]).some((e) => isEntry(e) && isPositive(e.limit)),
  );
}

export function budgetsEnabledIsExplicit(budgets) {
  return (
    isEntry(budgets) &&
    budgets.enabled !== undefined &&
    budgets.enabled !== null
  );
}

// Whether an org-level entry was stored by the Set Budget dialog (an object)
// rather than as Org Config's flat fields.
export function isDialogEntry(value) {
  return isEntry(value);
}

function namedAction(entry) {
  const action =
    entry?.action ||
    entry?.action_mode ||
    entry?.actionMode ||
    entry?.on_exceed ||
    entry?.onExceed;
  return typeof action === "string" && action ? action.toLowerCase() : null;
}

export function entryAction(entry) {
  const action = namedAction(entry);
  if (action) return action;
  if (entry?.hard === true) return "block";
  if (entry?.hard === false) return "warn";
  return null;
}

// Org Config's flat org budget keeps its action at the top level.
function topLevelAction(budgets) {
  return {
    action: budgets.action,
    action_mode: budgets.action_mode,
    on_exceed: budgets.on_exceed,
  };
}

// The entry whose action and throttle rate apply to a dialog-level row. While
// no save is marked, the push lets an API "organization" entry's action win
// over Organization's, that one over Hard limit's, and the flat one come last.
// A marked Organization entry sent without an action (API only) takes that of
// the budgets it replaces, so a Hard limit goes on blocking.
function actionEntry(budgets, key, inForce) {
  const own = budgets[key];
  if (inForce !== key || (isMarkedInForce(own) && key === "hard_limit")) {
    if (!isEntry(own)) return topLevelAction(budgets);
    // The section's action counts before a mere "hard" flag.
    const flat = topLevelAction(budgets);
    const flagOnly = entryAction(own) && !namedAction(own);
    return inForce === key && flagOnly && namedAction(flat) ? flat : own;
  }
  if (isMarkedInForce(own)) {
    const hard = budgets.hard_limit;
    const organization = [budgets.organization, budgets.org].find(isEntry);
    return (
      [
        own,
        namedAction(organization) && organization,
        namedAction(hard) && hard,
        topLevelAction(budgets),
        isEntry(hard) && !entryAction(hard)
          ? { ...hard, action: "block" }
          : hard,
        typeof hard !== "boolean" && organization,
      ].find((entry) => isEntry(entry) && entryAction(entry)) || own
    );
  }
  return [
    [budgets.organization, budgets.org].find(isEntry),
    budgets.org_limit,
    budgets.hard_limit,
    topLevelAction(budgets),
  ].find((entry) => isEntry(entry) && entryAction(entry));
}

// Whether this entry was saved after the one in force, before the server
// marked saves: it has never been enforced, and saving it again enforces it.
function savedAfterUnmarked(budgets, key, inForce) {
  if (!inForce || inForce === key || isMarkedInForce(budgets[inForce]))
    return false;
  const own = savedAtMs(budgets[key]);
  const enforced = savedAtMs(budgets[inForce]);
  return own !== null && (enforced === null || own > enforced);
}

// The period that the budgets which a save of `key` replaces hand on to it: the
// dialog sends none, and the period in force does not change with a save.
export function carriedPeriod(budgets, key) {
  if (!isEntry(budgets) || !ORG_DIALOG_KEYS.includes(key)) return undefined;
  const periodOf = (entry) => (isEntry(entry) ? entry.period : undefined);
  return (
    (key !== "org_limit" && periodOf(budgets.org_limit)) ||
    budgets.org_period ||
    budgets.orgPeriod ||
    (key !== "hard_limit" && periodOf(budgets.hard_limit)) ||
    periodOf([budgets.organization, budgets.org].find(isEntry)) ||
    undefined
  );
}

// The period a level counts spend over, as the gateway reads it.
function orgPeriod(budgets, entry) {
  return (
    (isEntry(entry) && entry.period) ||
    budgets.org_period ||
    budgets.orgPeriod ||
    budgets.default_period ||
    budgets.defaultPeriod ||
    "monthly"
  );
}

// The period the org-level budget counts over (the period the push applies
// to a Set Budget save): org_period, else default_period, else monthly.
export function orgBudgetPeriod(budgets) {
  return orgPeriod(isEntry(budgets) ? budgets : {}, undefined);
}

function levelPeriod(budgets, entry) {
  return (
    (isEntry(entry) && entry.period) ||
    budgets.default_period ||
    budgets.defaultPeriod ||
    "monthly"
  );
}

// Every budget level as a row: the org-level entries (with which one is in
// force) and each team, user, key and tag entry.
export function budgetRows(budgets) {
  const b = isEntry(budgets) ? budgets : {};
  const inForce = orgEntryInForce(b);
  const legacyWarnFraction = Number(b.warn_threshold ?? b.warnThreshold);
  const legacyAlertPercent =
    legacyWarnFraction > 0 && legacyWarnFraction <= 1
      ? Number((legacyWarnFraction * 100).toPrecision(12))
      : undefined;
  const rows = [];

  ORG_DIALOG_KEYS.forEach((key) => {
    const value = b[key];
    // A boolean hard_limit is Org Config's flag, not a level.
    const isLevel =
      key === "org_limit"
        ? typeof value === "number" || isEntry(value)
        : isEntry(value);
    if (!isLevel) return;
    const entry = isEntry(value) ? value : { limit: value };
    const applied = actionEntry(b, key, inForce);
    rows.push({
      id: key,
      level: key,
      group: "org",
      label: ORG_LEVEL_LABELS[key],
      limit: Number(entry.limit ?? 0),
      period:
        (isMarkedInForce(entry) &&
          (entry.period
            ? key === "hard_limit" && (b.org_period || b.orgPeriod)
            : carriedPeriod(b, key))) ||
        orgPeriod(b, entry),
      action:
        entryAction(applied) ||
        (typeof b.hard_limit === "boolean"
          ? b.hard_limit
            ? "block"
            : "warn"
          : key === "hard_limit"
            ? "block"
            : "warn"),
      throttleRpm: applied?.throttle_rpm ?? b.throttle_rpm,
      // A dialog entry stores a percent; the legacy org limit stores its
      // threshold as a fraction alongside the limit.
      alertThreshold: isEntry(value)
        ? entry.alert_threshold ?? entry.alertThreshold
        : legacyAlertPercent,
      inForce: inForce === key,
      overriddenBy:
        inForce && inForce !== key ? ORG_LEVEL_LABELS[inForce] : null,
      laterSave: Boolean(
        inForce && inForce !== key && isMarkedInForce(b[inForce]),
      ),
      saveAgain: savedAfterUnmarked(b, key, inForce),
      removable: true,
      entry,
    });
  });

  ["organization", "org"].forEach((key) => {
    if (!isEntry(b[key])) return;
    rows.push({
      id: key,
      level: key,
      group: "org",
      label: ORG_LEVEL_LABELS[key],
      limit: Number(b[key].limit ?? 0),
      period: orgPeriod(b, b[key]),
      action: entryAction(b[key]) || "block",
      throttleRpm: b[key].throttle_rpm,
      inForce: inForce === null,
      overriddenBy: inForce ? ORG_LEVEL_LABELS[inForce] : null,
      laterSave: false,
      // Set through the API; remove-budget pops the key, as it did before.
      removable: true,
      entry: b[key],
    });
  });

  LEVEL_GROUPS.forEach(({ key, label }) => {
    if (!isEntry(b[key])) return;
    Object.entries(b[key]).forEach(([name, entry]) => {
      if (!isEntry(entry)) return;
      rows.push({
        id: `${key}:${name}`,
        level: `${key}:${name}`,
        group: key,
        name,
        label: `${label} ${name}`,
        limit: Number(entry.limit ?? 0),
        period: levelPeriod(b, entry),
        action: entryAction(entry) || "block",
        throttleRpm: entry.throttle_rpm,
        inForce: true,
        overriddenBy: null,
        laterSave: false,
        removable: false,
        entry,
      });
    });
  });

  return rows;
}

// The periods whose spend the Budgets page reads, sorted, once each: those of
// the organization's own levels, and of the tags where they are shown too.
export function spendPeriods(rows, { withTags = false } = {}) {
  const shown = (r) => r.group === "org" || (withTags && r.group === "tags");
  return [...new Set(rows.filter(shown).map((r) => r.period))].sort();
}

// What a tag budget that waits for a save (tagBudgetWaits) does until then. It
// holds the requests it held before the update, those with metadata named
// "tag:<name>", and counts the others with its tag.
const HOLDS = {
  block: { holds: "Blocks", hold: "block", held: "blocked" },
  throttle: { holds: "Throttles", hold: "throttle", held: "throttled" },
};
export function waitingTagWords(name, action) {
  const { holds, hold, held } = HOLDS[action] || HOLDS.block;
  const form = `tag:${String(name).split(":")[0]}`;
  return {
    // A long name is cut at its end, so "only" comes before it.
    chip: `${holds} only ${form}`,
    holdsNow: `${holds} only requests with the metadata ${form}. The others with this tag are counted since the update`,
    hold,
    held,
  };
}

// Whether a budget has model limits and no limit of its own, and its entry does not
// say that they hold alone (per_model_alone). They do not apply then, except on a
// tag budget that waits for no save (tagBudgetWaits).
export function modelLimitsIdle(entry) {
  return (
    !(Number(entry?.limit) > 0) &&
    entry?.per_model_alone !== true &&
    entryAction(entry) !== "warn" &&
    Object.values(entry?.per_model || entry?.perModel || {}).some(
      (limit) => Number(limit) > 0,
    )
  );
}

// Whether the tag budget `name` counts every request with its tag, but blocks or
// throttles by that only after somebody has saved it again. `waiting` is the
// config read's waiting_tag_budgets. An entry with request_tags is one that is to
// be saved so (Org config).
export function tagBudgetWaits(name, entry, waiting) {
  return (
    Array.isArray(waiting) &&
    waiting.includes(name) &&
    entry?.request_tags !== true
  );
}
