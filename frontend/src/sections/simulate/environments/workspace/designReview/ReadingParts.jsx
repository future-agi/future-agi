import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { Box, Stack, Typography } from "@mui/material";
import { ROW_HEIGHT } from "src/theme/sizes";
import ReviewSection from "./ReviewSection";
import { Spinner } from "./BuildStrip";
import { REVIEW_COPY, clockWords } from "./designReview.constants";

const SECTIONS = [
  REVIEW_COPY.recordsAndTools,
  REVIEW_COPY.rules,
  REVIEW_COPY.useCases,
];

export function ReadingValue({ text = REVIEW_COPY.readingValue }) {
  return (
    <Stack direction="row" alignItems="center" spacing={1}>
      <Spinner />
      <Typography sx={{ typography: "s1", color: "text.tertiary" }}>
        {text}
      </Typography>
    </Stack>
  );
}

ReadingValue.propTypes = { text: PropTypes.string };

export function ReadingSubtitle({ since = null, agent, files }) {
  const [mounted] = useState(() => Date.now());
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const parsed = since ? Date.parse(since) : NaN;
  const started = Number.isNaN(parsed) ? mounted : Math.min(parsed, now);
  return (
    <Typography
      role="status"
      sx={{ typography: "s1", color: "text.tertiary", mt: 0.25 }}
    >
      {REVIEW_COPY.readingSubtitle({
        agent,
        files,
        elapsed: clockWords(now - started),
      })}
    </Typography>
  );
}

ReadingSubtitle.propTypes = {
  since: PropTypes.string,
  agent: PropTypes.bool,
  files: PropTypes.number,
};

export function ReadingSections({ text }) {
  return (
    <Box sx={{ mt: 2 }} data-testid="design-reading">
      {SECTIONS.map((label) => (
        <ReviewSection key={label} label={label} countText="">
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{ px: 1.5, minHeight: ROW_HEIGHT.default }}
          >
            <Spinner />
            <Typography sx={{ typography: "s1", color: "text.tertiary" }}>
              {text}
            </Typography>
          </Stack>
        </ReviewSection>
      ))}
    </Box>
  );
}

ReadingSections.propTypes = { text: PropTypes.string.isRequired };
