import { useEffect, useMemo } from "react";
import PropTypes from "prop-types";
import { Box, Button, Typography } from "@mui/material";
import ConfirmDialog from "src/components/custom-dialog/confirm-dialog";
import { useDeleteEnvironment } from "src/api/simulate-environments/environments";
import {
  harnessJobToEnvironment,
  useHarnessJob,
} from "src/api/simulate-environments/environment";
import useDeleteRefusal from "../hooks/useDeleteRefusal";
import { BUILD_STATUS } from "../myEnvironments.constants";
import { REPLACED_ENV_COPY as C } from "./workspace.constants";

const STOPPED = [BUILD_STATUS.FAILED, BUILD_STATUS.NEEDS_INPUT];

// After New build on a stopped build that can't be resumed, offers to delete the
// stopped environment this build replaces: only a stopped one, never this page's own.
export default function ReplacedEnvPrompt({ replacedId, currentId, onDone }) {
  const other = Boolean(replacedId) && replacedId !== currentId;
  const job = useHarnessJob(replacedId, { enabled: other });
  const replaced = useMemo(
    () => (job.data ? harnessJobToEnvironment(job.data).env : null),
    [job.data],
  );
  const stopped = STOPPED.includes(replaced?.buildStatus);
  const deleteEnv = useDeleteEnvironment();
  const { showDeleteRefusal, unlockConfirm } = useDeleteRefusal();

  // Nothing to offer: drop the param so it can't come back later.
  const settled = !other || job.isError || (job.isSuccess && !stopped);
  useEffect(() => {
    if (replacedId && settled) onDone();
  }, [replacedId, settled, onDone]);

  return (
    <>
      <ConfirmDialog
        open={other && stopped}
        onClose={onDone}
        title={C.title}
        cancelLabel={C.keep}
        content={
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>
            <Box component="span" sx={{ fontWeight: 600 }}>
              {replaced?.name}
            </Box>{" "}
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
  currentId: PropTypes.string,
  onDone: PropTypes.func.isRequired,
};
