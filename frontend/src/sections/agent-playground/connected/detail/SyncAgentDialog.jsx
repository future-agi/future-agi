import PropTypes from "prop-types";
import React, { useState } from "react";
import { useSnackbar } from "notistack";
import { Box, Stack, Switch, TextField, Typography } from "@mui/material";
import ModalWrapper from "src/components/ModalWrapper/ModalWrapper";
import { useAgentVersion, useChangeVersion } from "src/api/agents/agentDetail";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { promptLength } from "src/api/agents/agentConstants";
import { LabeledField } from "./bits";
import CurrentVersionShell from "./CurrentVersionShell";
import SavedVersionChoice from "./SavedVersionChoice";
import {
  PROMPT_HELP,
  PROMPT_MAX,
  changeBody,
  initialValues,
  nameProblem,
  phoneProblem,
  promptProblem,
} from "./syncAgentValues";

const nextLabel = (agent) => `v${(agent.versionCount || 0) + 1}`;

function SpeaksFirst({ checked, onChange }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      spacing={1.5}
      sx={{
        px: 1.75,
        py: 1.25,
        borderRadius: 1,
        border: "1px solid",
        borderColor: "divider",
      }}
    >
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Typography sx={{ typography: "s2", fontWeight: 500 }}>
          Agent speaks first
        </Typography>
        <Typography sx={{ typography: "s3", color: "text.subtitle", mt: 0.25 }}>
          Turn on if your agent greets first. The simulator waits for it before
          replying.
        </Typography>
      </Box>
      <Switch
        size="small"
        checked={checked}
        onChange={(e) => onChange(e.target.checked)}
        inputProps={{ "aria-label": "Agent speaks first" }}
      />
    </Stack>
  );
}

SpeaksFirst.propTypes = {
  checked: PropTypes.bool.isRequired,
  onChange: PropTypes.func.isRequired,
};

function SyncForm({
  agent,
  kind,
  start,
  needsRuntime = false,
  saving,
  onClose,
  onSave,
}) {
  const [values, setValues] = useState(start);
  const [touched, setTouched] = useState({});
  const set = (name) => (value) => setValues((v) => ({ ...v, [name]: value }));
  const touch = (name) => () => setTouched((t) => ({ ...t, [name]: true }));

  const problems = {
    prompt: promptProblem(values.prompt),
    phoneNumber: kind === "phone" ? phoneProblem(values.phoneNumber) : null,
    agentName: kind === "livekit" ? nameProblem(values.agentName) : null,
  };
  const body = changeBody(kind, start, values);
  const changed = Boolean(body.prompt !== undefined || body.settings);
  const canSave = changed || needsRuntime;
  const valid = !Object.values(problems).some(Boolean);
  const next = nextLabel(agent);
  const shown = (name) => (touched[name] ? problems[name] : null);

  const submit = () => {
    setTouched({ prompt: true, phoneNumber: true, agentName: true });
    if (!valid || !canSave) return;
    const payload =
      !changed && needsRuntime
        ? { ...body, prompt: values.prompt.trim() }
        : body;
    onSave(payload);
  };

  return (
    <ModalWrapper
      open
      onClose={onClose}
      isLoading={saving}
      title={`Add version ${next}`}
      actionBtnTitle={`Save as ${next}`}
      isValid={canSave && valid}
      onSubmit={submit}
      modalWidth="560px"
    >
      <Stack spacing={2}>
        <Typography sx={{ typography: "s2_1", color: "text.secondary" }}>
          We can&apos;t read this agent from where it runs. Change these to
          match your live agent, and saving makes {next}.
        </Typography>
        <LabeledField
          id="sync-agent-prompt"
          label="System prompt"
          required
          error={shown("prompt")}
          helper={`${PROMPT_HELP[kind]} ${promptLength(values.prompt.trim()).toLocaleString()} / ${PROMPT_MAX.toLocaleString()}`}
        >
          <TextField
            id="sync-agent-prompt"
            size="small"
            fullWidth
            multiline
            minRows={6}
            maxRows={14}
            value={values.prompt}
            onChange={(e) => set("prompt")(e.target.value)}
            onBlur={touch("prompt")}
            error={Boolean(shown("prompt"))}
            inputProps={{ "data-testid": "sync-agent-prompt" }}
          />
        </LabeledField>
        {kind === "phone" && (
          <LabeledField
            id="sync-agent-phone"
            label="Phone number"
            required
            error={shown("phoneNumber")}
            helper="The platform calls this number, so calls are always inbound."
          >
            <TextField
              id="sync-agent-phone"
              size="small"
              fullWidth
              placeholder="+14155550100"
              value={values.phoneNumber}
              onChange={(e) => set("phoneNumber")(e.target.value)}
              onBlur={touch("phoneNumber")}
              error={Boolean(shown("phoneNumber"))}
              inputProps={{ "data-testid": "sync-agent-phone" }}
            />
          </LabeledField>
        )}
        {kind === "livekit" && (
          <LabeledField
            id="sync-agent-name"
            label="LiveKit agent name"
            required
            error={shown("agentName")}
            helper="The name your worker registers with; each call dispatches it into the room."
          >
            <TextField
              id="sync-agent-name"
              size="small"
              fullWidth
              placeholder="returns-line-agent"
              value={values.agentName}
              onChange={(e) => set("agentName")(e.target.value)}
              onBlur={touch("agentName")}
              error={Boolean(shown("agentName"))}
              inputProps={{ "data-testid": "sync-agent-name" }}
            />
          </LabeledField>
        )}
        <SpeaksFirst
          checked={values.speaksFirst}
          onChange={set("speaksFirst")}
        />
      </Stack>
    </ModalWrapper>
  );
}

SyncForm.propTypes = {
  agent: PropTypes.object.isRequired,
  kind: PropTypes.oneOf(["phone", "livekit"]).isRequired,
  start: PropTypes.object.isRequired,
  needsRuntime: PropTypes.bool,
  saving: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onSave: PropTypes.func.isRequired,
};

export default function SyncAgentDialog({ agent, onClose, onMade }) {
  const { enqueueSnackbar } = useSnackbar();
  // The save and the saved version are held here, not in the form: the form
  // and its loading state start again when production changes, even while a
  // save is under way, and what follows a save must not be lost with it.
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
            ? `${label} already matches your agent`
            : `${label} created; environments using this agent will offer a rebuild`,
          { variant: data.up_to_date ? "info" : "success" },
        );
        // A version that is not production is offered for builds next, once
        // its check passed; production only changes when the person asks.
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
        onClose={onClose}
      />
    );
  }
  if (version.isLoading || version.isError) {
    return (
      <CurrentVersionShell
        title={`Add version ${nextLabel(agent)}`}
        isError={version.isError}
        onClose={onClose}
      />
    );
  }
  return (
    <SyncForm
      key={agent.activeVersionId}
      agent={agent}
      kind={agent.source}
      start={initialValues(version.data?.config)}
      needsRuntime={version.data?.check == null}
      saving={change.isPending}
      onClose={onClose}
      onSave={save}
    />
  );
}

SyncAgentDialog.propTypes = {
  agent: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
  onMade: PropTypes.func,
};
