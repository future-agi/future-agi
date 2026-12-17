import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Button, Stack, Tooltip, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { useFixScenarioRows } from "src/api/simulate-environments/fixRuns";

import {
  ceilingCards,
  checkIcon,
  checksSummary,
  describeChecks,
  headline,
  pct,
  provenOnTargetsOnly,
  resultRows,
  resultSentence,
  verifiedHeldBackLabel,
  winnerOf,
  worksOnNewCases,
} from "./fixRunView";
import { heldBackTally } from "./scenarioOutcomes";

const num = { fontVariantNumeric: "tabular-nums" };

// The live version's bar is grey, the proposed version's is the brand colour.
const BAR = { live: "border.strong", proposed: "primary.main" };

function Swatch({ color }) {
  return (
    <Box
      aria-hidden
      sx={{ width: 10, height: 10, borderRadius: "2px", bgcolor: color }}
    />
  );
}
Swatch.propTypes = { color: PropTypes.string.isRequired };

function Legend() {
  return (
    <Stack
      direction="row"
      spacing={2}
      data-testid="verdict-legend"
      sx={{ ml: "auto", flexShrink: 0, display: { xs: "none", sm: "flex" } }}
    >
      {[
        ["Live version", BAR.live],
        ["Proposed version", BAR.proposed],
      ].map(([label, color]) => (
        <Stack key={label} direction="row" spacing={0.75} alignItems="center">
          <Swatch color={color} />
          <Typography
            variant="label_sm"
            sx={{ fontWeight: 400, color: "text.subtitle" }}
          >
            {label}
          </Typography>
        </Stack>
      ))}
    </Stack>
  );
}

function Bar({ value, version }) {
  const proposed = version === "proposed";
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1}
      data-testid={`bar-${version}`}
    >
      <Box
        role="meter"
        aria-label={proposed ? "Proposed version" : "Live version"}
        aria-valuenow={value}
        aria-valuemin={0}
        aria-valuemax={100}
        sx={{
          flex: 1,
          height: 8,
          borderRadius: 999,
          bgcolor: "background.muted",
          overflow: "hidden",
        }}
      >
        <Box
          sx={{
            // A 0% bar keeps a sliver, so the row still reads as a bar.
            width: `${Math.max(value, 1)}%`,
            height: "100%",
            borderRadius: 999,
            bgcolor: BAR[version],
          }}
        />
      </Box>
      <Typography
        variant="body_sm"
        sx={{
          width: 36,
          flexShrink: 0,
          textAlign: "right",
          ...num,
          ...(proposed
            ? { fontWeight: 600, color: "text.primary" }
            : { color: "text.secondary" }),
        }}
      >
        {`${value}%`}
      </Typography>
    </Stack>
  );
}
Bar.propTypes = {
  value: PropTypes.number.isRequired,
  version: PropTypes.oneOf(["live", "proposed"]).isRequired,
};

const changeColor = (delta) =>
  delta > 0
    ? "status.success.fg"
    : delta < 0
      ? "status.danger.fg"
      : "text.secondary";

const changeText = (delta) =>
  delta ? `${delta > 0 ? "↑" : "↓"} ${Math.abs(delta)} pts` : "No change";

// One set of tests: its pass rate on the live version above the proposed one's.
function RatePanel({ row }) {
  return (
    <Stack
      spacing={1}
      data-testid={`verdict-row-${row.id}`}
      sx={{ minWidth: 0 }}
    >
      <Typography variant="label_md" sx={{ color: "text.primary", ...num }}>
        {`Pass rate on ${row.label.toLowerCase()} `}
        <Box
          component="span"
          data-testid={`verdict-change-${row.id}`}
          sx={{ color: changeColor(row.delta) }}
        >
          {changeText(row.delta)}
        </Box>
      </Typography>
      <Bar value={row.live} version="live" />
      <Bar value={row.proposed} version="proposed" />
    </Stack>
  );
}
RatePanel.propTypes = { row: PropTypes.object.isRequired };

// A label above its value, as the facts block shows them; detail reads on hover.
function Fact({ id, label, value, note, color = "text.primary" }) {
  const fact = (
    <Box data-testid={`verdict-fact-${id}`} sx={{ minWidth: 0 }}>
      <Typography
        variant="label_sm"
        component="div"
        noWrap
        sx={{ fontWeight: 400, color: "text.subtitle" }}
      >
        {label}
      </Typography>
      <Typography
        variant="label_md"
        component="div"
        noWrap
        sx={{ color, ...num }}
      >
        {value}
      </Typography>
    </Box>
  );
  if (!note) return fact;
  return (
    <Tooltip arrow describeChild title={note} enterDelay={400}>
      {fact}
    </Tooltip>
  );
}
Fact.propTypes = {
  id: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  note: PropTypes.string,
  color: PropTypes.string,
};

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
      sx={{ borderTop: "1px solid", borderColor: "border.subtle" }}
    >
      <Stack
        direction="row"
        alignItems="center"
        columnGap={1.5}
        sx={{ px: 2, py: 1, minWidth: 0 }}
      >
        <Typography
          noWrap
          sx={{
            typography: "body_sm",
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
            <Typography noWrap variant="label_md">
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

// The facts beside the bars: works on new cases, latency, cost per run and the
// checks count, each a label above its value.
function factsOf(fix, tiers) {
  const newCases = worksOnNewCases(fix);
  const ceilings = Object.fromEntries(ceilingCards(fix).map((c) => [c.id, c]));
  return [
    newCases && {
      id: "new-cases",
      label: "Works on new cases?",
      value: newCases.value,
      note: newCases.note,
      color: newCases.ok ? "status.success.fg" : "status.warning.fg",
    },
    ceilings.latency,
    ceilings.cost,
    tiers.length > 0 && {
      id: "checks",
      label: "Checks",
      value: checksSummary(tiers),
    },
  ].filter(Boolean);
}

// The design's verdict block: the Verified chip, the result in one line and the
// legend; the live and proposed versions' pass rates as bars beside the facts;
// then notes and every check behind Show all.
export default function FixVerdict({ fix }) {
  const winner = winnerOf(fix);
  const text = headline(fix);
  if (!winner || !text) return null;
  const rows = resultRows(fix);
  const tiers = winner.verdict.tiers || [];
  const facts = factsOf(fix, tiers);
  // The line says the result plainly; the server's own sentence reads on hover.
  const sentence = resultSentence(fix);
  // Too few held back to call it verified, whatever the verdict says.
  const limited = !!fix.limited_validation;
  const provenOnTargets = provenOnTargetsOnly(fix);
  const verifiedLabel = verifiedHeldBackLabel(fix);
  const heldCount = rows.find((r) => r.id === "held")?.count;
  const title = (
    <Typography
      variant="label_md"
      data-testid="verdict-sentence"
      sx={{ color: "text.primary", minWidth: 0 }}
    >
      {sentence || text}
    </Typography>
  );
  const panels = rows.length + (facts.length ? 1 : 0);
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
        spacing={1.5}
        sx={{ px: 2, py: 1.25 }}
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
        {rows.length > 0 && <Legend />}
      </Stack>
      {limited && <HeldBackTally fix={fix} winner={winner} />}
      {provenOnTargets && (
        <Typography
          variant="body_sm"
          sx={{ px: 2, mt: -0.75, pb: 1, color: "text.secondary" }}
        >
          Proven on the targets only
        </Typography>
      )}
      {panels > 0 && (
        <Box
          data-testid="verdict-panels"
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "minmax(0, 1fr)",
              md: [
                ...rows.map(() => "minmax(0, 1fr)"),
                ...(facts.length ? ["minmax(0, 1.3fr)"] : []),
              ].join(" "),
            },
            borderTop: "1px solid",
            borderColor: "border.subtle",
            "& > *": { px: 2, py: 1.75, borderColor: "border.subtle" },
            "& > *:not(:last-child)": {
              borderRightWidth: { md: 1 },
              borderBottomWidth: { xs: 1, md: 0 },
              borderStyle: "solid",
              borderTopWidth: 0,
              borderLeftWidth: 0,
            },
          }}
        >
          {rows.map((row) => (
            <RatePanel key={row.id} row={row} />
          ))}
          {facts.length > 0 && (
            <Box
              data-testid="verdict-facts"
              sx={{
                display: "grid",
                gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
                gap: "10px 16px",
                alignContent: "start",
              }}
            >
              {facts.map((f) => (
                <Fact key={f.id} {...f} />
              ))}
            </Box>
          )}
        </Box>
      )}
      {/* Notes and every check open with Show all. */}
      {tiers.length > 0 ? (
        <Checks
          tiers={describeChecks(
            tiers,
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
