import { Box, Button } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import {
  SCENARIOS_COPY,
  SCENARIO_TOOLBAR_COMPACT,
  scenarioToolbarButtonSx,
} from "../scenarios.constants";

interface AddScenariosButtonProps {
  onClick: () => void;
  // Why it can't be used, if it can't.
  lockReason?: string | null;
  short?: boolean;
}

// The add CTA. Rendered in two places (the toolbar when the list is populated, and
// the empty placeholder), so it lives here as one node. It opens the Add
// scenarios panel. A locked template or a Viewer gets it disabled, with the
// reason on a tooltip; the span keeps the tooltip firing over the disabled
// button.
// `short` is the toolbar form: the list it sits on says what gets added, so the
// visible label drops the noun and the accessible name keeps it.
export default function AddScenariosButton({
  onClick,
  lockReason,
  short = false,
}: AddScenariosButtonProps) {
  const addLabelTail = SCENARIOS_COPY.addLabel.slice(
    SCENARIOS_COPY.addShortLabel.length,
  );
  return (
    <CustomTooltip
      show={!!lockReason}
      type="black"
      arrow
      size="small"
      title={lockReason}
    >
      <Box component="span" sx={{ display: "inline-flex", flexShrink: 0 }}>
        <Button
          variant="contained"
          color="primary"
          size="small"
          disabled={!!lockReason}
          onClick={onClick}
          aria-label={SCENARIOS_COPY.addLabel}
          startIcon={<Iconify icon="solar:add-circle-linear" width={14} />}
          sx={{
            ...scenarioToolbarButtonSx,
            [SCENARIO_TOOLBAR_COMPACT]: { px: 1 },
          }}
        >
          {short ? (
            SCENARIOS_COPY.addShortLabel
          ) : (
            <Box component="span">
              {SCENARIOS_COPY.addShortLabel}
              <Box
                component="span"
                sx={{ [SCENARIO_TOOLBAR_COMPACT]: { display: "none" } }}
              >
                {addLabelTail}
              </Box>
            </Box>
          )}
        </Button>
      </Box>
    </CustomTooltip>
  );
}
