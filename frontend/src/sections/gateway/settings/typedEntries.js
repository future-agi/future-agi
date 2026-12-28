import { useEffect, useState } from "react";
import { budgetsEnabled } from "../budgets/budgetLevels";
import { MAX_MODEL_FALLBACKS } from "../fallbacks/fallbackLimits";
import { extractChannels } from "../monitoring/alertingModel";
import { isModelTimeout } from "./modelTimeoutLimits";

// What stands in the entry field of a list and was not added with Enter or
// "Add". The editor keeps it, so it outlives a change of tab, and saving takes
// it along: a rule must not be stored without the entry just typed for it. An
// entry that is wrong or half typed stops the save with a sentence instead.

export const NOTHING_TYPED = Object.freeze({});

/** The typed entries and their setter; a tab without the editor has its own. */
export function useTyped(editorTyped, onTypedChange) {
  const [own, setOwn] = useState(NOTHING_TYPED);
  const typed = editorTyped ?? own;
  const type = (values) =>
    (onTypedChange ?? setOwn)((latest) => ({ ...latest, ...values }));
  return [typed, type];
}

/**
 * The models that a field offers. A chosen one that is not among them any more is
 * emptied, so it is not saved unseen. While no list is there, it stays and shows.
 */
export function useOfferedModels(models, chosen, empty) {
  const known = models.length > 0;
  const gone = known && Boolean(chosen) && !models.includes(chosen);
  useEffect(() => {
    if (gone) empty();
  });
  return known || !chosen ? models : [chosen];
}

// The field's key in the typed entries and the list it adds to.
const LISTS = {
  ip_acl: [
    ["allowIP", "allow"],
    ["denyIP", "deny"],
  ],
  tool_policy: [
    ["allowTool", "allow"],
    ["denyTool", "deny"],
  ],
};
const PROVIDER_LISTS = [
  ["allowedProvider", "allowed_providers"],
  ["deniedProvider", "deny_providers"],
];
// The field's key, the routing section, its name in an older config, its title.
const STATUS_CODES = [
  ["breakerCode", "circuit_breaker", "circuitBreaker", "circuit breaker"],
  ["retryCode", "retry", "retry", "retry"],
];
const BUDGET_SCOPES = [
  ["teams", "Team budgets"],
  ["users", "User budgets"],
  ["keys", "Key budgets"],
  ["tags", "Tag budgets"],
];

/** The key of a budget name, or of a model limit below the budget `name`. */
export const budgetField = (level, name) =>
  name === undefined ? `budget.${level}` : `budget.${level}.${name}`;

/** The key of the model chosen as the next fallback of `primary`. */
export const fallbackField = (primary) => `fallback.${primary}`;

const text = (value) => String(value ?? "").trim();
const has = (object, name) =>
  Object.prototype.hasOwnProperty.call(object || {}, name);

// `next`, or `before` itself if every value in it is the same.
const changed = (before, next) =>
  Object.keys(next).some((key) => next[key] !== before[key]) ? next : before;

/** A typed status code as a number; null if it is none from 100 to 599. */
export function statusCode(value) {
  const code = Number(text(value));
  return Number.isInteger(code) && code >= 100 && code <= 599 ? code : null;
}

// `rule` with what is typed for its lists. The fields show only while the rule
// is on, so nothing is added to one that is off.
function withLists(rule, lists, typed, read = text) {
  if (!rule?.enabled) return rule;
  return lists.reduce((current, [field, list, older]) => {
    const entry = read(typed[field]);
    const entries = current[list] || current[older] || [];
    return !entry || entries.includes(entry)
      ? current
      : { ...current, [list]: [...entries, entry] };
  }, rule);
}

function withTypedRouting(routing, typed) {
  if (!routing) return routing;
  const next = { ...routing };
  const lock = withLists(routing.provider_lock, PROVIDER_LISTS, typed);
  if (lock) next.provider_lock = lock;
  for (const [field, section, older] of STATUS_CODES) {
    const lists = [[field, "on_status_codes", "onStatusCodes"]];
    const rule = routing[section] || routing[older];
    const typedRule = withLists(rule, lists, typed, statusCode);
    if (typedRule !== rule) next[section] = typedRule;
  }
  const chains = routing.model_fallbacks || routing.modelFallbacks || {};
  for (const [primary, backups] of Object.entries(chains)) {
    const backup = typed[fallbackField(primary)];
    if (backup && backups.length < MAX_MODEL_FALLBACKS)
      next.model_fallbacks = {
        ...(next.model_fallbacks || chains),
        [primary]: [...backups, backup],
      };
  }
  const model = text(typed.timeoutModel);
  const timeout = text(typed.timeout);
  if (model && isModelTimeout(timeout)) {
    next.model_timeouts = {
      ...(routing.model_timeouts || routing.modelTimeouts),
      [model]: timeout,
    };
  }
  return changed(routing, next);
}

/** The draft with every typed entry in its list; the draft itself if none is. */
export function withTypedEntries(draft, typed) {
  const next = { ...draft, routing: withTypedRouting(draft.routing, typed) };
  for (const [section, lists] of Object.entries(LISTS))
    next[section] = withLists(draft[section], lists, typed);
  const name = text(typed.patternName);
  const pattern = text(typed.patternRegex);
  if (draft.privacy?.enabled && name && pattern) {
    const { redactPatterns, ...privacy } = draft.privacy;
    next.privacy = {
      ...privacy,
      redact_patterns: [
        ...(privacy.redact_patterns || redactPatterns || []),
        { name, pattern },
      ],
    };
  }
  const model = text(typed.mapModel);
  if (model && typed.mapProvider && !has(draft.model_map, model))
    next.model_map = { ...draft.model_map, [model]: typed.mapProvider };
  return changed(draft, next);
}

function unfinishedRouting(routing, typed) {
  for (const [field, section, older, title] of STATUS_CODES) {
    const { enabled } = routing?.[section] || routing?.[older] || {};
    if (enabled && text(typed[field]) && statusCode(typed[field]) === null)
      return `Give the ${title} status code in Routing a number from 100 to 599, or clear it.`;
  }
  const model = text(typed.timeoutModel);
  const timeout = text(typed.timeout);
  if (timeout && !isModelTimeout(timeout))
    return "Give the model timeout in Routing a time such as 60s or 2m, or clear it.";
  if (timeout && !model)
    return "Choose a model for the model timeout in Routing, or clear the time.";
  if (model && !timeout)
    return `Give "${model}" in Routing > Model timeouts a time such as 60s or 2m, or choose None.`;
  return null;
}

// A name alone is no entry yet: its price, limit or address is filled in after
// "Add", and stored without them it would count as a price or a limit of 0.
// Each with the field's key, the entries there are, the place and what is
// missing. A field shows only while its section is on.
function namesToFillIn({ budgets, cost_tracking: cost, alerting, ...draft }) {
  const names = [];
  if (budgetsEnabled(budgets || {})) {
    for (const [level, title] of BUDGET_SCOPES) {
      const place = `Budgets > ${title}`;
      names.push([budgetField(level), budgets?.[level], place, "limit"]);
      for (const [name, entry] of Object.entries(budgets?.[level] || {}))
        names.push([
          budgetField(level, name),
          entry?.per_model || entry?.perModel,
          `${place} > ${name}`,
          "limit",
        ]);
    }
  }
  if (cost?.enabled) {
    const prices = cost.custom_pricing || cost.customPricing;
    names.push(["pricedModel", prices, "Budgets > Custom pricing", "price"]);
  }
  if (alerting?.enabled) {
    const channels = extractChannels({ alerting }).map((ch) => [ch?.name, ch]);
    names.push([
      "channel",
      Object.fromEntries(channels),
      "Alerting > Notification channels",
      "address",
    ]);
  }
  const overrides = draft.model_database?.overrides;
  names.push(["override", overrides, "Model database", "value"]);
  return names;
}

function unfinishedMapping(map, typed) {
  const model = text(typed.mapModel);
  const provider = typed.mapProvider;
  if (!model)
    return provider
      ? "Type a model name for the mapping in Model map, or choose None as its provider."
      : null;
  if (!has(map, model))
    return provider
      ? null
      : `Choose a provider for "${model}" in Model map, or clear the name.`;
  return !provider || map[model] === provider
    ? null
    : `"${model}" has a provider in Model map already. Remove that mapping, or clear the name.`;
}

/** What a typed entry still needs before it can be saved; null if nothing. */
export function unfinishedEntry(draft, typed) {
  const routing = unfinishedRouting(draft.routing, typed);
  if (routing) return routing;
  for (const [field, entries, place, missing] of namesToFillIn(draft)) {
    const name = text(typed[field]);
    if (name && !has(entries, name))
      return `"${name}" in ${place} has no ${missing} yet. Add it and fill it in, or clear the field.`;
  }
  if (
    draft.privacy?.enabled &&
    Boolean(text(typed.patternName)) !== Boolean(text(typed.patternRegex))
  )
    return "Give the redaction pattern in Security a name and a regex, or clear it.";
  return unfinishedMapping(draft.model_map, typed);
}
