import { forwardRef } from "react";
import { Button } from "@mui/material";
import type { ButtonProps } from "@mui/material";

import Iconify from "src/components/iconify";

import { FIX_WITH_CODING_AGENT } from "./codingAgentBrief";

type FixWithCodingAgentButtonProps = Omit<ButtonProps, "variant" | "children">;

// Opens the run's brief for the person's own coding agent. It sits next to Run
// Epoch; the caller shows it only on a finished run while coding-agent attempts
// are on (useCodingAgentAttemptsEnabled). It takes a ref, so a Tooltip can wrap it.
const FixWithCodingAgentButton = forwardRef<
  HTMLButtonElement,
  FixWithCodingAgentButtonProps
>(function FixWithCodingAgentButton(props, ref) {
  return (
    <Button
      ref={ref}
      variant="outlined"
      size="small"
      startIcon={<Iconify icon="solar:programming-linear" width={15} />}
      {...props}
    >
      {FIX_WITH_CODING_AGENT}
    </Button>
  );
});

export default FixWithCodingAgentButton;
