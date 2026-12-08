import React, { useId } from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Box, ButtonBase, Chip, Typography } from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import StatusBadge from "src/components/status-badge";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { isLiveRun } from "src/sections/projects/LLMTracing/InstantEval/useInstantEval";
import { formatAgo } from "src/sections/projects/LLMTracing/InstantEval/instantEvalUnits";
import {
  recentAnswer,
  recentQuestionText,
  recentRunLink,
  useRecentQuestions,
} from "./recentQuestions.js";

// The Ask pick page's "Recent questions": each project's latest questions,
// so the page is useful before a project is picked. A row opens its run.

// A wide card fits the question, project, answer and age on one line.
const WIDE_CARD = "@container (min-width: 640px)";
const COLUMNS = "minmax(0, 1fr) auto 160px 96px";
const NUMBER = { fontVariantNumeric: "tabular-nums" };

function RecentRow({ run }) {
  const question = recentQuestionText(run);
  const live = isLiveRun(run);
  return (
    <ButtonBase
      component={RouterLink}
      to={recentRunLink(run)}
      sx={{
        width: "100%",
        display: "grid",
        gridTemplateColumns: "minmax(0, 1fr) auto auto",
        py: 1,
        [WIDE_CARD]: { gridTemplateColumns: COLUMNS, py: 0 },
        alignItems: "center",
        gap: 1.5,
        minHeight: 40,
        px: 2,
        borderTop: "1px solid",
        borderColor: "divider",
        textAlign: "left",
        color: "text.primary",
        textDecoration: "none",
        "&:hover": { bgcolor: "action.hover" },
        "&.Mui-focusVisible": {
          outline: (t) => `2px solid ${t.palette.border.focus}`,
          outlineOffset: -2,
        },
      }}
    >
      <Typography
        variant="s1"
        component="span"
        noWrap
        title={question}
        sx={{
          display: "block",
          fontWeight: 500,
          gridColumn: "1 / -1",
          [WIDE_CARD]: { gridColumn: "auto" },
        }}
      >
        {question}
      </Typography>
      <Chip
        size="small"
        variant="outlined"
        label={run.projectName}
        title={run.projectName}
        sx={{
          justifySelf: "start",
          maxWidth: "100%",
          [WIDE_CARD]: { maxWidth: 160 },
        }}
      />
      <Typography
        variant="s1"
        component="span"
        noWrap
        sx={{
          display: "block",
          color: "text.secondary",
          textAlign: "right",
          ...NUMBER,
        }}
      >
        {recentAnswer(run)}
      </Typography>
      <Box sx={{ display: "flex", justifyContent: "flex-end", minWidth: 0 }}>
        {live ? (
          <StatusBadge
            status="running"
            label="Running"
            variant="dot"
            title="Still being answered"
          />
        ) : (
          <Typography
            variant="s1"
            component="span"
            noWrap
            sx={{ color: "text.tertiary", ...NUMBER }}
          >
            {formatAgo(run.createdAt)}
          </Typography>
        )}
      </Box>
    </ButtonBase>
  );
}

RecentRow.propTypes = {
  run: PropTypes.shape({
    taskId: PropTypes.string.isRequired,
    projectId: PropTypes.string.isRequired,
    projectName: PropTypes.string,
    unit: PropTypes.string,
    createdAt: PropTypes.string,
    items: PropTypes.array.isRequired,
  }).isRequired,
};

function Title({ id }) {
  return (
    <Typography
      id={id}
      variant="m3"
      component="h3"
      sx={{ fontWeight: 600, color: "text.primary" }}
    >
      Recent questions
    </Typography>
  );
}

Title.propTypes = { id: PropTypes.string.isRequired };

function Body({ titleId, recent }) {
  if (recent.isLoading) {
    return (
      <ContentSkeleton
        rows={2}
        label="Loading recent questions"
        sx={{ px: 2 }}
      />
    );
  }
  if (recent.isError) {
    return (
      <ErrorState
        title="Could not load recent questions"
        onRetry={() => recent.refetch()}
        sx={{ py: 3 }}
      />
    );
  }
  return (
    <Box
      component="ul"
      aria-labelledby={titleId}
      sx={{ listStyle: "none", m: 0, p: 0 }}
    >
      {recent.runs.map((run) => (
        <Box component="li" key={run.taskId} sx={{ display: "flex" }}>
          <RecentRow run={run} />
        </Box>
      ))}
    </Box>
  );
}

Body.propTypes = {
  titleId: PropTypes.string.isRequired,
  recent: PropTypes.object.isRequired,
};

export default function RecentQuestions() {
  const titleId = useId();
  // Read only once Instant eval is known to be on: a denied read would pop
  // the upgrade notice for a card the viewer never asked for.
  const { allowed } = useFeatureAllowed(CAPABILITY.INSTANT_EVAL);
  const recent = useRecentQuestions({ enabled: allowed });
  if (!allowed || recent.hidden) return null;

  const empty = !recent.isLoading && !recent.isError && !recent.runs.length;
  if (empty) {
    // Nothing asked yet: one line, not an empty card.
    return (
      <Box
        component="section"
        aria-labelledby={titleId}
        sx={{
          mt: 3,
          px: 2,
          py: 1.5,
          display: "flex",
          alignItems: "baseline",
          gap: 1.5,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 1,
        }}
      >
        <Title id={titleId} />
        <Typography
          variant="s1"
          component="p"
          sx={{ m: 0, color: "text.secondary" }}
        >
          No questions asked yet
        </Typography>
      </Box>
    );
  }
  return (
    <Box
      component="section"
      aria-labelledby={titleId}
      sx={{
        mt: 3,
        containerType: "inline-size",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        overflow: "hidden",
      }}
    >
      <Box sx={{ px: 2, pt: 1.5, pb: 1 }}>
        <Title id={titleId} />
      </Box>
      <Body titleId={titleId} recent={recent} />
    </Box>
  );
}
