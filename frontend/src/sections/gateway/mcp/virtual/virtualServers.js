// Virtual-server configuration and candidate inventory. The raw admin tool
// list does not contain the gateway composer's retained name holders, so it
// cannot establish the served tool set (including refresh quarantine).

export const SLUG_PATTERN = /^[a-z0-9][a-z0-9-]{0,62}$/;

export const NAMING = [
  {
    value: "prefixed",
    label: "Prefixed",
    example: "support-tools__create_ticket",
  },
  { value: "flat", label: "Flat", example: "create_ticket" },
];

// The gateway's MCP endpoint for a virtual server (or its default, /mcp,
// with no slug): the OpenAI-compatible base URL without its /v1.
export function mcpEndpoint(baseUrl, slug) {
  if (!baseUrl) return null;
  const root = String(baseUrl).replace(/\/+$/, "").replace(/\/v1$/, "");
  return slug ? `${root}/mcp/v/${slug}` : `${root}/mcp`;
}

// Whether the gateway's default address, /mcp, lists no tools to a key that is
// not bound to a virtual server. It serves the virtual server that is the
// Organization default. Without one it serves the servers that the
// organization's access default allows (Deny until it is set), and never those
// added from the connector catalog. Without any server there is nothing to
// serve, which is not for this rule to say.
export function orgDefaultServesNone(mcp) {
  const values = (part) => Object.values(mcp?.[part] || {});
  if (
    values("virtual_servers").some(
      (server) => server?.access?.default_for_org === true,
    )
  )
    return false;
  if (mcp?.access?.default !== "allow") return true;
  const servers = values("servers");
  return (
    servers.length > 0 &&
    servers.every((server) => Boolean(server?.catalog_ref))
  );
}

// Organization MCP status is independent of a virtual server's candidate
// inventory. Candidates do not prove this endpoint is serving: composition,
// retained-name quarantine and caller access are resolved by the gateway.
export function virtualServerStatus(
  verdict,
  candidateCount,
  { toolsKnown = true } = {},
) {
  const kind = verdict?.kind;
  if (kind === "gateway_off" || kind === "org_off") {
    return { tone: "neutral", label: "MCP off" };
  }
  if (kind === "empty") return { tone: "neutral", label: "No candidates" };
  if (kind !== "on" || !toolsKnown) {
    return { tone: "neutral", label: "Status unknown" };
  }
  if (!candidateCount) return { tone: "neutral", label: "No candidates" };
  return { tone: "healthy", label: "MCP on" };
}

// vserver.globMatch: "*" matches any run of characters, "/" included.
export function globMatch(pattern, value) {
  const parts = String(pattern).split("*");
  if (parts.length === 1) return pattern === value;
  if (!value.startsWith(parts[0])) return false;
  let rest = value.slice(parts[0].length);
  for (const part of parts.slice(1, -1)) {
    const index = rest.indexOf(part);
    if (index < 0) return false;
    rest = rest.slice(index + part.length);
  }
  return rest.endsWith(parts[parts.length - 1]);
}

const anyMatch = (patterns, names) =>
  (patterns || []).some((pattern) =>
    names.some((name) => globMatch(pattern, name)),
  );

// A member names a server, or one of its accounts as <server>@<account>:
// cut at the first @ only when both sides are set, as the gateway does.
export function parseMember(id) {
  const at = id.indexOf("@");
  if (at > 0 && at < id.length - 1) {
    return { id, server: id.slice(0, at), account: id.slice(at + 1) };
  }
  return { id, server: id, account: "" };
}

// A server's catalog record, read as the gateway reads it: under the first
// spelling present, even when that one is null. "" when it has none.
export function catalogTag(server) {
  if (!server || typeof server !== "object") return "";
  const value =
    "catalog_ref" in server ? server.catalog_ref : server.catalogRef;
  return typeof value === "string" ? value : "";
}

// The ids of the org's servers added from Connectors (a catalog record), in
// order. Each joins only its own virtual server, the one whose slug is its
// id: a save that adds it to another is refused.
export function connectorServerIds(mcp) {
  const servers =
    mcp?.servers && typeof mcp.servers === "object" ? mcp.servers : {};
  return Object.keys(servers)
    .filter((id) => catalogTag(servers[id]))
    .sort();
}

// Servers whose tool hints the gateway trusts for approvals: the stored
// trusted_annotations, read under the first spelling present as the API
// reads it. Unset is not trusted.
export function trustedServerIds(mcp) {
  const servers =
    mcp?.servers && typeof mcp.servers === "object" ? mcp.servers : {};
  return Object.keys(servers)
    .filter((id) => {
      const server = servers[id];
      if (!server || typeof server !== "object") return false;
      const value =
        server.trusted_annotations !== undefined
          ? server.trusted_annotations
          : server.trustedAnnotations;
      return value === true;
    })
    .sort();
}

function upstreamName(tool) {
  if (tool.upstream_name) return tool.upstream_name;
  const prefix = `${tool.server_id}__`;
  return tool.name?.startsWith(prefix)
    ? tool.name.slice(prefix.length)
    : tool.name;
}

// Uncomposed candidates after member, include/exclude and hidden-override
// filtering. Keep their upstream references, not guessed exposed names.
// Normalization, reserved names, collisions and incumbent quarantine belong
// to the gateway composer and are deliberately not predicted here.
export function toolCandidates(entry, tools) {
  const out = [];
  const include = entry?.tools?.include;
  const exclude = entry?.tools?.exclude;
  const overrides = entry?.overrides || {};
  (entry?.members || []).forEach((memberId) => {
    const member = parseMember(memberId);
    (tools || [])
      .filter((tool) => tool.server_id === member.server)
      .forEach((tool) => {
        const name = upstreamName(tool);
        const ref = `${member.id}/${name}`;
        const names = member.account
          ? [ref, `${member.server}/${name}`]
          : [ref];
        if (include?.length && !anyMatch(include, names)) return;
        if (anyMatch(exclude, names)) return;
        const override = names.map((n) => overrides[n]).find(Boolean);
        if (override?.hidden) return;
        // The tool's MCP hints and the names an approval pattern matches
        // (server/tool and server__tool, as the gateway checks), for the
        // approval preview.
        out.push({
          ref,
          server: member.server,
          names,
          annotations: tool.annotations,
          approvalNames: [
            ...new Set([
              ...names,
              `${member.server}/${name}`,
              `${member.server}__${name}`,
              tool.name,
            ]),
          ].filter(Boolean),
        });
      });
  });
  return out.sort((a, b) => (a.ref < b.ref ? -1 : a.ref > b.ref ? 1 : 0));
}

// vserver.matches: a rule with no match criteria applies to every caller.
function matchesEveryone(match) {
  if (!match || typeof match !== "object") return true;
  return !["key_ids", "agent_ids", "user_ids"].some(
    (field) => Array.isArray(match[field]) && match[field].length,
  );
}

// vserver.DeniedByRules over the candidates: how many an access rule refuses
// to every caller (the gateway's tools/list leaves them out), and how many
// only to the callers a rule names. Each rule only narrows, so a deny wins.
export function ruleDenials(entry, candidates) {
  const rules = (
    Array.isArray(entry?.access?.rules) ? entry.access.rules : []
  ).filter((rule) => rule && typeof rule === "object");
  let everyone = 0;
  let some = 0;
  (candidates || []).forEach(({ names = [] }) => {
    let denied = "";
    for (const rule of rules) {
      const refuses =
        (rule.allow?.length && !anyMatch(rule.allow, names)) ||
        anyMatch(rule.deny, names);
      if (!refuses) continue;
      if (matchesEveryone(rule.match)) {
        denied = "everyone";
        break;
      }
      denied = "some";
    }
    if (denied === "everyone") everyone += 1;
    else if (denied === "some") some += 1;
  });
  return { everyone, some };
}

// What the Tool candidates count leaves to the access rules, said beside it:
// "" when no rule refuses a candidate.
export function ruleDeniedNote({ everyone = 0, some = 0 } = {}) {
  const parts = [];
  if (everyone) parts.push(`${everyone} denied by an access rule`);
  if (some) parts.push(`${some} denied to some callers by an access rule`);
  return parts.length ? ` (${parts.join(", ")})` : "";
}

export function virtualServerRows(mcp, tools, baseUrl) {
  const servers = mcp?.virtual_servers;
  if (!servers || typeof servers !== "object") return [];
  return Object.entries(servers)
    .filter(([, entry]) => entry && typeof entry === "object")
    .map(([slug, entry]) => {
      const candidates = Array.isArray(tools)
        ? toolCandidates(entry, tools)
        : null;
      return {
        slug,
        id: entry.id || "",
        title: entry.title || slug,
        description: entry.description || "",
        members: Array.isArray(entry.members) ? entry.members : [],
        naming: entry.naming || "prefixed",
        candidateCount: candidates ? candidates.length : null,
        ruleDenied: candidates ? ruleDenials(entry, candidates) : null,
        endpoint: mcpEndpoint(baseUrl, slug),
        access: entry.access,
        isDefault: entry.access?.default_for_org === true,
        notEnforced: notEnforced(entry),
        entry,
      };
    })
    .sort((a, b) => a.title.localeCompare(b.title));
}

// Non-dollar limits and the accepted approval kernel are enforced. Dollar
// tool budgets remain stored-only on this release; never label them active.
export function notEnforced(entry) {
  const items = [];
  if (entry?.budgets?.max_tool_usd_per_run != null) {
    items.push({
      key: "budgets",
      label: "Dollar tool budgets",
      detail: "max_tool_usd_per_run",
    });
  }
  return items;
}

export const GROUP_PRINCIPAL_PREFIX = "group:";

export function toGroupPrincipal(groupId) {
  const clean = String(groupId || "").trim();
  if (!clean) return "";
  return clean.startsWith(GROUP_PRINCIPAL_PREFIX)
    ? clean
    : `${GROUP_PRINCIPAL_PREFIX}${clean}`;
}

export function extractGroupIds(users) {
  if (!Array.isArray(users)) return [];
  const seen = new Set();
  const groups = [];
  for (const raw of users) {
    const entry = String(raw || "").trim();
    if (!entry.startsWith(GROUP_PRINCIPAL_PREFIX)) continue;
    const id = entry.slice(GROUP_PRINCIPAL_PREFIX.length).trim();
    if (!id || seen.has(id)) continue;
    seen.add(id);
    groups.push(id);
  }
  return groups;
}

export function extractDirectUserIds(users) {
  if (!Array.isArray(users)) return [];
  return users
    .map((raw) => String(raw || "").trim())
    .filter((entry) => entry && !entry.startsWith(GROUP_PRINCIPAL_PREFIX));
}

const plural = (count, word) => `${count} ${word}${count === 1 ? "" : "s"}`;

// vserver.Usable: a virtual server that names no keys, agents, groups or users
// is open to every principal of the org.
export function accessSummary(access) {
  if (access?.default_for_org) return "Every key (organization default)";
  const parts = [];
  if (access?.keys?.length) parts.push(plural(access.keys.length, "key"));
  if (access?.agents?.length) parts.push(plural(access.agents.length, "agent"));
  const groups = extractGroupIds(access?.users);
  const directUsers = extractDirectUserIds(access?.users);
  if (groups.length) parts.push(plural(groups.length, "group"));
  if (directUsers.length) parts.push(plural(directUsers.length, "user"));
  return parts.length ? parts.join(", ") : "Every key in the organization";
}

export function slugFromTitle(title) {
  return String(title || "")
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+/, "")
    .replace(/-+$/, "")
    .slice(0, 63);
}

export function slugError(slug, taken) {
  if (!slug) return "A slug is required.";
  if (!SLUG_PATTERN.test(slug)) {
    return "Use lowercase letters, digits and dashes, starting with a letter or digit (63 at most).";
  }
  if (taken.includes(slug)) return "A virtual server already uses this slug.";
  return "";
}

export function formFromEntry(entry, slug = "") {
  return {
    slug,
    title: entry?.title || "",
    description: entry?.description || "",
    members: Array.isArray(entry?.members) ? [...entry.members] : [],
    naming: entry?.naming || "prefixed",
    include: [...(entry?.tools?.include || [])],
    exclude: [...(entry?.tools?.exclude || [])],
    keys: [...(entry?.access?.keys || [])],
    agents: [...(entry?.access?.agents || [])],
    groups: extractGroupIds(entry?.access?.users),
    defaultForOrg: entry?.access?.default_for_org === true,
  };
}

const listOrNull = (list) => (list && list.length ? [...list] : null);

// The update-config merge patch (RFC 7386) for one virtual server. It sends
// only what the form edits; every other stored field (id, approval, budgets,
// overrides, access rules and direct users, mode) is left out, so the merge
// keeps it. Group principals ("group:<id>") are stored in access.users while
// preserving any existing direct user IDs. A null clears a field.
export function virtualServerPatch(form, stored) {
  const include = listOrNull(form.include);
  const exclude = listOrNull(form.exclude);
  const keys = listOrNull(form.keys);
  const agents = listOrNull(form.agents);
  const normalizedGroups = [
    ...new Set(
      (Array.isArray(form.groups) ? form.groups : [])
        .map((id) => String(id || "").trim())
        .filter(Boolean),
    ),
  ];
  const storedGroups = extractGroupIds(stored?.access?.users);
  const storedDirectUsers = extractDirectUserIds(stored?.access?.users);
  const touchesUsers = normalizedGroups.length > 0 || storedGroups.length > 0;
  const users = touchesUsers
    ? listOrNull([
        ...storedDirectUsers,
        ...normalizedGroups.map(toGroupPrincipal),
      ])
    : undefined;
  const defaultForOrg = form.defaultForOrg ? true : null;
  let access = null;
  if (keys || agents || touchesUsers || defaultForOrg || stored?.access) {
    access = {
      keys,
      agents,
      ...(touchesUsers ? { users } : {}),
      default_for_org: defaultForOrg,
    };
  }
  return {
    virtual_servers: {
      [form.slug]: {
        title: form.title.trim() || null,
        description: form.description.trim() || null,
        members: [...form.members],
        naming: form.naming,
        tools: include || exclude ? { include, exclude } : null,
        access,
        ...(form.approvalPatch !== undefined
          ? { approval: form.approvalPatch }
          : {}),
        ...(form.limitsPatch !== undefined
          ? { budgets: form.limitsPatch }
          : {}),
      },
    },
  };
}

export function deleteVirtualServerPatch(slug) {
  return { virtual_servers: { [slug]: null } };
}
