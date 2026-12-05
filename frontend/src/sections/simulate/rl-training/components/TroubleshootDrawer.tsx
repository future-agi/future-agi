import { Box, Stack, Typography } from "@mui/material";

import SideDrawer from "src/sections/simulate/environments/components/SideDrawer";

import { RL_ERRORS } from "../rlErrors";
import { RL_STAGES, type RlStageId } from "../rlTraining.constants";

interface TroubleshootDrawerProps {
  // The step the drawer was opened from; its problems come first.
  stage: RlStageId | null;
  onClose: () => void;
}

/*
  Every refusal and failure, grouped by step, with the same words the inline
  refusals use (rlErrors.ts). Opened from any step's "Something not working?".
*/
export default function TroubleshootDrawer({ stage, onClose }: TroubleshootDrawerProps) {
  const order = stage ? [stage, ...RL_STAGES.map((s) => s.id).filter((id) => id !== stage)] : RL_STAGES.map((s) => s.id);
  return (
    <SideDrawer open={Boolean(stage)} onClose={onClose} width={560}>
      <Stack sx={{ height: "100%" }} data-testid="rl-troubleshoot">
        <Box sx={{ px: 3, pt: 1.5, pb: 1.5, borderBottom: "1px solid", borderColor: "divider" }}>
          <Typography sx={{ typography: "m1" }}>Something not working?</Typography>
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            Every refusal and failure, what it means, and what to do. The code in small text is what your trainer or the SDK sees.
          </Typography>
        </Box>
        <Box sx={{ flex: 1, overflow: "auto", px: 3, py: 2 }}>
          <Stack spacing={2.5}>
            {order.map((id) => {
              const entries = RL_ERRORS.filter((e) => e.step === id);
              if (!entries.length) return null;
              const meta = RL_STAGES.find((s) => s.id === id);
              const n = RL_STAGES.findIndex((s) => s.id === id) + 1;
              return (
                <Box key={id} data-testid={`rl-troubleshoot-${id}`}>
                  <Typography sx={{ typography: "m3", mb: 1 }}>
                    Step {n}. {meta?.label}
                    {id === stage ? " (this step)" : ""}
                  </Typography>
                  <Stack spacing={1.25}>
                    {entries.map((e) => (
                      <Box key={e.id} sx={{ borderLeft: "2px solid", borderColor: "divider", pl: 1.5 }}>
                        <Typography sx={{ typography: "s1", fontWeight: 500 }}>{e.title}</Typography>
                        <Typography sx={{ typography: "s1", color: "text.secondary" }}>{e.body}</Typography>
                        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 0.25 }}>
                          {e.what} · Retries by itself: {e.retries} · Charged: {e.charged} ·{" "}
                          <Box component="code" sx={{ fontFamily: "monospace" }}>
                            {e.codes.join(", ")}
                            {e.status ? ` (${e.status})` : ""}
                          </Box>
                        </Typography>
                      </Box>
                    ))}
                  </Stack>
                </Box>
              );
            })}
          </Stack>
        </Box>
      </Stack>
    </SideDrawer>
  );
}
