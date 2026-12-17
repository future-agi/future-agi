import { useContext } from "react";

import { GatewayContext } from "../../context/GatewayContext";
import { useGatewayConfig } from "../../providers/hooks/useGatewayConfig";

// The app's server cards: the catalog record's `servers`, else the one card
// the drawer shows.
function cardsOf(app, server) {
  return Array.isArray(app?.servers) && app.servers.length
    ? app.servers
    : [server];
}

// What disconnecting the app does to its own virtual server, decided as the
// backend's remove_connector does: the app's servers are dropped from every
// virtual server's members (a member is a server id, optionally
// "<server id>@..."), and the app's own virtual server is deleted only when
// no member is left. One of:
// - "none": no card names a virtual server of the app's own;
// - "removed": no other server is on it, so it goes with its tool rules;
// - "kept": another server is on it, so it stays without the app's tools;
// - "unknown": the gateway config is not read (loading or failed), or it does
//   not list that virtual server, or the cards disagree.
export function virtualServerFate(
  app,
  server,
  config,
  { requireCurrent = false } = {},
) {
  if (
    requireCurrent &&
    (config?.isFetching || config?.isPending || config?.isError)
  )
    return "unknown";
  const cards = cardsOf(app, server);
  if (cards.every((card) => card && card.virtual_server === null)) {
    return "none";
  }
  const slugs = cards
    .map((card) => card?.virtual_server?.slug)
    .filter((slug) => typeof slug === "string" && slug);
  const virtualServers = config?.data?.mcp?.virtual_servers;
  if (config?.isError || !virtualServers || typeof virtualServers !== "object")
    return "unknown";
  if (!slugs.length) return "unknown";
  const serverIds = new Set(
    cards.map((card) => card?.server_id).filter(Boolean),
  );
  const fates = new Set(
    slugs.map((slug) => {
      const members = virtualServers[slug]?.members;
      if (
        !Array.isArray(members) ||
        (requireCurrent &&
          members.some((member) => typeof member !== "string" || !member))
      )
        return "unknown";
      const others = members.filter(
        (member) => !serverIds.has(String(member).split("@", 1)[0]),
      );
      if (others.length) return "kept";
      return serverIds.has(slug) ? "removed" : "unknown";
    }),
  );
  return fates.size === 1 ? [...fates][0] : "unknown";
}

// The same, reading the organization's gateway config (the read the drawer
// already makes, shared through the query cache) while the confirm is open.
// `gatewayId` falls back to the gateway the page is on.
export function useVirtualServerFate(app, server, { gatewayId, enabled } = {}) {
  const gateway = useContext(GatewayContext);
  const id = gatewayId || gateway?.gatewayId || undefined;
  const config = useGatewayConfig(id, {
    enabled: Boolean(id) && enabled,
    meta: { errorHandled: true },
  });
  return virtualServerFate(app, server, config);
}

function normalizeBundleName(entry, fallbackTitle, slug) {
  const fromEntry = typeof entry?.title === "string" ? entry.title.trim() : "";
  if (fromEntry) return fromEntry;
  const fromCard =
    typeof fallbackTitle === "string" ? fallbackTitle.trim() : "";
  return fromCard || slug;
}

/**
 * Inspect the org's gateway virtual server bundles and determine every bundle
 * referencing any of the disconnecting app's servers.
 */
export function affectedVirtualServerBundles(
  app,
  config,
  { serverIds, requireCurrent = true } = {},
) {
  const cards = Array.isArray(app?.servers) ? app.servers : [];
  const hasExplicitServerIds = Array.isArray(serverIds);
  const ids = new Set(
    (hasExplicitServerIds
      ? serverIds
      : cards.map((card) => card?.server_id)
    ).filter(Boolean),
  );
  const cardBundles = new Map();
  for (const card of cards) {
    if (hasExplicitServerIds && !ids.has(card?.server_id)) continue;
    const slug = card?.virtual_server?.slug;
    if (typeof slug === "string" && slug && !cardBundles.has(slug)) {
      cardBundles.set(slug, card?.virtual_server?.title || "");
    }
  }

  const virtualServers = config?.data?.mcp?.virtual_servers;
  const unresolved =
    !config ||
    Boolean(config.isError) ||
    (requireCurrent && Boolean(config.isPending || config.isFetching)) ||
    !virtualServers ||
    typeof virtualServers !== "object";

  if (unresolved) {
    return {
      resolved: false,
      pending: Boolean(config?.isPending || config?.isFetching),
      bundles: Array.from(cardBundles, ([slug, title]) => ({
        id: slug,
        name: normalizeBundleName(null, title, slug),
        impact: "unknown",
        ownServer: ids.has(slug),
      })),
    };
  }

  const bundles = [];
  const seen = new Set();
  for (const [slug, entry] of Object.entries(virtualServers)) {
    const members = entry?.members;
    const validArray = Array.isArray(members);
    const completeMembers =
      validArray &&
      members.every((member) => typeof member === "string" && member);
    const matchesServer = validArray
      ? members.some(
          (member) =>
            typeof member === "string" &&
            ids.has(member.split("@", 1)[0]),
        )
      : false;
    if (!matchesServer && !cardBundles.has(slug)) continue;
    seen.add(slug);
    let impact = "unknown";
    if (validArray && (!requireCurrent || completeMembers)) {
      const others = members.filter(
        (member) => !ids.has(String(member).split("@", 1)[0]),
      );
      impact = others.length > 0 ? "loses_tools" : "left_empty";
    }
    bundles.push({
      id: slug,
      name: normalizeBundleName(entry, cardBundles.get(slug), slug),
      impact,
      ownServer: ids.has(slug),
    });
  }

  for (const [slug, title] of cardBundles) {
    if (seen.has(slug)) continue;
    bundles.push({
      id: slug,
      name: normalizeBundleName(null, title, slug),
      impact: "unknown",
      ownServer: ids.has(slug),
    });
  }

  return { resolved: true, pending: false, bundles };
}

export function useAffectedVirtualServerBundles(
  app,
  { gatewayId, enabled = true, serverIds, requireCurrent = true } = {},
) {
  const gateway = useContext(GatewayContext);
  const id = gatewayId || gateway?.gatewayId || undefined;
  const config = useGatewayConfig(id, {
    enabled: Boolean(id) && Boolean(enabled),
    meta: { errorHandled: true },
  });
  return affectedVirtualServerBundles(app, config, {
    serverIds,
    requireCurrent,
  });
}
