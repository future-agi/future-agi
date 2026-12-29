import { useState } from "react";
import { Button, Stack, Typography } from "@mui/material";
import { HostedAgentDialog } from "src/pages/dashboard/harness/ReleaseGallery";
import { BTN_SX, T12 } from "../../drawerStyles";
import { displayNameOf, suitesOf } from "./readyWorldText";
import type { ReadyWorld } from "./readyWorld.types";

interface HostedAgentOfferProps {
  world: ReadyWorld;
  disabled: boolean;
}

/** Runs a Playground agent against the world, for someone with no endpoint of their own. */
export default function HostedAgentOffer({
  world,
  disabled,
}: HostedAgentOfferProps) {
  const [open, setOpen] = useState(false);
  return (
    <>
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        spacing={1}
        sx={{
          px: 1.5,
          py: 1,
          borderRadius: 1,
          border: "1px solid",
          borderColor: "divider",
        }}
      >
        <Typography sx={{ ...T12, color: "text.secondary" }}>
          No external endpoint? Run a Playground / hosted chat agent directly
          against this environment.
        </Typography>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          disabled={disabled}
          onClick={() => setOpen(true)}
          sx={{ ...BTN_SX, flexShrink: 0 }}
        >
          Run Playground agent
        </Button>
      </Stack>
      {open && (
        <HostedAgentDialog
          release={
            world.release || {
              name: displayNameOf(world),
              suites: suitesOf(world),
            }
          }
          open={open}
          onClose={() => setOpen(false)}
        />
      )}
    </>
  );
}
