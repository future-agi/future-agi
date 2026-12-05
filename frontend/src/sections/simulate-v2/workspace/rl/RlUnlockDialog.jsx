import PropTypes from "prop-types";
import { Button, Typography } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import { unlockPatch } from "../../_mock/release";

/* Unlock a locked release: its running attempts stop (cancelled · unlocked),
   its scores stay, and each scenario keeps its split for the next lock. */
export default function RlUnlockDialog({ envState, patch, version, onClose }) {
  return (
    <ConfirmDialog
      open
      onClose={onClose}
      PaperProps={{ sx: { maxWidth: 480 } }}
      title={`Unlock ${version}?`}
      content={
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {`Training runs on ${version} stop, and attempts still running end Not scored. Scores stay; each scenario keeps its split.`}
        </Typography>
      }
      action={
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={() => {
            onClose();
            patch?.(unlockPatch(envState));
          }}
        >
          Unlock
        </Button>
      }
    />
  );
}
RlUnlockDialog.propTypes = {
  envState: PropTypes.object.isRequired,
  patch: PropTypes.func,
  version: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
};
