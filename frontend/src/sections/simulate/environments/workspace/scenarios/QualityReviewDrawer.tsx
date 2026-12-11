import { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  IconButton,
  InputBase,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import SideDrawer from "../../components/SideDrawer";
import {
  QUALITY_GATE_BADGE_MAP,
  QUALITY_REVIEW_NOTE_MAX_LENGTH,
  QUALITY_REVIEW_STATUS,
  QUALITY_REVIEW_STATUS_META,
  buildQualityReviewSummary,
  resolveQualityGateState,
  type QualityReviewCounts,
  type QualityReviewStatus,
  type ScenarioQualityReview,
} from "src/api/simulate-environments/scenarioQualityReview";

export interface QualityReviewScenarioItem {
  scenarioKey: string;
  name: string;
  useCase?: string | null;
  instruction?: string | null;
  tests?: string | null;
  qualityReview: ScenarioQualityReview | null;
}

export interface QualityReviewUpdatePayload {
  scenarioKey: string;
  status: QualityReviewStatus;
  note: string;
}

export interface QualityReviewDrawerProps {
  open: boolean;
  onClose: () => void;
  items: readonly QualityReviewScenarioItem[];
  totalScenarioCount?: number;
  qualityReviewCounts?: QualityReviewCounts | null;
  locked?: boolean;
  savingScenarioKey?: string | null;
  errorMessage?: string | null;
  onUpdateReview?: (payload: QualityReviewUpdatePayload) => void;
  onOpenScenario?: (scenarioKey: string) => void;
}

function statusOf(item: QualityReviewScenarioItem): QualityReviewStatus {
  return item.qualityReview?.status ?? QUALITY_REVIEW_STATUS.UNREVIEWED;
}

function groupItemsByUseCase(
  items: readonly QualityReviewScenarioItem[],
): Array<{ groupLabel: string; rows: QualityReviewScenarioItem[] }> {
  const groups: Array<{
    groupLabel: string;
    rows: QualityReviewScenarioItem[];
  }> = [];
  for (const item of items) {
    const groupLabel = item.useCase?.trim() || "General";
    const existingGroup = groups.find(
      (candidate) => candidate.groupLabel === groupLabel,
    );
    if (existingGroup) {
      existingGroup.rows.push(item);
    } else {
      groups.push({ groupLabel, rows: [item] });
    }
  }
  return groups;
}

function SpotCheckRow({
  item,
  isFirst,
  locked,
  isSaving,
  onUpdateReview,
}: {
  item: QualityReviewScenarioItem;
  isFirst: boolean;
  locked: boolean;
  isSaving: boolean;
  onUpdateReview?: (payload: QualityReviewUpdatePayload) => void;
}) {
  const review = item.qualityReview;
  const currentStatus = statusOf(item);
  const storedNote = review?.note ?? "";
  const isStale = Boolean(review?.stale);

  const [expanded, setExpanded] = useState(false);
  const [noteDraft, setNoteDraft] = useState(storedNote);

  useEffect(() => {
    setNoteDraft(storedNote);
  }, [storedNote]);

  const controlsDisabled = locked || isSaving || !onUpdateReview;
  const showNoteEditor =
    currentStatus === QUALITY_REVIEW_STATUS.FLAGGED ||
    currentStatus === QUALITY_REVIEW_STATUS.SET_ASIDE ||
    storedNote.length > 0;

  const commitStatus = (nextStatus: QualityReviewStatus) => {
    if (!onUpdateReview) return;
    const nextNote =
      nextStatus === QUALITY_REVIEW_STATUS.UNREVIEWED ||
      nextStatus === QUALITY_REVIEW_STATUS.LOOKS_GOOD
        ? ""
        : noteDraft;
    onUpdateReview({
      scenarioKey: item.scenarioKey,
      status: nextStatus,
      note: nextNote,
    });
  };

  const commitNote = () => {
    if (!onUpdateReview) return;
    onUpdateReview({
      scenarioKey: item.scenarioKey,
      status: currentStatus,
      note: noteDraft,
    });
  };

  return (
    <Box
      data-testid={`quality-row-${item.scenarioKey}`}
      sx={{
        px: 1.5,
        py: 1,
        borderTop: isFirst ? "none" : "1px solid",
        borderColor: "divider",
      }}
    >
      <Stack direction="row" alignItems="center" spacing={1} flexWrap="wrap">
        <ButtonBase
          type="button"
          onClick={() => setExpanded((previous) => !previous)}
          aria-expanded={expanded}
          sx={{
            flex: "1 1 180px",
            minWidth: 0,
            justifyContent: "flex-start",
            textAlign: "left",
            gap: 0.75,
            py: 0.25,
            borderRadius: "4px",
          }}
        >
          <Iconify
            icon={
              expanded
                ? "solar:alt-arrow-down-linear"
                : "solar:alt-arrow-right-linear"
            }
            width={14}
            sx={{ color: "text.disabled", flexShrink: 0 }}
          />
          <Typography noWrap sx={{ typography: "s1", minWidth: 0 }}>
            {item.name}
          </Typography>
          {isStale && (
            <Tooltip
              arrow
              title="Scenario changed since it was last reviewed"
            >
              <span>
                <StatusBadge
                  status="stale"
                  role="warning"
                  label="Stale"
                  size="sm"
                  dot={false}
                />
              </span>
            </Tooltip>
          )}
        </ButtonBase>

        <Stack
          direction="row"
          alignItems="center"
          spacing={0.5}
          role="group"
          aria-label={`Review decision for ${item.name}`}
          sx={{ flexShrink: 0 }}
        >
          <ButtonBase
            type="button"
            disabled={controlsDisabled}
            aria-pressed={currentStatus === QUALITY_REVIEW_STATUS.LOOKS_GOOD}
            onClick={() => {
              if (currentStatus !== QUALITY_REVIEW_STATUS.LOOKS_GOOD) {
                commitStatus(QUALITY_REVIEW_STATUS.LOOKS_GOOD);
              }
            }}
            sx={{
              height: 24,
              px: 1,
              gap: 0.5,
              borderRadius: "6px",
              border: "1px solid",
              borderColor:
                currentStatus === QUALITY_REVIEW_STATUS.LOOKS_GOOD
                  ? "status.success.border"
                  : "divider",
              bgcolor:
                currentStatus === QUALITY_REVIEW_STATUS.LOOKS_GOOD
                  ? "status.success.bg"
                  : "background.paper",
              color:
                currentStatus === QUALITY_REVIEW_STATUS.LOOKS_GOOD
                  ? QUALITY_REVIEW_STATUS_META[QUALITY_REVIEW_STATUS.LOOKS_GOOD]
                      .tone
                  : "text.primary",
              typography: "s3",
              fontWeight: 500,
              whiteSpace: "nowrap",
              "&:hover": {
                bgcolor:
                  currentStatus === QUALITY_REVIEW_STATUS.LOOKS_GOOD
                    ? "status.success.bg"
                    : "action.hover",
              },
              "&.Mui-disabled": { opacity: 0.48 },
            }}
          >
            {currentStatus === QUALITY_REVIEW_STATUS.LOOKS_GOOD && (
              <Iconify
                icon={
                  QUALITY_REVIEW_STATUS_META[QUALITY_REVIEW_STATUS.LOOKS_GOOD]
                    .icon
                }
                width={14}
              />
            )}
            Looks good
          </ButtonBase>

          <ButtonBase
            type="button"
            disabled={controlsDisabled}
            aria-pressed={currentStatus === QUALITY_REVIEW_STATUS.FLAGGED}
            onClick={() => {
              if (currentStatus !== QUALITY_REVIEW_STATUS.FLAGGED) {
                commitStatus(QUALITY_REVIEW_STATUS.FLAGGED);
              }
            }}
            sx={{
              height: 24,
              px: 1,
              gap: 0.5,
              borderRadius: "6px",
              bgcolor:
                currentStatus === QUALITY_REVIEW_STATUS.FLAGGED
                  ? "action.selected"
                  : "transparent",
              color:
                currentStatus === QUALITY_REVIEW_STATUS.FLAGGED
                  ? QUALITY_REVIEW_STATUS_META[QUALITY_REVIEW_STATUS.FLAGGED]
                      .tone
                  : "text.secondary",
              typography: "s3",
              fontWeight: 500,
              whiteSpace: "nowrap",
              "&:hover": {
                bgcolor: "action.hover",
                color:
                  currentStatus === QUALITY_REVIEW_STATUS.FLAGGED
                    ? QUALITY_REVIEW_STATUS_META[QUALITY_REVIEW_STATUS.FLAGGED]
                        .tone
                    : "text.primary",
              },
              "&.Mui-disabled": { opacity: 0.48 },
            }}
          >
            <Iconify
              icon={
                QUALITY_REVIEW_STATUS_META[QUALITY_REVIEW_STATUS.FLAGGED].icon
              }
              width={14}
            />
            Flag
          </ButtonBase>

          <ButtonBase
            type="button"
            disabled={controlsDisabled}
            aria-pressed={currentStatus === QUALITY_REVIEW_STATUS.SET_ASIDE}
            onClick={() => {
              if (currentStatus !== QUALITY_REVIEW_STATUS.SET_ASIDE) {
                commitStatus(QUALITY_REVIEW_STATUS.SET_ASIDE);
              }
            }}
            sx={{
              height: 24,
              px: 1,
              gap: 0.5,
              borderRadius: "6px",
              bgcolor:
                currentStatus === QUALITY_REVIEW_STATUS.SET_ASIDE
                  ? "action.selected"
                  : "transparent",
              color:
                currentStatus === QUALITY_REVIEW_STATUS.SET_ASIDE
                  ? QUALITY_REVIEW_STATUS_META[QUALITY_REVIEW_STATUS.SET_ASIDE]
                      .tone
                  : "text.secondary",
              typography: "s3",
              fontWeight: 500,
              whiteSpace: "nowrap",
              "&:hover": {
                bgcolor: "action.hover",
                color:
                  currentStatus === QUALITY_REVIEW_STATUS.SET_ASIDE
                    ? QUALITY_REVIEW_STATUS_META[
                        QUALITY_REVIEW_STATUS.SET_ASIDE
                      ].tone
                    : "text.primary",
              },
              "&.Mui-disabled": { opacity: 0.48 },
            }}
          >
            <Iconify
              icon={
                QUALITY_REVIEW_STATUS_META[QUALITY_REVIEW_STATUS.SET_ASIDE].icon
              }
              width={14}
            />
            Set aside
          </ButtonBase>

          {currentStatus !== QUALITY_REVIEW_STATUS.UNREVIEWED && (
            <Tooltip arrow title="Reset review">
              <span>
                <IconButton
                  size="small"
                  aria-label="Reset"
                  disabled={controlsDisabled}
                  onClick={() =>
                    commitStatus(QUALITY_REVIEW_STATUS.UNREVIEWED)
                  }
                >
                  <Iconify icon="solar:restart-linear" width={14} />
                </IconButton>
              </span>
            </Tooltip>
          )}
        </Stack>
      </Stack>

      {isStale && (
        <Typography
          sx={{
            typography: "s3",
            color: "status.warning.fg",
            ml: 2.75,
            mt: 0.25,
          }}
        >
          {review?.reviewed_by?.name
            ? `Edited since last review · previously reviewed by ${review.reviewed_by.name}`
            : "Edited since last review"}
        </Typography>
      )}

      {!isStale &&
        currentStatus !== QUALITY_REVIEW_STATUS.UNREVIEWED &&
        review?.reviewed_by?.name && (
          <Typography
            sx={{
              typography: "s3",
              color: "text.tertiary",
              ml: 2.75,
              mt: 0.25,
            }}
          >
            {`Reviewed by ${review.reviewed_by.name}`}
          </Typography>
        )}

      {expanded && (
        <Box
          sx={{
            mt: 0.75,
            mb: 0.5,
            ml: 2.75,
            display: "grid",
            gridTemplateColumns: "84px minmax(0, 1fr)",
            columnGap: 1.5,
            rowGap: 0.375,
          }}
        >
          {item.instruction && (
            <>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                Asks
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {item.instruction}
              </Typography>
            </>
          )}
          {item.tests && (
            <>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                Passes when
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {item.tests}
              </Typography>
            </>
          )}
        </Box>
      )}

      {showNoteEditor && (
        <Stack spacing={0.75} sx={{ mt: 0.75, ml: 2.75 }}>
          <InputBase
            fullWidth
            multiline
            value={noteDraft}
            disabled={controlsDisabled}
            inputProps={{ maxLength: QUALITY_REVIEW_NOTE_MAX_LENGTH }}
            onChange={(event) => setNoteDraft(event.target.value)}
            placeholder="What's off — an unrealistic caller, a check that's wrong, a missing step…"
            sx={{
              px: 1.25,
              py: 0.75,
              borderRadius: "6px",
              border: "1px solid",
              borderColor: "divider",
              typography: "s1",
            }}
          />
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
          >
            <Typography
              sx={{
                typography: "s3",
                color: "text.tertiary",
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {`${noteDraft.length}/${QUALITY_REVIEW_NOTE_MAX_LENGTH}`}
            </Typography>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={controlsDisabled}
              onClick={commitNote}
            >
              Save note
            </Button>
          </Stack>
        </Stack>
      )}
    </Box>
  );
}

export default function QualityReviewDrawer({
  open,
  onClose,
  items,
  totalScenarioCount,
  qualityReviewCounts = null,
  locked = false,
  savingScenarioKey = null,
  errorMessage = null,
  onUpdateReview,
  onOpenScenario,
}: QualityReviewDrawerProps) {
  const summary = buildQualityReviewSummary({
    counts: qualityReviewCounts,
    items,
    totalScenarioCount,
  });
  const {
    totalCount: resolvedTotal,
    reviewedCount,
    sampleCount,
    flaggedCount,
    setAsideCount,
    staleCount,
  } = summary;
  const setAsideItems = items.filter(
    (item) => statusOf(item) === QUALITY_REVIEW_STATUS.SET_ASIDE,
  );
  const remainingCount = Math.max(0, sampleCount - reviewedCount);
  const passedGateCount = Math.max(
    0,
    resolvedTotal - setAsideCount - flaggedCount,
  );
  const gateState = resolveQualityGateState(summary);
  const badge = QUALITY_GATE_BADGE_MAP[gateState];
  const groups = groupItemsByUseCase(items);

  const summaryRows = [
    {
      id: "gate",
      label: "Quality gate",
      value: String(passedGateCount) + " of " + String(resolvedTotal) + " pass",
      todo:
        setAsideCount > 0 ? String(setAsideCount) + " set aside" : null,
    },
    {
      id: "spot-check",
      label: "Spot-check",
      value: `${reviewedCount} of ${sampleCount} read`,
      todo: remainingCount > 0 ? `${remainingCount} to read` : null,
      testId: "spot-check-counter",
    },
    {
      id: "flagged",
      label: "Flagged",
      value:
        String(flaggedCount) +
        " flagged" +
        (staleCount > 0 ? " · " + String(staleCount) + " stale" : ""),
      todo:
        flaggedCount + staleCount > 0
          ? String(flaggedCount + staleCount) + " to check"
          : null,
    },
  ];

  return (
    <SideDrawer open={open} onClose={onClose} width={640} hideClose>
      <Stack sx={{ height: "100%" }}>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.5}
          sx={{
            px: 2.5,
            py: 2,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Box flex={1} minWidth={0}>
            <Stack direction="row" alignItems="center" spacing={1}>
              <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                Quality review
              </Typography>
              <Box
                component="span"
                sx={{
                  display: "inline-flex",
                  alignItems: "center",
                  height: 20,
                  px: 0.75,
                  borderRadius: "4px",
                  border: "1px solid",
                  borderColor: "divider",
                  bgcolor: "transparent",
                  typography: "s3",
                  fontWeight: 500,
                  color: "text.secondary",
                  whiteSpace: "nowrap",
                }}
              >
                {badge.label}
              </Box>
            </Stack>
            <Typography
              sx={{ typography: "s1", color: "text.tertiary", mt: 0.25 }}
            >
              Whether the scenarios can be trusted before you rely on run
              results.
            </Typography>
          </Box>
          <IconButton size="small" onClick={onClose} aria-label="Close">
            <Iconify
              icon="solar:close-circle-linear"
              width={20}
              sx={{ color: "text.tertiary" }}
            />
          </IconButton>
        </Stack>

        <Box sx={{ flex: 1, overflowY: "auto", px: 2.5, py: 2 }}>
          {errorMessage && (
            <Alert severity="error" sx={{ mb: 2 }}>
              {errorMessage}
            </Alert>
          )}

          <Box
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "8px",
              overflow: "hidden",
            }}
          >
            {summaryRows.map((row, index) => (
              <Stack
                key={row.id}
                direction="row"
                alignItems="center"
                spacing={1.5}
                sx={{
                  px: 1.5,
                  py: 0.75,
                  borderTop: index > 0 ? "1px solid" : "none",
                  borderColor: "divider",
                }}
              >
                <Iconify
                  icon={
                    row.todo
                      ? "solar:clock-circle-linear"
                      : "solar:check-circle-linear"
                  }
                  width={16}
                  sx={{
                    flexShrink: 0,
                    color: row.todo ? "text.secondary" : "status.success.fg",
                  }}
                />
                <Typography
                  sx={{
                    typography: "s1",
                    width: 110,
                    flexShrink: 0,
                    color: "text.secondary",
                  }}
                >
                  {row.label}
                </Typography>
                <Typography
                  data-testid={row.testId}
                  sx={{
                    typography: "s1",
                    flex: 1,
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {row.value}
                </Typography>
                <Typography
                  sx={{
                    typography: "s1",
                    fontWeight: row.todo ? 500 : 400,
                    color: row.todo ? "text.primary" : "text.tertiary",
                    whiteSpace: "nowrap",
                  }}
                >
                  {row.todo ?? "Done"}
                </Typography>
              </Stack>
            ))}
          </Box>

          {setAsideItems.length > 0 && (
            <Box sx={{ mt: 2.5 }} data-testid="quality-to-fix">
              <Typography
                sx={{
                  typography: "m3",
                  fontWeight: 600,
                  color: "text.primary",
                  mb: 1,
                }}
              >
                To fix
              </Typography>
              <Stack
                sx={{
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "8px",
                }}
                divider={
                  <Box
                    sx={{ borderBottom: "1px solid", borderColor: "divider" }}
                  />
                }
              >
                {setAsideItems.map((item) => (
                  <Stack
                    key={item.scenarioKey}
                    direction="row"
                    spacing={1.5}
                    alignItems="flex-start"
                    sx={{ px: 1.5, py: 1 }}
                  >
                    <Box flex={1} minWidth={0}>
                      <Typography
                        noWrap
                        sx={{ typography: "s1", fontWeight: 500 }}
                      >
                        {item.name}
                      </Typography>
                      <Typography
                        sx={{ typography: "s3", color: "text.tertiary" }}
                      >
                        {item.qualityReview?.note
                          ? `Set aside · ${item.qualityReview.note}`
                          : "Set aside for rework"}
                      </Typography>
                    </Box>
                    {onOpenScenario && (
                      <ButtonBase
                        type="button"
                        onClick={() => onOpenScenario(item.scenarioKey)}
                        sx={{
                          typography: "s3",
                          fontWeight: 600,
                          color: "text.primary",
                          flexShrink: 0,
                          "&:hover": { textDecoration: "underline" },
                        }}
                      >
                        Open
                      </ButtonBase>
                    )}
                  </Stack>
                ))}
              </Stack>
            </Box>
          )}

          <Box sx={{ mt: 2.5 }}>
            <Stack
              direction="row"
              alignItems="baseline"
              spacing={1}
              sx={{ mb: 1 }}
            >
              <Typography
                sx={{ typography: "m3", fontWeight: 600, flex: 1, minWidth: 0 }}
              >
                Spot-check · read each one: is it realistic, and are its checks
                right?
              </Typography>
              <Typography
                sx={{
                  typography: "s1",
                  color: "text.tertiary",
                  fontVariantNumeric: "tabular-nums",
                  whiteSpace: "nowrap",
                }}
              >
                {`${reviewedCount} of ${sampleCount}`}
              </Typography>
            </Stack>

            {items.length === 0 ? (
              <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                No scenarios to spot-check yet.
              </Typography>
            ) : (
              <Box
                sx={{
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: "8px",
                  overflow: "hidden",
                }}
              >
                {groups.map((group, groupIndex) => (
                  <Box key={group.groupLabel}>
                    <Typography
                      sx={{
                        px: 1.5,
                        py: 0.75,
                        typography: "s3",
                        fontWeight: 600,
                        color: "text.secondary",
                        bgcolor: "action.hover",
                        borderTop: groupIndex > 0 ? "1px solid" : "none",
                        borderBottom: "1px solid",
                        borderColor: "divider",
                      }}
                    >
                      {group.groupLabel}
                      <Box
                        component="span"
                        sx={{
                          color: "text.disabled",
                          fontWeight: 400,
                          ml: 0.75,
                        }}
                      >
                        {group.rows.length}
                      </Box>
                    </Typography>
                    {group.rows.map((item, rowIndex) => (
                      <SpotCheckRow
                        key={item.scenarioKey}
                        item={item}
                        isFirst={rowIndex === 0}
                        locked={locked}
                        isSaving={savingScenarioKey === item.scenarioKey}
                        onUpdateReview={onUpdateReview}
                      />
                    ))}
                  </Box>
                ))}
              </Box>
            )}
          </Box>
        </Box>
      </Stack>
    </SideDrawer>
  );
}
