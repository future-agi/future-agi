import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { useFixScenarioRows } from "src/api/simulate-environments/fixRuns";

import {
  ceilingCards,
  checkIcon,
  checksLine,
  describeChecks,
  headline,
  heldBackCountOf,
  pct,
  provenOnTargetsOnly,
  resultSentence,
  verdictCards,
  verifiedHeldBackLabel,
  winnerOf,
} from "./fixRunView";
import { heldBackTally } from "./scenarioOutcomes";

const num = { fontVariantNumeric: "tabular-nums" };
const line = { typography: "s3", color: "text.subtitle" };

// A rate card reads from → to, the gap in points; a cost or reply-time card
// comes already worded.
const cardValue = (card) => {
  if (card.from != null) return `${card.from}% → ${card.to}%`;
  return card.value;
};

function Card({ card }) {
  const value = cardValue(card);
  // Two lines, the label and the value; a card's why reads on hover.
  return (
    <Tooltip arrow describeChild title={card.note || ""} enterDelay={400}>
      <Box
        data-testid={`verdict-card-${card.id}`}
        sx={{ px: 2, py: 0.875, minWidth: 0 }}
      >
        <Typography noWrap sx={line}>
          {card.label}
        </Typography>
        <Stack direction="row" alignItems="baseline" spacing={1}>
          <Typography
            noWrap
            sx={{
              typography: "s1",
              fontWeight: 600,
              ...num,
              // Works on new cases? answered No is a warning.
              ...(card.ok === false && { color: "status.warning.fg" }),
            }}
          >
            {value}
          </Typography>
          {!!card.delta && (
            <Typography
              noWrap
              sx={{
                typography: "s3",
                fontWeight: 600,
                ...num,
                color:
                  card.delta > 0 ? "status.success.fg" : "status.danger.fg",
              }}
            >
              {`${card.delta > 0 ? "↑" : "↓"} ${Math.abs(card.delta)} pts`}
            </Typography>
          )}
        </Stack>
      </Box>
    </Tooltip>
  );
}
Card.propTypes = { card: PropTypes.object.isRequired };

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
              color: "status.warning.fg",
              flexShrink: 0,
              alignSelf: "center",
            }}
          />
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>
            {caveat}
          </Typography>
        </Stack>
      ))}
    </Box>
  );
}
Caveats.propTypes = { caveats: PropTypes.arrayOf(PropTypes.string).isRequired };

// One check in the expanded list: icon, name and detail in fixed columns, so
// every row lines up and a long detail wraps under itself instead of truncating.
const ROW_COLUMNS = "14px 176px minmax(0, 1fr)";

function CheckRow({ check, nested = false }) {
  const status =
    check.status === "skipped"
      ? check.notRun
        ? `Not run: an earlier check failed (${check.notRunBecause})`
        : check.unknown || "Couldn't measure"
      : null;
  return (
    <Box
      data-check={
        check.status === "skipped"
          ? check.notRun
            ? "not-run"
            : "unmeasured"
          : check.status
      }
      sx={{
        display: "grid",
        gridTemplateColumns: ROW_COLUMNS,
        columnGap: 1,
        alignItems: "start",
        ...(nested && {
          pl: 2.75,
          gridTemplateColumns: "14px 154px minmax(0, 1fr)",
        }),
      }}
    >
      <Iconify
        icon={checkIcon(check)}
        width={14}
        sx={{
          mt: "2px",
          color:
            check.status === "failed" ? "status.danger.fg" : "text.secondary",
        }}
      />
      <Typography
        sx={{
          typography: "s1",
          fontWeight: nested ? 500 : 600,
          color: nested ? "text.secondary" : "text.primary",
        }}
      >
        {check.label || check.name}
      </Typography>
      <Typography sx={{ typography: "s1", color: "text.secondary" }}>
        {status && (
          <Box component="span" sx={{ fontWeight: 500, color: "text.primary" }}>
            {status}
          </Box>
        )}
        {status && !check.notRun && check.detail ? " · " : ""}
        {!check.notRun && check.detail && (
          <Box component="span">{check.detail}</Box>
        )}
      </Typography>
    </Box>
  );
}
CheckRow.propTypes = {
  check: PropTypes.object.isRequired,
  nested: PropTypes.bool,
};

// The caveats under the expanded checks: one heading, then each note on its own.
function Notes({ caveats }) {
  if (!caveats.length) return null;
  return (
    <Box
      data-testid="verdict-caveats"
      sx={{
        mx: 2,
        mb: 1.5,
        px: 1.5,
        py: 1,
        borderRadius: "6px",
        bgcolor: "background.neutral",
      }}
    >
      <Stack
        direction="row"
        spacing={0.75}
        alignItems="center"
        sx={{ mb: 0.5 }}
      >
        <Iconify
          icon="solar:danger-triangle-linear"
          width={14}
          sx={{ color: "status.warning.fg" }}
        />
        <Typography sx={{ typography: "s1", fontWeight: 600 }}>
          Notes
        </Typography>
      </Stack>
      <Stack component="ul" spacing={0.5} sx={{ m: 0, pl: 4 }}>
        {caveats.map((caveat) => (
          <Typography
            component="li"
            key={caveat}
            sx={{ typography: "s1", color: "text.secondary" }}
          >
            {caveat}
          </Typography>
        ))}
      </Stack>
    </Box>
  );
}
Notes.propTypes = { caveats: PropTypes.arrayOf(PropTypes.string).isRequired };

function Checks({ tiers, caveats }) {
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
            color: failed.length ? "status.danger.fg" : "text.secondary",
            flexShrink: 0,
          }}
        />
        <Typography
          noWrap
          sx={{ typography: "s1", fontWeight: 600, flexShrink: 0 }}
        >
          {checksLine(tiers)}
        </Typography>
        <Typography
          noWrap
          sx={{
            typography: "s1",
            color: "status.danger.fg",
            flex: 1,
            minWidth: 0,
          }}
        >
          {failed.map((t) => t.label || t.name).join(" · ")}
        </Typography>
        {caveats.length > 0 && (
          <Stack
            direction="row"
            alignItems="center"
            spacing={0.5}
            data-testid="verdict-caveat-count"
            sx={{ flexShrink: 0, color: "status.warning.fg" }}
          >
            <Iconify icon="solar:danger-triangle-linear" width={14} />
            <Typography noWrap sx={{ typography: "s1", fontWeight: 600 }}>
              {`${caveats.length} ${caveats.length === 1 ? "note" : "notes"}`}
            </Typography>
          </Stack>
        )}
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
        <Stack spacing={1} sx={{ px: 2, pt: 0.5, pb: 1.5 }}>
          {tiers.map((t) => (
            <Stack key={t.name} spacing={0.5}>
              <CheckRow check={t} />
              {/* A tier that holds several checks, such as each ceiling,
                  shows what each one verified. */}
              {(t.parts || []).map((part) => (
                <CheckRow key={part.name} check={part} nested />
              ))}
            </Stack>
          ))}
        </Stack>
      )}
      {all && <Notes caveats={caveats} />}
    </Box>
  );
}
Checks.propTypes = {
  tiers: PropTypes.array.isRequired,
  caveats: PropTypes.arrayOf(PropTypes.string).isRequired,
};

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
          sx={{ color: "status.warning.fg", flexShrink: 0 }}
        />
        <Typography sx={{ typography: "s1", fontWeight: 600 }}>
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
          <Typography key={`${i}-name`} noWrap sx={{ typography: "s1" }}>
            {w.name}
          </Typography>,
          <Typography
            key={`${i}-rate`}
            sx={{
              typography: "s1",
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
        typography: "s1",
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
  const heldCount = heldBackCountOf(fix);
  // The line says the result plainly; the server's own sentence reads on hover.
  const sentence = resultSentence(fix);
  const title = (
    <Typography
      data-testid="verdict-sentence"
      sx={{ typography: "s1", fontWeight: 600 }}
    >
      {sentence || text}
    </Typography>
  );
  return (
    <Box
      sx={{
        mb: 1.5,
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
          <StatusBadge role="warning" size="sm" label="Limited validation" />
        )}
        {!limited && verifiedLabel && (
          <Tooltip
            arrow
            describeChild
            title={`The proposed version was run again on the ${heldCount ? `${heldCount} ` : ""}tests it never saw and the must-pass tests after it was picked.`}
            enterDelay={400}
          >
            <span>
              <StatusBadge
                status="passed"
                label={verifiedLabel}
                size="sm"
                data-testid="verified-held-back-badge"
              />
            </span>
          </Tooltip>
        )}
        {sentence ? (
          <Tooltip arrow describeChild title={text} enterDelay={400}>
            {title}
          </Tooltip>
        ) : (
          title
        )}
      </Stack>
      {limited && <HeldBackTally fix={fix} winner={winner} />}
      {provenOnTargets && (
        <Typography
          sx={{
            px: 2,
            mt: -0.75,
            pb: 1,
            typography: "s1",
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
      {/* Checks and caveats share one line; their detail opens with Show all. */}
      {winner.verdict.tiers?.length > 0 ? (
        <Checks
          tiers={describeChecks(
            winner.verdict.tiers,
            fix.request,
            winner.verdict,
            winner.wording,
          )}
          caveats={winner.wording?.caveats || []}
        />
      ) : (
        <Caveats caveats={winner.wording?.caveats || []} />
      )}
      {fix.eval_warnings?.length > 0 && (
        <EvalWarnings warnings={fix.eval_warnings} />
      )}
    </Box>
  );
}

FixVerdict.propTypes = { fix: PropTypes.object.isRequired };
