import PropTypes from "prop-types";
import {
  Box,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";

import { isVerifyChange } from "src/api/simulate-environments/verifyChange";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";

import { formatCredits } from "./fixRunView";

const num = { fontVariantNumeric: "tabular-nums" };

// The design's credit strip, contract fields only and nothing computed: what
// was spent, what is committed (spent plus holds for unbilled check runs), and
// the budget (or "Charged like a run" for Verify a change). Below it, per-candidate
// costs when reported.
export default function FixCostTab({ fix }) {
  const verify = isVerifyChange(fix);
  const spent = fix.spent_credits ?? 0;
  const committed = fix.committed_credits ?? spent;
  const continuedFrom = fix.request?.continued_from_budget_credits;
  const lineageBudget =
    fix.lineage_budget_credits ?? fix.request?.lineage_budget_credits;
  const lineageSpent = fix.lineage_spent_credits;
  const isContinued = continuedFrom != null && lineageBudget != null;
  const showSplitLineage =
    isContinued &&
    (Boolean(fix.retried_from_id) ||
      (lineageSpent != null && Number(lineageSpent) !== Number(spent)));
  const cells = verify
    ? [
        { label: "Spent", display: formatCredits(spent) },
        { label: "Billing", display: "Charged like a run" },
      ]
    : [
        {
          label: showSplitLineage ? "This run" : "Spent",
          display: formatCredits(spent),
        },
        { label: "Committed", display: formatCredits(committed) },
        {
          label: showSplitLineage ? "Total budget" : "Budget",
          display: formatCredits(
            isContinued ? lineageBudget : fix.request?.budget_credits,
          ),
        },
        ...(showSplitLineage && lineageSpent != null
          ? [{ label: "Total spent", display: formatCredits(lineageSpent) }]
          : []),
      ];
  const candidateCosts = [...(fix.candidates || [])]
    .filter((c) => c.cost_credits != null)
    .sort((a, b) => (a.attempt ?? 0) - (b.attempt ?? 0));
  return (
    <Stack spacing={2}>
      <Box>
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "repeat(2, minmax(0, 1fr))",
              md: `repeat(${cells.length}, minmax(0, 1fr))`,
            },
            border: "1px solid",
            borderColor: "divider",
            borderRadius: "8px",
            bgcolor: "background.paper",
            "& > *:not(:first-of-type)": {
              borderLeft: "1px solid",
              borderColor: "divider",
            },
          }}
        >
          {cells.map((c) => (
            <Box
              key={c.label}
              data-testid={`cost-${c.label}`}
              sx={{ px: 1.5, py: 1 }}
            >
              <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
                {c.label}
              </Typography>
              <Typography sx={{ typography: "s2", fontWeight: 600, ...num }}>
                {c.display}
              </Typography>
            </Box>
          ))}
        </Box>
        <Typography sx={{ typography: "s3", color: "text.subtitle", pt: 1 }}>
          {verify
            ? "Each checked version is billed like a simulation run on the checked scenarios and evaluations."
            : isContinued
              ? `Budget raised from ${formatCredits(continuedFrom)} to ${formatCredits(lineageBudget)}. Spent includes the engine's model calls and billed evaluations on its check runs.`
              : "Spent includes the engine's model calls and billed evaluations on its check runs. Committed adds a worst-case hold for each check run still running."}
        </Typography>
      </Box>
      {candidateCosts.length > 0 && (
        <Box data-testid="cost-by-candidate">
          <Typography sx={{ typography: "m3", mb: 1 }}>
            Cost by candidate
          </Typography>
          <Table size="small" aria-label="Cost by candidate">
            <TableHead>
              <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                <TableCell>Candidate</TableCell>
                <TableCell align="right">Cost</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {candidateCosts.map((c) => (
                <TableRow
                  key={c.id ?? c.attempt}
                  sx={{ height: ROW_HEIGHT.default }}
                >
                  <TableCell>
                    <Typography sx={{ typography: "s2", fontWeight: 500 }}>
                      {`Candidate ${c.attempt}`}
                      {c.version_number != null
                        ? ` · v${c.version_number}`
                        : ""}
                    </Typography>
                  </TableCell>
                  <TableCell align="right">
                    <Typography sx={{ typography: "s2", ...num }}>
                      {formatCredits(c.cost_credits)}
                    </Typography>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </Box>
      )}
    </Stack>
  );
}

FixCostTab.propTypes = { fix: PropTypes.object.isRequired };
