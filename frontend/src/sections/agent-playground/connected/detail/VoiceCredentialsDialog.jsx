import PropTypes from "prop-types";
import { useState } from "react";
import { Stack, TextField, Typography } from "@mui/material";
import { useSnackbar } from "notistack";
import {
  useChangeVersion,
  useEditVoiceCredentials,
} from "src/api/agents/agentDetail";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  isLiveKitProvider,
  providerDisplayName,
  providerKeyAlias,
} from "./agentConnections";

function ReplaceKeyDialog({ agent, hasStoredKey, onClose }) {
  const change = useChangeVersion(agent.id);
  const { enqueueSnackbar } = useSnackbar();
  const provider = agent.provider || agent.source || "";
  const isLiveKit = isLiveKitProvider(provider);
  const keyAlias = providerKeyAlias(provider);
  const platformName = providerDisplayName(provider);
  const [key, setKey] = useState("");
  const [secret, setSecret] = useState("");
  const [serverUrl, setServerUrl] = useState("");

  const valid = isLiveKit
    ? Boolean(key.trim() && secret.trim())
    : Boolean(keyAlias && key.trim());

  const submit = () => {
    if (!valid || change.isPending) return;
    const secretValues = isLiveKit
      ? {
          LIVEKIT_API_KEY: key.trim(),
          LIVEKIT_API_SECRET: secret.trim(),
          ...(serverUrl.trim() ? { LIVEKIT_URL: serverUrl.trim() } : {}),
        }
      : { [keyAlias]: key.trim() };
    change.mutate(
      { kind: "credentials", secret_values: secretValues },
      {
        onSuccess: (data) => {
          const label = data?.version?.version_name_display;
          enqueueSnackbar(
            data?.up_to_date
              ? `${label || "The current version"} already holds this key.`
              : `Saved as ${label || "a new version"} — the key is stored encrypted and never shown in full.`,
            { variant: data?.up_to_date ? "info" : "success" },
          );
          onClose();
        },
        onError: (error) =>
          enqueueSnackbar(errorMessage(error), { variant: "error" }),
      },
    );
  };

  const title = hasStoredKey
    ? `Replace ${platformName} API key`
    : `Add ${platformName} API key`;

  return (
    <ModalWrapper
      open
      title={title}
      onClose={onClose}
      isLoading={change.isPending}
      isValid={valid}
      actionBtnTitle={hasStoredKey ? "Replace key" : "Save key"}
      onSubmit={submit}
    >
      <Stack spacing={2}>
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          Saves a new credentials version without changing your agent&apos;s
          history. The key is stored encrypted and never shown in full.
        </Typography>
        <TextField
          size="small"
          fullWidth
          label={isLiveKit ? "LiveKit API key" : `${platformName} API key`}
          type="password"
          autoComplete="new-password"
          value={key}
          onChange={(e) => setKey(e.target.value)}
          inputProps={{ "data-testid": "replace-api-key-input" }}
        />
        {isLiveKit && (
          <>
            <TextField
              size="small"
              fullWidth
              label="LiveKit API secret"
              type="password"
              autoComplete="new-password"
              value={secret}
              onChange={(e) => setSecret(e.target.value)}
              inputProps={{ "data-testid": "replace-api-secret-input" }}
            />
            <TextField
              size="small"
              fullWidth
              label="LiveKit URL (optional)"
              placeholder={
                agent.livekitUrl || "wss://your-project.livekit.cloud"
              }
              helperText="Leave blank to keep the current LiveKit server URL."
              value={serverUrl}
              onChange={(e) => setServerUrl(e.target.value)}
            />
          </>
        )}
      </Stack>
    </ModalWrapper>
  );
}

ReplaceKeyDialog.propTypes = {
  agent: PropTypes.object.isRequired,
  hasStoredKey: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
};

export default function VoiceCredentialsDialog({
  agent,
  mode = "reenter",
  hasStoredKey = true,
  onClose,
}) {
  if (mode === "replace-key") {
    return (
      <ReplaceKeyDialog
        agent={agent}
        hasStoredKey={hasStoredKey}
        onClose={onClose}
      />
    );
  }
  return <ReenterVoiceCredentialsDialog agent={agent} onClose={onClose} />;
}

function ReenterVoiceCredentialsDialog({ agent, onClose }) {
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

ReenterVoiceCredentialsDialog.propTypes = {
  agent: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
};

VoiceCredentialsDialog.propTypes = {
  agent: PropTypes.object.isRequired,
  mode: PropTypes.oneOf(["reenter", "replace-key"]),
  hasStoredKey: PropTypes.bool,
  onClose: PropTypes.func.isRequired,
};
