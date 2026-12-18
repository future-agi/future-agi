import React, { useState } from "react";
import { IconButton, Popover, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import StepConcurrencyControl from "./StepConcurrencyControl";

export default function AgentSettingsButton() {
  const [anchorEl, setAnchorEl] = useState(null);

  return (
    <>
      <CustomTooltip type="" size="small" title="Agent settings" arrow>
        <IconButton
          size="small"
          aria-label="Agent settings"
          onClick={(event) => setAnchorEl(event.currentTarget)}
        >
          <Iconify icon="solar:settings-linear" width={20} />
        </IconButton>
      </CustomTooltip>
      <Popover
        open={Boolean(anchorEl)}
        anchorEl={anchorEl}
        onClose={() => setAnchorEl(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <Stack gap={1.5} sx={{ p: 1.5, width: 320 }}>
          <Typography typography="m3" color="text.primary">
            Agent settings
          </Typography>
          <StepConcurrencyControl />
        </Stack>
      </Popover>
    </>
  );
}
