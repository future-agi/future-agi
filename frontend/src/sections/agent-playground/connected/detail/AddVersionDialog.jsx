import PropTypes from "prop-types";
import React, { useState } from "react";
import { useSnackbar } from "notistack";
import { Stack, TextField, Typography } from "@mui/material";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { useAgentVersion, useChangeVersion } from "src/api/agents/agentDetail";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { LabeledField } from "./bits";
import CurrentVersionShell from "./CurrentVersionShell";
import SavedVersionChoice from "./SavedVersionChoice";

const nextLabel = (agent) => `v${(agent.versionCount || 0) + 1}`;

/**
 * A new version of a built-in agent from an edited prompt. The same prompt
 * again makes no version: the server answers with the one that already stands
 * for it.
 */
function AddVersionForm({
  agent,
  open,
  startPrompt,
  becomesProduction,
  saving,
  onClose,
  onSave,
}) {
  const [prompt, setPrompt] = useState(startPrompt);
  const next = nextLabel(agent);

  const submit = () => onSave({ kind: "manual", prompt });

  return (
    <ModalWrapper
      open={open}
      onClose={onClose}
      isLoading={saving}
      title={`Add version ${next}`}
      actionBtnTitle={`Save as ${next}`}
      isValid={!!prompt.trim()}
      onSubmit={submit}
      modalWidth="720px"
    >
      <Stack spacing={1.5}>
        <Typography sx={{ typography: "s2_1", color: "text.secondary" }}>
          {becomesProduction
            ? `Edit the prompt as it now stands. No version that builds can use is in production, so ${next} becomes production as soon as its check passes.`
            : "Edit the prompt as it now stands. The new version is checked, and then you can set it as production."}
        </Typography>
        <LabeledField id="add-version-prompt" label="Prompt" required>
          <TextField
            id="add-version-prompt"
            size="small"
            fullWidth
            multiline
            minRows={6}
            maxRows={14}
            value={prompt}
            onChange={(e) => setPrompt(e.target.value)}
            inputProps={{ "data-testid": "add-version-prompt" }}
          />
        </LabeledField>
      </Stack>
    </ModalWrapper>
  );
}

AddVersionForm.propTypes = {
  agent: PropTypes.object.isRequired,
  open: PropTypes.bool.isRequired,
  startPrompt: PropTypes.string.isRequired,
  becomesProduction: PropTypes.bool.isRequired,
  saving: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onSave: PropTypes.func.isRequired,
};

export default function AddVersionDialog({ agent, open, onClose, onMade }) {
  const { enqueueSnackbar } = useSnackbar();
  // The save and the saved version are held here, not in the form: the form
  // starts again when production changes, even while a save is under way, and
  // what follows a save must not be lost with it.
  const change = useChangeVersion(agent.id);
  const [saved, setSaved] = useState(null);
  const version = useAgentVersion(agent.id, agent.activeVersionId);

  const save = (body) =>
    change.mutate(body, {
      onSuccess: (data) => {
        if (!data.up_to_date) onMade?.(data.version.id);
        const label = data.version.version_name_display;
        enqueueSnackbar(
          data.up_to_date
            ? `${label} already has this prompt`
            : `${label} created from the new prompt`,
          { variant: data.up_to_date ? "info" : "success" },
        );
        // Production only changes when the person asks for it next.
        if (data.version.is_active || !data.version.id) onClose();
        else setSaved({ id: data.version.id, label });
      },
      onError: (e) => enqueueSnackbar(errorMessage(e), { variant: "error" }),
    });

  if (saved) {
    return (
      <SavedVersionChoice
        key={saved.id}
        agentId={agent.id}
        saved={saved}
        open={open}
        onClose={onClose}
      />
    );
  }
  if (agent.activeVersionId && (version.isLoading || version.isError)) {
    return (
      <CurrentVersionShell
        title={`Add version ${nextLabel(agent)}`}
        isError={version.isError}
        onClose={onClose}
      />
    );
  }
  const startPrompt = agent.activeVersionId
    ? version.data?.config?.description || ""
    : agent.description || "";
  return (
    <AddVersionForm
      key={agent.activeVersionId || "none"}
      agent={agent}
      open={open}
      startPrompt={startPrompt}
      // The server keeps a production version only when it has a check: one
      // from before versions were checked gives way to the new one.
      becomesProduction={!agent.activeVersionId || version.data?.check === null}
      saving={change.isPending}
      onClose={onClose}
      onSave={save}
    />
  );
}

AddVersionDialog.propTypes = {
  agent: PropTypes.object.isRequired,
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onMade: PropTypes.func,
};
