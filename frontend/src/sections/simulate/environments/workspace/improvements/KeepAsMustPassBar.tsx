import { useState } from "react";
import { Button, Stack, Typography } from "@mui/material";
import { enqueueSnackbar } from "notistack";

import Iconify from "src/components/iconify";
import type {
  AgentFixCandidateDetailApi,
  AgentFixRunDetailApi,
} from "src/generated/api-contracts/api.schemas";
import { useFixScenarioRows } from "src/api/simulate-environments/fixRuns";
import { useAmendScenarios } from "src/api/simulate-environments/scenariosHooks";

import { refusalText } from "../evals/refusalText";
import { isReadyToShip, isShipped, winnerOf } from "./fixRunView";
import { scenarioOutcomes } from "./scenarioOutcomes";

interface AmendPayload {
  rework: boolean;
  changes: Array<{
    op: "set_field";
    scenarios: string[];
    field: "must_pass";
    value: boolean;
  }>;
}

interface AmendReceipt {
  scenario?: string;
  outcome?: string;
  why?: string;
}

interface AmendResponse {
  receipts?: AmendReceipt[];
}

interface ScenarioOutcomeRow {
  key: string;
  outcome: string;
}

export interface KeepAsMustPassBarProps {
  fix: AgentFixRunDetailApi;
}

// Only non-variation target scenarios that the winning candidate actually fixed
// should be offered as must-pass. Held-back scenarios, generated variations,
// and still-failing targets are excluded.
export function fixedTargetScenarioKeys(
  fix: AgentFixRunDetailApi,
  outcomes: ScenarioOutcomeRow[],
): string[] {
  const targetKeys = fix.request?.target_scenario_keys ?? [];
  if (!targetKeys.length) return [];

  const heldBackKeys = new Set(fix.request?.held_back_scenario_keys ?? []);
  const variationKeys = new Set(
    Object.keys(fix.request?.variation_parents ?? {}),
  );
  const fixedOutcomeKeys = new Set(
    outcomes.filter((row) => row.outcome === "fixed").map((row) => row.key),
  );

  return Array.from(
    new Set(
      targetKeys.filter(
        (key) =>
          !heldBackKeys.has(key) &&
          !variationKeys.has(key) &&
          fixedOutcomeKeys.has(key),
      ),
    ),
  );
}

interface KeepAsMustPassBarContentProps {
  fix: AgentFixRunDetailApi;
  winner: AgentFixCandidateDetailApi;
}

function KeepAsMustPassBarContent({
  fix,
  winner,
}: KeepAsMustPassBarContentProps) {
  const [kept, setKept] = useState(false);
  const amend = useAmendScenarios(fix.environment_id);
  const mutateAmend = amend.mutateAsync as unknown as (
    payload: AmendPayload,
  ) => Promise<AmendResponse | undefined>;
  const { before, after, isLoading, isError } = useFixScenarioRows(
    fix,
    winner.id,
  );

  if (isLoading || isError) return null;

  const outcomes = scenarioOutcomes(
    before,
    after,
    winner.verdict,
    fix.scenario_names,
  ) as ScenarioOutcomeRow[];
  const fixedKeys = fixedTargetScenarioKeys(fix, outcomes);

  if (!fixedKeys.length) return null;

  const count = fixedKeys.length;
  const noun = count === 1 ? "scenario" : "scenarios";

  const handleKeep = async () => {
    try {
      const data = await mutateAmend({
        rework: false,
        changes: [
          {
            op: "set_field",
            scenarios: fixedKeys,
            field: "must_pass",
            value: true,
          },
        ],
      });
      const receipts = data?.receipts ?? [];
      const refused = receipts.filter((r) => r.outcome === "refused");
      const applied = receipts.length - refused.length;
      if (refused.length && applied === 0) {
        enqueueSnackbar(
          refused[0].why || "Could not mark scenarios as must-pass.",
          { variant: "warning" },
        );
        return;
      }
      if (refused.length > 0) {
        setKept(true);
        enqueueSnackbar(
          `Kept ${applied} of ${receipts.length} scenarios as must-pass (${refused.length} skipped).`,
          { variant: "warning" },
        );
        return;
      }
      setKept(true);
      enqueueSnackbar(`Kept ${count} ${noun} as must-pass`, {
        variant: "success",
      });
    } catch (error) {
      enqueueSnackbar(
        refusalText(error, "Could not mark scenarios as must-pass. Try again."),
        { variant: "error" },
      );
    }
  };

  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.25}
      data-testid="keep-as-must-pass-bar"
      sx={{
        mb: 1.5,
        px: 2,
        py: 1.25,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: kept ? "status.success.bg" : "background.paper",
      }}
    >
      <Iconify
        icon={kept ? "solar:check-circle-linear" : "solar:shield-check-linear"}
        width={16}
        sx={{
          color: kept ? "status.success.fg" : "text.secondary",
          flexShrink: 0,
        }}
      />
      <Typography
        sx={{
          typography: "s1",
          color: kept ? "status.success.fg" : "text.primary",
          flex: 1,
          minWidth: 0,
        }}
      >
        {kept
          ? `Kept ${count} ${noun} from this Epoch as must-pass`
          : `Keep ${count} ${noun} from this Epoch as must-pass`}
      </Typography>
      {!kept && (
        <Button
          size="small"
          variant="outlined"
          disabled={amend.isPending}
          onClick={handleKeep}
          sx={{ flexShrink: 0 }}
        >
          {amend.isPending ? "Saving…" : "Keep as must-pass"}
        </Button>
      )}
    </Stack>
  );
}

// Post-ship bar: lets the user lock the Epoch's fixed non-variation target
// scenarios as must-pass so future changes cannot regress what this Epoch fixed.
export default function KeepAsMustPassBar({ fix }: KeepAsMustPassBarProps) {
  const winner = winnerOf(fix) as AgentFixCandidateDetailApi | undefined;
  const shipped =
    isReadyToShip(fix) &&
    Boolean(winner?.pull_request_url || isShipped(fix, winner));
  const targetKeys = fix.request?.target_scenario_keys ?? [];

  if (!shipped || !winner?.id || !targetKeys.length) return null;

  return <KeepAsMustPassBarContent fix={fix} winner={winner} />;
}
