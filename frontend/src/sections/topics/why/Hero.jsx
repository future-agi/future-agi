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
import CheckedStrip from "./CheckedStrip";
import FactorBars from "./FactorBars";
import ForkChart from "./ForkChart";
import MixBar from "./MixBar";
import NumberTiles from "./NumberTiles";
import PartialNote from "./PartialNote";
import { RulersLegend } from "./Rescore";
import { useRecentChanges } from "./whatChanged";
import { rescoreModel, rescoredResult } from "./whyRescore";
import {
  causeHeadline,
  chanceChangeOf,
  checkedFooter,
  confidenceLine,
  costFactorsModel,
  headlineOf,
  howChecks,
  mixModel,
  oddsTiles,
  undrawnNote,
  verdictSentence,
  waterfallModel,
} from "./whyApi";

// The answer, above the fold: the headline (the cause and the share of the
// change it explains) with the answer's actions on the same row, the
// Checked strip, the chart and the two "how sure" numbers, beside the cost
// split when changes that landed together moved cost. No line above the
// headline names the kind of change: the list's cards carry that. How sure
// we are, in a word and why, the cause's points, the verdict's sentence and
// the checks behind it (a tick, a cross or an empty circle each), then how
// much the run read, sit in the headline's ⓘ, not on the page. The cause's
// points are written as the waterfall's bar and the cause row write them,
// so all three read the same string.

const CHECK_MARK = {
  pass: { word: "Passed", icon: "solar:check-circle-linear" },
  fail: { word: "Failed", icon: "solar:close-circle-linear" },
  not_run: { word: "Not run yet", icon: "solar:circle-linear" },
};

// A check's mark: a tick, a cross, or an empty circle for one not run yet.
// Its word is its name for a screen reader.
function CheckMark({ state }) {
  const mark = CHECK_MARK[state] ?? CHECK_MARK.not_run;
  return (
    <Box
      component="span"
      role="img"
      aria-label={mark.word}
      data-state={state}
      sx={{
        display: "inline-flex",
        flexShrink: 0,
        mt: "1px",
        color: state === "not_run" ? "text.disabled" : "text.secondary",
      }}
    >
      <Iconify icon={mark.icon} width={13} aria-hidden />
    </Box>
  );
}

CheckMark.propTypes = { state: PropTypes.string.isRequired };

function HowWeKnow({ sentence, sure, points, checks, footer }) {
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
      {sentence && <Typography variant="s1">{sentence}</Typography>}
      {checks.length > 0 && (
        <Stack gap={0.5} data-testid="why-check-rows">
          {checks.map((check) => (
            <Stack
              key={check.id ?? check.label}
              direction="row"
              alignItems="flex-start"
              gap={0.75}
              data-testid="why-check-row"
            >
              <CheckMark state={check.state} />
              <Typography variant="s3">
                <Box component="span" sx={{ fontWeight: 500 }}>
                  {check.label}
                </Box>
                {check.text ? ` · ${check.text}` : ""}
              </Typography>
            </Stack>
          ))}
        </Stack>
      )}
      {footer && (
        <Typography
          variant="s3"
          data-testid="why-checked-footer"
          sx={{ color: "text.secondary" }}
        >
          {footer}
        </Typography>
      )}
    </Stack>
  );
}

HowWeKnow.propTypes = {
  sentence: PropTypes.string,
  sure: PropTypes.string,
  points: PropTypes.string,
  checks: PropTypes.array.isRequired,
  footer: PropTypes.string,
};

export default function Hero({
  explanation,
  sources,
  worse = null,
  tone = worse,
  marked = false,
  openLane = null,
  onOpenChip,
  onFocusLead,
  transition,
  onTransition,
  releases,
  changesOf = null,
  actions = null,
  voice = false,
}) {
  const wide = useMediaQuery("(min-width: 1800px)");
  // The project's changes of the last two weeks, read once an answer shows.
  const recent = useRecentChanges(changesOf, { enabled: Boolean(changesOf) });
  const saved = explanation?.result;
  const result = saved ?? {};
  // Two stretches of days with no real change between them: why it is not
  // called one stands on the page, as the title still shows their numbers.
  const sentence = verdictSentence(explanation);
  const told = chanceChangeOf(saved) ? sentence : "";
  const undrawn = undrawnNote(explanation);
  // How sure and the checks as a finished re-score proves them.
  const proved = rescoredResult(explanation) ?? result;
  const sure = confidenceLine(proved, sources);
  const checks = howChecks(proved);
  const factors = costFactorsModel(explanation);
  // The same model the waterfall draws, so the cause's points match it.
  const model = useMemo(() => waterfallModel(saved), [saved]);
  const mix = mixModel(result, worse);
  // The verdict's own headline for every kind: a run that found no cause
  // says so ("Not sure yet · 2 changes fit by timing"), and never leads with
  // one change's rollout share, which the change history below shows.
  const headline = headlineOf(
    result,
    explanation?.request?.window?.bucket ?? null,
  );
  // The cause's points as the bar and the row write them: in the ⓘ, or in
  // the headline itself when it is not split into a share and points.
  const points = causeHeadline(headline.points, model);
  const title = headline.points
    ? headline.text
    : causeHeadline(headline.text, model);
  // Once the eval that changed was re-scored, the chart adds the design's
  // two rulers: the same sessions scored by both versions, faint and
  // dashed under what was reported.
  const rescored = rescoreModel(explanation);
  const rulers = rescored?.rulers?.length >= 2 ? rescored : null;
  return (
    <Box
      component="section"
      aria-label="The answer"
      sx={{ pb: 3, borderBottom: "1px solid", borderColor: "divider" }}
    >
      {/* The headline and the strip on the left; the answer's actions on
          the right of the same block. */}
      <Stack
        direction="row"
        alignItems="center"
        flexWrap="wrap"
        sx={{ columnGap: 2, rowGap: 1 }}
      >
        <Box sx={{ flex: "1 1 360px", minWidth: 0 }}>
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
              {title}
            </Typography>
            <Tooltip
              title={
                <HowWeKnow
                  sentence={told ? "" : sentence}
                  sure={sure}
                  points={points}
                  checks={checks}
                  footer={checkedFooter(explanation)}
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
                <Iconify icon="solar:info-circle-linear" width={13} />
              </IconButton>
            </Tooltip>
          </Stack>
          {told && (
            <Typography
              variant="s1"
              component="p"
              data-testid="why-not-real"
              sx={{ color: "text.secondary", mt: 0.5, maxWidth: 640 }}
            >
              {told}
            </Typography>
          )}
          {/* The strip is always at rest under the headline. */}
          <Box sx={{ mt: 1 }} data-testid="why-strip">
            <CheckedStrip
              sources={sources}
              worse={tone}
              openLane={openLane}
              onOpen={onOpenChip}
              onFocusLead={onFocusLead}
              voice={voice}
            />
          </Box>
        </Box>
        {actions && (
          <Box
            data-testid="why-hero-actions"
            sx={{ flexShrink: 0, ml: "auto", maxWidth: "100%" }}
          >
            {actions}
          </Box>
        )}
      </Stack>
      <Box sx={{ mt: 1, minWidth: 0 }}>
        <ForkChart
          height={wide ? 320 : 252}
          result={result}
          transition={transition}
          onTransition={onTransition}
          worse={tone}
          bucket={explanation?.request?.window?.bucket ?? null}
          metric={explanation?.request?.metric ?? null}
          marked={marked}
          releases={releases}
          recent={recent}
          onOpenRow={
            onFocusLead ? (eventId) => onFocusLead({ eventId }) : undefined
          }
          rulers={rulers}
        />
        {undrawn && (
          <Typography
            variant="s3"
            component="p"
            data-testid="why-undrawn"
            sx={{ m: 0, color: "text.tertiary" }}
          >
            {undrawn}
          </Typography>
        )}
        {/* Under "All changes (N)", at the marker row's right end: what its
            count leaves out, or why it has none. */}
        <PartialNote
          parts={recent.events ? recent.partial : []}
          short={recent.short}
          unread={recent.unread}
          data-testid="why-hero-partial"
          sx={{ textAlign: "right" }}
        />
        {rulers && <RulersLegend model={rulers} result={result} />}
        {/* A users verdict: the move split into new and same requests. */}
        {mix && (
          <MixBar
            model={mix}
            unit={model?.unit ?? ""}
            digits={model?.partDecimals ?? 1}
          />
        )}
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
          {oddsTiles(proved).length > 0 && (
            <Box sx={{ flex: "1 1 280px", minWidth: 0, maxWidth: 432 }}>
              <NumberTiles result={proved} />
            </Box>
          )}
        </Stack>
      ) : (
        // A finished re-score adds its sign test where the run had none.
        <NumberTiles result={proved} />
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
  /** The change's colour, as `worse`: null as well where nothing tested it. */
  tone: PropTypes.bool,
  /** Whether the change is marked as expected. */
  marked: PropTypes.bool,
  /** The lane whose popover is open, if any. */
  openLane: PropTypes.string,
  onOpenChip: PropTypes.func,
  /** (source) when a strip chip is double-clicked: jump to its row. */
  onFocusLead: PropTypes.func,
  /** The project's releases in the window, drawn on the chart. */
  releases: PropTypes.array,
  /**
   * The project whose changes of the last two weeks "All changes (N)"
   * lists, or null to list only the run's own.
   */
  changesOf: PropTypes.string,
  /**
   * The answer's actions (its one primary button, Mark as expected and the
   * ⋯ menu), on the right of the headline's row.
   */
  actions: PropTypes.node,
  /** A voice project: the strip names its model lane for speech too. */
  voice: PropTypes.bool,
};
