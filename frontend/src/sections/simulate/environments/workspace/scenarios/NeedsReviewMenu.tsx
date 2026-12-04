import { useState, type ReactNode } from "react";
import { Box, Button, Popover, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import {
  QUALITY_GATE_BADGE_MAP,
  QUALITY_GATE_STATE,
  resolveQualityGateState,
  type QualityReviewSummary,
} from "src/api/simulate-environments/scenarioQualityReview";

export type { QualityReviewSummary };

const DRAFT_IMPORT_STATUS = {
  DRAFTING: "drafting",
} as const;

const DRAFT_SOURCE_PHRASE: Record<string, string> = {
  dataset: "from a dataset",
  transcript: "from transcripts",
  session: "from Observe sessions",
  call: "from Observe calls",
  trace: "from Observe traces",
};

export interface DraftImportNoticeItem {
  id: string;
  source_kind: string;
  case_count: number;
  drafted_count?: number | null;
  status: string;
  created_at?: string | null;
}

export interface NeedsReviewMenuProps {
  notProvedCount?: number;
  validatableCount?: number;
  validating?: boolean;
  onReviewNotProved?: () => void;
  onValidateNotProved?: () => void;
  draftImports?: readonly DraftImportNoticeItem[];
  onResumeDraftImport?: (
    importId: string,
    options: { drafting: boolean },
  ) => void;
  qualityReviewSummary?: QualityReviewSummary | null;
  onOpenQualityReview?: () => void;
  envVersionLabel?: string | null;
}

interface NoticeAction {
  label: string;
  primary?: boolean;
  disabled?: boolean;
  onClick: () => void;
}

interface ReviewNoticeRow {
  id: string;
  icon: string;
  attention: boolean;
  title: ReactNode;
  subtitle: ReactNode;
  actions: NoticeAction[];
}

function formatDraftImportTitle(item: DraftImportNoticeItem): string {
  const count =
    item.drafted_count && item.drafted_count > 0
      ? item.drafted_count
      : item.case_count;
  const sourcePhrase =
    DRAFT_SOURCE_PHRASE[item.source_kind] ?? "from an import";
  return (
    String(count) +
    " drafted scenario" +
    (count === 1 ? "" : "s") +
    " " +
    sourcePhrase +
    " waiting for review"
  );
}

function formatQualitySummaryFacts(summary: QualityReviewSummary): ReactNode {
  const passedGateCount = Math.max(
    0,
    summary.totalCount - summary.setAsideCount - summary.flaggedCount,
  );
  const trailingParts: string[] = [
    `spot-check ${summary.reviewedCount} of ${summary.sampleCount}`,
  ];
  if (summary.flaggedCount > 0) {
    trailingParts.push(`${summary.flaggedCount} flagged`);
  }
  if (summary.staleCount > 0) {
    trailingParts.push(`${summary.staleCount} stale`);
  }

  return (
    <>
      {`${passedGateCount} of ${summary.totalCount} pass the quality gate`}
      {summary.setAsideCount > 0 && (
        <>
          {" · "}
          <Box component="span" sx={{ color: "status.danger.fg" }}>
            {`${summary.setAsideCount} set aside`}
          </Box>
        </>
      )}
      {` · ${trailingParts.join(" · ")}`}
    </>
  );
}

export default function NeedsReviewMenu({
  notProvedCount = 0,
  validatableCount = 0,
  validating = false,
  onReviewNotProved,
  onValidateNotProved,
  draftImports = [],
  onResumeDraftImport,
  qualityReviewSummary = null,
  onOpenQualityReview,
  envVersionLabel = null,
}: NeedsReviewMenuProps) {
  const [anchorElement, setAnchorElement] = useState<HTMLElement | null>(null);

  const notices: ReviewNoticeRow[] = [];

  if (notProvedCount > 0) {
    const actions: NoticeAction[] = [];
    if (onReviewNotProved) {
      actions.push({
        label: "Review",
        primary: true,
        onClick: onReviewNotProved,
      });
    }
    if (validatableCount > 0 && onValidateNotProved) {
      actions.push({
        label: "Validate " + String(validatableCount),
        disabled: validating,
        onClick: onValidateNotProved,
      });
    }
    notices.push({
      id: "not-proved",
      icon: "solar:refresh-circle-linear",
      attention: true,
      title: (
        <Box component="span" sx={{ color: "status.danger.fg" }}>
          {String(notProvedCount) + " to rewrite"}
        </Box>
      ),
      subtitle: envVersionLabel
        ? `Checked against environment ${envVersionLabel}. Flagged ones run but don't count until fixed.`
        : "Flagged scenarios run but don't count until fixed.",
      actions,
    });
  }

  const safeDraftImports = Array.isArray(draftImports) ? draftImports : [];
  for (const importItem of safeDraftImports) {
    const isStillDrafting =
      importItem.status === DRAFT_IMPORT_STATUS.DRAFTING &&
      !(importItem.drafted_count && importItem.drafted_count > 0);
    notices.push({
      id: "draft-import-" + importItem.id,
      icon: "solar:inbox-linear",
      attention: true,
      title: formatDraftImportTitle(importItem),
      subtitle: isStillDrafting
        ? "Still drafting — resume to view progress."
        : "Drafts never run until you review and add them.",
      actions: onResumeDraftImport
        ? [
            {
              label: "Resume",
              onClick: () =>
                onResumeDraftImport(importItem.id, {
                  drafting: isStillDrafting,
                }),
            },
          ]
        : [],
    });
  }

  if (qualityReviewSummary) {
    const gateState = resolveQualityGateState(qualityReviewSummary);
    const badge = QUALITY_GATE_BADGE_MAP[gateState];
    notices.push({
      id: "quality-review",
      icon: "solar:shield-check-linear",
      attention: gateState !== QUALITY_GATE_STATE.READY,
      title: (
        <Stack direction="row" alignItems="center" spacing={1} component="span">
          <span>Quality review</span>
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
      ),
      subtitle: formatQualitySummaryFacts(qualityReviewSummary),
      actions: onOpenQualityReview
        ? [
            {
              label: "Review",
              onClick: onOpenQualityReview,
            },
          ]
        : [],
    });
  }

  if (notices.length === 0) {
    return null;
  }

  const attentionCount = notices.filter((notice) => notice.attention).length;
  const triggerLabel = attentionCount > 0 ? "Needs review" : "Quality review";

  return (
    <>
      <Button
        size="small"
        variant="outlined"
        color="inherit"
        onClick={(event) => setAnchorElement(event.currentTarget)}
        startIcon={
          <Iconify
            icon={
              attentionCount > 0
                ? "solar:eye-linear"
                : "solar:shield-check-linear"
            }
            width={14}
          />
        }
        sx={{
          flexShrink: 0,
          whiteSpace: "nowrap",
          color: "text.primary",
          borderColor: anchorElement ? "text.primary" : "divider",
          bgcolor: anchorElement ? "action.selected" : "transparent",
        }}
      >
        {triggerLabel}
        {attentionCount > 0 && (
          <Box
            component="span"
            sx={{
              ml: 0.75,
              px: 0.625,
              minWidth: 18,
              height: 18,
              borderRadius: "4px",
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              typography: "s3",
              fontWeight: 600,
              fontVariantNumeric: "tabular-nums",
              color: "text.secondary",
              bgcolor: "action.selected",
            }}
          >
            {attentionCount}
          </Box>
        )}
      </Button>

      <Popover
        open={Boolean(anchorElement)}
        anchorEl={anchorElement}
        onClose={() => setAnchorElement(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: {
            sx: {
              width: 460,
              maxWidth: "calc(100vw - 32px)",
              mt: 0.5,
              py: 0.5,
            },
          },
        }}
      >
        <Stack
          divider={
            <Box sx={{ borderBottom: "1px solid", borderColor: "divider" }} />
          }
        >
          {notices.map((notice) => (
            <Stack
              key={notice.id}
              data-testid={`needs-review-row-${notice.id}`}
              direction="row"
              alignItems="center"
              spacing={1.25}
              sx={{ px: 1.75, py: 1 }}
            >
              <Iconify
                icon={notice.icon}
                width={16}
                sx={{
                  color: "text.tertiary",
                  flexShrink: 0,
                  alignSelf: "flex-start",
                  mt: "2px",
                }}
              />
              <Box flex={1} minWidth={0}>
                <Typography
                  component="div"
                  sx={{ typography: "s1", fontWeight: 600 }}
                >
                  {notice.title}
                </Typography>
                <Typography
                  component="div"
                  sx={{
                    typography: "s3",
                    color: "text.secondary",
                    mt: 0.125,
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {notice.subtitle}
                </Typography>
              </Box>
              {notice.actions.length > 0 && (
                <Stack direction="row" spacing={0.75} sx={{ flexShrink: 0 }}>
                  {notice.actions.map((action) => (
                    <Button
                      key={action.label}
                      size="small"
                      variant={action.primary ? "contained" : "outlined"}
                      color={action.primary ? "primary" : "inherit"}
                      disabled={action.disabled}
                      onClick={() => {
                        setAnchorElement(null);
                        action.onClick();
                      }}
                      sx={{ whiteSpace: "nowrap" }}
                    >
                      {action.label}
                    </Button>
                  ))}
                </Stack>
              )}
            </Stack>
          ))}
        </Stack>
      </Popover>
    </>
  );
}
