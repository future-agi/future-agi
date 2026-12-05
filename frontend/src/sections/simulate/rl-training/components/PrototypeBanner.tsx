import { useState } from "react";
import { Box, Dialog, DialogContent, DialogTitle, IconButton, Link, Stack, Typography } from "@mui/material";

import Iconify from "src/components/iconify";
import { UI_ONLY_FEATURES } from "src/sections/simulate/environments/uiOnlyFeatures";

import { RL_COPY } from "../rlTraining.constants";

type Feature = { label: string; ask: string };

// The RL entries of the UI-only list: one per sample element.
const RL_FEATURES = Object.entries(UI_ONLY_FEATURES as Record<string, Feature>).filter(([id]) => id.startsWith("rl") || id === "runEstimate");

/*
  One quiet line for the whole RL journey instead of a "UI only" pill on every
  sample element. The link lists each sample element and what its backend needs.
*/
export default function PrototypeBanner() {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Stack direction="row" spacing={0.75} alignItems="center" data-testid="rl-prototype-banner" sx={{ color: "text.tertiary" }}>
        <Iconify icon="solar:info-circle-linear" width={14} />
        <Typography sx={{ typography: "s3" }}>{RL_COPY.prototype}</Typography>
        <Link component="button" type="button" underline="hover" onClick={() => setOpen(true)} sx={{ typography: "s3" }}>
          {RL_COPY.prototypeLink}
        </Link>
      </Stack>
      <Dialog open={open} onClose={() => setOpen(false)} maxWidth="sm" fullWidth>
        <DialogTitle sx={{ typography: "m3", display: "flex", alignItems: "center" }}>
          {RL_COPY.prototypeTitle}
          <IconButton aria-label="Close" size="small" onClick={() => setOpen(false)} sx={{ ml: "auto" }}>
            <Iconify icon="solar:close-circle-linear" width={18} />
          </IconButton>
        </DialogTitle>
        <DialogContent>
          <Stack spacing={1.5} data-testid="rl-prototype-list">
            {RL_FEATURES.map(([id, f]) => (
              <Box key={id}>
                <Typography sx={{ typography: "s1", fontWeight: 500 }}>{f.label}</Typography>
                <Typography sx={{ typography: "s3", color: "text.secondary" }}>Needs {f.ask}.</Typography>
              </Box>
            ))}
          </Stack>
        </DialogContent>
      </Dialog>
    </>
  );
}
