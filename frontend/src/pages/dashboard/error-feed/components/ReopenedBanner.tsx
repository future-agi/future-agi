import { Box, Button, Stack, Typography } from "@mui/material";
import { formatDistanceToNowStrict } from "date-fns";

import Iconify from "src/components/iconify";
import { useIssueEpoch } from "src/api/errorFeed/epochFromIssue";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "src/sections/simulate/environments/workspace/workspace.constants";

import { isEpochLive } from "../epoch/issueEpochView";

export interface ReopenedIssueInfo {
  cluster_id: string;
  project_id?: string | null;
  status?: string | null;
  status_origin?: string | null;
  status_changed_at?: string | null;
  last_seen?: string | null;
  occurrences?: number | null;
  trace_count?: number | null;
}

export interface ReopenedBannerProps {
  issue?: ReopenedIssueInfo | null;
  readOnly?: boolean;
  onFixAgain?: () => void;
}

function formatRelativeTime(iso?: string | null): string | null {
  if (!iso) return null;
  const parsed = new Date(iso);
  if (Number.isNaN(parsed.getTime())) return null;
  const clamped = parsed.getTime() > Date.now() ? new Date() : parsed;
  return formatDistanceToNowStrict(clamped, { addSuffix: true });
}

interface BannerContentProps {
  issue: ReopenedIssueInfo;
  showFixButton: boolean;
  canRun?: boolean;
  onFixAgain?: () => void;
}

function ReopenedBannerContent({
  issue,
  showFixButton,
  canRun = true,
  onFixAgain,
}: BannerContentProps) {
  const isManual = issue.status_origin === "manual";
  const reopenedAgo = formatRelativeTime(issue.status_changed_at);
  const lastSeenAgo = formatRelativeTime(issue.last_seen);

  const headline = isManual
    ? reopenedAgo
      ? `Reopened manually ${reopenedAgo}`
      : "Reopened manually"
    : reopenedAgo
      ? `Reopened ${reopenedAgo} — seen again after being resolved`
      : "Reopened — seen again after being resolved";

  const detailParts: string[] = [];
  if (isManual) {
    detailParts.push("Reopened for another pass.");
  } else if (lastSeenAgo) {
    detailParts.push(`Latest occurrence ${lastSeenAgo}.`);
  } else if (!showFixButton) {
    detailParts.push("New occurrences arrived in production traces.");
  }
  if (showFixButton && canRun) {
    detailParts.push("Fix again starts a new Epoch on this issue.");
  }

  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={1.5}
      role="status"
      data-testid="reopened-banner"
      sx={{
        px: 2,
        py: 1.25,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        flexShrink: 0,
      }}
    >
      <Iconify
        icon="solar:restart-linear"
        width={14}
        aria-hidden="true"
        sx={{ color: "status.danger.fg", flexShrink: 0 }}
      />
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography
          sx={{ typography: "s2", fontWeight: 600, color: "text.primary" }}
        >
          {headline}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {detailParts.join(" ")}
        </Typography>
      </Box>
      {showFixButton && onFixAgain && (
        <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={!canRun}
            startIcon={<Iconify icon="solar:magic-stick-3-linear" width={13} />}
            onClick={onFixAgain}
            data-testid="reopened-fix-again"
            sx={{ flexShrink: 0 }}
          >
            Fix again
          </Button>
        </ViewerLock>
      )}
    </Stack>
  );
}

interface AuthenticatedBannerProps {
  issue: ReopenedIssueInfo;
  projectId: string;
  onFixAgain: () => void;
}

function AuthenticatedReopenedBanner({
  issue,
  projectId,
  onFixAgain,
}: AuthenticatedBannerProps) {
  const { canRun } = useSimulationAccess();
  const { allowed } = useFeatureAllowed(CAPABILITY.FIX_MY_AGENT);
  const { status, known } = useIssueEpoch({
    clusterId: issue.cluster_id,
    projectId,
  });
  const showFixButton = Boolean(allowed && known && !isEpochLive(status));
  return (
    <ReopenedBannerContent
      issue={issue}
      showFixButton={showFixButton}
      canRun={canRun}
      onFixAgain={onFixAgain}
    />
  );
}

/**
 * Shown on an Error Feed issue that returned after being resolved.
 * Names when it reopened and offers "Fix again" to start a new Epoch.
 */
export default function ReopenedBanner({
  issue,
  readOnly = false,
  onFixAgain,
}: ReopenedBannerProps) {
  if (!issue || issue.status !== "reopened") return null;

  if (!readOnly && onFixAgain && issue.project_id) {
    return (
      <AuthenticatedReopenedBanner
        issue={issue}
        projectId={issue.project_id}
        onFixAgain={onFixAgain}
      />
    );
  }

  return <ReopenedBannerContent issue={issue} showFixButton={false} />;
}
