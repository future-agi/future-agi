import { useContext, useEffect, useMemo, useState } from "react";
import { QueryClientContext } from "@tanstack/react-query";

import { paths } from "src/routes/paths";

import { CATALOG_QUERY_KEY } from "src/sections/gateway/connectors/hooks/useConnectorCatalog";

// Palette rows for the apps of the connector catalog: typing an app's name
// ("Slack", "GitHub") opens the catalog on that app (?app=<id>, the link the
// page already honours). They read only the catalog the page has already
// loaded in this session; the palette makes no request of its own, so a
// person who has not opened Connectors yet finds the page, not its apps.

/** Palette commands for catalog apps, in catalog order. */
export function connectorAppCommandsOf(apps) {
  return (Array.isArray(apps) ? apps : [])
    .filter((app) => app && typeof app.id === "string" && app.name)
    .map((app) => ({
      id: `gateway.connector-app:${app.id}`,
      group: "Go to",
      label: `${app.name} in Connectors`,
      keywords: [app.name, app.id, "connector", "app"],
      icon: "solar:link-round-linear",
      hint: "AI Gateway · Connectors",
      href: `${paths.dashboard.gateway.integrations}?app=${encodeURIComponent(app.id)}`,
    }));
}

// The most recently read copy of the catalog in the query cache, if any.
function cachedApps(client) {
  const reads = client
    .getQueriesData({ queryKey: CATALOG_QUERY_KEY })
    .map(([key, data]) => ({
      data,
      at: client.getQueryState(key)?.dataUpdatedAt ?? 0,
    }))
    .filter((read) => Array.isArray(read.data?.apps));
  reads.sort((a, b) => b.at - a.at);
  return reads[0]?.data.apps ?? null;
}

/** App commands from the catalog already in the cache; [] before it loads. */
export function useConnectorAppCommands({ enabled = true } = {}) {
  // No provider (a bare palette) is no catalog, not an error.
  const client = useContext(QueryClientContext);
  const [apps, setApps] = useState(() => (client ? cachedApps(client) : null));
  useEffect(() => {
    if (!enabled || !client) return undefined;
    setApps(cachedApps(client));
    return client.getQueryCache().subscribe(() => {
      const next = cachedApps(client);
      setApps((previous) => (previous === next ? previous : next));
    });
  }, [client, enabled]);
  return useMemo(
    () => (enabled ? connectorAppCommandsOf(apps) : []),
    [apps, enabled],
  );
}
