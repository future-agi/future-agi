import { useState } from "react";
import { Alert, Box, Button, Stack, Typography } from "@mui/material";

import CodeBlock from "src/components/code-block";
import { useCreateTrainerKey } from "src/api/rl-training/trainerKey";
import { REPLAY_BLOCK_CLASS } from "src/utils/sessionReplayPolicy";

interface TrainerKey {
  apiKey?: string;
  secretKey?: string;
}

// The API client rejects with the response's error body ({ message, result, ... }).
function mintErrorMessage(error: unknown): string {
  const body = (error ?? {}) as { message?: unknown; result?: unknown };
  const server =
    typeof body.message === "string" && body.message
      ? body.message
      : typeof body.result === "string" && body.result
        ? body.result
        : "";
  return server
    ? `Could not mint an RL trainer key: ${server}`
    : "Could not mint an RL trainer key.";
}

export default function TrainerKeyMint({ envId }: { envId: string }) {
  // Nothing keeps the secret once the drawer closes.
  const mint = useCreateTrainerKey(envId, {
    gcTime: 0,
    networkMode: "always",
  });
  // A secret is shown once, so the last one stays while another is minted, and if that fails.
  const [mintedKey, setMintedKey] = useState<TrainerKey | null>(null);

  return (
    <Stack spacing={1}>
      <Typography sx={{ typography: "s3", color: "text.secondary" }}>
        Mint an <code>rl_trainer</code> key scoped to this environment so your
        external trainer can access the train split only.
      </Typography>
      <Box>
        <Button
          size="small"
          variant="outlined"
          onClick={() => mint.mutate({}, { onSuccess: setMintedKey })}
          disabled={mint.isPending}
        >
          {mint.isPending ? "Minting key..." : "Mint RL trainer key"}
        </Button>
      </Box>
      {mint.error && (
        <Alert severity="error">{mintErrorMessage(mint.error)}</Alert>
      )}
      {mintedKey && (
        <Stack spacing={1} className={REPLAY_BLOCK_CLASS} data-sentry-block>
          <Alert severity="success">
            Save these credentials now — the secret key is shown once.
          </Alert>
          <CodeBlock
            code={`export FI_RL_API_KEY="${mintedKey.apiKey ?? ""}"
export FI_RL_SECRET_KEY="${mintedKey.secretKey ?? ""}"`}
            ariaLabel="Copy: RL trainer credentials"
            quietScrollbar
          />
        </Stack>
      )}
    </Stack>
  );
}
