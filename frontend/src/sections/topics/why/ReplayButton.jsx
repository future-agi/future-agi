import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Tooltip } from "@mui/material";
import Iconify from "src/components/iconify";
import { enqueueSnackbar } from "src/components/snackbar";
import { actionErrorMessage } from "src/sections/projects/requestErrors";
import { replayRefusalText, requestReplay } from "./whyReplay";

// The verdict's replay button. A click asks the server for the replay;
// while Simulate cannot play back recorded tool replies the server refuses
// it, and the button then stays disabled with the server's reason and what
// the replay would take, so nothing pretends to have run.

export default function ReplayButton({
  action,
  explanationId,
  onClicked,
  onStarted,
  buttonProps,
}) {
  const [busy, setBusy] = useState(false);
  const [refusal, setRefusal] = useState("");

  if (refusal) {
    return (
      <Tooltip title={refusal} describeChild arrow>
        {/* Focusable, so the reason shows from the keyboard too. */}
        <Box component="span" tabIndex={0} data-testid="why-replay-refused">
          <Button
            {...buttonProps}
            disabled
            startIcon={<Iconify icon="solar:play-linear" width={14} />}
          >
            {action.label}
          </Button>
        </Box>
      </Tooltip>
    );
  }

  const replay = async () => {
    if (busy || !explanationId) return;
    onClicked?.(action.id);
    setBusy(true);
    try {
      const answer = await requestReplay(explanationId);
      if (answer.refused) {
        const text = replayRefusalText(answer.refused);
        setRefusal(text);
        enqueueSnackbar(text, { variant: "info" });
      } else {
        onStarted?.(answer.started);
      }
    } catch (err) {
      enqueueSnackbar(
        actionErrorMessage(err, { fallback: "Couldn't start the replay." }),
        { variant: "error" },
      );
    } finally {
      setBusy(false);
    }
  };

  const button = (
    <Button
      {...buttonProps}
      disabled={busy || !explanationId}
      onClick={replay}
      startIcon={<Iconify icon="solar:play-linear" width={14} />}
    >
      {action.label}
    </Button>
  );
  if (!action.tip) return button;
  return (
    <Tooltip title={action.tip} describeChild arrow>
      {button}
    </Tooltip>
  );
}

ReplayButton.propTypes = {
  /** replayAction(result): `{ id, label, tip }`. */
  action: PropTypes.shape({
    id: PropTypes.string.isRequired,
    label: PropTypes.string.isRequired,
    tip: PropTypes.string,
  }).isRequired,
  /** The explanation whose conversations are replayed. */
  explanationId: PropTypes.string,
  /** Called with the action's id when it is clicked. */
  onClicked: PropTypes.func,
  /** Called with the server's answer once a replay starts. */
  onStarted: PropTypes.func,
  /** The verdict button's shared props (size, variant, test id). */
  buttonProps: PropTypes.object,
};
