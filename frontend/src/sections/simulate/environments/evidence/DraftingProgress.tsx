import { useEffect, useRef, useState } from "react";
import { Alert, Box, Button, Stack, Tooltip, Typography } from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";
import { useQueryClient } from "@tanstack/react-query";
import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import StatusBadge from "src/components/status-badge";
import {
  evidenceImportsKey,
  useDraftAllPending,
} from "src/api/simulate-environments/evidenceImports";
import {
  draftingLeft,
  evidenceReviewKey,
  useEvidenceReview,
  useStopDrafting,
  type EvidenceReview,
  type ReviewCase,
} from "src/api/simulate-environments/evidenceReview";
import type { SourcePanelEnv } from "./sourcePanel";
import { errorText } from "./evidence.constants";
import { PROGRESS_COPY, reasonText } from "./reviewCopy";

// An import holds up to 2,000 cases: the list shows the first ones and counts
// the rest, so a 10 s poll never redraws thousands of rows.
const SHOWN_ROWS = 200;

interface DraftingProgressProps {
  env: SourcePanelEnv;
  importId: string;
  onReview: () => void;
  onClose: () => void;
}

// Cases no batch will draft any more, of every case.
const settledOf = (review: EvidenceReview) => {
  const p = review.progress;
  return p.total - p.pending - p.queued - p.drafting;
};

const ROW_LABEL: Record<string, string> = {
  drafted: PROGRESS_COPY.rowStatus.drafted,
  added: PROGRESS_COPY.rowStatus.drafted,
  merged: PROGRESS_COPY.rowStatus.drafted,
  rejected: PROGRESS_COPY.rowStatus.drafted,
  drafting: PROGRESS_COPY.rowStatus.drafting,
  queued: PROGRESS_COPY.rowStatus.queued,
  pending: PROGRESS_COPY.rowStatus.pending,
  blocked: PROGRESS_COPY.rowStatus.blocked,
  duplicate: PROGRESS_COPY.rowStatus.duplicate,
  unavailable: PROGRESS_COPY.rowStatus.unavailable,
};

function title(review: EvidenceReview, stopAsked: boolean) {
  const p = review.progress;
  const left = draftingLeft(review);
  const settled = settledOf(review);
  if (left > 0 && (p.stopped || stopAsked)) return PROGRESS_COPY.stopping;
  if (left > 0)
    return PROGRESS_COPY.drafting(Math.min(settled + 1, p.total), p.total);
  if (p.stopped || p.pending > 0)
    return PROGRESS_COPY.stopped(settled, p.total);
  if (p.drafted === 0 && p.blocked > 0) return PROGRESS_COPY.blocked(p.blocked);
  return PROGRESS_COPY.ready(p.drafted);
}

function CaseRow({ one }: { one: ReviewCase }) {
  const blocked = one.status === "blocked";
  return (
    <Stack
      direction="row"
      alignItems="flex-start"
      spacing={1.5}
      sx={{ py: 0.75, borderBottom: 1, borderColor: "divider" }}
      data-testid={`progress-row-${one.id}`}
    >
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography noWrap sx={{ typography: "s1", color: "text.primary" }}>
          {one.scenario_name || one.name || one.source_ref || one.source_id}
        </Typography>
        {blocked ? (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {reasonText(one.reason_code)}
          </Typography>
        ) : null}
      </Box>
      {blocked ? (
        <StatusBadge role="danger" label={ROW_LABEL.blocked} size="sm" />
      ) : (
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {ROW_LABEL[one.status] ?? ""}
        </Typography>
      )}
    </Stack>
  );
}

// C1: the drafting of a just-made import, batch by batch, in the Add
// scenarios drawer. Closing is safe: drafting goes on on the server, and
// Resume in Draft imports opens this again.
export default function DraftingProgress({
  env,
  importId,
  onReview,
  onClose,
}: DraftingProgressProps) {
  const queryClient = useQueryClient();
  const review = useEvidenceReview(env.id, importId);
  const stop = useStopDrafting(env.id, importId);
  const retry = useDraftAllPending(env.id);
  // "Retry the N left" shows the cost again before it starts.
  const [confirmRetry, setConfirmRetry] = useState(false);
  const running = draftingLeft(review.data) > 0;
  const runningImportRef = useRef<string | null>(null);

  useEffect(() => {
    if (running) {
      runningImportRef.current = importId;
      return;
    }
    if (runningImportRef.current === importId) {
      runningImportRef.current = null;
      queryClient.invalidateQueries({ queryKey: evidenceImportsKey(env.id) });
    }
  }, [running, importId, queryClient, env.id]);

  if (review.isLoading)
    return (
      <Box sx={{ flex: 1, p: 2.5 }}>
        <ContentSkeleton variant="rows" rows={4} />
      </Box>
    );
  if (review.error || !review.data)
    return (
      <Box sx={{ flex: 1, p: 2.5 }}>
        <ErrorState
          title={PROGRESS_COPY.loadError}
          onRetry={() => review.refetch()}
        />
      </Box>
    );

  const data = review.data;
  const p = data.progress;
  const stopAsked = stop.isSuccess || stop.isPending;
  const left = p.pending;
  const batches = Math.ceil(left / p.batch_size);
  const batch = Math.min(p.batches_done + 1, p.batches_total);
  const cases = data.cases.slice(0, SHOWN_ROWS);
  const more = data.cases.length - cases.length;

  const onRetry = () =>
    retry.mutate(importId, {
      onSuccess: () => {
        setConfirmRetry(false);
        stop.reset();
        queryClient.invalidateQueries({
          queryKey: evidenceReviewKey(env.id, importId),
        });
      },
    });

  return (
    <Stack sx={{ flex: 1, minHeight: 0 }} data-testid="drafting-progress">
      <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", p: 2.5 }}>
        <Typography sx={{ typography: "m3", fontWeight: "fontWeightMedium" }}>
          {title(data, stopAsked)}
        </Typography>
        <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
          {PROGRESS_COPY.sub(importId.slice(0, 8))}
        </Typography>
        {p.stopped && p.stopped_message ? (
          <Alert
            severity={p.stopped_reason === "usage_limit" ? "warning" : "info"}
            sx={{ mt: 1.5 }}
            data-testid="drafting-stopped"
          >
            {p.stopped_message}
          </Alert>
        ) : null}
        {running && p.batches_total ? (
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", mt: 0.5 }}
            data-testid="drafting-batch"
          >
            {PROGRESS_COPY.batch(batch, p.batches_total, p.batch_size)}
          </Typography>
        ) : null}
        <Box sx={{ mt: 2 }}>
          {cases.map((one) => (
            <CaseRow key={one.id} one={one} />
          ))}
          {more > 0 ? (
            <Typography
              sx={{ typography: "s3", color: "text.tertiary", pt: 1 }}
            >
              {PROGRESS_COPY.more(more)}
            </Typography>
          ) : null}
        </Box>
        {confirmRetry ? (
          <Alert
            severity={batches > 1 ? "warning" : "info"}
            sx={{ mt: 2 }}
            data-testid="drafting-retry-warning"
          >
            {PROGRESS_COPY.retryWarning(left, batches, p.batch_size)}
          </Alert>
        ) : null}
        {stop.error || retry.error ? (
          <Alert severity="error" sx={{ mt: 2 }}>
            {errorText(stop.error || retry.error)}
          </Alert>
        ) : null}
      </Box>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{
          px: 2.5,
          py: 1.5,
          borderTop: 1,
          borderColor: "divider",
          flexShrink: 0,
        }}
      >
        <Typography sx={{ typography: "s3", color: "text.tertiary", flex: 1 }}>
          {running ? PROGRESS_COPY.closeSafe : ""}
        </Typography>
        <Button size="small" onClick={onClose} sx={{ color: "text.secondary" }}>
          Close
        </Button>
        {running ? (
          <Tooltip title={PROGRESS_COPY.stopTip}>
            <span>
              <LoadingButton
                size="small"
                variant="outlined"
                disabled={stopAsked}
                loading={stop.isPending}
                onClick={() => stop.mutate({})}
              >
                {stop.isPending ? PROGRESS_COPY.stopping_ : PROGRESS_COPY.stop}
              </LoadingButton>
            </span>
          </Tooltip>
        ) : null}
        {!running && left > 0 ? (
          <LoadingButton
            size="small"
            variant="outlined"
            loading={retry.isPending}
            onClick={confirmRetry ? onRetry : () => setConfirmRetry(true)}
          >
            {confirmRetry
              ? PROGRESS_COPY.startRetry
              : PROGRESS_COPY.retryLeft(left)}
          </LoadingButton>
        ) : null}
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={p.drafted < 1}
          onClick={onReview}
        >
          {PROGRESS_COPY.review(p.drafted)}
        </Button>
      </Stack>
    </Stack>
  );
}
