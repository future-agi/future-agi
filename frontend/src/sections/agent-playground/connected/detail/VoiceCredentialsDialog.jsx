import PropTypes from "prop-types";
import { useState } from "react";
import { Stack, TextField } from "@mui/material";
import { useSnackbar } from "notistack";
import { useEditVoiceCredentials } from "src/api/agents/agentDetail";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";

export default function VoiceCredentialsDialog({ agent, onClose }) {
  const edit = useEditVoiceCredentials(agent.id);
  const { enqueueSnackbar } = useSnackbar();
  const [provider, setProvider] = useState("");
  const [target, setTarget] = useState("");
  const [key, setKey] = useState("");
  // Pin the edit to the version shown when the dialog opened.
  const [source] = useState(agent.activeVersionId);
  const valid = Boolean(provider && target.trim() && key.trim());
  const submit = () => {
    if (!valid || edit.isPending) return;
    edit.mutate(
      {
        provider,
        assistant_id: target.trim(),
        api_key: key.trim(),
        ...(source && { source_version_id: source }),
      },
      {
        onSuccess: () => {
          enqueueSnackbar("Voice credentials saved", { variant: "success" });
          onClose();
        },
        onError: (error) =>
          enqueueSnackbar(errorMessage(error), { variant: "error" }),
      },
    );
  };
  return (
    <ModalWrapper
      open
      title="Re-enter voice credentials"
      onClose={onClose}
      isLoading={edit.isPending}
      isValid={valid}
      actionBtnTitle="Save credentials"
      onSubmit={submit}
    >
      <Stack spacing={2}>
        <TextField
          select
          SelectProps={{ native: true }}
          id="voice-credential-provider"
          label="Provider"
          InputLabelProps={{ shrink: true }}
          value={provider}
          onChange={(e) => setProvider(e.target.value)}
        >
          <option value="">Select a provider</option>
          <option value="vapi">Vapi</option>
          <option value="bland">Bland</option>
        </TextField>
        <TextField
          label={provider === "bland" ? "Pathway ID" : "Assistant ID"}
          value={target}
          onChange={(e) => setTarget(e.target.value)}
        />
        <TextField
          label="API key"
          type="password"
          autoComplete="new-password"
          value={key}
          onChange={(e) => setKey(e.target.value)}
        />
      </Stack>
    </ModalWrapper>
  );
}

VoiceCredentialsDialog.propTypes = {
  agent: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};
