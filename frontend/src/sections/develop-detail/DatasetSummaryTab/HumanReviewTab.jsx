import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import {
  Box,
  Button,
  Divider,
  LinearProgress,
  Link,
  Stack,
  Typography,
} from "@mui/material";
import { useNavigate } from "react-router-dom";
import CustomTooltip from "src/components/tooltip";
import { fmtPct, NUM_SX } from "src/sections/common/format/fmt";
import Iconify from "src/components/iconify";
import { paths } from "src/routes/paths";
import AnnotationCard from "./AnnotationCard";
import AnnotationCardLoading from "./Loaders/AnnotationCardLoading";
import JudgeHumanMatrix from "./JudgeHumanMatrix";
import { num } from "./summaryApi";
import SummaryReadError from "./SummaryReadError";

const tabular = NUM_SX;

function Stat({ label, value, sub, tip }) {
  const body = (
    <Stack gap={0.25} sx={tip ? { cursor: "help" } : undefined}>
      <Typography typography="s3" color="text.secondary">
        {label}
      </Typography>
      <Typography typography="s1" fontWeight={600} sx={tabular}>
        {value}
        {sub && (
          <Typography
            component="span"
            typography="s2"
            color="text.secondary"
            sx={{ ml: 0.5 }}
          >
            {sub}
          </Typography>
        )}
      </Typography>
    </Stack>
  );
  return tip ? (
    <CustomTooltip show size="small" placement="top" title={tip}>
      {body}
    </CustomTooltip>
  ) : (
    body
  );
}

Stat.propTypes = {
  label: PropTypes.string,
  value: PropTypes.node,
  sub: PropTypes.node,
  tip: PropTypes.string,
};

/**
 * Human review sub-tab: who reviewed how much, inter-annotator agreement, the
 * queue, judge-vs-human agreement, then the label charts and annotators.
 */
const HumanReviewTab = ({
  datasetId,
  summary,
  isLoading,
  isError,
  error,
  onRetry,
  splitIds,
  version,
  evalOrder,
  setCurrentTab,
}) => {
  const navigate = useNavigate();
  if (isError) {
    return (
      <SummaryReadError label="Human review" error={error} onRetry={onRetry} />
    );
  }
  if (isLoading) return <AnnotationCardLoading />;
  if (!summary)
    return <SummaryReadError label="Human review" onRetry={onRetry} />;
  // annotation-summary answers labels, annotators and a header. The reviewed
  // rows, the queue and judge vs human show only when it sends them too.
  const review = summary.review ?? {};
  const header = summary.header ?? {};
  const queue = review.queue;
  const total = review.total_rows;
  const reviewed = review.reviewed_rows;
  const share =
    total > 0 && reviewed != null ? Math.round((reviewed / total) * 100) : null;
  const pairs = summary.judge_agreement;

  return (
    <Stack gap={2}>
      <Box
        sx={{
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
          bgcolor: "background.paper",
          px: 2,
          py: 1.5,
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          gap={3}
          flexWrap="wrap"
          divider={<Divider orientation="vertical" flexItem />}
        >
          {reviewed != null && (
            <Stat
              label="Reviewed rows"
              value={`${num(reviewed, 0)} / ${num(total, 0)}`}
              sub={share == null ? null : `(${share}%)`}
              tip="Distinct rows in view with at least one human annotation. Counts are shown only when supplied by the summary. Label coverage is a different measure."
            />
          )}
          {reviewed == null && header.dataset_coverage != null && (
            <Stat
              label="Dataset coverage"
              value={`${num(header.dataset_coverage, 1)}%`}
              tip="Share of the rows in view that have a value for every label used on this dataset."
            />
          )}
          <Stat
            label="Overall agreement"
            value={num(header.overall_agreement)}
            tip="Legacy aggregate of label-specific agreement measures. This is not an exact same-answer agreement rate; measures can differ by label type. Missing evidence is unavailable, not zero."
          />
          <Stat
            label="Reviewers"
            value={num(review.annotators ?? summary.annotators?.length, 0)}
            tip="Distinct people who annotated at least one row in view."
          />
          {queue && (
            <Stack gap={0.25}>
              <Typography typography="s3" color="text.secondary">
                Queue
              </Typography>
              <Stack direction="row" gap={1} alignItems="baseline">
                <Typography typography="s1" fontWeight={600}>
                  {queue.name}
                </Typography>
                {queue.pending != null && (
                  <Typography
                    typography="s2"
                    color="text.secondary"
                    sx={tabular}
                  >
                    {queue.pending} pending
                  </Typography>
                )}
                <Link
                  component={RouterLink}
                  to={paths.dashboard.annotations.queueDetail(queue.id)}
                  underline="hover"
                  typography="s2"
                  fontWeight={500}
                >
                  Open queue
                </Link>
              </Stack>
            </Stack>
          )}
          <Box sx={{ flex: 1 }} />
          {queue && (
            <Stack gap={0.5} alignItems="flex-end">
              <CustomTooltip
                show
                size="small"
                placement="top"
                title={
                  queue.pending == null
                    ? "Open the review page"
                    : `Open the review page at the next of ${queue.pending} pending rows`
                }
              >
                <Button
                  variant="contained"
                  color="primary"
                  size="small"
                  onClick={() =>
                    navigate(paths.dashboard.annotations.annotate(queue.id))
                  }
                  startIcon={
                    <Iconify icon="solar:user-check-linear" width={14} />
                  }
                >
                  {queue.pending
                    ? `Review ${queue.pending} pending`
                    : "Open the review queue"}
                </Button>
              </CustomTooltip>
              {queue.total > 0 && queue.completed != null ? (
                <CustomTooltip
                  show
                  size="small"
                  placement="bottom"
                  title={`${queue.completed} of ${queue.total} rows done in “${queue.name}”`}
                >
                  <Stack direction="row" alignItems="center" gap={1}>
                    <LinearProgress
                      variant="determinate"
                      value={(queue.completed / queue.total) * 100}
                      sx={{ width: 120, height: 6, borderRadius: 3 }}
                    />
                    <Typography
                      typography="s3"
                      color="text.secondary"
                      sx={tabular}
                    >
                      {fmtPct(queue.completed / queue.total, { dp: 0 })}
                    </Typography>
                  </Stack>
                </CustomTooltip>
              ) : null}
            </Stack>
          )}
        </Stack>
      </Box>

      {pairs?.length > 0 && (
        <JudgeHumanMatrix
          pairs={pairs}
          datasetId={datasetId}
          version={version}
          evalOrder={evalOrder}
        />
      )}
      {pairs?.length === 0 && (
        <Typography typography="s2" color="text.secondary">
          No rows have both an eval score and a positive/negative human label
          yet.
        </Typography>
      )}

      <AnnotationCard
        datasetId={datasetId}
        setCurrentTab={setCurrentTab}
        summary={summary}
        splitIds={splitIds}
        version={version}
        showHeader={false}
        hideEmpty={pairs?.length > 0}
      />
    </Stack>
  );
};

HumanReviewTab.propTypes = {
  datasetId: PropTypes.string,
  summary: PropTypes.object,
  isLoading: PropTypes.bool,
  isError: PropTypes.bool,
  error: PropTypes.object,
  onRetry: PropTypes.func,
  splitIds: PropTypes.array,
  version: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  evalOrder: PropTypes.array,
  setCurrentTab: PropTypes.func,
};

export default HumanReviewTab;
