import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { Box, Button, Stack, TextField, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import {
  usePatchRunPlanBlocker,
  useRecheck,
} from "src/api/simulate-environments/readiness";
import ViewerLock from "../../components/ViewerLock";
import { WORKSPACE_COPY } from "../workspace.constants";
import { refusalText } from "../evals/refusalText";
import Spinner from "./readiness/Spinner";
import { READY_TO_RUN_COPY } from "./readiness/readiness.constants";
import { boxSx, lineSx } from "./readiness/readinessStyles";
import {
  BLOCKER_CODE_TITLE,
  BLOCKER_FIELD_META,
  BLOCKER_TO_CHECK_ID,
  LIVE_RUN_PLAN_COPY as COPY,
  READINESS_LINE_STATUS,
  READINESS_LINE_STATUS_LABEL,
  READINESS_LINE_STATUS_ROLE,
  dedupeReadinessLines,
  formatReadinessCheckLabel,
  formatReadinessDetail,
} from "./liveRunPlan.constants";

const DETAIL_GRID_SX = {
  display: "grid",
  gridTemplateColumns: "110px minmax(0, 1fr)",
  columnGap: 1.5,
  rowGap: 0.75,
  alignItems: "center",
  typography: "s3",
};

const blockerTitleFor = (blocker) =>
  BLOCKER_CODE_TITLE[blocker.code] ||
  BLOCKER_FIELD_META[blocker.field]?.title ||
  COPY.blockerFallbackTitle;

export function RunPlanBlockersList({
  envId,
  blockers = [],
  busy = false,
  disabled = false,
  canEdit = true,
  onAfterSave,
  onOpenAgentVersions,
  onSavingChange,
}) {
  const patchBlocker = usePatchRunPlanBlocker(envId);
  const [fieldDrafts, setFieldDrafts] = useState({});
  const [savingField, setSavingField] = useState(null);
  const [fieldErrors, setFieldErrors] = useState({});

  const isSaving = Boolean(savingField);
  useEffect(() => {
    onSavingChange?.(isSaving);
  }, [isSaving, onSavingChange]);
  useEffect(() => () => onSavingChange?.(false), [onSavingChange]);

  if (!blockers.length) return null;

  const isBusy = busy || isSaving;
  const blockerCount = blockers.length;

  const valueForField = (field) => {
    if (Object.prototype.hasOwnProperty.call(fieldDrafts, field)) {
      return fieldDrafts[field];
    }
    return BLOCKER_FIELD_META[field]?.defaultValue ?? "";
  };

  const handleFieldChange = (field, nextValue) => {
    setFieldDrafts((previous) => ({ ...previous, [field]: nextValue }));
    setFieldErrors((previous) => {
      if (!previous[field]) return previous;
      const next = { ...previous };
      delete next[field];
      return next;
    });
  };

  const handleSaveAndRecheck = async (blocker) => {
    const field = blocker.field;
    const trimmedValue = valueForField(field).trim();
    if (!field || !trimmedValue || isBusy || disabled || !canEdit) return;
    setSavingField(field);
    setFieldErrors((previous) => {
      if (!previous[field]) return previous;
      const next = { ...previous };
      delete next[field];
      return next;
    });
    try {
      await patchBlocker.mutateAsync({ field, value: trimmedValue });
      setFieldDrafts((previous) => {
        if (!Object.prototype.hasOwnProperty.call(previous, field)) {
          return previous;
        }
        const next = { ...previous };
        delete next[field];
        return next;
      });
      await onAfterSave?.();
    } catch (error) {
      setFieldErrors((previous) => ({
        ...previous,
        [field]: refusalText(error, COPY.blockerSaveError),
      }));
    } finally {
      setSavingField(null);
    }
  };

  return (
    <Box sx={lineSx} data-testid="run-plan-blockers">
      <Box sx={boxSx}>
        <Stack
          direction="row"
          spacing={1}
          alignItems="center"
          sx={{ px: 1.5, py: 1 }}
        >
          <Iconify
            icon="solar:user-linear"
            width={16}
            sx={{ color: "text.secondary", flexShrink: 0 }}
          />
          <Box sx={{ minWidth: 0, flex: 1 }}>
            <Typography
              sx={{ typography: "s2", fontWeight: "fontWeightMedium" }}
            >
              {`${COPY.needsYou} · ${blockerCount}`}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.secondary" }}>
              {COPY.needsYouHint}
            </Typography>
          </Box>
        </Stack>

        {blockers.map((blocker) => {
          const fieldMeta = blocker.field
            ? BLOCKER_FIELD_META[blocker.field]
            : null;
          const fieldValue = fieldMeta ? valueForField(blocker.field) : "";
          const isSavingThis = savingField === blocker.field;
          const canSave =
            Boolean(fieldMeta) &&
            Boolean(fieldValue.trim()) &&
            !isBusy &&
            !disabled &&
            canEdit;
          const saveError = blocker.field ? fieldErrors[blocker.field] : null;

          return (
            <Box
              key={`${blocker.code}:${blocker.field || ""}`}
              data-testid={`run-plan-blocker-${blocker.code}`}
              sx={lineSx}
            >
              <Stack direction="row" spacing={1} alignItems="center">
                <Box sx={{ flexShrink: 0 }}>
                  <StatusBadge
                    status={READINESS_LINE_STATUS.BLOCKED}
                    role={
                      READINESS_LINE_STATUS_ROLE[READINESS_LINE_STATUS.BLOCKED]
                    }
                    label={blockerTitleFor(blocker)}
                    variant="dot"
                  />
                </Box>
                <Typography
                  noWrap
                  sx={{
                    typography: "s3",
                    color: "text.secondary",
                    flex: 1,
                    minWidth: 0,
                  }}
                >
                  {blocker.message}
                </Typography>
              </Stack>

              <Stack spacing={1} sx={{ pt: 1, pl: 2 }}>
                <Box sx={DETAIL_GRID_SX}>
                  <Box sx={{ color: "text.secondary" }}>
                    {COPY.blockerGrid.saw}
                  </Box>
                  <Box sx={{ color: "text.primary", minWidth: 0 }}>
                    {blocker.message}
                  </Box>

                  {blocker.fix && (
                    <>
                      <Box sx={{ color: "text.secondary" }}>
                        {COPY.blockerGrid.fix}
                      </Box>
                      <Box sx={{ color: "text.primary", minWidth: 0 }}>
                        {blocker.fix}
                      </Box>
                    </>
                  )}

                  {fieldMeta && (
                    <>
                      <Typography
                        component="label"
                        htmlFor={`run-plan-blocker-input-${blocker.field}`}
                        sx={{ typography: "s3", color: "text.secondary" }}
                      >
                        {fieldMeta.label}
                      </Typography>
                      <TextField
                        id={`run-plan-blocker-input-${blocker.field}`}
                        size="small"
                        fullWidth
                        value={fieldValue}
                        placeholder={fieldMeta.placeholder}
                        disabled={isBusy || disabled || !canEdit}
                        onChange={(event) =>
                          handleFieldChange(blocker.field, event.target.value)
                        }
                        inputProps={{
                          "aria-label": fieldMeta.label,
                          maxLength: fieldMeta.maxLength,
                        }}
                        sx={{
                          "& .MuiInputBase-root": { typography: "s2" },
                        }}
                      />
                    </>
                  )}
                </Box>

                {fieldMeta && (
                  <>
                    <Typography
                      sx={{ typography: "s3", color: "text.secondary" }}
                    >
                      {COPY.singleFieldNote}
                    </Typography>
                    {saveError && (
                      <Typography
                        role="alert"
                        data-testid={`run-plan-blocker-error-${blocker.field}`}
                        sx={{ typography: "s3", color: "error.main" }}
                      >
                        {saveError}
                      </Typography>
                    )}
                    <Box>
                      <ViewerLock
                        locked={!canEdit}
                        title={WORKSPACE_COPY.viewer.edit}
                      >
                        <Button
                          size="small"
                          variant="contained"
                          disabled={!canSave}
                          startIcon={isSavingThis ? <Spinner /> : null}
                          onClick={() => handleSaveAndRecheck(blocker)}
                        >
                          {isSavingThis
                            ? COPY.savingAndRechecking
                            : COPY.saveAndRecheck}
                        </Button>
                      </ViewerLock>
                    </Box>
                  </>
                )}

                {!fieldMeta && onOpenAgentVersions && (
                  <Box>
                    <Button
                      size="small"
                      variant="outlined"
                      disabled={isBusy || disabled}
                      onClick={onOpenAgentVersions}
                    >
                      {READY_TO_RUN_COPY.openAgentVersions}
                    </Button>
                  </Box>
                )}
              </Stack>
            </Box>
          );
        })}
      </Box>
    </Box>
  );
}

RunPlanBlockersList.propTypes = {
  envId: PropTypes.string,
  blockers: PropTypes.arrayOf(
    PropTypes.shape({
      code: PropTypes.string.isRequired,
      field: PropTypes.string,
      message: PropTypes.string.isRequired,
      fix: PropTypes.string,
    }),
  ),
  busy: PropTypes.bool,
  disabled: PropTypes.bool,
  canEdit: PropTypes.bool,
  onAfterSave: PropTypes.func,
  onOpenAgentVersions: PropTypes.func,
  onSavingChange: PropTypes.func,
};

export function RunPlanReadinessRows({ readinessLines = [], busy = false }) {
  const uniqueReadinessLines = dedupeReadinessLines(readinessLines);
  if (!uniqueReadinessLines.length) return null;

  return (
    <Box data-testid="run-plan-readiness-lines">
      {uniqueReadinessLines.map((line) => {
        const checkLabel = formatReadinessCheckLabel(line.check);
        const statusLabel =
          READINESS_LINE_STATUS_LABEL[line.status] || line.status;
        const role = READINESS_LINE_STATUS_ROLE[line.status] || "neutral";
        const detailText = formatReadinessDetail(
          line.check,
          line.status,
          line.detail,
        );

        return (
          <Stack
            key={`${line.check}:${line.status}`}
            data-testid={`run-plan-readiness-line-${line.check}`}
            direction="row"
            spacing={1}
            alignItems="center"
            sx={{ ...lineSx, opacity: busy ? 0.5 : 1 }}
          >
            <Box sx={{ flexShrink: 0 }}>
              <StatusBadge
                status={line.status}
                role={role}
                label={`${checkLabel}: ${statusLabel}`}
                variant="dot"
              />
            </Box>
            {detailText && (
              <Typography
                sx={{
                  typography: "s3",
                  color: "text.secondary",
                  minWidth: 0,
                  flex: 1,
                }}
              >
                {detailText}
              </Typography>
            )}
          </Stack>
        );
      })}
    </Box>
  );
}

RunPlanReadinessRows.propTypes = {
  readinessLines: PropTypes.arrayOf(
    PropTypes.shape({
      check: PropTypes.string.isRequired,
      status: PropTypes.string.isRequired,
      detail: PropTypes.string,
    }),
  ),
  busy: PropTypes.bool,
};

export default function RunPlanChecksSection({
  envId,
  picks = {},
  readinessLines = [],
  blockers = [],
  rechecking = false,
  disabled = false,
  canEdit = true,
  onAfterSave,
  onAfterRecheck,
  onSendingChange,
  onOpenAgentVersions,
}) {
  const recheck = useRecheck(envId);
  const [savingBlocker, setSavingBlocker] = useState(false);
  const picksKey = JSON.stringify(picks || {});
  const { reset: resetRecheck } = recheck;

  const sending = Boolean(recheck.isPending) || savingBlocker;
  useEffect(() => {
    onSendingChange?.(sending);
  }, [sending, onSendingChange]);
  useEffect(() => () => onSendingChange?.(false), [onSendingChange]);
  useEffect(() => {
    resetRecheck();
  }, [picksKey, resetRecheck]);

  if (!readinessLines.length && !blockers.length) return null;

  const isBusy = rechecking || sending;
  const blockerCount = blockers.length;
  const blockerCheckIds = new Set(
    blockers
      .map((blocker) => BLOCKER_TO_CHECK_ID[blocker.code])
      .filter(Boolean),
  );
  const visibleReadinessLines = dedupeReadinessLines(
    readinessLines,
    blockerCheckIds,
  );
  const recheckError = recheck.isError ? recheck.error : null;
  const answer = recheck.data?.validation;
  const cantCheck = answer?.state === "unavailable";
  const alreadyChecked = answer?.state === "ready" && !answer.job_id;
  let noteState = null;
  if (isBusy) noteState = "checking";
  else if (recheckError) noteState = "refused";
  else if (cantCheck) noteState = "unavailable";
  else if (alreadyChecked) noteState = "alreadyChecked";
  const noteText =
    noteState &&
    (typeof READY_TO_RUN_COPY.states[noteState] === "function"
      ? READY_TO_RUN_COPY.states[noteState](
          recheckError ? refusalText(recheckError, "") : "",
        )
      : READY_TO_RUN_COPY.states[noteState]);
  const noteRole =
    noteState === "refused"
      ? "danger"
      : noteState === "unavailable"
        ? "warning"
        : "info";

  const handleRecheck = () => {
    if (isBusy || disabled) return;
    recheck.mutate(picks, {
      onSettled: () => onAfterRecheck?.(),
    });
  };

  return (
    <Box data-testid="run-plan-checks" sx={boxSx}>
      <Stack
        direction="row"
        spacing={1}
        alignItems="center"
        sx={{ px: 1.5, py: 1 }}
      >
        <Typography noWrap sx={{ typography: "s2", flex: 1, minWidth: 0 }}>
          <Box component="span" sx={{ fontWeight: "fontWeightSemiBold" }}>
            {!isBusy && blockerCount > 0
              ? COPY.cantStartTitle
              : COPY.readinessTitle}
          </Box>
          <Box component="span" sx={{ color: "text.secondary" }}>
            {` · ${isBusy ? READY_TO_RUN_COPY.checkingPair : COPY.readinessBlockers(blockerCount)}`}
          </Box>
        </Typography>
        <Button
          size="small"
          variant="outlined"
          disabled={isBusy || disabled}
          startIcon={isBusy ? <Spinner /> : null}
          onClick={handleRecheck}
          sx={{ py: 0, flexShrink: 0 }}
        >
          {isBusy ? COPY.checking : COPY.recheck}
        </Button>
      </Stack>

      {noteText && (
        <Stack direction="row" spacing={0.75} alignItems="center" sx={lineSx}>
          <StatusBadge
            status={noteState}
            role={noteRole}
            label=""
            variant="dot"
            sx={{ gap: 0 }}
          />
          <Typography
            aria-live="polite"
            sx={{ typography: "s3", color: "text.secondary" }}
          >
            {noteText}
          </Typography>
        </Stack>
      )}

      <RunPlanBlockersList
        envId={envId}
        blockers={blockers}
        busy={isBusy}
        disabled={disabled}
        canEdit={canEdit}
        onAfterSave={onAfterSave}
        onOpenAgentVersions={onOpenAgentVersions}
        onSavingChange={setSavingBlocker}
      />

      <RunPlanReadinessRows
        readinessLines={visibleReadinessLines}
        busy={isBusy}
      />
    </Box>
  );
}

RunPlanChecksSection.propTypes = {
  envId: PropTypes.string,
  picks: PropTypes.object,
  readinessLines: PropTypes.arrayOf(
    PropTypes.shape({
      check: PropTypes.string.isRequired,
      status: PropTypes.string.isRequired,
      detail: PropTypes.string,
    }),
  ),
  blockers: PropTypes.arrayOf(
    PropTypes.shape({
      code: PropTypes.string.isRequired,
      field: PropTypes.string,
      message: PropTypes.string.isRequired,
      fix: PropTypes.string,
    }),
  ),
  rechecking: PropTypes.bool,
  disabled: PropTypes.bool,
  canEdit: PropTypes.bool,
  onAfterSave: PropTypes.func,
  onAfterRecheck: PropTypes.func,
  onSendingChange: PropTypes.func,
  onOpenAgentVersions: PropTypes.func,
};
