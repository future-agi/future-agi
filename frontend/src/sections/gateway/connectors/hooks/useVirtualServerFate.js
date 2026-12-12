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
