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
} from "./fixRunView";
import { heldBackTally } from "./scenarioOutcomes";

const num = { fontVariantNumeric: "tabular-nums" };

// The result table: the live version against the proposed one, a row per set
// of tests, then what each row means in words.
const COLUMNS = [
  { id: "set", label: "Pass rate" },
  { id: "live", label: "Live version", right: true },
  { id: "proposed", label: "Proposed version", right: true },
  { id: "change", label: "Change", right: true },
  { id: "meaning", label: "What it means" },
];
const GRID = "minmax(0, 2.2fr) repeat(3, minmax(0, 1fr)) minmax(0, 2.6fr)";

const cell = (right) => ({
  px: 2,
  py: 1,
  minWidth: 0,
  textAlign: right ? "right" : "left",
  borderTop: "1px solid",
  borderColor: "border.subtle",
});

const changeColor = (delta) =>
  delta > 0
    ? "status.success.fg"
    : delta < 0
      ? "status.danger.fg"
      : "text.secondary";

const changeText = (delta) =>
  delta ? `${delta > 0 ? "↑" : "↓"} ${Math.abs(delta)} pts` : "No change";

function ResultTable({ rows }) {
  return (
    <Box
      role="table"
      aria-label="Pass rate, live version against proposed version"
      data-testid="verdict-table"
      sx={{ display: "grid", gridTemplateColumns: GRID, ...num }}
    >
      <Box role="row" sx={{ display: "contents" }}>
        {COLUMNS.map((c) => (
          <Typography
            key={c.id}
            role="columnheader"
            variant="label_sm"
            noWrap
            sx={{
              ...cell(c.right),
              py: 0.75,
              fontWeight: 400,
              color: "text.subtitle",
              bgcolor: "background.subtle",
            }}
          >
            {c.label}
          </Typography>
        ))}
      </Box>
      {rows.map((row) => (
        <Box
          key={row.id}
          role="row"
          data-testid={`verdict-row-${row.id}`}
          sx={{ display: "contents" }}
        >
          <Typography role="rowheader" variant="label_md" noWrap sx={cell()}>
            {row.label}
            {row.count != null && (
              <Box
                component="span"
                sx={{ fontWeight: 400, color: "text.subtitle" }}
              >
                {` · ${row.count}`}
              </Box>
            )}
          </Typography>
          <Typography
            role="cell"
            variant="body_sm"
            sx={{ ...cell(true), color: "text.secondary" }}
          >
            {`${row.live}%`}
          </Typography>
          <Typography
            role="cell"
            variant="body_sm"
            sx={{ ...cell(true), fontWeight: 600 }}
          >
            {`${row.proposed}%`}
          </Typography>
          <Typography
            role="cell"
            variant="label_md"
            data-testid={`verdict-change-${row.id}`}
            sx={{ ...cell(true), color: changeColor(row.delta) }}
          >
            {changeText(row.delta)}
          </Typography>
          {/* A meaning too long for its cell reads in full on hover. */}
          <Tooltip arrow describeChild title={row.meaning} enterDelay={400}>
            <Typography
              role="cell"
              variant="body_sm"
              noWrap
              data-testid={`verdict-meaning-${row.id}`}
              sx={{
                ...cell(),
                color:
                  row.tone === "warning"
                    ? "status.warning.fg"
                    : "text.secondary",
              }}
            >
              {row.meaning}
            </Typography>
          </Tooltip>
        </Box>
      ))}
    </Box>
  );
}
ResultTable.propTypes = { rows: PropTypes.array.isRequired };

// One label-and-value pair on the footer line; its note reads on hover.
function FooterItem({ id, label, value, note }) {
  const item = (
    <Typography
      noWrap
      variant="body_sm"
      data-testid={`verdict-footer-${id}`}
      sx={{ color: "text.secondary", flexShrink: 0, ...num }}
    >
      {`${label} `}
      <Box component="span" sx={{ fontWeight: 500, color: "text.primary" }}>
        {value}
      </Box>
    </Typography>
  );
  if (!note) return item;
  return (
    <Tooltip arrow describeChild title={note} enterDelay={400}>
      {item}
    </Tooltip>
  );
}
FooterItem.propTypes = {
  id: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  note: PropTypes.string,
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

function Checks({ tiers, caveats, ceilings }) {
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
        columnGap={3}
        sx={{ px: 2, py: 1.25, minWidth: 0 }}
      >
        {ceilings.map((c) => (
          <FooterItem
            key={c.id}
            id={c.id}
            label={c.label}
            value={c.value}
            note={c.note}
          />
        ))}
        <FooterItem id="checks" label="Checks" value={checksSummary(tiers)} />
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
  ceilings: PropTypes.array.isRequired,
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

// The design's verdict block: the Verified chip and the result in one line, the
// live version against the proposed one in a small table, then cost, latency,
// checks and notes on one footer line.
export default function FixVerdict({ fix }) {
  const winner = winnerOf(fix);
  const text = headline(fix);
  if (!winner || !text) return null;
  const rows = resultRows(fix);
  const ceilings = ceilingCards(fix);
  // The line says the result plainly; the server's own sentence reads on hover.
  const sentence = resultSentence(fix);
  // Too few held back to call it verified, whatever the verdict says.
  const limited = !!fix.limited_validation;
  const provenOnTargets = provenOnTargetsOnly(fix);
  const verifiedLabel = verifiedHeldBackLabel(fix);
  const title = (
    <Typography
      variant="label_md"
      data-testid="verdict-sentence"
      sx={{ color: "text.primary" }}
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
            title="The proposed version was run again on the tests it never saw and the must-pass tests after it was picked."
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
          variant="body_sm"
          sx={{ px: 2, mt: -0.75, pb: 1, color: "text.secondary" }}
        >
          Proven on the targets only
        </Typography>
      )}
      {rows.length > 0 && <ResultTable rows={rows} />}
      {/* Cost, latency, checks and notes share one line; detail opens with Show all. */}
      {winner.verdict.tiers?.length > 0 ? (
        <Checks
          tiers={describeChecks(
            winner.verdict.tiers,
            fix.request,
            winner.verdict,
            winner.wording,
          )}
          caveats={winner.wording?.caveats || []}
          ceilings={ceilings}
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
