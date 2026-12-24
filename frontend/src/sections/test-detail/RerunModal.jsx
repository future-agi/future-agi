import { LoadingButton } from "@mui/lab";
import {
  Box,
  Button,
  Dialog,
  DialogContent,
  DialogTitle,
  FormControl,
  FormControlLabel,
  IconButton,
  Radio,
  RadioGroup,
  Typography,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useEffect, useRef, useState } from "react";
import Iconify from "src/components/iconify";
import { enqueueSnackbar } from "src/components/snackbar";
import { RerunTestOptions } from "./common";
import { selectAllRerunCalls } from "./rerunSelectAll";
import { useRerunTest } from "src/api/tests/testDetails";
import { AGENT_TYPES } from "../agents/constants";

const RerunModal = ({
  open,
  onClose,
  selectedNodes,
  selectAll,
  selectedCount,
  getView,
  executionId,
  agentType,
}) => {
  const [rerunType, setRerunType] = useState(
    agentType === AGENT_TYPES.CHAT
      ? RerunTestOptions.EVAL_ONLY
      : RerunTestOptions.CALL_AND_EVAL,
  );

  const { mutate: rerunTest, isPending: isRerunPending } = useRerunTest(
    executionId,
    {
      onSuccess: (response) => {
        const dispatchError = response?.data?.dispatch_error;
        // The server answers 200 even when it did not rerun some calls.
        const failedReruns = response?.data?.failed_reruns ?? [];
        if (dispatchError) {
          enqueueSnackbar(response?.data?.message || dispatchError, {
            variant: "error",
          });
        } else if (failedReruns.length) {
          enqueueSnackbar(
            `${failedReruns.length} not rerun: ${failedReruns[0].error}`,
            { variant: "error" },
          );
        }
        onClose();
      },
    },
  );

  const [isReadingCalls, setIsReadingCalls] = useState(false);
  // Closing the window while the calls are read cancels the rerun.
  const openRef = useRef(open);
  useEffect(() => {
    openRef.current = open;
    return () => {
      openRef.current = false;
    };
  }, [open]);

  const handleRun = async () => {
    let calls = { select_all: false, call_execution_ids: selectedNodes };
    if (selectAll) {
      setIsReadingCalls(true);
      try {
        calls = await selectAllRerunCalls({
          executionId,
          view: getView?.(),
          excludedIds: selectedNodes,
          count: selectedCount,
        });
      } catch {
        if (openRef.current) {
          enqueueSnackbar(
            "Couldn't read the selected calls. Nothing was rerun. Try again.",
            { variant: "error" },
          );
        }
        return;
      } finally {
        setIsReadingCalls(false);
      }
      if (!openRef.current) return;
      if (!calls) {
        enqueueSnackbar(
          "The calls in the table changed. Nothing was rerun. Select them again.",
          { variant: "warning" },
        );
        onClose();
        return;
      }
    }
    rerunTest({ ...calls, rerun_type: rerunType });
  };

  return (
    <Dialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 560 } }}
      fullWidth
    >
      <DialogTitle
        sx={{
          padding: 2,
          borderBottom: "1px solid",
          borderColor: "action.hover",
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
        }}
      >
        <Typography typography="m3" fontWeight="fontWeightMedium">
          Rerun Test
        </Typography>
        <IconButton
          onClick={onClose}
          sx={{
            color: "text.primary",
          }}
          size="small"
        >
          <Iconify icon="solar:close-linear" width={14} height={14} />
        </IconButton>
      </DialogTitle>
      <DialogContent
        sx={{
          padding: "16px !important",
          display: "flex",
          flexDirection: "column",
          gap: 2,
        }}
      >
        <Box sx={{ display: "flex", flexDirection: "column", gap: 1 }}>
          <Typography typography="m3" fontWeight="fontWeightMedium">
            {selectedCount} rows selected
          </Typography>
          <FormControl>
            {agentType === AGENT_TYPES.CHAT ? (
              <Typography typography="m3">
                Only evals can be re-run for selected chats
              </Typography>
            ) : (
              <RadioGroup
                name="radio-buttons-group"
                value={rerunType}
                onChange={(e) => setRerunType(e.target.value)}
              >
                <FormControlLabel
                  value={RerunTestOptions.EVAL_ONLY}
                  control={<Radio />}
                  label="Run Evals"
                />
                {agentType === AGENT_TYPES.VOICE && (
                  <FormControlLabel
                    value={RerunTestOptions.CALL_AND_EVAL}
                    control={<Radio />}
                    label="Run test + Evals"
                  />
                )}
              </RadioGroup>
            )}
          </FormControl>
        </Box>
        <Box
          sx={{
            display: "flex",
            flexDirection: "row",
            justifyContent: "flex-end",
            gap: 2,
            alignItems: "center",
          }}
        >
          <Button onClick={onClose} variant="outlined" size="small">
            Cancel
          </Button>
          <LoadingButton
            size="small"
            variant="contained"
            color="primary"
            loading={isReadingCalls || isRerunPending}
            onClick={handleRun}
          >
            Run
          </LoadingButton>
        </Box>
      </DialogContent>
    </Dialog>
  );
};

RerunModal.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  selectedNodes: PropTypes.array.isRequired,
  selectAll: PropTypes.bool.isRequired,
  selectedCount: PropTypes.number.isRequired,
  // The search, filters and total the table was last read with.
  getView: PropTypes.func,
  executionId: PropTypes.string.isRequired,
  agentType: PropTypes.string,
};

export default RerunModal;
