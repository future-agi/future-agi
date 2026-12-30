import { useQuery } from "@tanstack/react-query";
import { Skeleton } from "@mui/material";

import LoadFailedState from "src/components/load-failed-state";
import Section from "src/components/section";
import { useGatewayAdmin } from "src/sections/gateway/hooks/useGatewayAdmin";
import axios from "src/utils/axios";

import WorkspaceSpendAttribution from "../UsageSummaryV2/WorkspaceSpendAttribution";
import { getBillingV2Endpoint, getHttpStatus } from "./retentionConstants";

const MONTH_RE = /^\d{4}-\d{2}$/;

/**
 * What each workspace of the organization costs in the current period. It names
 * every workspace, so only an organization Owner or Admin sees it: a workspace
 * admin can open Billing without having access to the other workspaces.
 */
export default function WorkspaceCostSection() {
  const { canEdit: isOrgAdmin } = useGatewayAdmin();
  const url = getBillingV2Endpoint("usageOverview");

  const {
    data: overview,
    error,
    isLoading,
    refetch,
    isRefetching,
  } = useQuery({
    queryKey: ["v2-usage-overview", "billing-workspaces"],
    queryFn: () => axios.get(getBillingV2Endpoint("usageOverview")),
    select: (res) => res?.data?.result,
    enabled: Boolean(isOrgAdmin && url),
    meta: { errorHandled: true },
  });

  // A build without usage billing does not serve the address.
  if (!isOrgAdmin || !url || getHttpStatus(error) === 404) return null;

  let body;
  if (isLoading) {
    body = <Skeleton variant="rounded" height={160} />;
  } else if (
    !Array.isArray(overview?.dimensions) ||
    overview.amounts_unavailable === true
  ) {
    body = (
      <LoadFailedState
        title="Workspace costs couldn't be loaded"
        onRetry={refetch}
        retrying={isRefetching}
      />
    );
  } else {
    body = (
      <WorkspaceSpendAttribution
        dimensions={overview.dimensions}
        period={MONTH_RE.test(overview.period) ? overview.period : undefined}
      />
    );
  }

  return (
    <Section
      title="Cost by workspace"
      description="Estimated usage charges this month, split by each workspace's share of the usage. Plan and add-on fees, credits and prepaid usage are not included."
      sx={{ mt: 4 }}
      data-testid="billing-workspace-costs"
    >
      {body}
    </Section>
  );
}
