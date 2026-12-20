import {
  Box,
  Button,
  ButtonBase,
  Checkbox,
  Stack,
  Typography,
} from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";
import ContentSkeleton from "src/components/content-skeleton";
import StatusBadge from "src/components/status-badge";
import type { ReviewCase } from "src/api/simulate-environments/evidenceReview";
import { REVIEW_COPY } from "./reviewCopy";
import {
  PAGE_ROWS,
  caseTitle,
  reproBadgeOf,
  shortSourceId,
} from "./draftGroups";

const BADGE_ROLE: Record<string, "danger" | "neutral" | "success"> = {
  blocked: "danger",
  duplicate: "neutral",
  unavailable: "neutral",
  rejected: "neutral",
  merged: "neutral",
  added: "success",
  discarded: "neutral",
};

interface DraftListProps {
  kind: string;
  cases: ReviewCase[];
  ticked: Set<string>;
  // The cases a person can tick for the add and Run Epoch.
  tickable: Set<string>;
  batchSize: number;
  // How many rows are drawn; "Show more" draws another page.
  shownRows: number;
  onShowMore: () => void;
  openId: string | null;
  drafting: boolean;
  canEdit: boolean;
  suggestions: ReviewCase[][];
  merging: boolean;
  onToggle: (id: string) => void;
  onOpen: (id: string) => void;
  onMergeSuggested: () => void;
}

// C2's left pane: one row per case. A case Run Epoch can run has a checkbox
// for the add; a blocked, rejected, merged, added or discarded one says so.
export default function DraftList({
  kind,
  cases,
  ticked,
  tickable,
  batchSize,
  shownRows,
  onShowMore,
  openId,
  drafting,
  canEdit,
  suggestions,
  merging,
  onToggle,
  onOpen,
  onMergeSuggested,
}: DraftListProps) {
  const shown = cases.slice(0, shownRows);
  const more = cases.length - shown.length;
  const suggested = suggestions.reduce((sum, set) => sum + set.length, 0);
  return (
    <Stack data-testid="draft-list">
      {suggestions.length && canEdit ? (
        <Box
          sx={{ px: 1.5, py: 1, borderBottom: 1, borderColor: "divider" }}
          data-testid="merge-suggestion"
        >
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {REVIEW_COPY.mergeSuggest(suggestions.length)}
          </Typography>
          <LoadingButton
            size="small"
            variant="outlined"
            loading={merging}
            onClick={onMergeSuggested}
            sx={{ mt: 0.75 }}
          >
            {REVIEW_COPY.merge(suggested)}
          </LoadingButton>
        </Box>
      ) : null}
      {!cases.length && !drafting ? (
        <Typography sx={{ typography: "s1", color: "text.tertiary", p: 1.5 }}>
          {REVIEW_COPY.empty}
        </Typography>
      ) : null}
      {shown.map((one) => {
        const title = caseTitle(one);
        const canTick = tickable.has(one.id);
        const badge = REVIEW_COPY.badge[one.status];
        const reproBadge =
          one.status === "drafted" ? reproBadgeOf(one, kind) : null;
        let subline: string;
        if (kind === "error_feed") {
          const unit = one.source_unit || "trace";
          const unitPart = REVIEW_COPY.source(unit, one.source_id);
          subline = one.source_issue?.cluster_id
            ? `${one.source_issue.cluster_id} · ${unitPart}`
            : unitPart;
        } else if (kind === "failing_case") {
          subline =
            one.source_scenario_key ||
            one.source_ref ||
            shortSourceId(one.source_id);
        } else if (kind === "transcript" || kind === "dataset") {
          subline = one.source_ref || shortSourceId(one.source_id);
        } else {
          subline = REVIEW_COPY.source(kind, one.source_id);
        }
        return (
          <Stack
            key={one.id}
            direction="row"
            alignItems="flex-start"
            sx={{
              borderBottom: 1,
              borderColor: "divider",
              bgcolor: openId === one.id ? "action.selected" : undefined,
            }}
            data-testid={`draft-row-${one.id}`}
          >
            <Box sx={{ width: 40, flexShrink: 0, pt: 0.5, pl: 0.5 }}>
              {canTick ? (
                <Checkbox
                  size="small"
                  checked={ticked.has(one.id)}
                  disabled={!canEdit}
                  onChange={() => onToggle(one.id)}
                  inputProps={{ "aria-label": REVIEW_COPY.include(title) }}
                />
              ) : null}
            </Box>
            <ButtonBase
              onClick={() => onOpen(one.id)}
              sx={{
                flex: 1,
                minWidth: 0,
                alignItems: "flex-start",
                justifyContent: "flex-start",
                gap: 1,
                textAlign: "left",
                py: 1,
                pr: 1.5,
              }}
            >
              <Box sx={{ minWidth: 0, flex: 1 }}>
                <Typography
                  sx={{
                    typography: "s1",
                    color: "text.primary",
                    display: "-webkit-box",
                    WebkitLineClamp: 2,
                    WebkitBoxOrient: "vertical",
                    overflow: "hidden",
                  }}
                >
                  {title}
                </Typography>
                <Typography
                  noWrap
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    fontFamily: "monospace",
                    mt: 0.25,
                  }}
                >
                  {subline}
                  {one.variant
                    ? kind === "failing_case"
                      ? ` · variation ${one.variant}`
                      : ` ${REVIEW_COPY.variant}`
                    : ""}
                </Typography>
              </Box>
              {badge ? (
                <Box sx={{ flexShrink: 0, pt: 0.125 }}>
                  <StatusBadge
                    role={BADGE_ROLE[one.status]}
                    label={badge}
                    size="sm"
                  />
                </Box>
              ) : reproBadge ? (
                <Box sx={{ flexShrink: 0, pt: 0.125 }}>
                  <StatusBadge
                    role={reproBadge.role}
                    label={reproBadge.label}
                    size="sm"
                  />
                </Box>
              ) : null}
            </ButtonBase>
          </Stack>
        );
      })}
      {more > 0 ? (
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ p: 1.5 }}
          data-testid="draft-list-more"
        >
          <Typography
            sx={{ typography: "s3", color: "text.tertiary", flex: 1 }}
          >
            {REVIEW_COPY.notShown(more)}
          </Typography>
          <Button size="small" variant="outlined" onClick={onShowMore}>
            {REVIEW_COPY.showMore(Math.min(more, PAGE_ROWS))}
          </Button>
        </Stack>
      ) : null}
      {drafting ? (
        <Box sx={{ p: 1.5 }} data-testid="draft-list-drafting">
          <ContentSkeleton variant="rows" rows={2} />
          <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 1 }}>
            {REVIEW_COPY.stillDrafting(batchSize)}
          </Typography>
        </Box>
      ) : null}
    </Stack>
  );
}
