import React, { useMemo } from "react";
import { isDevelopEndpointOffered } from "src/sections/develop-detail/DataTab/dataAccessGate";
import PropTypes from "prop-types";
import { Box, Button, Chip, Skeleton, Stack, Typography } from "@mui/material";
import { useNavigate } from "react-router-dom";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import ActivityList from "src/sections/common/RowPanel/ActivityList";
import EmptyState from "src/sections/common/ux/EmptyState";
import ErrorState from "src/sections/common/ux/ErrorState";
import { useViewUrlState } from "src/sections/common/ux/viewState";
import { fmtCount } from "src/sections/common/format/fmt";
import { useRowActivity } from "src/api/develop/row-view";
import CommentThreads from "src/sections/common/Collab/CommentThread";
import CommentComposer from "src/sections/common/Collab/CommentComposer";
import {
  ALL_RUN_THREADS,
  fieldAnchorOptions,
} from "src/sections/common/Collab/commentModel";
import {
  collabError,
  usePostComment,
  useRowComments,
} from "src/api/develop/row-collab";
import {
  ROW_COMMENTS_NOT_OFFERED,
  rowCommentsOffered,
} from "src/sections/common/Collab/collabOffer";
import { notify } from "src/sections/common/ux/toast";
import { isSurfaceShown } from "src/launch/launchSwitch";
import { useQuery } from "@tanstack/react-query";
import axios, { endpoints } from "src/utils/axios";
import { sectionLabelSx } from "../Versions/ChangeParts";
import {
  ACTIVITY_FILTERS as HISTORY_FILTERS,
  COLLAB_ACTIVITY_FILTERS,
  COMMENT_STATUS_FILTERS,
  activityErrorReason,
  activityListExpired,
  collabActivityCounts as activityCounts,
  filterCollabActivity as filterActivity,
  groupActivity,
  threadStatusCounts,
  withCommentThreads,
} from "./activityModel";
import { runResultHref } from "./runsModel";

const VIEW_DEFAULTS = { ract: "all", rcs: "open", rcompose: "", ranchor: "" };

// Chips that always show. The others show only when the feed holds such
// events: the row history lists row and cell changes, so an empty Runs,
// Annotations or Splits chip would say "none" about things it never lists.
const ALWAYS_CHIPS = ["all", "comments", "edits"];

// The Row view's column read (same key as RowView, so it is shared).
const useRowColumns = (datasetId) =>
  useQuery({
    queryKey: ["dataset-detail-average", datasetId],
    queryFn: () =>
      axios.get(endpoints.develop.getDatasetDetail(datasetId), {
        params: { column_config_only: true },
      }),
    select: (d) => d.data?.result?.column_config ?? [],
    enabled: Boolean(datasetId),
  });

/** W4-1: the composer pinned under the other chips (posts a whole-row or field comment). */
function PinnedComposer({ datasetId, rowId, anchorOptions }) {
  const q = useRowComments(datasetId, rowId);
  const post = usePostComment(datasetId, rowId);
  if (q.data?.me?.perms?.view === false) return null;
  return (
    <Box
      sx={{
        position: "sticky",
        bottom: 0,
        pt: 1,
        pb: 0.5,
        mt: 1,
        bgcolor: "background.paper",
        zIndex: 1,
      }}
    >
      <CommentComposer
        limits={q.data?.limits}
        access={q.data?.access}
        anchorOptions={anchorOptions}
        busy={post.isPending}
        onSubmit={async (body, anchor) => {
          try {
            await post.mutateAsync({ body, anchor });
            return true;
          } catch (e) {
            notify(collabError(e, "Couldn't post the comment."), {
              variant: "error",
            });
            return false;
          }
        }}
      />
    </Box>
  );
}

PinnedComposer.propTypes = {
  datasetId: PropTypes.string.isRequired,
  rowId: PropTypes.string.isRequired,
  anchorOptions: PropTypes.array,
};

/** A failed refresh or older page, under loaded history (kept on screen). */
function HistoryNotice({ title, reason, actionLabel, onAction, testId }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={1}
      role="alert"
      data-testid={testId}
      sx={{ mt: 1, flexWrap: "wrap" }}
    >
      <Iconify
        icon="solar:danger-circle-linear"
        width={14}
        sx={{ color: "error.main", flexShrink: 0 }}
      />
      <Typography
        typography="s2"
        color="text.secondary"
        sx={{ flex: 1, minWidth: 0, wordBreak: "break-word" }}
      >
        <Box component="span" sx={{ fontWeight: 600, color: "text.primary" }}>
          {title}
        </Box>
        {reason ? ` ${reason}` : ""}
      </Typography>
      <Button
        size="small"
        variant="outlined"
        color="inherit"
        onClick={onAction}
      >
        {actionLabel}
      </Button>
    </Stack>
  );
}

HistoryNotice.propTypes = {
  title: PropTypes.string.isRequired,
  reason: PropTypes.string,
  actionLabel: PropTypes.string.isRequired,
  onAction: PropTypes.func.isRequired,
  testId: PropTypes.string,
};

/**
 * The row's history (PRODUCT-SPEC §3.4 Activity, N8), newest first:
 * versions (links open the row as of that version with diff on), split
 * changes, queues, scores and every run of the row.
 * R3 (RV#22): filter chips `All 17 · Runs 9 · Edits 3 · Annotations 4 ·
 * Splits 1` (URL `ract`), day headers (Today · Yesterday · This week ·
 * Last week · Older), bursts of runs folded into `Ran in 9 runs · 6 passed`,
 * relative times with the absolute time on hover.
 *
 * L6 launch switch: the tab (dataset.rowTab.activity) hosts two claims.
 * The history feed and its chips need dataset.rowExtras.activity; the
 * threads, the Comments chip and the composer need dataset.collab.comments.
 * With comments alone the tab is the row's threads (every comment door
 * opens here), read from the comments endpoint only.
 * Where the deployment does not offer comments (collabOffer.js), the
 * comments part is one sentence: no threads, no composer, no comments read.
 *
 * Row activity (c2.6): the history is read a page at a time, newest first
 * (`Show older activity` appends the next page). Its loading and failure
 * stay inside the history region, so the threads and the composer keep
 * working while it loads, fails or retries (G2A-collab-04).
 */
const RowActivityTab = ({ datasetId, rowId, onOpenVersion, readOnly = false }) => {
  const historyShown = isSurfaceShown("dataset.rowExtras.activity");
  const commentsShown = isSurfaceShown("dataset.collab.comments");
  const commentsOnly = commentsShown && !historyShown;
  const commentsOffered = rowCommentsOffered();
  const navigate = useNavigate();
  const q = useRowActivity(
    datasetId,
    rowId,
    historyShown &&
      isDevelopEndpointOffered(endpoints?.develop?.datasetRows?.activity)
      ? {}
      : { enabled: false },
  );
  // A first read that failed (nothing loaded) or is still loading; a
  // failed refresh or older page keeps what is already loaded.
  const historyFailed = historyShown && Boolean(q.isError) && !q.data;
  const historyLoading = historyShown && !historyFailed && Boolean(q.isLoading);
  const historyKnown = !historyFailed && !historyLoading;
  const more = historyShown && historyKnown && Boolean(q.hasNextPage);
  const loadingOlder = historyShown && Boolean(q.isFetchingNextPage);
  const olderFailed =
    historyShown && !loadingOlder && Boolean(q.isFetchNextPageError);
  const refreshFailed =
    historyShown && Boolean(q.isRefetchError) && !q.isFetching;
  const expired = olderFailed && activityListExpired(q.error);
  // The history lists row and cell changes only, so comments are listed and
  // counted from the threads (the same read as the Row view's: no extra call).
  const threads = useRowComments(datasetId, rowId, {
    runId: ALL_RUN_THREADS,
    ...(commentsShown ? {} : { enabled: false }),
  });
  const { data: columns } = useRowColumns(datasetId);
  const anchorOptions = useMemo(() => fieldAnchorOptions(columns), [columns]);
  const [view, setView] = useViewUrlState(VIEW_DEFAULTS);
  const filters = commentsShown ? COLLAB_ACTIVITY_FILTERS : HISTORY_FILTERS;
  // Without the comments claim the history carries no thread events.
  const events = useMemo(() => {
    const all = historyShown ? q.data ?? [] : [];
    return commentsShown
      ? withCommentThreads(all, threads.data?.threads, more)
      : all.filter((e) => e?.type !== "comment");
  }, [q.data, threads.data, more, historyShown, commentsShown]);
  // null until the threads are read: then no number, instead of 0.
  const statusCounts = useMemo(
    () =>
      commentsShown && threads.data?.threads
        ? threadStatusCounts(threads.data.threads)
        : null,
    [threads.data, commentsShown],
  );
  // All holds the changes and every thread, also one that waits for its place.
  const counts = useMemo(() => {
    const c = activityCounts(events);
    return statusCounts
      ? {
          ...c,
          all: c.all - c.comments + statusCounts.all,
          comments: statusCounts.all,
        }
      : c;
  }, [events, statusCounts]);
  const commentsRead =
    Boolean(statusCounts) || !commentsShown || !commentsOffered;
  const commentStatus = COMMENT_STATUS_FILTERS.some((f) => f.key === view.rcs)
    ? view.rcs
    : "open";
  const chips = filters.filter(
    (f) => ALWAYS_CHIPS.includes(f.key) || (counts[f.key] ?? 0) > 0,
  );
  const active = commentsOnly
    ? "comments"
    : chips.some((f) => f.key === view.ract)
      ? view.ract
      : "all";
  const groups = useMemo(
    () => groupActivity(filterActivity(events, active)),
    [events, active],
  );

  const current = filters.find((f) => f.key === active);
  const olderReason = expired
    ? "This list has expired. Reload it to continue."
    : activityErrorReason(q.error);
  return (
    <Box sx={{ px: 2, pt: 1.25, pb: 1 }}>
      {historyShown && (
        <Stack
          direction="row"
          gap={0.75}
          data-testid="activity-filters"
          role="group"
          aria-label="Show activity"
          sx={{ flexWrap: "wrap", mb: 0.5 }}
        >
          {chips.map((f) => {
            const comments = f.key === "comments";
            const n = counts[f.key] ?? 0;
            const known = comments
              ? Boolean(statusCounts)
              : historyKnown && (f.key !== "all" || commentsRead);
            const on = active === f.key;
            // W4-1: Comments stays clickable at 0 (that is where you start one).
            const always = f.key === "all" || comments;
            // Counts wait for the history; with older pages unread they
            // are a floor (`All 50+`) and an empty chip may still fill.
            const off = historyKnown && !n && !always && !more;
            const floor = more && !comments ? "+" : "";
            const chip = (
              <Chip
                size="small"
                label={known ? `${f.label} ${fmtCount(n)}${floor}` : f.label}
                variant={on ? "filled" : "outlined"}
                color={on ? "primary" : "default"}
                disabled={off}
                aria-pressed={on}
                data-testid={`activity-chip-${f.key}`}
                onClick={() => setView({ ract: on ? "all" : f.key })}
                sx={{
                  fontVariantNumeric: "tabular-nums",
                  ...(!on && { borderColor: "divider" }),
                }}
              />
            );
            return off ? (
              <CustomTooltip
                key={f.key}
                show
                size="small"
                placement="top"
                arrow
                title={f.none}
              >
                <span>{chip}</span>
              </CustomTooltip>
            ) : (
              <React.Fragment key={f.key}>{chip}</React.Fragment>
            );
          })}
        </Stack>
      )}
      {historyFailed && (
        <ErrorState
          thing="this row's activity"
          error={activityErrorReason(q.error)}
          requestId={q.error?.responseHeaders?.["x-request-id"]}
          onRetry={() => q.refetch()}
          compact
        />
      )}
      {refreshFailed && (
        <HistoryNotice
          testId="activity-refresh-error"
          title="Couldn't refresh this row's activity."
          reason={activityErrorReason(q.error)}
          actionLabel="Retry"
          onAction={() => q.refetch()}
        />
      )}
      {active === "comments" && !commentsOffered ? (
        <Typography
          typography="s2"
          color="text.secondary"
          data-testid="activity-comments-not-offered"
          sx={{ mt: 1 }}
        >
          {ROW_COMMENTS_NOT_OFFERED}
        </Typography>
      ) : active === "comments" ? (
        <Box data-testid="activity-comments">
          <Stack
            direction="row"
            gap={0.5}
            role="group"
            aria-label="Show comments"
            sx={{ mt: 0.75, mb: 1 }}
          >
            {COMMENT_STATUS_FILTERS.map((f) => {
              const on = commentStatus === f.key;
              return (
                <Chip
                  key={f.key}
                  size="small"
                  label={
                    statusCounts
                      ? `${f.label} ${fmtCount(statusCounts[f.key])}`
                      : f.label
                  }
                  variant={on ? "filled" : "outlined"}
                  color={on ? "primary" : "default"}
                  aria-pressed={on}
                  data-testid={`comment-status-${f.key}`}
                  onClick={() => setView({ rcs: f.key })}
                  sx={{
                    fontVariantNumeric: "tabular-nums",
                    ...(!on && { borderColor: "divider" }),
                  }}
                />
              );
            })}
          </Stack>
          <CommentThreads
            datasetId={datasetId}
            rowId={rowId}
            includeRuns
            status={commentStatus}
            anchorOptions={anchorOptions}
            showComposer={!readOnly}
            readOnly={readOnly}
            focusComposer={view.rcompose}
            onComposerFocused={() => setView({ rcompose: "" })}
            composerAnchorKey={view.ranchor}
          />
        </Box>
      ) : historyFailed ? null : historyLoading ? (
        <Stack
          gap={1.25}
          role="status"
          aria-busy="true"
          aria-label="Loading activity"
          data-testid="activity-loading"
          sx={{ pt: 1 }}
        >
          <Skeleton variant="rounded" height={24} width={320} />
          {[0, 1, 2, 3].map((i) => (
            <Skeleton key={i} variant="rounded" height={28} />
          ))}
        </Stack>
      ) : events.length === 0 ? (
        <EmptyState
          compact
          icon="solar:history-linear"
          title="No activity on this row yet"
          body="Cell edits, deletes and restores are listed here, newest first. Changes made before this history started aren't included."
        />
      ) : groups.length === 0 ? (
        <EmptyState
          compact
          icon="solar:filter-outline"
          title={
            more
              ? "None in the activity loaded so far"
              : current?.none ?? "Nothing here"
          }
          actions={[
            {
              label: "Show all activity",
              onClick: () => setView({ ract: "all" }),
            },
          ]}
        />
      ) : (
        <Box data-testid="activity-feed">
          {groups.map((g) => (
            <Box key={g.key} data-testid="activity-day">
              <Typography sx={{ ...sectionLabelSx, mt: 1.25, mb: 0.25 }}>
                {g.title}
              </Typography>
              <ActivityList
                events={g.events}
                onOpenVersion={onOpenVersion}
                onOpenRun={(ev) =>
                  navigate(runResultHref(ev, rowId, { datasetId }))
                }
                onOpenComment={
                  commentsShown
                    ? (ev) =>
                        setView({
                          ract: "comments",
                          rcs: ev.deleted
                            ? "all"
                            : ev.resolved
                              ? "resolved"
                              : "open",
                        })
                    : undefined
                }
              />
            </Box>
          ))}
        </Box>
      )}
      {active !== "comments" &&
        (olderFailed ? (
          <HistoryNotice
            testId="activity-older-error"
            title="Couldn't load older activity."
            reason={olderReason}
            actionLabel={expired ? "Reload" : "Try again"}
            onAction={() => (expired ? q.refetch() : q.fetchNextPage())}
          />
        ) : more || loadingOlder ? (
          // Stays focusable while the older page loads (a disabled button
          // drops keyboard focus); a second press does nothing meanwhile.
          <Button
            size="small"
            variant="text"
            onClick={() => {
              if (!loadingOlder) q.fetchNextPage();
            }}
            aria-disabled={loadingOlder || undefined}
            aria-busy={loadingOlder}
            data-testid="activity-load-more"
            startIcon={<Iconify icon="solar:history-linear" width={14} />}
            sx={{ mt: 1 }}
          >
            {loadingOlder ? "Loading older activity…" : "Show older activity"}
          </Button>
        ) : null)}
      {!readOnly &&
        commentsShown &&
        commentsOffered &&
        active !== "comments" &&
        rowId && (
          <PinnedComposer
            datasetId={datasetId}
            rowId={rowId}
            anchorOptions={anchorOptions}
          />
        )}
    </Box>
  );
};

RowActivityTab.propTypes = {
  datasetId: PropTypes.string.isRequired,
  rowId: PropTypes.string.isRequired,
  onOpenVersion: PropTypes.func,
  readOnly: PropTypes.bool,
};

export default RowActivityTab;
