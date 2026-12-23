import {
  Alert,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
} from "@mui/material";
import PropTypes from "prop-types";
import React, { useMemo, useState } from "react";
import { useAgentConfigForm, useAgentSubmit } from "../useAgentConfigForm";
import { createAgentDefinitionSchema } from "../helper";
import KeyConfiguration from "./KeyConfiguration";
import { LoadingButton } from "@mui/lab";
import { ClosableDialog } from "src/components/custom-dialog";
import { enqueueSnackbar } from "src/components/snackbar";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";

const UpdateKeysDialogChild = ({
  agentDetails,
  isSaving,
  onSavingChange,
  onClose,
  onComplete,
  agentDefinitionId,
}) => {
  const defaultValue = useMemo(() => {
    if (!agentDetails) return null;
    return {
      ...agentDetails,
      api_key: agentDetails.api_key,
      configuration_snapshot: {
        ...agentDetails.configuration_snapshot,
        commit_message: "Updated keys",
      },
    };
  }, [agentDetails]);
  const schema = useMemo(
    () =>
      createAgentDefinitionSchema({ keysRequired: true, agentDefinitionId }),
    [agentDefinitionId],
  );
  const { control, handleSubmit, reset, formState } = useAgentConfigForm(
    schema,
    defaultValue,
  );

  const { canEdit } = useSimulationAccess();
  const { onSubmit, error } = useAgentSubmit({
    agentDefinitionId,
    reset,
    enqueueSnackbar,
    onClose: onComplete,
  });

  const { errors, isSubmitting } = formState;

  const save = async (data) => {
    onSavingChange(true);
    try {
      await onSubmit(data);
    } finally {
      onSavingChange(false);
    }
  };

  return (
    <Box
      component="form"
      noValidate
      onSubmit={handleSubmit(save)}
      sx={{ display: "contents" }}
    >
      <DialogTitle sx={{ padding: 2 }}>
        Update Keys for {agentDetails?.configuration_snapshot?.agent_name}
      </DialogTitle>
      <DialogContent sx={{ padding: 2 }}>
        <Box
          sx={{ display: "flex", flexDirection: "column", gap: 2, paddingY: 1 }}
        >
          {error && <Alert severity="error">{error}</Alert>}
          <KeyConfiguration control={control} errors={errors} required={true} />
        </Box>
      </DialogContent>
      <DialogActions sx={{ padding: 2 }}>
        <Button
          variant="outlined"
          color="inherit"
          disabled={isSaving}
          onClick={onClose}
        >
          Cancel
        </Button>
        <LoadingButton
          variant="contained"
          color="primary"
          type="submit"
          loading={isSubmitting}
          disabled={!canEdit}
        >
          Save
        </LoadingButton>
      </DialogActions>
    </Box>
  );
};

UpdateKeysDialogChild.propTypes = {
  agentDetails: PropTypes.object,
  isSaving: PropTypes.bool,
  onSavingChange: PropTypes.func,
  onClose: PropTypes.func,
  onComplete: PropTypes.func,
  agentDefinitionId: PropTypes.string,
};

const UpdateKeysDialog = ({
  open,
  onClose,
  agentDetails,
  onComplete,
  agentDefinitionId,
}) => {
  const [isSaving, setIsSaving] = useState(false);
  return (
    <ClosableDialog
      open={open}
      onClose={isSaving ? undefined : onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720 } }}
      fullWidth
    >
      <UpdateKeysDialogChild
        agentDetails={agentDetails}
        isSaving={isSaving}
        onSavingChange={setIsSaving}
        onClose={onClose}
        onComplete={onComplete}
        agentDefinitionId={agentDefinitionId}
      />
    </ClosableDialog>
  );
};

UpdateKeysDialog.propTypes = {
  open: PropTypes.bool,
  onClose: PropTypes.func,
  agentDetails: PropTypes.object,
  onComplete: PropTypes.func,
  agentDefinitionId: PropTypes.string,
};

export default UpdateKeysDialog;
