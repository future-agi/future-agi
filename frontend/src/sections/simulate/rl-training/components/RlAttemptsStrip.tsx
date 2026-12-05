import { Box, Button, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import UiOnlyFlag from "src/sections/simulate/environments/components/UiOnlyFlag";

import { useTrainingRuns } from "../rlApi";

interface RlAttemptsStripProps {
  envId: string;
  // Opens the Train with RL tab at its Results step.
  onOpen: () => void;
}

const num = new Intl.NumberFormat("en-US");

/*
  One line at the top of the Runs tab for a trainer's practice attempts. They
  are a different record from runs (one RlSession each, thousands per training
  run), so they are summarised here and listed in the RL tab, keeping the Runs
  tab usable while RL shows where people look for runs. Hidden until a trainer
  has sent attempts.
*/
export default function RlAttemptsStrip({ envId, onOpen }: RlAttemptsStripProps) {
  const { data: runs } = useTrainingRuns(envId);
  if (!runs.length) return null;
  const attempts = runs.reduce((s, r) => s + r.attempts, 0);
  return (
    <Box
      data-testid="rl-attempts-strip"
      sx={{ mx: 2, mt: 1.5, px: 1.5, py: 1, border: "1px solid", borderColor: "divider", borderRadius: "8px" }}
    >
      <Stack direction="row" spacing={1} alignItems="center">
        <Iconify icon="solar:cpu-bolt-linear" width={16} sx={{ color: "text.secondary" }} />
        <Typography sx={{ typography: "s1", flex: 1 }}>
          Practice attempts from your trainer: {num.format(attempts)} in {runs.length} training {runs.length === 1 ? "run" : "runs"}
        </Typography>
        <UiOnlyFlag feature="rlAttempts" />
        <Button size="small" variant="text" onClick={onOpen} endIcon={<Iconify icon="solar:arrow-right-linear" width={14} />}>
          Open
        </Button>
      </Stack>
    </Box>
  );
}
