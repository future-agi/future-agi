import { Fragment, useState } from "react";
import { useLocation } from "react-router-dom";
import {
  Box,
  ButtonBase,
  Link,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Tooltip,
  Typography,
} from "@mui/material";

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import type {
  AgentFixCheckRunApi,
  AgentFixOverrideApi,
  AgentFixRunDetailApi,
} from "src/generated/api-contracts/api.schemas";
import { RouterLink } from "src/routes/components";
import { paths } from "src/routes/paths";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { fDateTime } from "src/utils/format-time";

import { isVerifyChange } from "src/api/simulate-environments/verifyChange";

import SideDrawer from "../../components/SideDrawer";

import EngineText from "./EngineText";
import FixChangesTab from "./FixChangesTab";
import FixScenariosTab from "./FixScenariosTab";
import { candidateGroups, candidateNumber, formatCredits } from "./fixRunView";

const COLUMNS = 7;
const num = { fontVariantNumeric: "tabular-nums" };
const quiet = { typography: "s1", color: "text.tertiary" };

// A candidate's pass rate as its row shows it: the score, and the change
// against the agent before the change in points.
interface CandidateRate {
  score: number;
  delta: number;
}

// One candidate's row, as fixRunView.candidateGroups builds it.
interface CandidateRow {
  id: string;
  attempt: number;
  displayNumber: number;
  tried: string;
  // What its patch changes, from the server, and the engine's note on its
  // last round; empty when the server has none.
  changes: string;
  notes: string;
  // The candidate's own check run, for its Open run.
  run: AgentFixCheckRunApi | null;
  costCredits: number | null;
  target: CandidateRate | null;
  held: CandidateRate | null;
  // Where it stopped, in words, and whether it broke a must-pass scenario.
  result: string;
  broke: boolean;
}

// The candidates that stopped at the same place, under one folding heading.
interface CandidateGroup {
  id: string;
  label: string;
  open: boolean;
  rows: CandidateRow[];
}

function RateCell({
  rate,
  emptyLabel = "—",
}: {
  rate: CandidateRate | null;
  emptyLabel?: string;
}) {
  if (!rate) return <Typography sx={quiet}>{emptyLabel}</Typography>;
  const { score, delta } = rate;
  return (
    <Box sx={{ display: "flex", justifyContent: "flex-end", gap: 0.75 }}>
      <Typography noWrap sx={{ typography: "s1", ...num }}>
        {`${score}%`}
      </Typography>
      <Typography
        noWrap
        sx={{
          typography: "s3",
          fontWeight: 500,
          textAlign: "right",
          flexShrink: 0,
          ...num,
          color:
            delta > 0
              ? "status.success.fg"
              : delta < 0
                ? "status.danger.fg"
                : "text.tertiary",
        }}
      >
        {delta === 0
          ? "same"
          : `${delta > 0 ? "↑" : "↓"} ${Math.abs(delta)} pts`}
      </Typography>
    </Box>
  );
}

function ResultCell({ row, winner }: { row: CandidateRow; winner: boolean }) {
  if (winner) {
    // A crown, as other rankings mark their top pick.
    return (
      <StatusBadge
        status="passed"
        role="success"
        label="Winner"
        icon={<Iconify icon="solar:crown-bold" width={11} />}
      />
    );
  }
  if (!row.result) return <Typography sx={quiet}>—</Typography>;
  return (
    <Tooltip arrow title={row.result} enterDelay={300}>
      <Typography
        noWrap
        sx={{
          typography: "s1",
          color: row.broke ? "status.danger.fg" : "text.secondary",
        }}
      >
        {row.result}
      </Typography>
    </Tooltip>
  );
}

// A trial only its must-pass check refused: the checks it broke and, once
// shipped anyway, who shipped it, when and why.
function OverrideLines({ override }: { override?: AgentFixOverrideApi | null }) {
  if (!override?.allowed) return null;
  return (
    <>
      <Typography sx={{ typography: "s3", color: "status.warning.fg" }}>
        {`Broke must-pass: ${override.regressions.join(", ")}`}
      </Typography>
      {override.at && (
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {`Shipped anyway by ${override.by?.name || "a teammate"} · ${fDateTime(override.at)}: ${override.reason}`}
        </Typography>
      )}
    </>
  );
}

// The design's Candidates tab (EpochCandidatesTable): every candidate the epoch
// tried, grouped by where it stopped. Each group folds; the ones worth reading
// start open. A candidate's run opens on its page; its change opens beside this one.
export default function CandidatesTable({
  fix,
}: {
  fix: AgentFixRunDetailApi;
}) {
  const location = useLocation();
  const groups: CandidateGroup[] = candidateGroups(fix);
  // A group's own default until the person folds or opens it, so a group that
  // appears later (a winner, on the next read) starts as it should.
  const [toggled, setToggled] = useState<Record<string, boolean>>({});
  const open: Record<string, boolean> = Object.fromEntries(
    groups.map((g) => [g.id, toggled[g.id] ?? g.open]),
  );
  const [seeing, setSeeing] = useState<string | null>(null);
  const toggle = (id: string) => setToggled((t) => ({ ...t, [id]: !open[id] }));
  const seen = (fix.candidates || []).find((c) => c.id === seeing);
  const verify = isVerifyChange(fix);
  return (
    <>
      <Table size="small" aria-label="Candidates">
        <TableHead>
          <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
            <TableCell>Candidate</TableCell>
            <TableCell>{verify ? "Version" : "What it changes"}</TableCell>
            <Tooltip
              arrow
              describeChild
              title="Pass rate on the scenarios the epoch tuned on, against the agent before the change. Sorted high to low in each group."
            >
              <TableCell align="right">Tests it practised on</TableCell>
            </Tooltip>
            <Tooltip
              arrow
              describeChild
              title="Tests kept out of the search. Only finalists run on them."
            >
              <TableCell align="right">Tests it never saw</TableCell>
            </Tooltip>
            <TableCell align="right">Cost</TableCell>
            <TableCell>Result</TableCell>
            <TableCell />
          </TableRow>
        </TableHead>
        <TableBody>
          {groups.map((g) => (
            <Fragment key={g.id}>
              <TableRow sx={{ height: ROW_HEIGHT.default }}>
                <TableCell colSpan={COLUMNS} sx={{ p: 0 }}>
                  <ButtonBase
                    data-testid={`candidate-group-${g.id}`}
                    aria-expanded={!!open[g.id]}
                    onClick={() => toggle(g.id)}
                    sx={{
                      width: 1,
                      height: ROW_HEIGHT.default,
                      px: 1.5,
                      gap: 0.75,
                      justifyContent: "flex-start",
                      bgcolor: "background.neutral",
                      "&:hover": { bgcolor: "action.hover" },
                    }}
                  >
                    <Iconify
                      icon={
                        open[g.id]
                          ? "solar:alt-arrow-down-linear"
                          : "solar:alt-arrow-right-linear"
                      }
                      width={11}
                      sx={{ color: "text.tertiary", flexShrink: 0 }}
                    />
                    <Typography
                      sx={{ typography: "s1", fontWeight: 500 }}
                      textAlign="left"
                    >
                      {g.label}
                    </Typography>
                    <Typography
                      sx={{ typography: "s1", color: "text.tertiary", ...num }}
                    >
                      {g.rows.length}
                    </Typography>
                    <Box flex={1} />
                  </ButtonBase>
                </TableCell>
              </TableRow>
              {open[g.id] &&
                g.rows.map((row) => (
                  <TableRow
                    key={row.id}
                    hover
                    data-testid={`candidate-${row.attempt}`}
                    sx={{ height: ROW_HEIGHT.twoLine }}
                  >
                    <TableCell>
                      <Typography
                        noWrap
                        sx={{ typography: "s2", fontWeight: 500 }}
                      >
                        {`Candidate ${row.displayNumber}`}
                      </Typography>
                    </TableCell>
                    <TableCell sx={{ maxWidth: 360 }}>
                      <Tooltip
                        arrow
                        describeChild
                        title={row.changes || ""}
                        enterDelay={400}
                      >
                        <Typography
                          data-testid="candidate-changes"
                          sx={{
                            typography: "s1",
                            color: "text.secondary",
                            display: "-webkit-box",
                            WebkitLineClamp: 2,
                            WebkitBoxOrient: "vertical",
                            overflow: "hidden",
                            overflowWrap: "anywhere",
                          }}
                        >
                          {row.changes || "—"}
                        </Typography>
                      </Tooltip>
                    </TableCell>
                    <TableCell align="right">
                      <RateCell rate={row.target} />
                    </TableCell>
                    <TableCell align="right">
                      <RateCell rate={row.held} emptyLabel="Not run" />
                    </TableCell>
                    <TableCell align="right">
                      <Typography
                        noWrap
                        data-testid="candidate-cost"
                        sx={{
                          typography: "s1",
                          ...num,
                          color:
                            row.costCredits != null
                              ? "text.secondary"
                              : "text.tertiary",
                        }}
                      >
                        {row.costCredits != null
                          ? formatCredits(row.costCredits)
                          : "—"}
                      </Typography>
                    </TableCell>
                    <TableCell sx={{ maxWidth: 280 }}>
                      <ResultCell row={row} winner={g.id === "winner"} />
                      <OverrideLines
                        override={
                          (fix.candidates || []).find((c) => c.id === row.id)
                            ?.override
                        }
                      />
                    </TableCell>
                    <TableCell align="right">
                      <Box
                        sx={{
                          display: "flex",
                          justifyContent: "flex-end",
                          gap: 1.5,
                        }}
                      >
                        {row.run && (
                          <Link
                            component={RouterLink}
                            href={paths.dashboard.simulate.environments.execution(
                              fix.environment_id,
                              row.run.run_id,
                              row.run.test_execution_id,
                            )}
                            state={{ backTo: location.pathname }}
                            underline="hover"
                            sx={{ typography: "s1", whiteSpace: "nowrap" }}
                          >
                            Open run
                          </Link>
                        )}
                        <Link
                          component="button"
                          type="button"
                          underline="hover"
                          onClick={() => setSeeing(row.id)}
                          sx={{ typography: "s1", whiteSpace: "nowrap" }}
                        >
                          See its change
                        </Link>
                      </Box>
                    </TableCell>
                  </TableRow>
                ))}
            </Fragment>
          ))}
        </TableBody>
      </Table>
      <SideDrawer open={!!seen} onClose={() => setSeeing(null)} width={640}>
        {seen && (
          <Box data-testid="candidate-change" sx={{ p: 2.5, pr: 5 }}>
            <Typography sx={{ typography: "s1", fontWeight: 600 }}>
              {`Candidate ${candidateNumber(seen, fix.candidates)}'s change`}
            </Typography>
            <Typography
              sx={{ typography: "s3", color: "text.subtitle", mb: 2 }}
            >
              {verify
                ? `Per-scenario diff for v${seen.version_number} against the baseline run`
                : "Against the version the epoch started from"}
            </Typography>
            {seen.summary && (
              <Box data-testid="candidate-notes" sx={{ mb: 2 }}>
                <Typography sx={{ typography: "s1", fontWeight: 500, mb: 0.5 }}>
                  Notes from Epoch
                </Typography>
                <Typography
                  sx={{
                    typography: "s1",
                    color: "text.secondary",
                    whiteSpace: "pre-line",
                    overflowWrap: "anywhere",
                  }}
                >
                  <EngineText text={seen.summary} />
                </Typography>
              </Box>
            )}
            {verify ? (
              <FixScenariosTab fix={fix} candidateId={seen.id} />
            ) : (
              <FixChangesTab fix={fix} candidateId={seen.id} />
            )}
          </Box>
        )}
      </SideDrawer>
    </>
  );
}
