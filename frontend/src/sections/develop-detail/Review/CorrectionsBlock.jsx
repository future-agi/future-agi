import React, { useEffect, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { Box, Button, Chip, Stack, Typography } from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state";
import notify from "src/sections/common/ux/toast";
import TextDiff from "src/sections/common/ValueViewer/TextDiff";
import {
  patchCorrection,
  refreshCorrections,
  useReviewCorrections,
} from "src/api/develop/review";
import { useChangeSetStore } from "src/sections/develop-detail/DataTab/Versions/changeSetStore";
import {
  correctionSource,
  correctionTitle,
  defaultAccepted,
  statusWords,
  versionNote,
} from "./correctionModel";
import useRescoreOnVersion from "./useRescoreOnVersion";
import { correctionsEnabled } from "./correctionsGate";

const errorText = (error, fallback) =>
  (typeof error?.response?.data?.result === "string" &&
    error.response.data.result) ||
  (typeof error?.result === "string" && error.result) ||
  fallback;

/** Existing review prototype, backed by server-owned atomic correction decisions. */
export default function CorrectionsBlock({ datasetId, queueId }) {
  return correctionsEnabled() ? (
    <CorrectionsContent datasetId={datasetId} queueId={queueId} />
  ) : null;
}

function CorrectionsContent({ datasetId, queueId }) {
  const queryClient = useQueryClient();
  const navigate = useNavigate();
  const query = useReviewCorrections(datasetId, { queueId });
  const list = useMemo(() => query.data?.corrections ?? [], [query.data]);
  const waiting = list.some((c) => c.status === "suggested");
  // The run list is a heavy read: only an owner with something to decide
  // needs it.
  const rescore = useRescoreOnVersion(datasetId, {
    enabled: waiting && Boolean(query.data?.can_apply),
  });
  const addOp = useChangeSetStore((state) => state.addOp);
  const defaults = useMemo(() => defaultAccepted(list), [list]);
  const [accepted, setAccepted] = useState(null);
  const [busy, setBusy] = useState(false);
  useEffect(() => setAccepted(null), [datasetId, queueId]);
  const picked = accepted ?? defaults;
  const canApply = Boolean(query.data?.can_apply);
  const chosen = list.filter(
    (c) =>
      c.status === "suggested" && !c.stale && !c.in_dataset && picked.has(c.id),
  );
  const suggested = list.filter(
    (c) => c.status === "suggested" && !c.in_dataset,
  );

  const toggle = (correction) => {
    const next = new Set(picked);
    if (next.has(correction.id)) next.delete(correction.id);
    else {
      list
        .filter(
          (c) =>
            c.row_id === correction.row_id &&
            c.column_id === correction.column_id,
        )
        .forEach((c) => next.delete(c.id));
      next.add(correction.id);
    }
    setAccepted(next);
  };

  const decide = async (corrections, status) => {
    setBusy(true);
    try {
      let number;
      // Each endpoint owns its write + version + decision transaction. Never
      // write a version first and mark a suggestion later in a second request.
      for (const correction of corrections) {
        // eslint-disable-next-line no-await-in-loop
        const result = await patchCorrection(datasetId, correction.id, {
          status,
        });
        number = result?.applied_version ?? number;
      }
      setAccepted(null);
      const door = number ? await rescore.offer(number) : {};
      notify(
        status === "applied"
          ? "Saved the corrections."
          : "Dismissed the correction.",
        {
          variant: "success",
          ...door,
        },
      );
    } catch (error) {
      notify(errorText(error, "Could not save the correction decision."), {
        variant: "error",
      });
    } finally {
      // Also refresh after partial success or a stale-value conflict.
      refreshCorrections(queryClient);
      setBusy(false);
    }
  };

  const toPending = () => {
    const hint = versionNote(chosen);
    chosen.forEach((c) =>
      addOp(datasetId, {
        op: "update_cell",
        row_id: c.row_id,
        column_id: c.column_id,
        value: c.after,
        before: c.current,
        source: correctionSource(c),
        description_hint: hint,
      }),
    );
    notify(
      `Added ${chosen.length} ${chosen.length === 1 ? "correction" : "corrections"} to the pending changes`,
      {
        variant: "success",
        key: "corrections-pending",
        action: () => (
          <Button
            size="small"
            color="inherit"
            onClick={() => navigate(`/dashboard/develop/${datasetId}?tab=data`)}
          >
            Open the dataset
          </Button>
        ),
      },
    );
  };

  // A server without this route yet has no corrections to show.
  if (
    query.isError &&
    (query.error?.statusCode ?? query.error?.response?.status) === 404
  )
    return null;
  if (query.isError)
    return (
      <ErrorState
        role="alert"
        title="Could not load corrections."
        onRetry={() => query.refetch()}
        retrying={query.isFetching}
      />
    );
  if (!list.length) return null;
  // On the Data tab (no review) a decided correction leaves the page; an
  // applied one stays in the version history. The re-score door stays until
  // it is used.
  if (!queueId && !waiting && !rescore.line) return null;
  return (
    <Box
      data-testid="corrections-block"
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 0.5,
        overflow: "hidden",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        gap={1}
        sx={{ px: 1.5, py: 1 }}
      >
        <Iconify icon="solar:document-text-linear" width={16} />
        <Typography
          typography="s1"
          fontWeight="fontWeightSemiBold"
          sx={{ flex: 1 }}
        >
          Corrections ({list.length})
        </Typography>
        {suggested.length && !canApply ? (
          <Typography typography="s3" color="text.secondary">
            Only the dataset owner can save or dismiss corrections.
          </Typography>
        ) : null}
      </Stack>
      {list.map((c) => (
        <Stack
          key={c.id}
          spacing={0.75}
          data-testid="correction-row"
          sx={{
            px: 1.5,
            py: 1.25,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Stack direction="row" alignItems="center" gap={1}>
            <Typography
              typography="s1"
              fontWeight="fontWeightMedium"
              sx={{ flex: 1 }}
            >
              {correctionTitle(c)}
            </Typography>
            {c.status !== "suggested" || c.stale || c.in_dataset ? (
              <Chip
                size="small"
                variant="outlined"
                label={statusWords(c)}
                color={c.stale ? "warning" : "default"}
              />
            ) : null}
            {c.status === "suggested" && canApply && c.in_dataset ? (
              <Button
                size="small"
                variant="outlined"
                disabled={busy}
                onClick={() => decide([c], "applied")}
              >
                Save correction
              </Button>
            ) : null}
            {c.status === "suggested" && canApply && !c.in_dataset ? (
              <>
                <Button
                  size="small"
                  variant="outlined"
                  color={picked.has(c.id) ? "primary" : "inherit"}
                  disabled={busy || c.stale}
                  onClick={() => toggle(c)}
                  aria-pressed={picked.has(c.id)}
                  sx={picked.has(c.id) ? { bgcolor: "action.selected" } : undefined}
                >
                  {picked.has(c.id) ? "Accepted" : "Accept"}
                </Button>
                <Button
                  size="small"
                  color="inherit"
                  disabled={busy}
                  onClick={() => decide([c], "dismissed")}
                >
                  Dismiss
                </Button>
              </>
            ) : null}
          </Stack>
          <Box
            sx={{
              px: 1,
              py: 0.75,
              borderRadius: 0.5,
              bgcolor: "background.neutral",
              typography: "body2",
            }}
          >
            <TextDiff from={c.stale ? c.current : c.before} to={c.after} />
          </Box>
          {c.reason ? (
            <Typography typography="s3" color="text.secondary">
              {c.reason}
            </Typography>
          ) : null}
          {c.stale ? (
            <Typography typography="s3" color="warning.dark">
              The diff is against the row as it is now; it was edited after the
              review.
            </Typography>
          ) : null}
        </Stack>
      ))}
      {canApply && suggested.length ? (
        <Stack
          direction="row"
          gap={1}
          alignItems="center"
          sx={{
            px: 1.5,
            py: 1,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Typography typography="s3" color="text.secondary" sx={{ flex: 1 }}>
            {chosen.length
              ? versionNote(chosen)
              : "Accept the corrections to save."}
          </Typography>
          <Button
            size="small"
            variant="outlined"
            disabled={busy || !chosen.length}
            onClick={toPending}
          >
            Add to pending changes
          </Button>
          <Button
            size="small"
            variant="contained"
            disabled={busy || !chosen.length}
            onClick={() => decide(chosen, "applied")}
          >
            Save {chosen.length}{" "}
            {chosen.length === 1 ? "correction" : "corrections"}
          </Button>
        </Stack>
      ) : null}
      {rescore.line}
      {rescore.dialog}
    </Box>
  );
}

CorrectionsContent.propTypes = CorrectionsBlock.propTypes = {
  datasetId: PropTypes.string,
  queueId: PropTypes.string,
};
