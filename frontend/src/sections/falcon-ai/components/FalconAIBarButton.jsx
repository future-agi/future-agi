import React from "react";
import IconButton from "@mui/material/IconButton";
import CustomTooltip from "src/components/tooltip";
import FalconIcon from "./FalconIcon";
import useFalconLauncher from "../hooks/useFalconLauncher";
import { FALCON_ARIA_KEYSHORTCUTS } from "../shortcut";

// The Falcon AI launcher as a button in the Omega mobile bar (Agent
// infrastructure routes below md). A floating button there covered page
// content at phone width (MA-N4 gap 4); in the bar it sits in sticky chrome,
// out of the content flow. Same action and same hiding rules as the floating
// button, and drawn for everyone as it is. It binds no key itself:
// FalconAIFab binds Cmd/Ctrl+I, and Cmd/Ctrl+K is the command palette's.
export default function FalconAIBarButton() {
  const { openFalconAI, hidden } = useFalconLauncher();
  if (hidden) return null;

  return (
    <CustomTooltip title="Falcon AI" show={true} placement="bottom-end" arrow>
      <IconButton
        size="small"
        onClick={openFalconAI}
        aria-label="Falcon AI"
        aria-keyshortcuts={FALCON_ARIA_KEYSHORTCUTS}
        data-testid="falcon-ai-launcher"
        data-placement="bar"
        sx={{
          flexShrink: 0,
          bgcolor: "primary.main",
          color: "primary.contrastText",
          "&:hover": { bgcolor: "primary.dark" },
          "&.Mui-focusVisible": {
            outline: "2px solid",
            outlineColor: "primary.main",
            outlineOffset: 2,
          },
        }}
      >
        <FalconIcon sx={{ fontSize: 14 }} />
      </IconButton>
    </CustomTooltip>
  );
}
