import { useCallback } from "react";
import { useQuery } from "@tanstack/react-query";

import axiosInstance, { endpoints } from "src/utils/axios";
import { useOrganization } from "src/contexts/OrganizationContext";

import { useConnectorCatalog } from "../hooks/useConnectorCatalog";
import { useMCPSwitch } from "../hooks/useMCPSwitch";
import { catalogReadiness } from "../readiness-cutover";
import MarketplaceView from "./MarketplaceView";

// The org's gateway, read with the same query as the gateway pages, which
// show the first one.
function useFirstGatewayId() {
  const query = useQuery({
    queryKey: ["agentcc-gateways"],
    queryFn: async ({ signal }) => {
      const res = await axiosInstance.get(endpoints.gateway.list, {
        timeout: 30000,
        signal,
      });
      return res.data;
    },
    retry: false,
  });
  const gateways = Array.isArray(query.data?.result) ? query.data.result : [];
  return { gatewayId: gateways[0]?.id || null, query };
}

// The Marketplace tab of Settings > Connectors: the connector catalog with
// each app's gateway readiness, so the Connected filter counts only apps the
// gateway has confirmed.
export default function ConnectorsMarketplace() {
  const { currentOrganizationId: orgId } = useOrganization();
  const { gatewayId, query: gatewaysQuery } = useFirstGatewayId();
  const mcp = useMCPSwitch(gatewayId, { enabled: Boolean(gatewayId) });
  const catalog = useConnectorCatalog({
    enabled: Boolean(gatewayId),
    gatewayId,
    orgId,
  });
  const apps = catalog.data?.apps;
  const catalogCurrent = Boolean(catalog.isComplete) && !catalog.isError;
  const switchState = mcp?.state;

  const readinessFor = useCallback(
    (app) =>
      catalogReadiness(app, {
        orgId,
        gatewayId,
        catalogCurrent,
        switchState,
      }),
    [orgId, gatewayId, catalogCurrent, switchState],
  );

  const loading =
    gatewaysQuery.isLoading || (Boolean(gatewayId) && catalog.isLoading);
  const noGateway = !gatewaysQuery.isLoading && !gatewayId;
  const unavailable =
    noGateway ||
    (Boolean(gatewayId) &&
      !catalog.isLoading &&
      !catalog.isError &&
      catalog.data === undefined &&
      !catalog.isFetching);

  return (
    <MarketplaceView
      apps={apps}
      readinessFor={readinessFor}
      loading={loading}
      error={gatewaysQuery.isError || catalog.isError ? true : null}
      onRetry={() => {
        gatewaysQuery.refetch();
        catalog.refetch?.();
      }}
      unavailable={!gatewaysQuery.isError && unavailable}
    />
  );
}
