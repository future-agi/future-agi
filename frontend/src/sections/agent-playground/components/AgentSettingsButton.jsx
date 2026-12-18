import React, { useRef, useState } from "react";
import { IconButton, Popover, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import StepConcurrencyControl from "./StepConcurrencyControl";

export default function AgentSettingsButton() {
  const [anchorEl, setAnchorEl] = useState(null);
  // A save started on blur must finish before the popover closes, so its
  // error can still be shown next to the field.
  const busyRef = useRef(false);

  const handleClose = () => {
    if (busyRef.current) return;
    setAnchorEl(null);
  };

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
        onClose={handleClose}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        <Stack gap={1.5} sx={{ p: 1.5, width: 320 }}>
          <Typography typography="m3" color="text.primary">
            Agent settings
          </Typography>
          <StepConcurrencyControl
            onBusyChange={(busy) => {
              busyRef.current = busy;
            }}
          />
        </Stack>
      </Popover>
    </>
  );
}
