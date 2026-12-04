import PropTypes from "prop-types";
import { Button, Typography } from "@mui/material";
import { ConfirmDialog } from "src/components/custom-dialog";
import { lockPatch, nextSplitOf } from "../../_mock/release";

/* The lock confirmation, shared by the Release card and the RL access tab:
   it names the split that freezes. */
export default function RlLockDialog({
  env,
  envState,
  patch,
  version,
  onClose,
}) {
  const { train, test } = nextSplitOf(envState);
  return (
    <ConfirmDialog
      open
      onClose={onClose}
      PaperProps={{ sx: { maxWidth: 480 } }}
      title={`Lock release ${version}?`}
      content={
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {`Train ${train.length} · Test ${test.length}. Each scenario keeps its split. Edits make a new version.`}
        </Typography>
      }
      action={
        <Button
          size="small"
          variant="contained"
          color="primary"
          onClick={() => {
            onClose();
            patch?.(lockPatch(env, envState));
          }}
        >
          Lock release
        </Button>
      }
    />
  );
}
RlLockDialog.propTypes = {
  env: PropTypes.object.isRequired,
  envState: PropTypes.object.isRequired,
  patch: PropTypes.func,
  version: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
};
