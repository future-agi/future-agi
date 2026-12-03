import PropTypes from "prop-types";
import { useState } from "react";
import { alpha } from "@mui/material/styles";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { useFixScenarioRows } from "src/api/simulate-environments/fixRuns";

import {
  ceilingCards,
  checksLine,
  describeChecks,
  headline,
  pct,
  provenOnTargetsOnly,
  verdictCards,
  verifiedHeldBackLabel,
  winnerOf,
} from "./fixRunView";
import CheckLine from "./CheckLine";
import { heldBackTally } from "./scenarioOutcomes";
import { BUILD_TONES } from "../../buildEnvironment/buildTones";

const num = { fontVariantNumeric: "tabular-nums" };
const line = { typography: "s3", color: "text.subtitle" };

// A rate card reads from → to, the gap in points; a cost or reply-time card
// comes already worded.
const cardValue = (card) => {
  // The gap's size; its note says which side did better.
  if (card.id === "gap") return `${Math.abs(card.value)} pts`;
  if (card.from != null) return `${card.from}% → ${card.to}%`;
  return card.value;
};

function Card({ card }) {
  const value = cardValue(card);
  return (
    <Box
      data-testid={`verdict-card-${card.id}`}
      sx={{ px: 2, py: 0.875, minWidth: 0 }}
    >
      <Typography noWrap sx={line}>
        {card.label}
      </Typography>
      <Stack direction="row" alignItems="baseline" spacing={1}>
        <Typography noWrap sx={{ typography: "s1", fontWeight: 600, ...num }}>
          {value}
        </Typography>
        {!!card.delta && (
          <Typography
            noWrap
            sx={{
              typography: "s3",
              fontWeight: 600,
              ...num,
              color: card.delta > 0 ? BUILD_TONES.green : BUILD_TONES.red,
            }}
          >
            {`${card.delta > 0 ? "▲" : "▼"} ${Math.abs(card.delta)} pts`}
          </Typography>
        )}
      </Stack>
      {/* A why that does not fit on one line reads in full on hover. */}
      <Tooltip arrow describeChild title={card.note} enterDelay={400}>
        <Typography noWrap sx={line}>
          {card.note}
        </Typography>
      </Tooltip>
    </Box>
  );
}
Card.propTypes = { card: PropTypes.object.isRequired };

function Checks({ tiers }) {
  const [all, setAll] = useState(false);
  const failed = tiers.filter((t) => t.status === "failed");
  return (
    <Box
      data-testid="verdict-checks"
      sx={{ borderTop: "1px solid", borderColor: "divider" }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ px: 2, py: 0.75, minWidth: 0 }}
      >
        <Iconify
          icon={
            failed.length
              ? "solar:close-circle-bold"
              : "solar:check-circle-linear"
          }
          width={14}
          sx={{
            color: failed.length ? BUILD_TONES.red : "text.secondary",
            flexShrink: 0,
          }}
        />
        <Typography
          noWrap
          sx={{ typography: "s2", fontWeight: 600, flexShrink: 0 }}
        >
          {checksLine(tiers)}
        </Typography>
        <Typography
          noWrap
          sx={{
            typography: "s2",
            color: BUILD_TONES.red,
            flex: 1,
            minWidth: 0,
          }}
        >
          {failed.map((t) => t.label || t.name).join(" · ")}
        </Typography>
        <Button
          size="small"
          onClick={() => setAll((o) => !o)}
          endIcon={
            <Iconify
              icon={
                all
                  ? "solar:alt-arrow-up-linear"
                  : "solar:alt-arrow-down-linear"
              }
              width={12}
            />
          }
          sx={{ color: "text.secondary", flexShrink: 0, minWidth: 0 }}
        >
          {all ? "Hide" : "Show all"}
        </Button>
      </Stack>
      {all && (
        <Box
          sx={{
            px: 2,
            pb: 1,
            pl: 4.25,
            display: "grid",
            gridTemplateColumns: { xs: "1fr", md: "repeat(2, minmax(0, 1fr))" },
            columnGap: 3,
            rowGap: 0.5,
          }}
        >
          {tiers.map((t) => (
            <Box key={t.name} sx={{ minWidth: 0 }}>
              <CheckLine check={t} variant="s2" noWrap />
              {/* A tier that holds several checks, such as each ceiling,
                  shows what each one verified. */}
              {(t.parts || []).map((part) => (
                <CheckLine
                  key={part.name}
                  check={part}
                  variant="s2"
                  noWrap
                  sx={{ pl: 2.75 }}
                />
              ))}
            </Box>
          ))}
        </Box>
      )}
    </Box>
  );
}
Checks.propTypes = { tiers: PropTypes.array.isRequired };

// What a reviewer must know before trusting the winner, in the server's words:
// the pull request lists the same sentences.
function Caveats({ caveats }) {
  if (!caveats.length) return null;
  return (
    <Box
      data-testid="verdict-caveats"
      sx={{ px: 2, py: 0.75, borderTop: "1px solid", borderColor: "divider" }}
    >
      {caveats.map((caveat) => (
        <Stack key={caveat} direction="row" spacing={1} alignItems="baseline">
          <Iconify
            icon="solar:danger-triangle-linear"
            width={14}
            sx={{
              color: BUILD_TONES.amber,
              flexShrink: 0,
              alignSelf: "center",
            }}
          />
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {caveat}
          </Typography>
        </Stack>
      ))}
    </Box>
  );
}
Caveats.propTypes = { caveats: PropTypes.arrayOf(PropTypes.string).isRequired };

// Platform evals the winner scores worse on than the base version. They are
// shown, never counted: the verdict stands on the scenarios' own checks.
function EvalWarnings({ warnings }) {
  const evals = warnings.length === 1 ? "eval" : "evals";
  return (
    <Box sx={{ borderTop: "1px solid", borderColor: "divider", px: 2, py: 1 }}>
      <Stack direction="row" spacing={1} alignItems="center">
        <Iconify
          icon="solar:danger-triangle-linear"
          width={14}
          sx={{ color: BUILD_TONES.amber, flexShrink: 0 }}
        />
        <Typography sx={{ typography: "s2", fontWeight: 600 }}>
          {`Does worse on ${warnings.length} platform ${evals} than the current version. The verdict does not count them.`}
        </Typography>
      </Stack>
      <Box
        sx={{
          pl: 2.75,
          pt: 0.5,
          display: "grid",
          gridTemplateColumns: "minmax(0, max-content) 1fr",
          columnGap: 2,
          rowGap: 0.25,
        }}
      >
        {warnings.map((w, i) => [
          <Typography key={`${i}-name`} noWrap sx={{ typography: "s2" }}>
            {w.name}
          </Typography>,
          <Typography
            key={`${i}-rate`}
            sx={{
              typography: "s2",
              color: "text.secondary",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {`${pct(w.pass_rate)}% vs ${pct(w.base_pass_rate)}% · ${w.trials} trials vs ${w.base_trials}`}
          </Typography>,
        ])}
      </Box>
    </Box>
  );
}
EvalWarnings.propTypes = { warnings: PropTypes.array.isRequired };

// How many held-back scenarios the winner fixed, scenario by scenario as on
// the Scenarios tab, for a fix held back on too few cases to call it proven.
function HeldBackTally({ fix, winner }) {
  const { before, after, isLoading, isError } = useFixScenarioRows(
    fix,
    winner.id,
  );
  // A run whose calls did not load would skew the count, so say nothing.
  if (isLoading || isError) return null;
  const { fixed, failing } = heldBackTally(
    before,
    after,
    fix.request?.held_back_scenario_keys || [],
  );
  if (!failing) return null;
  const scenarios = failing === 1 ? "scenario" : "scenarios";
  const minimum = fix.held_back_verified_min;
  return (
    <Typography
      sx={{
        px: 2,
        mt: -0.75,
        pb: 1,
        typography: "s2",
        color: "text.secondary",
      }}
    >
      {`Too few to tell · Fixed ${fixed} of ${failing} failing ${scenarios} it never saw`}
      {minimum == null ? "." : ` — it takes ${minimum} or more to tell.`}
    </Typography>
  );
}
HeldBackTally.propTypes = {
  fix: PropTypes.object.isRequired,
  winner: PropTypes.object.isRequired,
};

// The design's verdict block: the headline, the cards side by side, the checks
// on one line, then its caveats.
export default function FixVerdict({ fix }) {
  const winner = winnerOf(fix);
  const text = headline(fix);
  if (!winner || !text) return null;
  const cards = [...verdictCards(fix), ...ceilingCards(fix)];
  // Too few held back to call it verified, whatever the verdict says.
  const limited = !!fix.limited_validation;
  const provenOnTargets = provenOnTargetsOnly(fix);
  const verifiedLabel = verifiedHeldBackLabel(fix);
  return (
    <Box
      sx={{
        mb: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
        overflow: "hidden",
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ px: 2, py: 1 }}
      >
        {limited && (
          <Box
            component="span"
            sx={{
              flexShrink: 0,
              px: 0.75,
              py: 0.25,
              borderRadius: 0.5,
              typography: "s3",
              fontWeight: 600,
              color: BUILD_TONES.amber,
              bgcolor: alpha(BUILD_TONES.amber, 0.12),
            }}
          >
            Limited validation
          </Box>
        )}
        {!limited && verifiedLabel && (
          <StatusBadge
            status="passed"
            label={verifiedLabel}
            size="sm"
            data-testid="verified-held-back-badge"
          />
        )}
        <Typography
          sx={{ typography: "s1", fontWeight: 600, lineHeight: 1.45 }}
        >
          {text}
        </Typography>
      </Stack>
      {limited && <HeldBackTally fix={fix} winner={winner} />}
      {provenOnTargets && (
        <Typography
          sx={{
            px: 2,
            mt: -0.75,
            pb: 1,
            typography: "s2",
            color: "text.secondary",
          }}
        >
          Proven on the targets only
        </Typography>
      )}
      <Box
        data-testid="verdict-cards"
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "repeat(2, minmax(0, 1fr))",
            md: `repeat(${cards.length}, minmax(0, 1fr))`,
          },
          borderTop: "1px solid",
          borderColor: "divider",
          "& > *": {
            borderColor: "divider",
            borderStyle: "solid",
            borderWidth: 0,
          },
          "& > *:not(:first-of-type)": { borderLeftWidth: 1 },
        }}
      >
        {cards.map((card) => (
          <Card key={card.id} card={card} />
        ))}
      </Box>
      {winner.verdict.tiers?.length > 0 && (
        <Checks
          tiers={describeChecks(
            winner.verdict.tiers,
            fix.request,
            winner.verdict,
            winner.wording,
          )}
        />
      )}
      <Caveats caveats={winner.wording?.caveats || []} />
      {fix.eval_warnings?.length > 0 && (
        <EvalWarnings warnings={fix.eval_warnings} />
      )}
    </Box>
  );
}

FixVerdict.propTypes = { fix: PropTypes.object.isRequired };
