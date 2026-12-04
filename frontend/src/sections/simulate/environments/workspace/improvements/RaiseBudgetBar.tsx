import { useMemo, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import {
  Box,
  Button,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import type { AgentFixRunDetailApi } from "src/generated/api-contracts/api.schemas";
import { paths } from "src/routes/paths";
import {
  fixErrorOf,
  useContinueFixRun,
} from "src/api/simulate-environments/fixRuns";

import ViewerLock from "../../components/ViewerLock";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace.constants";

import { formatCredits, winnerOf } from "./fixRunView";

const MAX_LINEAGE_CREDITS = 50000;
const BUDGET_PRESETS = [500, 1000, 1500, 2500, 5000, 10000, 25000, 50000];

const COMPACT_SELECT_SX = {
  minWidth: 160,
  "& .MuiInputBase-root": { typography: "s2", height: 30 },
  "& .MuiSelect-select": { typography: "s2", py: 0 },
};

function budgetChoices(currentCap: number): number[] {
  const floor = Math.max(0, Math.ceil(currentCap));
  const choices = BUDGET_PRESETS.filter((n) => n > floor);
  if (!choices.length && floor < MAX_LINEAGE_CREDITS) {
    choices.push(MAX_LINEAGE_CREDITS);
  }
  return choices;
}

export default function RaiseBudgetBar({ fix }: { fix: AgentFixRunDetailApi }) {
  const navigate = useNavigate();
  const location = useLocation();
  const { canRun } = useSimulationAccess();
  const cont = useContinueFixRun(fix);

  const currentCap = Math.max(
    Number(fix.lineage_budget_credits ?? fix.request?.budget_credits ?? 0),
    Number(fix.lineage_spent_credits ?? fix.spent_credits ?? 0),
  );
  const lineageSpent = Number(
    fix.lineage_spent_credits ?? fix.spent_credits ?? 0,
  );
  const choices = useMemo(() => budgetChoices(currentCap), [currentCap]);
  const [selected, setSelected] = useState<number>(() => choices[0] ?? 0);

  if (fix.state !== "out_of_budget" || !fix.continuable || !choices.length) {
    return null;
  }

  const targetBudget = choices.includes(selected) ? selected : choices[0];
  const addsUpTo = Math.max(0, Math.round(targetBudget - lineageSpent));
  const hasWinner = Boolean(winnerOf(fix));

  const handleContinue = () => {
    cont.mutate(
      { budgetCredits: targetBudget, notifyMe: Boolean(fix.notify_me) },
      {
        onSuccess: (next) => {
          navigate(
            paths.dashboard.simulate.environments.improvement(
              fix.environment_id,
              next.id,
            ),
            location.state ? { state: location.state } : undefined,
          );
        },
        onError: (err) => {
          enqueueSnackbar(
            fixErrorOf(err).message || "Could not continue this epoch",
            { variant: "error" },
          );
        },
      },
    );
  };

  return (
    <Box
      data-testid="raise-budget-bar"
      sx={{
        mb: 2,
        p: 2,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
        bgcolor: "background.paper",
      }}
    >
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ xs: "flex-start", sm: "center" }}
        justifyContent="space-between"
        spacing={2}
      >
        <Box minWidth={0}>
          <Typography sx={{ typography: "s2", fontWeight: 600 }}>
            {hasWinner
              ? "Stopped at budget — keep exploring or ship the winner"
              : "Raise budget and continue"}
          </Typography>
          <Typography
            sx={{
              typography: "s3",
              color: "text.secondary",
              mt: 0.25,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {`Total budget ${formatCredits(currentCap)} (${formatCredits(lineageSpent)} spent total). Adds up to ${addsUpTo.toLocaleString("en-US")} more credits and reuses finished check runs.`}
          </Typography>
        </Box>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1}
          sx={{ flexShrink: 0 }}
        >
          <TextField
            select
            size="small"
            value={targetBudget}
            onChange={(e) => setSelected(Number(e.target.value))}
            SelectProps={{
              SelectDisplayProps: { "aria-label": "New total budget" },
            }}
            sx={COMPACT_SELECT_SX}
          >
            {choices.map((credits) => (
              <MenuItem key={credits} value={credits} sx={{ typography: "s2" }}>
                {formatCredits(credits)}
              </MenuItem>
            ))}
          </TextField>
          <ViewerLock locked={!canRun} title={WORKSPACE_COPY.viewer.run}>
            <Button
              size="small"
              variant={hasWinner ? "outlined" : "contained"}
              color="primary"
              disabled={!canRun || cont.isPending}
              startIcon={<Iconify icon="solar:play-linear" width={16} />}
              onClick={handleContinue}
            >
              {cont.isPending ? "Starting..." : "Raise budget and continue"}
            </Button>
          </ViewerLock>
        </Stack>
      </Stack>
    </Box>
  );
}
