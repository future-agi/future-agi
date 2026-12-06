import React, { useMemo } from "react";
import PropTypes from "prop-types";
import { Box, IconButton, Stack, Tooltip, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CheckedStrip from "./CheckedStrip";
import ForkChart from "./ForkChart";
import NumberTiles from "./NumberTiles";
import {
  causeHeadline,
  confidenceLine,
  shownChecks,
  waterfallModel,
} from "./whyApi";

// The answer, above the fold: the headline (the cause and its points), the
// Checked strip, the chart and the two "how sure" numbers. The headline
// writes the cause's points as the waterfall's bar and the cause row do,
// so all three read the same string. How sure we are, in a word and why,
// the verdict's sentence and the checks behind it sit in the headline's ⓘ,
// not on the page.

const CHECK_MARK = { pass: "Passed", fail: "Failed" };

function HowWeKnow({ verdict, sure, checks }) {
  return (
    <Stack gap={0.75} sx={{ maxWidth: 340 }} data-testid="why-how-we-know">
      {sure && (
        <Typography variant="s1" sx={{ fontWeight: 600 }}>
          {sure}
        </Typography>
      )}
      {verdict?.sentence && (
        <Typography variant="s1">{verdict.sentence}</Typography>
      )}
      {checks.map((check) => (
        <Typography key={check.id ?? check.label} variant="s3">
          {[check.label, CHECK_MARK[check.state], check.text]
            .filter(Boolean)
            .join(" · ")}
        </Typography>
      ))}
    </Stack>
  );
}

HowWeKnow.propTypes = {
  verdict: PropTypes.object,
  sure: PropTypes.string,
  checks: PropTypes.array.isRequired,
};

export default function Hero({
  explanation,
  sources,
  worse = null,
  openLane = null,
  onOpenChip,
}) {
  const saved = explanation?.result;
  const result = saved ?? {};
  const verdict = result.verdict ?? null;
  const sure = confidenceLine(result, sources);
  const checks = shownChecks(result);
  // The same model the waterfall draws, so the cause's points match it.
  const model = useMemo(() => waterfallModel(saved), [saved]);
  // A completed snapshot is final, so a missing headline is not "yet".
  const headline =
    typeof verdict?.headline === "string" && verdict.headline.trim()
      ? causeHeadline(verdict.headline, model)
      : "No verdict";
  return (
    <Box component="section" aria-label="The answer">
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        gap={0.5}
        data-testid="why-headline"
      >
        <Typography variant="m1" component="h3">
          {headline}
        </Typography>
        <Tooltip
          title={<HowWeKnow verdict={verdict} sure={sure} checks={checks} />}
          describeChild
          arrow
        >
          <IconButton
            size="small"
            aria-label="How we know"
            sx={{ color: "text.disabled" }}
          >
            <Iconify icon="solar:info-circle-linear" width={14} />
          </IconButton>
        </Tooltip>
      </Stack>
      <Box sx={{ mt: 1 }} data-testid="why-strip">
        <CheckedStrip
          sources={sources}
          worse={worse}
          openLane={openLane}
          onOpen={onOpenChip}
        />
      </Box>
      <Box sx={{ mt: 2 }}>
        <ForkChart result={result} worse={worse} />
      </Box>
      <Box sx={{ mt: 2 }}>
        <NumberTiles result={result} />
      </Box>
    </Box>
  );
}

Hero.propTypes = {
  /** The explanation: `{ request, result }`. */
  explanation: PropTypes.object,
  /** stripSources(result). */
  sources: PropTypes.array.isRequired,
  /** true for a change for the worse, false for the better, null if neither. */
  worse: PropTypes.bool,
  /** The lane whose popover is open, if any. */
  openLane: PropTypes.string,
  onOpenChip: PropTypes.func,
};
