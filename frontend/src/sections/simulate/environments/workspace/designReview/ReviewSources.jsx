import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  Button,
  ButtonBase,
  Collapse,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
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
import {
  canRetrySources,
  isApplyingSourceReview,
  sourceRows,
} from "./designReview.utils";

const COPY = REVIEW_COPY.sources;

const BADGE = {
  reading: { status: "reading", label: COPY.reading },
  applying: { status: "reading", label: COPY.applying },
  read: { status: "passed", label: COPY.read },
  needs_review: { status: "needs_review", label: COPY.needsReview },
  not_read: { status: "not_started", label: COPY.notRead },
  unavailable: { status: "unavailable", label: COPY.unavailable },
  cancelled: { status: "cancelled", label: COPY.cancelled },
  expired: { status: "expired", label: COPY.expired },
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

// Worst first, so a source that couldn't be read leads the summary.
const SUMMARY_ORDER = [
  "failed",
  "needs_review",
  "unavailable",
  "reading",
  "applying",
  "adding",
  "not_read",
  "read",
  "added",
  "expired",
  "cancelled",
];

// About five sources, then the list scrolls instead of pushing the page down.
const LIST_MAX_HEIGHT = 5 * ROW_HEIGHT.twoLine;

const listSx = {
  bgcolor: "background.paper",
  maxHeight: LIST_MAX_HEIGHT,
  overflowY: "auto",
  "& > *": { borderBottom: "1px solid", borderColor: "divider" },
  "& > *:last-child": { borderBottom: 0 },
};

// A row's badge: a source read again after Apply shows as Applying immediately.
const APPLYING_REPLACEABLE = new Set(["reading", "read", "needs_review"]);
const badgeKey = (status, applying) =>
  applying && APPLYING_REPLACEABLE.has(status) ? "applying" : status;

// The build screen's one-line Sources heading: how many, and how they read.
function SourcesSummary({ rows, applying, open, onToggle }) {
  const counts = SUMMARY_ORDER.map((status) => [
    status,
    rows.filter((row) => badgeKey(row.status, applying) === status).length,
  ]).filter(([status, count]) => count > 0 && BADGE[status]);
  return (
    <ButtonBase
      onClick={onToggle}
      aria-expanded={open}
      sx={{
        flex: 1,
        minWidth: 0,
        justifyContent: "flex-start",
        gap: 1,
        px: 1.5,
        minHeight: ROW_HEIGHT.default,
        "&:hover, &.Mui-focusVisible": { bgcolor: "action.hover" },
      }}
    >
      <Iconify
        icon="solar:alt-arrow-right-linear"
        width={16}
        sx={{
          color: "text.tertiary",
          flexShrink: 0,
          transition: "transform .15s ease",
          transform: open ? "rotate(90deg)" : "none",
        }}
      />
      <Typography sx={{ typography: "m3", fontWeight: 500 }}>
        {COPY.label}
      </Typography>
      <Typography
        sx={{
          typography: "m3",
          color: "text.tertiary",
          fontVariantNumeric: "tabular-nums",
          flex: 1,
          textAlign: "left",
        }}
      >
        {rows.length}
      </Typography>
      <Stack direction="row" alignItems="center" spacing={1.5}>
        {counts.map(([status, count]) => (
          <StatusBadge
            key={status}
            status={BADGE[status].status}
            label={`${count} ${BADGE[status].label.toLowerCase()}`}
            variant="dot"
            role={status === "failed" ? "danger" : undefined}
            icon={
              ["reading", "applying"].includes(status) ? <Spinner /> : undefined
            }
          />
        ))}
      </Stack>
    </ButtonBase>
  );
}

SourcesSummary.propTypes = {
  rows: PropTypes.arrayOf(PropTypes.shape({ status: PropTypes.string }))
    .isRequired,
  applying: PropTypes.bool,
  open: PropTypes.bool,
  onToggle: PropTypes.func.isRequired,
};

function foundWords(found) {
  if (!found.length) return "";
  if (found.length > 1) return plural(found.length, "file");
  const [one] = found;
  const role = ROLES.find((item) => item.id === one.pin?.role)?.label;
  const rows = one.row_count != null ? plural(one.row_count, "row") : "";
  return [role, rows].filter(Boolean).join(" · ");
}

function SourceRow({ row, applying, editable, busy, onRetry, onRemove }) {
  const shownStatus = badgeKey(row.status, applying);
  const badge = BADGE[shownStatus];
  const detail = [
    "failed",
    "not_read",
    "unavailable",
    "cancelled",
    "expired",
  ].includes(row.status)
    ? ""
    : foundWords(row.found);
  const kindLabel = COPY.kind[row.kind] || COPY.kind.document;
  const purposeLabel = row.purpose ? COPY.purpose?.[row.purpose] : null;
  const subtitle = [kindLabel, purposeLabel].filter(Boolean).join(" · ");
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
          {subtitle}
        </Typography>
        {row.status === "failed" && row.failureReason && (
          <Typography
            sx={{ typography: "s3", color: "status.danger.fg", mt: 0.25 }}
          >
            {row.failureReason}
          </Typography>
        )}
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
            icon={
              ["reading", "applying"].includes(shownStatus) ? (
                <Spinner />
              ) : undefined
            }
          />
        )}
        {detail && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {detail}
          </Typography>
        )}
      </Stack>
      {editable && (
        <Stack direction="row" alignItems="center" spacing={0.75}>
          {row.status === "failed" && onRetry && (
            <Button
              size="small"
              variant="outlined"
              disabled={busy}
              onClick={onRetry}
              sx={actionSx}
            >
              {COPY.tryAgain}
            </Button>
          )}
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
        </Stack>
      )}
    </Stack>
  );
}

SourceRow.propTypes = {
  row: PropTypes.shape({
    key: PropTypes.string.isRequired,
    kind: PropTypes.string,
    purpose: PropTypes.string,
    name: PropTypes.string.isRequired,
    status: PropTypes.string.isRequired,
    found: PropTypes.array.isRequired,
    failureReason: PropTypes.string,
  }).isRequired,
  applying: PropTypes.bool,
  editable: PropTypes.bool,
  busy: PropTypes.bool,
  onRetry: PropTypes.func,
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
  applying: applyingProp,
  onApplying: onApplyingProp,
  onBusyChange,
  onAcceptable,
}) {
  const { data: review, isError } = useEnvironmentSourceReview(reviewId);
  const retry = useRetryDesignSources(envId);
  const remove = useRemoveDesignSource(envId);
  const [confirmRemove, setConfirmRemove] = useState(null);
  // The build screen folds the list to one line, so the build stays in view.
  const [open, setOpen] = useState(false);
  const busy = retry.isPending || remove.isPending;
  useEffect(() => {
    if (!onBusyChange) return undefined;
    onBusyChange(busy);
    return () => onBusyChange(false);
  }, [busy, onBusyChange]);
  const editable = canEdit && waiting;
  const rows = sourceRows(items, review, isError);
  const showError = (error) =>
    enqueueSnackbar(errorMessage(error), { variant: "error" });
  const [applyingFrom, setApplyingFrom] = useSessionState(
    !onApplyingProp && reviewId ? `source-review:${reviewId}:applying` : null,
    null,
  );
  const sawReading = useRef(false);
  useEffect(() => {
    if (onApplyingProp || !review || applyingFrom == null) return;
    if (review.state === "reading") {
      sawReading.current = true;
      return;
    }
    if (sawReading.current || review.revision > applyingFrom) {
      sawReading.current = false;
      setApplyingFrom(null);
    }
  }, [onApplyingProp, review, applyingFrom, setApplyingFrom]);
  const onApplying = (byButton, revision) => {
    if (onApplyingProp) {
      onApplyingProp(byButton, revision);
      return;
    }
    setApplyingFrom(byButton ? revision : null);
  };
  const isApplying = Boolean(
    (onApplyingProp ? applyingProp : applyingFrom != null) ||
      isApplyingSourceReview(review),
  );
  const panelShown =
    !listOnly &&
    (isError ||
      (Boolean(review) && !["reading", "cancelled"].includes(review.state)));

  const retryable = editable && canRetrySources(review);
  const onRetry = retryable
    ? () => retry.mutate(undefined, { onError: showError })
    : undefined;
  const hasFailedRow = rows.some((row) => row.status === "failed");
  const shownFailureDiagnostics = rows
    .filter((row) => row.status === "failed" && row.failureReason && row.failure)
    .map((row) => row.failure);
  const headerRetryButton = retryable &&
    (listOnly ? !open || !hasFailedRow : !hasFailedRow) && (
      <Button
        size="small"
        variant="outlined"
        disabled={busy}
        onClick={onRetry}
        sx={actionSx}
      >
        {COPY.tryAgain}
      </Button>
    );
  const list = rows.map((row) => (
    <SourceRow
      key={row.key}
      row={row}
      applying={isApplying}
      editable={editable}
      busy={busy}
      onRetry={onRetry}
      onRemove={setConfirmRemove}
    />
  ));

  return (
    <Box sx={{ mt: listOnly ? 2 : 3 }}>
      {listOnly ? (
        <Box
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            overflow: "hidden",
          }}
        >
          <Stack direction="row" alignItems="center">
            <SourcesSummary
              rows={rows}
              applying={isApplying}
              open={open}
              onToggle={() => setOpen((value) => !value)}
            />
            {headerRetryButton && <Box sx={{ pr: 1.5 }}>{headerRetryButton}</Box>}
          </Stack>
          <Collapse in={open} unmountOnExit>
            <Box
              sx={{ ...listSx, borderTop: "1px solid", borderColor: "divider" }}
            >
              {list}
            </Box>
          </Collapse>
        </Box>
      ) : (
        <>
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{ mb: 0.5 }}
          >
            <Typography sx={{ typography: "m3", fontWeight: 500, flex: 1 }}>
              {COPY.label}
            </Typography>
            {headerRetryButton}
          </Stack>
          {rows.length > 0 && (
            <Box
              sx={{
                ...listSx,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 1,
              }}
            >
              {list}
            </Box>
          )}
        </>
      )}
      {panelShown && (
        <Box sx={{ px: 1.5, py: 1.5 }}>
          <SourceReviewPanel
            compact
            inlineActions
            suppressAcceptanceError
            suppressedFailureDiagnostics={shownFailureDiagnostics}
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
      purpose: PropTypes.string,
      name: PropTypes.string.isRequired,
    }),
  ).isRequired,
  canEdit: PropTypes.bool,
  waiting: PropTypes.bool,
  choosable: PropTypes.bool,
  listOnly: PropTypes.bool,
  applying: PropTypes.bool,
  onApplying: PropTypes.func,
  onBusyChange: PropTypes.func,
  onAcceptable: PropTypes.func,
};
