import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { paths } from "src/routes/paths";
import { liveRunKey } from "src/api/simulate-environments/liveRun";
import {
  LIVE_RUN_STATUS,
  useRunGroup,
} from "src/api/simulate-environments/runGroups";
import StatusChip from "../../StatusChip";
import {
  RUN_GROUP_COPY,
  canNavigateToRunGroupMember,
  formatMemberCountsSummary,
  isRunGroupMemberFailedToStart,
  memberStatusLabelOf,
  sortRunGroupMembers,
} from "./runGroups.constants";

function formatFailureTooltip(member) {
  const message =
    member?.error?.message || RUN_GROUP_COPY.picker.genericFailureMessage;
  if (member?.error?.code) {
    return `${message} (${member.error.code})`;
  }
  return message;
}

function GroupMemberPill({ member, isCurrent, onSelectMember }) {
  const failedToStart = isRunGroupMemberFailedToStart(member);
  const isNavigable = !isCurrent && canNavigateToRunGroupMember(member);
  const statusLabel = memberStatusLabelOf(member);
  const countsSummary = failedToStart
    ? null
    : formatMemberCountsSummary(member);

  if (failedToStart) {
    return (
      <Tooltip title={formatFailureTooltip(member)} arrow>
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          data-testid={`run-group-member-${member.environment_id}`}
          data-member-state="failed-to-start"
          sx={{
            px: 1.25,
            py: 0.5,
            border: "1px solid",
            borderColor: "status.danger.border",
            borderRadius: "8px",
            bgcolor: "status.danger.bg",
          }}
        >
          <Iconify
            icon="solar:danger-circle-linear"
            width={14}
            sx={{ color: "status.danger.fg", flexShrink: 0 }}
          />
          <Typography
            noWrap
            sx={{
              typography: "s2",
              fontWeight: 600,
              color: "text.primary",
              maxWidth: 220,
            }}
          >
            {member.environment_name}
          </Typography>
          <StatusChip status={LIVE_RUN_STATUS.FAILED} label={statusLabel} />
        </Stack>
      </Tooltip>
    );
  }

  const content = (
    <>
      <Typography
        noWrap
        sx={{
          typography: "s2",
          fontWeight: isCurrent ? 600 : 500,
          color: "text.primary",
          maxWidth: 220,
        }}
      >
        {member.environment_name}
      </Typography>
      <StatusChip status={member.status} label={statusLabel} />
      {countsSummary && (
        <Typography
          noWrap
          sx={{
            typography: "s3",
            color: "text.secondary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {countsSummary}
        </Typography>
      )}
      {isCurrent ? (
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          · {RUN_GROUP_COPY.bar.currentLabel}
        </Typography>
      ) : (
        isNavigable && (
          <Iconify
            icon="solar:alt-arrow-right-linear"
            width={13}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
        )
      )}
    </>
  );

  if (isNavigable) {
    const targetUrl = paths.dashboard.simulate.environments.execution(
      member.environment_id,
      member.run_test_id,
      member.test_execution_id,
    );

    return (
      <Stack
        component={RouterLink}
        to={targetUrl}
        direction="row"
        alignItems="center"
        spacing={0.75}
        data-testid={`run-group-member-${member.environment_id}`}
        data-member-state="sibling"
        onClick={() => onSelectMember?.(member, targetUrl)}
        sx={{
          px: 1.25,
          py: 0.5,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
          bgcolor: "background.paper",
          textDecoration: "none",
          color: "inherit",
          "&:hover": {
            bgcolor: "action.hover",
            borderColor: "text.secondary",
          },
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "text.primary",
            outlineOffset: "2px",
          },
        }}
      >
        {content}
      </Stack>
    );
  }

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={0.75}
      aria-current={isCurrent ? "page" : undefined}
      data-testid={`run-group-member-${member.environment_id}`}
      data-member-state={isCurrent ? "current" : "unlinked"}
      sx={{
        px: 1.25,
        py: 0.5,
        border: "1px solid",
        borderColor: isCurrent ? "text.primary" : "divider",
        borderRadius: "8px",
        bgcolor: isCurrent ? "action.selected" : "background.paper",
      }}
    >
      {content}
    </Stack>
  );
}

GroupMemberPill.propTypes = {
  member: PropTypes.shape({
    environment_id: PropTypes.string.isRequired,
    environment_name: PropTypes.string.isRequired,
    position: PropTypes.number,
    run_test_id: PropTypes.string,
    test_execution_id: PropTypes.string,
    status: PropTypes.string,
    counts: PropTypes.object,
    error: PropTypes.shape({
      code: PropTypes.string,
      message: PropTypes.string,
    }),
  }).isRequired,
  isCurrent: PropTypes.bool.isRequired,
  onSelectMember: PropTypes.func,
};

export default function LiveRunGroupBar({
  group,
  currentExecutionId = null,
  currentEnvironmentId = null,
  currentRunCounts = null,
  currentRunStatus = null,
  onSelectMember,
}) {
  const { allowed: liveViewAllowed } = useFeatureAllowed(
    CAPABILITY.SIMULATE_LIVE_VIEW,
  );
  const groupId = group?.id ?? null;

  const groupQuery = useRunGroup(groupId, {
    enabled: Boolean(liveViewAllowed && groupId),
  });

  // Subscribe to the active execution's live snapshot cache without issuing a network fetch
  // so the current member chip never disagrees with LiveRunHeader.
  const currentLiveSnapshotQuery = useQuery({
    queryKey: liveRunKey(currentExecutionId),
    queryFn: () => null,
    enabled: false,
  });
  const liveCurrentRun = currentLiveSnapshotQuery.data?.run ?? null;
  const effectiveCurrentCounts =
    currentRunCounts ?? liveCurrentRun?.counts ?? null;
  const effectiveCurrentStatus =
    currentRunStatus ?? liveCurrentRun?.status ?? null;

  if (!liveViewAllowed || !groupId) {
    return null;
  }

  const groupData = groupQuery.data ?? null;
  const fallbackMemberCount = group?.member_count ?? 0;

  if (groupQuery.isLoading && !groupData) {
    return (
      <Box
        role="region"
        aria-label={RUN_GROUP_COPY.bar.regionLabel}
        data-testid="live-run-group-bar"
        sx={{
          px: 3,
          py: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        <Stack direction="row" alignItems="center" spacing={1}>
          <Iconify
            icon="solar:layers-linear"
            width={15}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {RUN_GROUP_COPY.bar.loading(fallbackMemberCount)}
          </Typography>
        </Stack>
      </Box>
    );
  }

  if (groupQuery.isError && !groupData) {
    return (
      <Box
        role="region"
        aria-label={RUN_GROUP_COPY.bar.regionLabel}
        data-testid="live-run-group-bar"
        sx={{
          px: 3,
          py: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
          bgcolor: "background.paper",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
        >
          <Stack direction="row" alignItems="center" spacing={1}>
            <Iconify
              icon="solar:layers-linear"
              width={15}
              sx={{ color: "text.secondary", flexShrink: 0 }}
            />
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              {RUN_GROUP_COPY.bar.loadError(fallbackMemberCount)}
            </Typography>
          </Stack>
          <Button
            size="small"
            variant="text"
            disabled={groupQuery.isFetching}
            onClick={() => groupQuery.retry()}
          >
            {groupQuery.isFetching
              ? RUN_GROUP_COPY.bar.retryingRefresh
              : RUN_GROUP_COPY.bar.retryRefresh}
          </Button>
        </Stack>
      </Box>
    );
  }

  const members = sortRunGroupMembers(groupData?.members);
  const memberCount = groupData?.member_count ?? members.length;
  const failedMembers = members.filter(isRunGroupMemberFailedToStart);

  if (members.length === 0) {
    return null;
  }

  return (
    <Box
      role="region"
      aria-label={RUN_GROUP_COPY.bar.regionLabel}
      data-testid="live-run-group-bar"
      sx={{
        px: 3,
        py: 1.25,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        useFlexGap
        spacing={1.25}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          sx={{ flexShrink: 0 }}
        >
          <Iconify
            icon="solar:layers-linear"
            width={15}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            {RUN_GROUP_COPY.bar.title(memberCount)}
          </Typography>
          {failedMembers.length > 0 && (
            <Typography
              data-testid="live-run-group-failed-count"
              sx={{
                typography: "s2",
                fontWeight: 500,
                color: "status.danger.fg",
              }}
            >
              · {RUN_GROUP_COPY.bar.failedCount(failedMembers.length)}
            </Typography>
          )}
        </Stack>

        <Stack
          direction="row"
          alignItems="center"
          flexWrap="wrap"
          useFlexGap
          spacing={1}
          sx={{ flex: 1, minWidth: 0 }}
        >
          {members.map((member) => {
            const isCurrent = Boolean(
              (currentExecutionId &&
                member.test_execution_id === currentExecutionId) ||
                (!currentExecutionId &&
                  currentEnvironmentId &&
                  member.environment_id === currentEnvironmentId),
            );
            const syncedMember =
              isCurrent && (effectiveCurrentCounts || effectiveCurrentStatus)
                ? {
                    ...member,
                    ...(effectiveCurrentStatus
                      ? { status: effectiveCurrentStatus }
                      : {}),
                    ...(effectiveCurrentCounts
                      ? { counts: effectiveCurrentCounts }
                      : {}),
                  }
                : member;
            return (
              <GroupMemberPill
                key={`${member.environment_id}-${member.position ?? 0}`}
                member={syncedMember}
                isCurrent={isCurrent}
                onSelectMember={onSelectMember}
              />
            );
          })}
        </Stack>
      </Stack>

      {groupQuery.isStaleError && (
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
          role="status"
          data-testid="live-run-group-stale-notice"
          sx={{
            mt: 1,
            px: 1.5,
            py: 0.5,
            border: "1px solid",
            borderColor: "status.warning.border",
            borderRadius: "8px",
            bgcolor: "status.warning.bg",
          }}
        >
          <Stack direction="row" alignItems="center" spacing={0.75}>
            <Iconify
              icon="solar:danger-triangle-linear"
              width={15}
              sx={{ color: "status.warning.fg", flexShrink: 0 }}
            />
            <Typography
              sx={{
                typography: "s3",
                fontWeight: 500,
                color: "status.warning.fg",
              }}
            >
              {RUN_GROUP_COPY.bar.staleNotice}
            </Typography>
          </Stack>
          <Button
            size="small"
            variant="text"
            disabled={groupQuery.isFetching}
            onClick={() => groupQuery.retry()}
          >
            {groupQuery.isFetching
              ? RUN_GROUP_COPY.bar.retryingRefresh
              : RUN_GROUP_COPY.bar.retryRefresh}
          </Button>
        </Stack>
      )}

      {failedMembers.length > 0 && (
        <Stack
          spacing={0.5}
          role="alert"
          data-testid="live-run-group-partial-failure"
          sx={{
            mt: 1,
            px: 1.5,
            py: 0.75,
            border: "1px solid",
            borderColor: "status.danger.border",
            borderRadius: "8px",
            bgcolor: "status.danger.bg",
          }}
        >
          {failedMembers.map((member) => (
            <Stack
              key={member.environment_id}
              direction="row"
              alignItems="center"
              spacing={0.75}
            >
              <Iconify
                icon="solar:danger-triangle-linear"
                width={15}
                sx={{ color: "status.danger.fg", flexShrink: 0 }}
              />
              <Typography
                sx={{
                  typography: "s3",
                  fontWeight: 500,
                  color: "status.danger.fg",
                }}
              >
                {RUN_GROUP_COPY.bar.failedDetail(
                  member.environment_name,
                  member.error?.message ||
                    RUN_GROUP_COPY.picker.genericFailureMessage,
                )}
              </Typography>
            </Stack>
          ))}
        </Stack>
      )}
    </Box>
  );
}

LiveRunGroupBar.propTypes = {
  group: PropTypes.shape({
    id: PropTypes.string,
    member_count: PropTypes.number,
    position: PropTypes.number,
  }),
  currentExecutionId: PropTypes.string,
  currentEnvironmentId: PropTypes.string,
  currentRunCounts: PropTypes.object,
  currentRunStatus: PropTypes.string,
  onSelectMember: PropTypes.func,
};
