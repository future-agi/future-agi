import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { Box, Stack, Typography } from "@mui/material";
import ContentSkeleton from "src/components/content-skeleton";
import ReviewSection from "./ReviewSection";
import { Spinner } from "./BuildStrip";
import { REVIEW_COPY, elapsedWords } from "./designReview.constants";

const SECTIONS = [
  REVIEW_COPY.recordsAndTools,
  REVIEW_COPY.rules,
  REVIEW_COPY.useCases,
];

export default function ReadingDesign({ since = null }) {
  const [mounted] = useState(() => Date.now());
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);
  const parsed = since ? Date.parse(since) : NaN;
  const started = Number.isNaN(parsed) ? mounted : Math.min(parsed, now);
  return (
    <Box sx={{ mt: 3 }} data-testid="design-reading">
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ pb: 1, borderBottom: "1px solid", borderColor: "divider" }}
      >
        <Typography sx={{ typography: "m3", fontWeight: 500 }}>
          {REVIEW_COPY.design}
        </Typography>
        <Spinner />
        <Typography
          role="status"
          sx={{ typography: "s1", color: "text.secondary" }}
        >
          {REVIEW_COPY.readingDesignFor(elapsedWords(now - started))}
        </Typography>
      </Stack>
      {SECTIONS.map((label) => (
        <ReviewSection key={label} label={label} countText="">
          <ContentSkeleton rows={2} label={`${label} loading`} />
        </ReviewSection>
      ))}
    </Box>
  );
}

ReadingDesign.propTypes = {
  since: PropTypes.string,
};
