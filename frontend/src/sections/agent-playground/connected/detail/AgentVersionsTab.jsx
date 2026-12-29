import React, { useEffect, useMemo, useRef, useState } from "react";
import { format } from "date-fns";
import { useLocation, useNavigate } from "react-router-dom";
import { useSnackbar } from "notistack";
import { Box, Button, Skeleton, Stack, Typography } from "@mui/material";
import { useScrollEnd } from "src/hooks/use-scroll-end";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import ErrorState from "src/components/error-state";
import {
  useDiscardVersion,
  useRestoreVersion,
  useRetryVersion,
  useSetProduction,
} from "src/api/agents/agentDetail";
import { useAuthContext } from "src/auth/hooks";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import CompareCard from "./code/CompareCard";
import ConfigCompareCard from "./ConfigCompareCard";
import { Card, LineSkeleton, Pill } from "./bits";
import { agentDetailPath } from "./agentDetailTabs";
import { MONO } from "./format";
import useAgentRoute from "./useAgentRoute";
import usePinnedVersions from "src/sections/common/agents/usePinnedVersions";
import {
  ORIGIN_LABEL,
  canDiscard,
  canPromote,
  canRetry,
  CHECK_FAILED_FALLBACK,
  checkLabel,
  noCodeChangesLabel,
  environmentsLabel,
  failureText,
  isReadingFailure,
} from "src/sections/common/agents/versionLabels";

// The row is a button too; keys pressed on an action stay with the action.
const actionProps = (onClick) => ({
  size: "small",
  variant: "outlined",
  color: "inherit",
  onClick: (e) => {
    e.stopPropagation();
    onClick();
  },
  onKeyDown: (e) => e.stopPropagation(),
});

// A timeline row while it loads, laid out like a real one: the dot and its
// line, then label, message and date at the same sizes and spacing.
function VersionSkeleton() {
  return (
    <Stack
      data-testid="version-skeleton"
      direction="row"
      spacing={1.5}
      sx={{ mx: -1, px: 1, pt: 0.75, pb: 1.5, mb: 0.75 }}
    >
      <Stack alignItems="center" sx={{ flexShrink: 0, pt: 0.25 }}>
        <Skeleton variant="circular" width={10} height={10} />
        <Box sx={{ width: 1.5, flex: 1, mt: 0.5, bgcolor: "divider" }} />
      </Stack>
      <Box flex={1} minWidth={0}>
        <Typography sx={{ typography: "s1" }}>
          <LineSkeleton width={36} />
        </Typography>
        <Typography sx={{ typography: "s3", mt: 0.5 }}>
          <LineSkeleton width="80%" />
        </Typography>
        <Typography sx={{ typography: "s2", mt: 0.25 }}>
          <LineSkeleton width={110} />
        </Typography>
      </Box>
    </Stack>
  );
}

const skeletons = (n) =>
  // eslint-disable-next-line react/no-array-index-key
  Array.from({ length: n }, (_, i) => (
    <VersionSkeleton key={`skeleton-${i}`} />
  ));

/**
 * Versions: a timeline from the paginated versions list (the one the Agent
 * Definition page uses), newest first. Each version can be viewed on the
 * Definition tab or made the one in production; environments keep the
 * version each is pinned to. Compare is coming soon.
 */
export default function AgentVersionsTab() {
  const { agentId, agent, versionId, selectVersion } = useAgentRoute();
  const navigate = useNavigate();
  const { search } = useLocation();
  const { enqueueSnackbar } = useSnackbar();
  const activate = useSetProduction(agentId);
  const restore = useRestoreVersion(agentId);
  const retry = useRetryVersion(agentId);
  const discard = useDiscardVersion(agentId);
  const { role } = useAuthContext();
  const canEdit = !!RolePermission.SIMULATION_AGENT[PERMISSIONS.UPDATE][role];
  const [toActivate, setToActivate] = useState(null);
  const [toRestore, setToRestore] = useState(null);
  const [toDiscard, setToDiscard] = useState(null);
  const {
    versions,
    loaded,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
    isLoading,
    isError,
    error,
    refetch,
  } = usePinnedVersions(agentId, versionId);
  // Like the Agent Definition page: the next page loads at the list's end.
  // The listener attaches once the list exists, so it waits for the agent.
  const scrollRef = useScrollEnd(() => {
    if (hasNextPage && !isFetchingNextPage) fetchNextPage();
  }, [
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
    !!agent,
    versions.length,
  ]);
  // A page that doesn't fill the list leaves nothing to scroll, so keep
  // loading until the list overflows or every version is in.
  useEffect(() => {
    const list = scrollRef.current;
    if (!list || !hasNextPage || isFetchingNextPage) return;
    if (list.scrollHeight <= list.clientHeight + 5) fetchNextPage();
  }, [
    scrollRef,
    hasNextPage,
    isFetchingNextPage,
    fetchNextPage,
    versions.length,
  ]);
  const total = agent?.versionCount;
  const compareRef = useRef(null);
  const [pair, setPair] = useState(null);
  const codeVersions = useMemo(
    () =>
      versions
        .filter((v) => ["github", "archive"].includes(v.source?.kind))
        .sort((a, b) => b.number - a.number),
    [versions],
  );
  const isCode = agent?.agentKind === "source" || codeVersions.length > 0;
  const comparableVersions = useMemo(
    () =>
      isCode ? codeVersions : [...versions].sort((a, b) => b.number - a.number),
    [isCode, codeVersions, versions],
  );
  const olderThan = (v) =>
    comparableVersions.find((one) => one.number < v.number);
  const defaultPair = useMemo(() => {
    const chosen =
      comparableVersions.find((v) => v.id === versionId) ??
      comparableVersions[0];
    if (!chosen) return null;
    const older = comparableVersions.find((v) => v.number < chosen.number);
    if (older) return { head: chosen.id, base: older.id };
    const newer = [...comparableVersions]
      .reverse()
      .find((v) => v.number > chosen.number);
    return newer ? { head: newer.id, base: chosen.id } : null;
  }, [comparableVersions, versionId]);
  const shownPair = pair ?? defaultPair;
  const compareWithPrevious = (v) => {
    const base = olderThan(v);
    if (!base) return;
    setPair({ head: v.id, base: base.id });
    compareRef.current?.scrollIntoView?.({
      behavior: "smooth",
      block: "start",
    });
  };
  const viewFile = (id, path) => {
    const params = new URLSearchParams(search);
    if (id === agent?.activeVersionId) params.delete("v");
    else params.set("v", id);
    params.set("file", path);
    params.delete("diff");
    navigate(`${agentDetailPath(agentId, "definition")}?${params.toString()}`);
  };

  // The Definition tab for a version: `?v=` as the picker writes it, so the
  // version in production keeps a clean URL.
  const viewDefinition = (v) => {
    const params = new URLSearchParams(search);
    if (v.id === agent?.activeVersionId) params.delete("v");
    else params.set("v", v.id);
    const query = params.toString();
    navigate(
      `${agentDetailPath(agentId, "definition")}${query ? `?${query}` : ""}`,
    );
  };

  const retryCheck = (v) =>
    retry.mutate(
      { versionId: v.id },
      {
        onSuccess: (response) => {
          const settled = response?.data?.message === "Connector settled";
          enqueueSnackbar(
            settled
              ? `${v.label} connector updated`
              : `${v.label} is being checked again`,
            {
              variant: settled ? "success" : "info",
            },
          );
        },
        onError: (e) =>
          enqueueSnackbar(errorMessage(e), {
            variant: "error",
          }),
      },
    );

  const discardVersion = () => {
    const v = toDiscard;
    discard.mutate(
      { versionId: v.id },
      {
        onSuccess: () => {
          setToDiscard(null);
          enqueueSnackbar(`${v.label} discarded`, { variant: "success" });
        },
        onError: (e) =>
          enqueueSnackbar(errorMessage(e), {
            variant: "error",
          }),
      },
    );
  };

  const restoreVersion = () => {
    const v = toRestore;
    restore.mutate(
      { versionId: v.id },
      {
        onSuccess: (data) => {
          setToRestore(null);
          const created = data?.version;
          const nextLabel = created?.version_number
            ? `v${created.version_number}`
            : "a new version";
          enqueueSnackbar(
            `Rolled back to ${v.label} — saved as ${nextLabel}.`,
            {
              variant: "success",
            },
          );
          if (created?.id) selectVersion(created.id);
        },
        onError: (e) =>
          enqueueSnackbar(errorMessage(e), {
            variant: "error",
          }),
      },
    );
  };

  const makeActive = () => {
    const v = toActivate;
    activate.mutate(
      { versionId: v.id },
      {
        onSuccess: (data) => {
          setToActivate(null);
          const moved = data?.moved_environment_ids?.length || 0;
          enqueueSnackbar(
            moved
              ? `${v.label} is now in production; ${moved} environment${moved === 1 ? "" : "s"} following production moved to it.`
              : `${v.label} is now in production. Environments that didn't move keep their version and are offered it.`,
            { variant: "success" },
          );
        },
        onError: (e) =>
          enqueueSnackbar(errorMessage(e), {
            variant: "error",
          }),
      },
    );
  };

  return (
    <Box
      sx={{
        display: "grid",
        gap: 2,
        gridTemplateColumns: { xs: "1fr", lg: "minmax(340px, 420px) 1fr" },
        alignItems: "start",
        // Side by side, the timeline fills the tab's height and scrolls
        // inside; stacked, the page scrolls.
        height: { lg: "100%" },
      }}
    >
      <Card
        title={
          agent ? (
            `${total} version${total === 1 ? "" : "s"}`
          ) : (
            <LineSkeleton width={72} />
          )
        }
        sx={{ height: { lg: "100%" } }}
      >
        <Box
          ref={scrollRef}
          data-testid="versions-scroll"
          sx={{
            px: 1.5,
            py: 1.5,
            flex: 1,
            minHeight: 0,
            overflowY: "auto",
          }}
        >
          {isError && (
            <ErrorState
              title="Couldn't load versions"
              detail={error?.message}
              onRetry={() => refetch()}
              sx={{ height: "auto", py: 4 }}
            />
          )}
          {isLoading && skeletons(3)}
          {loaded && versions.length === 0 && (
            <Typography sx={{ typography: "s1", color: "text.secondary" }}>
              No versions yet
            </Typography>
          )}
          {versions.map((v, i) => {
            const selected = v.id === versionId;
            return (
              <Stack
                key={v.id}
                data-testid="version-entry"
                direction="row"
                spacing={1.5}
                aria-current={selected ? "true" : undefined}
                sx={{
                  mx: -1,
                  px: 1,
                  pt: 0.75,
                  pb: i === versions.length - 1 ? 0.75 : 1.5,
                  mb: i === versions.length - 1 ? 0 : 0.75,
                  borderRadius: 1,
                  bgcolor: selected ? "action.selected" : "transparent",
                }}
              >
                <Stack alignItems="center" sx={{ flexShrink: 0, pt: 0.25 }}>
                  <Box
                    data-testid="version-dot"
                    data-selected={selected ? "true" : undefined}
                    sx={{
                      width: 10,
                      height: 10,
                      borderRadius: "50%",
                      bgcolor: selected ? "text.primary" : "transparent",
                      border: "2px solid",
                      borderColor: selected ? "text.primary" : "text.disabled",
                    }}
                  />
                  {i < versions.length - 1 && (
                    <Box
                      sx={{ width: 1.5, flex: 1, mt: 0.5, bgcolor: "divider" }}
                    />
                  )}
                </Stack>
                <Box flex={1} minWidth={0}>
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={0.75}
                    flexWrap="wrap"
                    rowGap={0.5}
                  >
                    <Typography
                      component="button"
                      type="button"
                      data-testid="version-label"
                      aria-pressed={selected}
                      onClick={() => selectVersion(v.id)}
                      sx={{
                        typography: "s1",
                        fontWeight: 500,
                        fontFamily: MONO,
                        background: "none",
                        border: 0,
                        p: 0,
                        color: "inherit",
                        cursor: "pointer",
                        "&:hover": { textDecoration: "underline" },
                      }}
                    >
                      {v.label}
                    </Typography>
                    {v.isLatest && <Pill>Latest</Pill>}
                    {v.isActive && <Pill>In production</Pill>}
                    {v.isDraft && !v.isActive && !checkLabel(v) && (
                      <Pill>Draft</Pill>
                    )}
                    {checkLabel(v) && <Pill>{checkLabel(v)}</Pill>}
                    {noCodeChangesLabel(v.noCodeChangesFrom) && (
                      <Pill>{noCodeChangesLabel(v.noCodeChangesFrom)}</Pill>
                    )}
                    {environmentsLabel(v.environmentsCount, v.check) && (
                      <Pill>
                        {environmentsLabel(v.environmentsCount, v.check)}
                      </Pill>
                    )}
                  </Stack>
                  {v.commitMessage && (
                    <Typography
                      sx={{
                        typography: "s1",
                        color: "text.secondary",
                        mt: 0.5,
                      }}
                    >
                      {v.commitMessage}
                    </Typography>
                  )}
                  {v.check === "failed" && (
                    <Typography
                      data-testid="version-check-failure"
                      sx={{
                        typography: "s2",
                        color: "status.warning.fg",
                        mt: 0.375,
                      }}
                    >
                      {failureText(v.checkFailure) || CHECK_FAILED_FALLBACK}
                    </Typography>
                  )}
                  {(v.createdAt || ORIGIN_LABEL[v.origin]) && (
                    <Typography
                      sx={{
                        typography: "s2",
                        color: "text.subtitle",
                        mt: 0.25,
                      }}
                    >
                      {[
                        ORIGIN_LABEL[v.origin],
                        v.createdAt &&
                          format(new Date(v.createdAt), "dd-MM-yyyy, h:mm a"),
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </Typography>
                  )}
                  <Stack
                    direction="row"
                    alignItems="center"
                    gap={0.75}
                    flexWrap="wrap"
                    sx={{ mt: 0.75 }}
                  >
                    <Button {...actionProps(() => viewDefinition(v))}>
                      View definition
                    </Button>
                    {olderThan(v) && (
                      <Button {...actionProps(() => compareWithPrevious(v))}>
                        Compare
                      </Button>
                    )}
                    {canEdit &&
                      agent &&
                      !agent.managedByEnvironment &&
                      canPromote(v) && (
                        <Button {...actionProps(() => setToActivate(v))}>
                          Set as production
                        </Button>
                      )}
                    {canEdit &&
                      isCode &&
                      agent &&
                      !agent.managedByEnvironment &&
                      canPromote(v) && (
                        <Button {...actionProps(() => setToRestore(v))}>
                          Roll back
                        </Button>
                      )}
                    {canEdit && canRetry(v) && (
                      <Button
                        {...actionProps(() => retryCheck(v))}
                        disabled={
                          retry.isPending && retry.variables?.versionId === v.id
                        }
                      >
                        {v.check === "failed" &&
                        isReadingFailure(v.checkFailure)
                          ? "Retry read"
                          : "Retry"}
                      </Button>
                    )}
                    {canEdit && canDiscard(v) && (
                      <Button {...actionProps(() => setToDiscard(v))}>
                        Discard
                      </Button>
                    )}
                  </Stack>
                </Box>
              </Stack>
            );
          })}
          {isFetchingNextPage && skeletons(2)}
        </Box>
      </Card>
      {isCode && shownPair ? (
        <Box ref={compareRef} sx={{ minWidth: 0, scrollMarginTop: 8 }}>
          <CompareCard
            agentId={agentId}
            versions={codeVersions}
            headId={shownPair.head}
            baseId={shownPair.base}
            onChange={(head, base) => setPair({ head, base })}
            onViewFile={viewFile}
          />
        </Box>
      ) : isCode ? (
        <Card title="Compare">
          <Typography
            sx={{ px: 1.5, py: 1.5, typography: "s1", color: "text.secondary" }}
          >
            Make a second version of this agent to compare its code.
          </Typography>
        </Card>
      ) : shownPair ? (
        <Box ref={compareRef} sx={{ minWidth: 0, scrollMarginTop: 8 }}>
          <ConfigCompareCard
            agentId={agentId}
            versions={comparableVersions}
            headId={shownPair.head}
            baseId={shownPair.base}
            onChange={(head, base) => setPair({ head, base })}
          />
        </Box>
      ) : (
        <Card title="Compare">
          <Typography
            sx={{ px: 1.5, py: 1.5, typography: "s1", color: "text.secondary" }}
          >
            Make a second version of this agent to compare what changed.
          </Typography>
        </Card>
      )}
      <ConfirmDialog
        open={!!toActivate}
        onClose={() => (activate.isPending ? null : setToActivate(null))}
        closeDisabled={activate.isPending}
        title={toActivate ? `Set ${toActivate.label} as production?` : ""}
        content={
          <Typography sx={{ typography: "s2_1", color: "text.secondary" }}>
            It becomes the version in production. Environments that follow
            production move to it when the change keeps their world working; the
            others keep their version and are offered this one.
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={activate.isPending}
            onClick={makeActive}
          >
            Set as production
          </Button>
        }
      />
      <ConfirmDialog
        open={!!toRestore}
        onClose={() => (restore.isPending ? null : setToRestore(null))}
        closeDisabled={restore.isPending}
        title={toRestore ? `Roll back to ${toRestore.label}?` : ""}
        content={
          <Typography sx={{ typography: "s2_1", color: "text.secondary" }}>
            Saves a new version restoring {toRestore?.label} and its attached
            library skills. Earlier versions stay intact in history.
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="primary"
            disabled={restore.isPending}
            onClick={restoreVersion}
          >
            {restore.isPending ? "Rolling back…" : "Roll back"}
          </Button>
        }
      />
      <ConfirmDialog
        open={!!toDiscard}
        onClose={() => (discard.isPending ? null : setToDiscard(null))}
        closeDisabled={discard.isPending}
        title={toDiscard ? `Discard ${toDiscard.label}?` : ""}
        content={
          <Typography sx={{ typography: "s2_1", color: "text.secondary" }}>
            It stays in the list, set aside; nothing runs it and it is never the
            one in production.
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            disabled={discard.isPending}
            onClick={discardVersion}
          >
            Discard
          </Button>
        }
      />
    </Box>
  );
}
