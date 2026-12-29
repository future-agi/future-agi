import { Box, Typography } from "@mui/material";
import { RUN_DIALOG_COPY as COPY } from "../../workspace.constants";
import { PlanRowSkeleton } from "../PlanRow";
import { SplitRow, VersionPickerRow } from "../PlanPickerRows";
import { RUN_PLAN_COPY } from "../readiness/readiness.constants";
import type { Piece, RunEnv, RunScope, Split } from "./runDialog.types";
import type useRunVersions from "./useRunVersions";

const ROW_ORDER: Piece[] = ["agent", "environment", "suite"];

export function RunPlanSkeleton() {
  return (
    <Box role="progressbar" aria-busy="true" aria-label={COPY.loading}>
      {ROW_ORDER.map((piece) => (
        <PlanRowSkeleton
          key={piece}
          label={RUN_PLAN_COPY.pickers[piece]}
          width={120}
        />
      ))}
      <PlanRowSkeleton label={RUN_PLAN_COPY.trialsLabel} width={240} />
    </Box>
  );
}

/** The versions the run uses, one picker per piece, and while the picked pair is locked, the split it takes. */
export default function RunVersionRows({
  env,
  versions,
  scope,
  blocked,
  refusedPiece,
  refusal,
  pickersOff,
  submitting,
  onPick,
  onSplit,
}: {
  env?: RunEnv;
  versions: ReturnType<typeof useRunVersions>;
  scope: RunScope;
  blocked: string | null;
  // The picker a refusal names, and its words.
  refusedPiece: Piece | null;
  refusal: string | null;
  // The versions fell back and wait for the user to take them.
  pickersOff: boolean;
  submitting: boolean;
  onPick: (piece: Piece, id: string) => void;
  onSplit: (split: Split | null) => void;
}) {
  const { versioned, options, unoffered, selected } = versions;
  const { runAll, runSplit, splitKeys, lockedVersion } = scope;
  // A whole split names its lock and how many run; a pick of its scenarios shows in the list instead.
  const splitLine = runAll && runSplit && !blocked && lockedVersion && (
    <Typography sx={{ typography: "s3", color: "text.secondary" }}>
      {COPY.split.line(
        runSplit,
        splitKeys?.length ?? lockedVersion[runSplit],
        lockedVersion.label,
      )}
    </Typography>
  );
  return (
    <>
      {versioned &&
        ROW_ORDER.filter(
          (piece) =>
            piece !== "agent" || !env?.composition || options.agent.length,
        ).map((piece) => (
          <VersionPickerRow
            key={piece}
            piece={piece}
            agentName={env?.testSubject?.name}
            value={selected[piece]}
            options={options[piece]}
            unoffered={piece === "agent" ? unoffered : []}
            disabled={submitting || pickersOff}
            errorText={refusedPiece === piece ? refusal : null}
            onChange={(id) => onPick(piece, id)}
          />
        ))}
      {lockedVersion && (
        <SplitRow
          lockedVersion={lockedVersion}
          testOnly={Boolean(env?.benchmarkRelease?.testOnly)}
          value={runSplit}
          line={splitLine}
          disabled={submitting}
          onChange={(next) => onSplit(next as Split | null)}
        />
      )}
    </>
  );
}
