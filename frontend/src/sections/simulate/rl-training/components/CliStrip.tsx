import { Box, Stack, ToggleButton, ToggleButtonGroup, Typography } from "@mui/material";

import CodeBlock from "src/components/code-block";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";

import { CLI_STATUS_LABEL, commandsFor, type CliStatus, type CliValues } from "../rlCli";
import type { DoIn } from "../useDoIn";
import { RL_COPY, stageMeta, type RlStageId } from "../rlTraining.constants";

// A command or code block's status: Works today, In review or Planned.
export function StatusTag({ status }: { status: CliStatus }) {
  const role = status === "works" ? "success" : "neutral";
  return <StatusBadge role={role} variant="badge" size="sm" label={CLI_STATUS_LABEL[status]} dot={false} />;
}

// "Do this in: App | Terminal", beside the step's title.
export function DoInSwitch({ value, onChange, stage }: { value: DoIn; onChange: (v: DoIn) => void; stage: RlStageId }) {
  return (
    <Stack direction="row" spacing={0.75} alignItems="center">
      <Typography sx={{ typography: "s3", color: "text.tertiary", whiteSpace: "nowrap" }}>{RL_COPY.doIn}</Typography>
      <ToggleButtonGroup
        exclusive
        size="small"
        value={value}
        onChange={(_, v: DoIn | null) => v && onChange(v)}
        aria-label={RL_COPY.doIn}
        data-testid={`rl-do-in-${stage}`}
      >
        <ToggleButton value="app" sx={{ px: 1.25, py: 0.25, gap: 0.5 }}>
          <Iconify icon="solar:monitor-linear" width={14} />
          {RL_COPY.app}
        </ToggleButton>
        <ToggleButton value="terminal" sx={{ px: 1.25, py: 0.25, gap: 0.5 }}>
          <Iconify icon="solar:code-square-linear" width={14} />
          {RL_COPY.terminal}
        </ToggleButton>
      </ToggleButtonGroup>
    </Stack>
  );
}

/*
  The step's Terminal view: its commands, Works today first, then In review,
  then Planned (greyed), with this environment's values filled in. It takes the
  place of the step's App view, so the two never sit on one screen.
*/
export default function TerminalView({ stage, values }: { stage: RlStageId; values: CliValues }) {
  const groups = commandsFor(stage, values);
  const inCode = stageMeta(stage).zone === "code";
  if (!groups.length) {
    return (
      <Typography sx={{ typography: "s1", color: "text.secondary" }} data-testid={`rl-cli-${stage}`}>
        {RL_COPY.terminalNone}
      </Typography>
    );
  }
  return (
    <Stack spacing={2} data-testid={`rl-cli-${stage}`}>
      <Typography sx={{ typography: inCode ? "m3" : "s1", color: inCode ? "text.primary" : "text.secondary" }}>
        {inCode ? RL_COPY.terminalCodeIntro : RL_COPY.terminalIntro}
      </Typography>
      {groups.map((group) => (
        <Stack key={group.status} spacing={1} data-testid={`rl-cli-group-${group.status}`}>
          <Box>
            <StatusTag status={group.status} />
          </Box>
          {group.commands.map((c) => (
            <Box key={c.id} sx={{ opacity: group.status === "planned" ? 0.6 : 1 }}>
              {c.note && <Typography sx={{ typography: "s3", color: "text.secondary", mb: 0.5 }}>{c.note}</Typography>}
              <CodeBlock code={c.cmd} ariaLabel={`Copy: ${c.cmd.split("\n")[0]}`} wrap />
            </Box>
          ))}
        </Stack>
      ))}
    </Stack>
  );
}
