import PropTypes from "prop-types";
import { useState } from "react";
import { Box, Button, Stack, TextField, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import AgentKeysForm from "src/sections/agent-playground/connected/detail/AgentKeysForm";
import { replayBlockProps } from "src/utils/replay-block";
import { isSecretEnvName } from "../buildDraft";
import { INPUT_SX, OUTLINED_BTN_SX, ROW_BOX_SX, T12 } from "../drawerStyles";
import { REASON_TEXT, VALUE_KIND, VALUE_REASON } from "./refusedValues";
import CredentialFileInput from "./CredentialFileInput";

const MONO = "ui-monospace, SFMono-Regular, Menlo, monospace";

function ValuesForm({ rows, atBuild, busy, onSubmit }) {
  const [values, setValues] = useState({});
  const [files, setFiles] = useState({});
  const complete = rows.every((row) =>
    row.kind === VALUE_KIND.FILE ? files[row.name] : values[row.name],
  );
  const submit = (event) => {
    event.preventDefault();
    if (!complete || busy) return;
    const valueRows = rows.filter((row) => row.kind !== VALUE_KIND.FILE);
    const fileRows = rows.filter((row) => row.kind === VALUE_KIND.FILE);
    onSubmit({
      values: Object.fromEntries(
        valueRows.map((row) => [row.name, values[row.name]]),
      ),
      files: fileRows.map((row) => files[row.name]),
    });
  };
  return (
    <Box
      component="form"
      onSubmit={submit}
      data-testid="values-to-update"
      sx={{ ...ROW_BOX_SX, overflow: "hidden" }}
    >
      <Stack
        direction="row"
        spacing={1}
        alignItems="flex-start"
        sx={{
          px: 1.5,
          py: 1,
          borderBottom: "1px solid",
          borderColor: "divider",
        }}
      >
        <Iconify
          icon="solar:key-linear"
          width={14}
          sx={{ color: "error.main", flexShrink: 0, mt: 0.25 }}
        />
        <Box flex={1} minWidth={0}>
          <Typography sx={{ ...T12, fontWeight: 600 }}>
            {atBuild
              ? "The agent's values didn't pass their check"
              : "Update these values to continue"}
          </Typography>
          <Typography sx={{ ...T12, color: "text.secondary" }}>
            {atBuild
              ? "Enter new values. They're checked again, then the build continues."
              : "Enter new values. Preflight runs again with them."}
          </Typography>
        </Box>
      </Stack>
      <Stack spacing={1.25} sx={{ px: 1.5, py: 1.25 }}>
        <Stack
          spacing={1.25}
          data-testid="values-to-update-rows"
          sx={{ maxHeight: 280, overflowY: "auto" }}
        >
          {rows.map((row) => (
            <Box key={row.name} data-testid={`value-to-update-${row.name}`}>
              <Stack
                direction="row"
                spacing={1}
                alignItems="baseline"
                sx={{ mb: 0.5 }}
              >
                <Typography
                  component="label"
                  htmlFor={`value-to-update-${row.name}`}
                  sx={{
                    ...T12,
                    fontWeight: 600,
                    fontFamily: MONO,
                    overflowWrap: "anywhere",
                  }}
                >
                  {row.name}
                </Typography>
                <Typography sx={{ ...T12, color: "error.main", flexShrink: 0 }}>
                  {REASON_TEXT[row.reason]}
                </Typography>
              </Stack>
              {row.kind === VALUE_KIND.FILE ? (
                <CredentialFileInput
                  row={row}
                  file={files[row.name]}
                  onFile={(file) =>
                    setFiles((current) => ({ ...current, [row.name]: file }))
                  }
                />
              ) : (
                <TextField
                  {...replayBlockProps()}
                  id={`value-to-update-${row.name}`}
                  fullWidth
                  size="small"
                  type={isSecretEnvName(row.name) ? "password" : "text"}
                  autoComplete={
                    isSecretEnvName(row.name) ? "new-password" : "off"
                  }
                  placeholder={`New value for ${row.name}`}
                  value={values[row.name] || ""}
                  onChange={(e) =>
                    setValues((current) => ({
                      ...current,
                      [row.name]: e.target.value,
                    }))
                  }
                  inputProps={{ spellCheck: false }}
                  sx={INPUT_SX}
                />
              )}
            </Box>
          ))}
        </Stack>
        <Stack direction="row" justifyContent="flex-end">
          <Button
            type="submit"
            size="small"
            variant="outlined"
            disabled={!complete || busy}
            sx={OUTLINED_BTN_SX}
          >
            Update and continue
          </Button>
        </Stack>
      </Stack>
    </Box>
  );
}
ValuesForm.propTypes = {
  rows: PropTypes.arrayOf(
    PropTypes.shape({
      name: PropTypes.string.isRequired,
      reason: PropTypes.oneOf(Object.values(VALUE_REASON)).isRequired,
      kind: PropTypes.oneOf(Object.values(VALUE_KIND)).isRequired,
    }),
  ).isRequired,
  atBuild: PropTypes.bool,
  busy: PropTypes.bool,
  onSubmit: PropTypes.func.isRequired,
};

export default function RefusedValuesForm({ build, canEdit, valuesInline }) {
  const rows = valuesInline ? [] : build.valuesToFix || [];
  const agentRows = build.agentValuesToFix || [];
  const busy = build.status === "running" || build.committing;
  if (!canEdit || !build.updateValues) return null;
  const showAgent = build.keysAgentId && agentRows.length > 0;
  if (!rows.length && !showAgent) return null;
  return (
    <Stack spacing={1.5}>
      {showAgent && (
        <AgentKeysForm
          key={agentRows.map((row) => `${row.name}:${row.reason}`).join(",")}
          agentId={build.keysAgentId}
          rows={agentRows}
          onReady={build.agentKeysSaved}
          disabled={busy}
        />
      )}
      {rows.length > 0 && (
        <ValuesForm
          key={rows.map((row) => `${row.name}:${row.reason}`).join(",")}
          rows={rows}
          atBuild={!!build.valuesRefusedAtBuild}
          busy={busy}
          onSubmit={build.updateValues}
        />
      )}
    </Stack>
  );
}
RefusedValuesForm.propTypes = {
  build: PropTypes.object.isRequired,
  canEdit: PropTypes.bool,
  valuesInline: PropTypes.bool,
};
