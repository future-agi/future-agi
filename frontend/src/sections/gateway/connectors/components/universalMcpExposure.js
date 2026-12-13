// Resolves effective MCP tool exposure for UniversalMcpModal matching
// agentcc-gateway/internal/tenant/config_mcp.go (MCPDefaultVirtualServer):
//   1. Key-bound virtual server (lowest slug whose access.keys contains keyID)
//   2. Org-default virtual server (lowest slug with access.default_for_org === true)
//   3. Compatibility view: enabled org servers WITHOUT catalog_ref (sorted)

function normalizeStringList(value) {
  if (!Array.isArray(value)) return [];
  const seen = new Set();
  const out = [];
  for (const item of value) {
    if (typeof item !== "string") continue;
    const trimmed = item.trim();
    if (!trimmed || seen.has(trimmed)) continue;
    seen.add(trimmed);
    out.push(trimmed);
  }
  return out;
}

function buildServerToolCountMap(mcpConfig, connectedApps = []) {
  const counts = new Map();
  const servers = mcpConfig?.servers || {};

  // First seed from connectedApps metadata (connector catalog apps).
  for (const app of connectedApps) {
    if (!app || typeof app !== "object") continue;
    const rawCount = Number(app.toolCount ?? app.tool_count ?? 0);
    const toolCount = Number.isFinite(rawCount) && rawCount > 0 ? rawCount : 0;
    const ids = new Set();
    if (typeof app.serverId === "string" && app.serverId.trim()) {
      ids.add(app.serverId.trim());
    }
    if (Array.isArray(app.serverIds)) {
      for (const sid of app.serverIds) {
        if (typeof sid === "string" && sid.trim()) ids.add(sid.trim());
      }
    }
    if (Array.isArray(app.servers)) {
      for (const srv of app.servers) {
        const sid = typeof srv === "string" ? srv : srv?.id;
        if (typeof sid === "string" && sid.trim()) ids.add(sid.trim());
      }
    }
    if (typeof app.id === "string" && app.id.trim()) {
      ids.add(app.id.trim());
    }
    for (const id of ids) {
      if (!counts.has(id) || counts.get(id) === 0) {
        counts.set(id, toolCount);
      }
    }
  }

  // Overlay any explicit server tool counts or tool lists from mcp.servers.
  for (const [id, srv] of Object.entries(servers)) {
    if (!srv || typeof srv !== "object") continue;
    if (Number.isFinite(Number(srv.tool_count))) {
      counts.set(id, Math.max(0, Number(srv.tool_count)));
    } else if (Array.isArray(srv.tools)) {
      counts.set(id, srv.tools.length);
    } else if (!counts.has(id)) {
      counts.set(id, 0);
    }
  }

  return counts;
}

function countMembersTools(memberIds, mcpConfig, toolCounts) {
  const servers = mcpConfig?.servers || {};
  const hasServersMap = Object.keys(servers).length > 0;
  let activeMemberCount = 0;
  let totalTools = 0;

  for (const memberId of memberIds) {
    const srv = servers[memberId];
    if (srv && srv.enabled === false) continue;
    if (hasServersMap && !srv && !toolCounts.has(memberId)) continue;
    activeMemberCount += 1;
    totalTools += toolCounts.get(memberId) || 0;
  }

  return { activeMemberCount, totalTools };
}

export function listVirtualServerOptions(mcpConfig, connectedApps = []) {
  const raw = mcpConfig?.virtual_servers;
  if (!raw || typeof raw !== "object") return [];
  const toolCounts = buildServerToolCountMap(mcpConfig, connectedApps);
  const slugs = Object.keys(raw).sort();

  return slugs
    .map((slug) => {
      const entry = raw[slug];
      if (!entry || typeof entry !== "object") return null;
      const members = normalizeStringList(entry.members);
      const boundKeys = normalizeStringList(entry.access?.keys);
      const isDefaultForOrg = entry.access?.default_for_org === true;
      const { activeMemberCount, totalTools } = countMembersTools(
        members,
        mcpConfig,
        toolCounts,
      );
      const explicitCount = Number(entry.tool_count);
      const toolCount =
        Number.isFinite(explicitCount) && explicitCount >= 0
          ? explicitCount
          : totalTools;

      return {
        slug,
        title:
          typeof entry.title === "string" && entry.title.trim()
            ? entry.title.trim()
            : slug,
        endpointPath: `/mcp/v/${encodeURIComponent(slug)}`,
        members,
        memberCount: activeMemberCount,
        toolCount,
        boundKeys,
        isDefaultForOrg,
      };
    })
    .filter(Boolean);
}

export function resolveEffectiveMcpEndpoint({
  mcpConfig,
  selectedKeyId = "",
  selectedVirtualSlug = "",
  connectedApps = [],
}) {
  const virtualServerOptions = listVirtualServerOptions(
    mcpConfig,
    connectedApps,
  );
  const cleanSelectedSlug =
    typeof selectedVirtualSlug === "string" ? selectedVirtualSlug.trim() : "";

  if (cleanSelectedSlug) {
    const chosen = virtualServerOptions.find(
      (item) => item.slug === cleanSelectedSlug,
    );
    if (chosen) {
      return {
        mode: "virtual_endpoint",
        endpointPath: chosen.endpointPath,
        virtualServer: chosen,
        effectiveTools: chosen.toolCount,
        effectiveServerCount: chosen.memberCount,
        virtualServerOptions,
      };
    }
  }

  const cleanKeyId =
    typeof selectedKeyId === "string" ? selectedKeyId.trim() : "";

  // 1. Key-bound virtual server (lowest slug wins, matching MCPDefaultVirtualServer).
  if (cleanKeyId) {
    const keyBound = virtualServerOptions.find((item) =>
      item.boundKeys.includes(cleanKeyId),
    );
    if (keyBound) {
      return {
        mode: "key_bound",
        endpointPath: "/mcp",
        virtualServer: keyBound,
        effectiveTools: keyBound.toolCount,
        effectiveServerCount: keyBound.memberCount,
        virtualServerOptions,
      };
    }
  }

  // 2. Org-default virtual server (lowest slug wins).
  const orgDefault = virtualServerOptions.find((item) => item.isDefaultForOrg);
  if (orgDefault) {
    return {
      mode: "org_default",
      endpointPath: "/mcp",
      virtualServer: orgDefault,
      effectiveTools: orgDefault.toolCount,
      effectiveServerCount: orgDefault.memberCount,
      virtualServerOptions,
    };
  }

  // 3. Compat view: enabled org servers without catalog_ref (sorted).
  const servers = mcpConfig?.servers || {};
  const toolCounts = buildServerToolCountMap(mcpConfig, connectedApps);
  const compatMembers = Object.keys(servers)
    .sort()
    .filter((id) => {
      const srv = servers[id];
      if (!srv || typeof srv !== "object") return false;
      if (srv.enabled === false) return false;
      const catalogRef =
        typeof srv.catalog_ref === "string" ? srv.catalog_ref.trim() : "";
      return catalogRef === "";
    });

  const { activeMemberCount, totalTools } = countMembersTools(
    compatMembers,
    mcpConfig,
    toolCounts,
  );

  return {
    mode: "compat",
    endpointPath: "/mcp",
    virtualServer: null,
    effectiveTools: totalTools,
    effectiveServerCount: activeMemberCount,
    virtualServerOptions,
  };
}
