import { nextUtcPeriodResetIso } from "../utils/resetWindow";

// Presentation helpers for organization and scoped gateway budgets.
// When the API returns effective_org_budget, the enforced org row renders those
// server-computed fields directly; local fallback handles unsaved drafts and
// older responses.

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

// The time of that next start; null for a total.
export const budgetNextReset = (period, nowMs) =>
  nextUtcPeriodResetIso(period, nowMs);

const isEntry = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

const isPositive = (value) =>
  typeof value === "number" && Number.isFinite(value) && value > 0;

function normalizeBudgetEntry(entry) {
  if (!isEntry(entry)) return entry;
  const out = { ...entry };
  if (out.action_mode === undefined && out.actionMode !== undefined) {
    out.action_mode = out.actionMode;
  }
  if (out.on_exceed === undefined && out.onExceed !== undefined) {
    out.on_exceed = out.onExceed;
  }
  if (out.alert_threshold === undefined && out.alertThreshold !== undefined) {
    out.alert_threshold = out.alertThreshold;
  }
  if (out.throttle_rpm === undefined && out.throttleRpm !== undefined) {
    out.throttle_rpm = out.throttleRpm;
  }
  return out;
}

function normalizeBudgetConfig(budgets) {
  if (!isEntry(budgets)) return {};
  const b = { ...budgets };
  if (b.org_period === undefined && b.orgPeriod !== undefined) {
    b.org_period = b.orgPeriod;
  }
  if (b.default_period === undefined && b.defaultPeriod !== undefined) {
    b.default_period = b.defaultPeriod;
  }
  if (b.warn_threshold === undefined && b.warnThreshold !== undefined) {
    b.warn_threshold = b.warnThreshold;
  }
  if (b.hard_limit === undefined && b.hardLimit !== undefined) {
    b.hard_limit = b.hardLimit;
  }
  if (b.org_limit === undefined && b.orgLimit !== undefined) {
    b.org_limit = b.orgLimit;
  }
  if (b.action_mode === undefined && b.actionMode !== undefined) {
    b.action_mode = b.actionMode;
  }
  if (b.on_exceed === undefined && b.onExceed !== undefined) {
    b.on_exceed = b.onExceed;
  }
  if (b.throttle_rpm === undefined && b.throttleRpm !== undefined) {
    b.throttle_rpm = b.throttleRpm;
  }
  ["org_limit", "hard_limit", "organization", "org"].forEach((key) => {
    if (isEntry(b[key])) {
      b[key] = normalizeBudgetEntry(b[key]);
    }
  });
  LEVEL_GROUPS.forEach(({ key }) => {
    if (!isEntry(b[key])) return;
    const normalized = {};
    Object.entries(b[key]).forEach(([name, entry]) => {
      normalized[name] = normalizeBudgetEntry(entry);
    });
    b[key] = normalized;
  });
  return b;
}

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
  const b = normalizeBudgetConfig(budgets);
  const marked = ORG_DIALOG_KEYS.find((key) => isMarkedInForce(b[key]));
  if (marked) return marked;
  if (b.org_limit !== undefined && b.org_limit !== null) return "org_limit";
  if (isEntry(b.hard_limit)) return "hard_limit";
  return null;
}

// The org-level limit the gateway enforces (0 when none).
export function effectiveOrgLimit(budgets) {
  const b = normalizeBudgetConfig(budgets);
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
  const b = normalizeBudgetConfig(budgets);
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
  const action = entry?.action || entry?.action_mode || entry?.on_exceed;
  return typeof action === "string" && action ? action.toLowerCase() : null;
}

export function entryAction(entry) {
  const normalized = normalizeBudgetEntry(entry);
  const action = namedAction(normalized);
  if (action) return action;
  if (normalized?.hard === true) return "block";
  if (normalized?.hard === false) return "warn";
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

// Fallback action derivation used only when effective_org_budget is absent
// (unsaved drafts or responses from older API versions).
function fallbackActionEntry(budgets, key, inForce) {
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
  const b = normalizeBudgetConfig(budgets);
  if (!ORG_DIALOG_KEYS.includes(key)) return undefined;
  const periodOf = (entry) => (isEntry(entry) ? entry.period : undefined);
  return (
    (key !== "org_limit" && periodOf(b.org_limit)) ||
    b.org_period ||
    (key !== "hard_limit" && periodOf(b.hard_limit)) ||
    periodOf([b.organization, b.org].find(isEntry)) ||
    undefined
  );
}

// The period a level counts spend over, as the gateway reads it.
function orgPeriod(budgets, entry) {
  return (
    (isEntry(entry) && entry.period) ||
    budgets.org_period ||
    budgets.default_period ||
    "monthly"
  );
}

// The period the org-level budget counts over (the period the push applies
// to a Set Budget save): org_period, else default_period, else monthly.
export function orgBudgetPeriod(budgets) {
  return orgPeriod(normalizeBudgetConfig(budgets), undefined);
}

function levelPeriod(budgets, entry) {
  return (
    (isEntry(entry) && entry.period) || budgets.default_period || "monthly"
  );
}

// Every budget level as a row: the org-level entries (with which one is in
// force) and each team, user, key and tag entry.
export function budgetRows(budgets, { effectiveOrgBudget } = {}) {
  const b = normalizeBudgetConfig(budgets);
  const serverEffective =
    isEntry(effectiveOrgBudget) && typeof effectiveOrgBudget.level === "string"
      ? normalizeBudgetEntry(effectiveOrgBudget)
      : null;
  const inForce =
    serverEffective && ORG_DIALOG_KEYS.includes(serverEffective.level)
      ? serverEffective.level
      : orgEntryInForce(b);
  const legacyWarnFraction = Number(b.warn_threshold);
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
    const useServer = serverEffective?.level === key;
    const applied = useServer ? null : fallbackActionEntry(b, key, inForce);
    const period =
      useServer && serverEffective.period
        ? serverEffective.period
        : (isMarkedInForce(entry) &&
            (entry.period
              ? key === "hard_limit" && b.org_period
              : carriedPeriod(b, key))) ||
          orgPeriod(b, entry);
    const action =
      useServer && serverEffective.action
        ? serverEffective.action
        : entryAction(applied) ||
          (typeof b.hard_limit === "boolean"
            ? b.hard_limit
              ? "block"
              : "warn"
            : key === "hard_limit"
              ? "block"
              : "warn");
    const throttleRpm = useServer
      ? serverEffective.throttle_rpm
      : applied?.throttle_rpm ?? b.throttle_rpm;
    rows.push({
      id: key,
      level: key,
      group: "org",
      label: ORG_LEVEL_LABELS[key],
      limit: Number(entry.limit ?? 0),
      period,
      action,
      throttleRpm,
      // A dialog entry stores a percent; the legacy org limit stores its
      // threshold as a fraction alongside the limit.
      alertThreshold: isEntry(value)
        ? entry.alert_threshold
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
    const useServer = serverEffective?.level === key;
    rows.push({
      id: key,
      level: key,
      group: "org",
      label: ORG_LEVEL_LABELS[key],
      limit: Number(b[key].limit ?? 0),
      period:
        useServer && serverEffective.period
          ? serverEffective.period
          : orgPeriod(b, b[key]),
      action:
        useServer && serverEffective.action
          ? serverEffective.action
          : entryAction(b[key]) || "block",
      throttleRpm: useServer
        ? serverEffective.throttle_rpm
        : b[key].throttle_rpm,
      inForce: useServer ? true : inForce === null,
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
