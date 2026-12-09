import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { enqueueSnackbar } from "notistack";
import { Box, Button, Stack, Typography } from "@mui/material";
import StatusBadge from "src/components/status-badge";
import { ConfirmDialog } from "src/components/custom-dialog";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { useEnvironmentSourceReview } from "src/api/simulate-environments/sourceImports";
import {
  useRemoveDesignSource,
  useRetryDesignSources,
} from "src/api/simulate-environments/designReview";
import { ROW_HEIGHT } from "src/theme/sizes";
import SourceReviewPanel from "../sources/SourceReviewPanel";
import useSessionState from "../sources/useSessionState";
import { ROLES, plural } from "../sources/sources.constants";
import { REVIEW_COPY } from "./designReview.constants";
import { Spinner } from "./BuildStrip";
import { nothingPrepared, sourceRows } from "./designReview.utils";

const COPY = REVIEW_COPY.sources;

const BADGE = {
  reading: { status: "reading", label: COPY.reading },
  applying: { status: "reading", label: COPY.applying },
  read: { status: "passed", label: COPY.read },
  failed: { status: "failed", label: COPY.failed },
  adding: { status: "building", label: COPY.adding },
  added: { status: "passed", label: COPY.added },
};

const actionSx = {
  height: 24,
  px: 1,
  minWidth: 0,
  typography: "s3",
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};

function foundWords(found) {
  if (!found.length) return "";
  if (found.length > 1) return plural(found.length, "file");
  const [one] = found;
  const role = ROLES.find((item) => item.id === one.pin?.role)?.label;
  const rows = one.row_count != null ? plural(one.row_count, "row") : "";
  return [role, rows].filter(Boolean).join(" · ");
}

function SourceRow({ row, applying, editable, busy, onRemove }) {
  const badge =
    BADGE[applying && row.status === "reading" ? "applying" : row.status];
  const detail = row.status === "failed" ? "" : foundWords(row.found);
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{ px: 1.5, py: 0.75, minHeight: ROW_HEIGHT.default }}
    >
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography noWrap sx={{ typography: "s1", fontWeight: 500 }}>
          {row.name}
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
          {COPY.kind[row.kind] || COPY.kind.document}
        </Typography>
      </Box>
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ minWidth: 0, flexShrink: 1 }}
      >
        {badge && (
          <StatusBadge
            status={badge.status}
            label={badge.label}
            variant="dot"
            role={row.status === "failed" ? "danger" : undefined}
            icon={row.status === "reading" ? <Spinner /> : undefined}
          />
        )}
        {detail && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {detail}
          </Typography>
        )}
      </Stack>
      {editable && (
        <Button
          size="small"
          variant="outlined"
          disabled={busy}
          onClick={() => onRemove(row)}
          aria-label={COPY.removeNamed(row.name)}
          sx={actionSx}
        >
          {COPY.remove}
        </Button>
      )}
    </Stack>
  );
}

SourceRow.propTypes = {
  row: PropTypes.shape({
    key: PropTypes.string.isRequired,
    kind: PropTypes.string,
    name: PropTypes.string.isRequired,
    status: PropTypes.string.isRequired,
    found: PropTypes.array.isRequired,
  }).isRequired,
  applying: PropTypes.bool,
  editable: PropTypes.bool,
  busy: PropTypes.bool,
  onRemove: PropTypes.func.isRequired,
};

export default function ReviewSources({
  envId,
  reviewId,
  items,
  canEdit,
  waiting,
  choosable,
  listOnly = false,
  onAcceptable,
}) {
  const { data: review, isError } = useEnvironmentSourceReview(reviewId);
  const retry = useRetryDesignSources(envId);
  const remove = useRemoveDesignSource(envId);
  const [confirmRemove, setConfirmRemove] = useState(null);
  const busy = retry.isPending || remove.isPending;
  const editable = canEdit && waiting;
  const rows = sourceRows(items, review, isError);
  const showError = (error) =>
    enqueueSnackbar(errorMessage(error), { variant: "error" });
  const [applyingFrom, setApplyingFrom] = useSessionState(
    reviewId ? `source-review:${reviewId}:applying` : null,
    null,
  );
  const sawReading = useRef(false);
  useEffect(() => {
    if (!review || applyingFrom == null) return;
    if (review.state === "reading") {
      sawReading.current = true;
      return;
    }
    if (sawReading.current || review.revision > applyingFrom) {
      sawReading.current = false;
      setApplyingFrom(null);
    }
  }, [review, applyingFrom, setApplyingFrom]);
  const onApplying = (byButton, revision) =>
    setApplyingFrom(byButton ? revision : null);
  const panelShown =
    !listOnly &&
    (isError ||
      (Boolean(review) && !["reading", "cancelled"].includes(review.state)));

  return (
    <Box sx={{ mt: 3 }}>
      <Stack direction="row" alignItems="center" spacing={1} sx={{ mb: 0.5 }}>
        <Typography sx={{ typography: "m3", fontWeight: 500, flex: 1 }}>
          {COPY.label}
        </Typography>
        {editable && nothingPrepared(review) && (
          <Button
            size="small"
            variant="outlined"
            disabled={busy}
            onClick={() => retry.mutate(undefined, { onError: showError })}
            sx={actionSx}
          >
            {COPY.tryAgain}
          </Button>
        )}
      </Stack>
      {rows.length > 0 && (
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            bgcolor: "background.paper",
            "& > *": { borderBottom: "1px solid", borderColor: "divider" },
            "& > *:last-child": { borderBottom: 0 },
          }}
        >
          {rows.map((row) => (
            <SourceRow
              key={row.key}
              row={row}
              applying={applyingFrom != null}
              editable={editable}
              busy={busy}
              onRemove={setConfirmRemove}
            />
          ))}
        </Box>
      )}
      {panelShown && (
        <Box sx={{ px: 1.5, py: 1.5 }}>
          <SourceReviewPanel
            compact
            inlineActions
            reviewId={reviewId}
            ownerId={envId}
            canEdit={Boolean(choosable)}
            acceptLabel={REVIEW_COPY.approve}
            onAcceptable={onAcceptable}
            onApplying={onApplying}
          />
        </Box>
      )}
      <ConfirmDialog
        open={Boolean(confirmRemove)}
        onClose={() => setConfirmRemove(null)}
        title={confirmRemove ? COPY.removeTitle(confirmRemove.name) : ""}
        content={COPY.removeContent}
        action={
          <Button
            variant="contained"
            color="error"
            disabled={remove.isPending}
            onClick={() => {
              const { key } = confirmRemove;
              setConfirmRemove(null);
              remove.mutate(key, { onError: showError });
            }}
          >
            {COPY.removeConfirm}
          </Button>
        }
      />
    </Box>
  );
}

ReviewSources.propTypes = {
  envId: PropTypes.string.isRequired,
  reviewId: PropTypes.string,
  items: PropTypes.arrayOf(
    PropTypes.shape({
      key: PropTypes.string.isRequired,
      kind: PropTypes.string,
      name: PropTypes.string.isRequired,
    }),
  ).isRequired,
  canEdit: PropTypes.bool,
  waiting: PropTypes.bool,
  choosable: PropTypes.bool,
  listOnly: PropTypes.bool,
  onAcceptable: PropTypes.func,
};
