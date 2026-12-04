import PropTypes from "prop-types";
import { useRef, useState } from "react";
import { Box, Button, Stack, TextField, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { useUploadSecretFile } from "src/api/simulate-environments/environments";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import AgentKeysForm from "src/sections/agent-playground/connected/detail/AgentKeysForm";
import { INPUT_SX, OUTLINED_BTN_SX, ROW_BOX_SX, T12 } from "../drawerStyles";
import { VALUE_KIND, VALUE_REASON } from "./refusedValues";

const MONO = "ui-monospace, SFMono-Regular, Menlo, monospace";

const REASON_TEXT = {
  [VALUE_REASON.REJECTED]: "Rejected by the provider",
  [VALUE_REASON.MISSING]: "Missing",
};

function FileInput({ row, file, onFile }) {
  const inputRef = useRef(null);
  const upload = useUploadSecretFile({ gcTime: 0 });
  const pick = (event) => {
    const [picked] = event.target.files || [];
    event.target.value = "";
    if (!picked) return;
    upload.mutate({ file: picked }, { onSuccess: onFile });
  };
  return (
    <Stack spacing={0.5}>
      <Stack direction="row" spacing={1} alignItems="center">
        <Button
          size="small"
          variant="outlined"
          disabled={upload.isPending}
          onClick={() => inputRef.current?.click()}
          startIcon={<Iconify icon="solar:upload-linear" width={14} />}
          sx={OUTLINED_BTN_SX}
        >
          {file ? "Replace JSON file" : "Upload JSON file"}
        </Button>
        <Typography
          noWrap
          sx={{ ...T12, fontFamily: MONO, color: "text.secondary" }}
        >
          {upload.isPending ? "Uploading…" : file?.name || "No file yet"}
        </Typography>
        <input
          ref={inputRef}
          type="file"
          hidden
          accept="application/json,.json"
          aria-label={`Credential file for ${row.name}`}
          onChange={pick}
        />
      </Stack>
      {upload.isError && (
        <Typography role="alert" sx={{ ...T12, color: "error.main" }}>
          {errorMessage(upload.error)}
        </Typography>
      )}
    </Stack>
  );
}
FileInput.propTypes = {
  row: PropTypes.shape({ name: PropTypes.string.isRequired }).isRequired,
  file: PropTypes.object,
  onFile: PropTypes.func.isRequired,
};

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
          width={16}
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
              <FileInput
                row={row}
                file={files[row.name]}
                onFile={(file) =>
                  setFiles((current) => ({ ...current, [row.name]: file }))
                }
              />
            ) : (
              <TextField
                id={`value-to-update-${row.name}`}
                fullWidth
                size="small"
                type="password"
                autoComplete="new-password"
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

export default function RefusedValuesForm({ build, canEdit }) {
  const rows = build.valuesToFix || [];
  const agentRows = build.agentValuesToFix || [];
  const busy = build.status === "running" || build.committing;
  if (!canEdit || !build.updateValues) return null;
  const showAgent = build.keysAgentId && agentRows.length > 0;
  if (!rows.length && !showAgent) return null;
  return (
    <Stack spacing={1.5}>
      {showAgent && (
        <AgentKeysForm
          key={agentRows.map((row) => row.name).join(",")}
          agentId={build.keysAgentId}
          names={agentRows.map((row) => row.name)}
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
};
