import { useId, useState } from "react";
import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import {
  Box,
  ButtonBase,
  Collapse,
  Skeleton,
  Stack,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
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
export default function WorkspaceCostSection({ defaultCollapsed = false }) {
  const { canEdit: isOrgAdmin } = useGatewayAdmin();
  const [expanded, setExpanded] = useState(!defaultCollapsed);
  const contentId = useId();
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

  const loadFailed =
    !isLoading &&
    (!Array.isArray(overview?.dimensions) ||
      overview.amounts_unavailable === true);
  let body;
  if (isLoading) {
    body = <Skeleton variant="rounded" height={160} />;
  } else if (loadFailed) {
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

  const description =
    "Estimated usage charges this month, split by each workspace's share of the usage. Plan and add-on fees, credits and prepaid usage are not included.";

  if (!defaultCollapsed) {
    return (
      <Section
        title="Cost by workspace"
        description={description}
        sx={{ mt: 4 }}
        data-testid="billing-workspace-costs"
      >
        {body}
      </Section>
    );
  }

  return (
    <Box
      component="section"
      sx={{ mt: 4 }}
      data-testid="billing-workspace-costs"
    >
      <ButtonBase
        type="button"
        onClick={() => setExpanded((prev) => !prev)}
        aria-expanded={expanded}
        aria-controls={contentId}
        sx={{
          width: "100%",
          textAlign: "left",
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          px: 2,
          py: 1.5,
          borderRadius: 1.5,
          border: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
          "&:hover": { bgcolor: "action.hover" },
        }}
      >
        <Stack spacing={0.25} minWidth={0}>
          <Typography component="h2" variant="subtitle1" fontWeight={600}>
            Cost by workspace
          </Typography>
          {!expanded && (
            <Typography
              variant="caption"
              color={loadFailed ? "error.main" : "text.secondary"}
            >
              {loadFailed
                ? "Couldn't be loaded. Open to try again."
                : "Estimated usage charges this month split by workspace"}
            </Typography>
          )}
        </Stack>
        <Iconify
          icon={
            expanded
              ? "solar:alt-arrow-up-linear"
              : "solar:alt-arrow-down-linear"
          }
          width={18}
          sx={{ color: "text.secondary", flexShrink: 0, ml: 1 }}
        />
      </ButtonBase>
      <Collapse in={expanded}>
        <Box id={contentId} pt={1.5}>
          <Typography variant="body2" color="text.secondary" mb={1.5}>
            {description}
          </Typography>
          {body}
        </Box>
      </Collapse>
    </Box>
  );
}

WorkspaceCostSection.propTypes = {
  defaultCollapsed: PropTypes.bool,
};
