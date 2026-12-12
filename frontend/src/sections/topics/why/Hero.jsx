import React, { useMemo } from "react";
import PropTypes from "prop-types";
import {
  Box,
  IconButton,
  Stack,
  Tooltip,
  Typography,
  useMediaQuery,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { ChangeSignals, observedHeadline } from "./ChangeJourney";
import CheckedStrip from "./CheckedStrip";
import FactorBars from "./FactorBars";
import ForkChart from "./ForkChart";
import NumberTiles from "./NumberTiles";
import {
  causeHeadline,
  confidenceLine,
  costFactorsModel,
  familyWord,
  headlineOf,
  oddsTiles,
  shownChecks,
  waterfallModel,
} from "./whyApi";

// The answer, above the fold: which kind of change it was, the headline (the
// cause and the share of the change it explains), the Checked strip, the
// chart and the two "how sure" numbers, beside the cost split when changes
// that landed together moved cost. How sure we are, in a word and why, the
// cause's points, the verdict's sentence and the checks behind it sit in
// the headline's ⓘ, not on the page. The cause's points are written as the
// waterfall's bar and the cause row write them, so all three read the same
// string.

const CHECK_MARK = { pass: "Passed", fail: "Failed" };

function HowWeKnow({ verdict, sure, points, checks }) {
  return (
    <Stack gap={0.75} sx={{ maxWidth: 340 }} data-testid="why-how-we-know">
      {sure && (
        <Typography variant="s1" sx={{ fontWeight: 600 }}>
          {sure}
        </Typography>
      )}
      {points && (
        <Typography variant="s1" data-testid="why-points">
          {points}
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
  points: PropTypes.string,
  checks: PropTypes.array.isRequired,
};

export default function Hero({
  explanation,
  sources,
  worse = null,
  marked = false,
  openLane = null,
  onOpenChip,
  transition,
  onTransition,
  releases,
}) {
  const wide = useMediaQuery("(min-width: 1800px)");
  const saved = explanation?.result;
  const result = saved ?? {};
  const verdict = result.verdict ?? null;
  const sure = confidenceLine(result, sources);
  const checks = shownChecks(result);
  const factors = costFactorsModel(explanation);
  // The same model the waterfall draws, so the cause's points match it.
  const model = useMemo(() => waterfallModel(saved), [saved]);
  const headline = headlineOf(result);
  const journey = result?.change_journey?.transitions ?? [];
  const annotated =
    journey.length > 0 && journey.some((s) => s.changes?.length > 0);
  const noAttribution =
    annotated &&
    (!verdict?.kind || ["unknown", "timing"].includes(verdict.kind));
  // The cause's points as the bar and the row write them: in the ⓘ, or in
  // the headline itself when it is not split into a share and points.
  const points = causeHeadline(headline.points, model);
  const title = headline.points
    ? headline.text
    : causeHeadline(headline.text, model);
  const family = familyWord(result);
  const checksRow = (
    <CheckedStrip
      sources={sources}
      worse={worse}
      openLane={openLane}
      onOpen={onOpenChip}
    />
  );
  return (
    <Box
      component="section"
      aria-label="The answer"
      sx={{ pb: 3, borderBottom: "1px solid", borderColor: "divider" }}
    >
      {family && (
        <Typography
          variant="s3"
          component="p"
          data-testid="why-family"
          sx={{ color: "text.tertiary", mb: 0.5 }}
        >
          {family}
        </Typography>
      )}
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        gap={0.5}
        data-testid="why-headline"
      >
        <Typography
          variant="s1"
          component="h3"
          sx={{ fontWeight: 600, overflowWrap: "anywhere" }}
        >
          {noAttribution ? observedHeadline(journey) : title}
        </Typography>
        <Tooltip
          title={
            <HowWeKnow
              verdict={verdict}
              sure={sure}
              points={points}
              checks={checks}
            />
          }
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
        {noAttribution ? (
          <ChangeSignals step={journey[0]}>{checksRow}</ChangeSignals>
        ) : (
          checksRow
        )}
      </Box>
      <Box sx={{ mt: 1, minWidth: 0 }}>
        <ForkChart
          height={wide ? 320 : 252}
          result={result}
          transition={transition}
          onTransition={onTransition}
          worse={worse}
          bucket={explanation?.request?.window?.bucket ?? null}
          metric={explanation?.request?.metric ?? null}
          marked={marked}
          releases={releases}
        />
      </Box>
      {factors ? (
        // Changes that landed together on cost: the cost split and the
        // number tiles share one row.
        <Stack
          direction="row"
          alignItems="flex-start"
          flexWrap="wrap"
          gap={3}
          sx={{ mt: 2 }}
        >
          <FactorBars model={factors} />
          {oddsTiles(result).length > 0 && (
            <Box sx={{ flex: "1 1 280px", minWidth: 0, maxWidth: 432 }}>
              <NumberTiles result={result} />
            </Box>
          )}
        </Stack>
      ) : (
        <NumberTiles result={result} />
      )}
    </Box>
  );
}

Hero.propTypes = {
  transition: PropTypes.number,
  onTransition: PropTypes.func,
  /** The explanation: `{ request, result }`. */
  explanation: PropTypes.object,
  /** stripSources(result). */
  sources: PropTypes.array.isRequired,
  /** true for a change for the worse, false for the better, null if neither. */
  worse: PropTypes.bool,
  /** Whether the change is marked as expected. */
  marked: PropTypes.bool,
  /** The lane whose popover is open, if any. */
  openLane: PropTypes.string,
  onOpenChip: PropTypes.func,
  /** The project's releases in the window, drawn on the chart. */
  releases: PropTypes.array,
};
