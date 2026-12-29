import { Button } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { RUN_DIALOG_COPY as COPY } from "../../workspace.constants";
import { READY_TO_RUN_COPY } from "../readiness/readiness.constants";

const RUN_BUTTON_MIN_WIDTH = 144;

export default function RunPlanFooter({
  runLabel,
  canSubmit,
  submitting,
  pairChecking,
  onCancel,
  onRun,
}: {
  runLabel: string;
  canSubmit: boolean;
  submitting: boolean;
  // The picked versions are being checked together; the tooltip says Run waits for it.
  pairChecking: boolean;
  onCancel: () => void;
  onRun: () => void;
}) {
  return (
    <>
      <Button
        variant="outlined"
        onClick={onCancel}
        disabled={submitting}
        sx={{ color: "text.primary", borderColor: "divider" }}
      >
        {COPY.cancel}
      </Button>
      <CustomTooltip
        show={pairChecking}
        type="black"
        size="small"
        arrow
        title={READY_TO_RUN_COPY.states.checking}
      >
        <span>
          <Button
            variant="contained"
            color="primary"
            onClick={onRun}
            disabled={!canSubmit}
            data-testid="run-submit"
            startIcon={<Iconify icon="solar:play-bold" width={14} />}
            sx={{ transition: "none", minWidth: RUN_BUTTON_MIN_WIDTH }}
          >
            {runLabel}
          </Button>
        </span>
      </CustomTooltip>
    </>
  );
}
