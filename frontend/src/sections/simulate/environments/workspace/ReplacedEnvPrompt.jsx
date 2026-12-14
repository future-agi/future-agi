import PropTypes from "prop-types";
import { Button, Typography } from "@mui/material";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import { useDeleteEnvironment } from "src/api/simulate-environments/environments";
import useDeleteRefusal from "../hooks/useDeleteRefusal";
import { REPLACED_ENV_COPY as C } from "./workspace.constants";

// After New build on a stopped build that can't be resumed, offers to delete the
// stopped environment this build replaces.
export default function ReplacedEnvPrompt({ replacedId, onDone }) {
  const deleteEnv = useDeleteEnvironment();
  const { showDeleteRefusal, unlockConfirm } = useDeleteRefusal();

  return (
    <>
      <ConfirmDialog
        open={Boolean(replacedId)}
        onClose={onDone}
        title={C.title}
        cancelLabel={C.keep}
        content={
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>
            {C.body}
          </Typography>
        }
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            disabled={deleteEnv.isPending}
            onClick={() =>
              deleteEnv.mutate(replacedId, {
                onSuccess: onDone,
                onError: (error) => {
                  onDone();
                  showDeleteRefusal(replacedId, error);
                },
              })
            }
          >
            {C.confirm}
          </Button>
        }
      />
      {unlockConfirm}
    </>
  );
}

ReplacedEnvPrompt.propTypes = {
  replacedId: PropTypes.string,
  onDone: PropTypes.func.isRequired,
};
