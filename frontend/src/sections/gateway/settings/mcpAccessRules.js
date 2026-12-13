// Pure helpers for the MCP access rules of the org config
// (mcp.virtual_servers.<slug>.access.rules and mcp.access.default).
//
// A rule is { match, allow, deny }: `match` names who it applies to (key_ids,
// agent_ids, user_ids; empty or absent means every caller), `deny` entries are
// tool names (<server>/<tool>, globs allowed) and a non-empty `allow` means
// only those tools. The gateway names a rule only by its place in the array
// (access.rules[i]), so a rule is edited by index and the whole array is saved.

const RULE_REF = /^access\.rules\[(\d+)\]$/;

const isObject = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

// The index in an "access.rules[i]" name, or null.
export function parseRuleRef(ref) {
  const found = typeof ref === "string" ? RULE_REF.exec(ref) : null;
  return found ? Number(found[1]) : null;
}

// The MCP access default: deny unless it is stored as allow.
export function accessDefaultOf(mcp) {
  return mcp?.access?.default === "allow" ? "allow" : "deny";
}

export function rulesOf(virtualServer) {
  const rules = virtualServer?.access?.rules;
  return Array.isArray(rules) ? rules : [];
}

// Each virtual server of the mcp section: slug, id ("vs_..."), title, rules.
export function virtualServerEntries(mcp) {
  const servers = mcp?.virtual_servers;
  if (!isObject(servers)) return [];
  return Object.entries(servers).map(([slug, server]) => ({
    slug,
    id: typeof server?.id === "string" ? server.id : "",
    title: typeof server?.title === "string" ? server.title : "",
    rules: rulesOf(server),
  }));
}

// A textarea's lines: trimmed, blank lines dropped.
export function splitLines(text) {
  return String(text ?? "")
    .split("\n")
    .map((line) => line.trim())
    .filter(Boolean);
}

export const emptyRuleForm = () => ({
  everyone: true,
  keyIds: "",
  agentIds: "",
  userIds: "",
  deny: "",
  allow: "",
});

const joinLines = (list) => (Array.isArray(list) ? list.join("\n") : "");

const MATCH_FIELDS = [
  ["keyIds", "key_ids"],
  ["agentIds", "agent_ids"],
  ["userIds", "user_ids"],
];

export function formFromRule(rule) {
  const match = isObject(rule?.match) ? rule.match : {};
  const hasIds = MATCH_FIELDS.some(
    ([, key]) => Array.isArray(match[key]) && match[key].length > 0,
  );
  return {
    everyone: !hasIds,
    keyIds: joinLines(match.key_ids),
    agentIds: joinLines(match.agent_ids),
    userIds: joinLines(match.user_ids),
    deny: joinLines(rule?.deny),
    allow: joinLines(rule?.allow),
  };
}

// The rule a form describes. Keys of `stored` the form does not edit stay.
export function ruleFromForm(form, stored) {
  const base = isObject(stored) ? stored : {};
  const { match: storedMatch, allow: _a, deny: _d, ...rest } = base;
  const match = {};
  if (!form.everyone) {
    const kept = isObject(storedMatch) ? storedMatch : {};
    Object.assign(match, kept);
    MATCH_FIELDS.forEach(([field, key]) => {
      const ids = splitLines(form[field]);
      if (ids.length) match[key] = ids;
      else delete match[key];
    });
  }
  const rule = { ...rest, match };
  const deny = splitLines(form.deny);
  const allow = splitLines(form.allow);
  if (allow.length) rule.allow = allow;
  if (deny.length) rule.deny = deny;
  return rule;
}

const duplicateIn = (list) => new Set(list).size !== list.length;

// Problems with a rule form, by field: {} when it can be saved.
export function validateRuleForm(form) {
  const errors = {};
  const deny = splitLines(form.deny);
  const allow = splitLines(form.allow);
  if (!deny.length && !allow.length) {
    errors.tools = "Add at least one denied or allowed tool.";
  }
  [
    ["deny", deny],
    ["allow", allow],
  ].forEach(([field, list]) => {
    if (list.some((entry) => /\s/.test(entry))) {
      errors[field] = "A tool name can't contain spaces. Use one per line.";
    } else if (duplicateIn(list)) {
      errors[field] = "A tool is listed twice.";
    }
  });
  if (!form.everyone) {
    let any = false;
    MATCH_FIELDS.forEach(([field]) => {
      const ids = splitLines(form[field]);
      if (ids.length) any = true;
      if (ids.some((entry) => /\s/.test(entry))) {
        errors[field] = "An id can't contain spaces. Use one per line.";
      } else if (duplicateIn(ids)) {
        errors[field] = "An id is listed twice.";
      }
    });
    if (!any) errors.match = "Add at least one key, agent or user id.";
  }
  return errors;
}

// The mcp section with one virtual server's whole rules array replaced. The
// API requires every rule to carry a match object, so a stored rule with a
// null or missing match (which the gateway reads as everyone) is sent as {}.
export function withRules(mcp, slug, rules) {
  const server = mcp?.virtual_servers?.[slug] || {};
  const sent = rules.map((rule) =>
    isObject(rule?.match) ? rule : { ...rule, match: {} },
  );
  return {
    ...mcp,
    virtual_servers: {
      ...mcp?.virtual_servers,
      [slug]: { ...server, access: { ...server.access, rules: sent } },
    },
  };
}

// The mcp section with the access default set.
export function withAccessDefault(mcp, value) {
  return { ...mcp, access: { ...mcp?.access, default: value } };
}
