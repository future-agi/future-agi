import PropTypes from "prop-types";
import {
  Box,
  Collapse,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import usePrefersReducedMotion from "../../../components/usePrefersReducedMotion";
import { RL_COMPARE_COPY, pct, pts } from "../rl.constants";

const COPY = RL_COMPARE_COPY;
const bar = { bgcolor: "divider" };
const ROWS = [
  { key: "training", rate: "trainingRate", label: COPY.scores.training },
  { key: "held_out", rate: "heldOutRate", label: COPY.scores.heldOut },
];
const grid = {
  display: "grid",
  gridTemplateColumns: "120px auto 1fr",
  columnGap: 2,
  rowGap: 0.5,
  alignItems: "center",
};

function Side({ rate }) {
  return rate == null ? (
    <Box component="span" sx={{ color: "text.tertiary" }}>
      {COPY.notScored}
    </Box>
  ) : (
    pct(rate)
  );
}
Side.propTypes = { rate: PropTypes.number };

const NOT_ENOUGH = "not enough to tell";
const SMALLEST_CALLED_CHANGE = 0.1;
const FEWEST_SCORES_CALLED = 3;
const verdictKey = ({ delta, verdict, fewestScored }) =>
  verdict === NOT_ENOUGH &&
  delta != null &&
  Math.abs(delta) < SMALLEST_CALLED_CHANGE &&
  fewestScored >= FEWEST_SCORES_CALLED
    ? "changeTooSmall"
    : verdict;

// A row's change: "+N pts" coloured by the API's call (green improved, red worse), or
// "not enough to tell" when that is the call or there is no change to show.
function Change({ delta = null, verdict = null, fewestScored }) {
  if (delta == null || verdict === NOT_ENOUGH) {
    return (
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        {verdictKey({ delta, verdict, fewestScored }) === "changeTooSmall"
          ? COPY.changeTooSmall
          : COPY.notEnough}
      </Typography>
    );
  }
  const color =
    verdict === "improved"
      ? "status.success.fg"
      : verdict === "worse"
        ? "status.danger.fg"
        : "text.primary";
  return (
    <Typography
      sx={{
        typography: "s2",
        fontWeight: "fontWeightSemiBold",
        fontVariantNumeric: "tabular-nums",
        color,
      }}
    >
      {pts(Math.round(delta * 100))}
    </Typography>
  );
}
Change.propTypes = {
  delta: PropTypes.number,
  verdict: PropTypes.string,
  fewestScored: PropTypes.number,
};

const frame = {
  border: 1,
  borderColor: "divider",
  borderRadius: "8px",
  px: 2,
  py: 1.25,
};

// The training and held-out score, each baseline to latest. The training row always shows
// compare/'s training change; the held-out row shows the headline's when its basis is
// held-out (both ends scored), else none. A side with no score reads Not scored. The line
// on top is the held-out call on that basis, else the training call.
export default function RlCompareScores({ data = null }) {
  const reduceMotion = usePrefersReducedMotion();
  if (!data) {
    return (
      <Stack spacing={1} sx={frame} data-testid="rl-compare-scores-skeleton">
        <Typography sx={{ typography: "s1" }}>
          <Skeleton variant="text" width={360} sx={bar} />
        </Typography>
        <Box sx={grid}>
          {ROWS.map(({ key, label }) => [
            <Typography
              key={key}
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              {label}
            </Typography>,
            <Typography key={`${key}-rates`} sx={{ typography: "s2" }}>
              <Skeleton variant="text" width={84} sx={bar} />
            </Typography>,
            <Typography key={`${key}-change`} sx={{ typography: "s2" }}>
              <Skeleton variant="text" width={56} sx={bar} />
            </Typography>,
          ])}
        </Box>
      </Stack>
    );
  }

  const base = data.runs[0];
  const latest = data.runs.at(-1);
  const pair = `${base?.name ?? base?.id} → ${latest?.name ?? latest?.id}`;
  const { headline } = data;
  // The headline is on "held_out" or "training"; any other basis gets no verdict line.
  const onHeldOut = headline.basis === "held_out";
  const changes = {
    training: headline.training,
    held_out: onHeldOut ? headline : null,
  };
  const line = onHeldOut
    ? COPY.verdicts.heldOut[verdictKey(headline)]
    : headline.basis === "training"
      ? COPY.verdicts.training[verdictKey(headline.training)]
      : null;
  return (
    <Stack spacing={1} sx={frame}>
      {line && (
        <Typography sx={{ typography: "s1", fontWeight: "fontWeightSemiBold" }}>
          {line}
        </Typography>
      )}
      <Box>
        <Box sx={grid}>
          {ROWS.map(({ key, rate, label }) => [
            <Typography
              key={key}
              sx={{ typography: "s2", color: "text.secondary" }}
            >
              {label}
            </Typography>,
            <Tooltip key={`${key}-rates`} arrow title={pair}>
              <Typography
                sx={{
                  typography: "s2",
                  fontVariantNumeric: "tabular-nums",
                  whiteSpace: "nowrap",
                }}
              >
                <Side rate={base?.[rate]} />
                {" → "}
                <Side rate={latest?.[rate]} />
              </Typography>
            </Tooltip>,
            changes[key] ? (
              <Change
                key={`${key}-change`}
                delta={changes[key].delta}
                verdict={changes[key].verdict}
                fewestScored={changes[key].fewestScored}
              />
            ) : (
              <Box key={`${key}-change`} />
            ),
          ])}
        </Box>
        <Collapse
          appear
          in={data.rewardVersionsDiffer}
          timeout={reduceMotion ? 0 : "auto"}
          unmountOnExit
        >
          <Typography sx={{ typography: "s2", color: "text.secondary", pt: 1 }}>
            {COPY.rewardVersionsDiffer}
          </Typography>
        </Collapse>
      </Box>
    </Stack>
  );
}

RlCompareScores.propTypes = {
  // compare/'s answer; null while it loads.
  data: PropTypes.shape({
    runs: PropTypes.array.isRequired,
    rewardVersionsDiffer: PropTypes.bool.isRequired,
    headline: PropTypes.shape({
      basis: PropTypes.string,
      delta: PropTypes.number,
      verdict: PropTypes.string,
      training: PropTypes.shape({
        delta: PropTypes.number,
        verdict: PropTypes.string,
        fewestScored: PropTypes.number,
      }).isRequired,
    }).isRequired,
  }),
};
