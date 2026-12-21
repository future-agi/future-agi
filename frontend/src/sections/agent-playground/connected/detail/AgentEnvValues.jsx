import PropTypes from "prop-types";
import React, { useMemo, useRef, useState } from "react";
import { useSnackbar } from "notistack";
import { useOutletContext } from "react-router-dom";
import {
  Alert,
  Box,
  Button,
  IconButton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { visuallyHidden } from "@mui/utils";
import Iconify from "src/components/iconify";
import { useAgentDefinitionVersions } from "src/api/agent-definition/agent-definition-version";
import {
  pollWhileChecking,
  toVersion,
  useAgentVersion,
  useAgentVersionValues,
  useChangeVersion,
} from "src/api/agents/agentDetail";
import { useUploadSecretFile } from "src/api/simulate-environments/environments";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import { parseDotEnv } from "src/pages/dashboard/harness/dotenv";
import { HintLine } from "src/sections/simulate/environments/buildDrawer/forms/formBits";
import { choiceNeededText } from "src/sections/agent-playground/connect/envChoices";
import { StockDensity } from "src/theme/stock-density";
import { LineSkeleton } from "./bits";
import { MONO } from "./format";
import {
  changeBody,
  draftEmpty,
  draftSummary,
  emptyDraft,
  envValueRows,
  isSecretName,
  leftBehindMessage,
  pasteValues,
  removeName,
  requiredCount,
  savedMessage,
  setFile,
  setValue,
  summaryLines,
  undoName,
  valueChoices,
  valuesToUpdate,
  withoutSaved,
  rejectedOnSave,
  stillRejected,
} from "./agentValues";

const KEY_W = 240;
const MAX_FILE = 5 * 1024 * 1024;

const shortcutSx = {
  typography: "s2",
  fontWeight: 600,
  color: "text.secondary",
  px: 0.75,
  minWidth: 0,
  flexShrink: 0,
};

const monoInputSx = {
  "& .MuiInputBase-input": { typography: "s2", fontFamily: MONO },
};

const noteSx = { typography: "s2", color: "text.secondary" };

function useDraft(agentId, versionId) {
  const page = useOutletContext();
  const own = useState(null);
  const [held, setHeld] = page?.valuesDraft ?? own;
  const of = (one) =>
    one?.agentId === agentId && one?.versionId === versionId
      ? one.draft
      : emptyDraft();
  return [
    of(held),
    (change) =>
      setHeld((current) => ({
        agentId,
        versionId,
        draft: change(of(current)),
      })),
  ];
}

function ValueInput({ row, draft, editable, onValue, rejected }) {
  if (row.file) {
    const pending = Object.values(draft.files ?? {})[0];
    return (
      <Typography noWrap sx={{ ...noteSx, fontFamily: MONO }}>
        {pending
          ? `${pending.name} · saved with the new version`
          : row.stored
            ? "File stored · upload a new one below to replace it"
            : "No file yet · upload it below"}
      </Typography>
    );
  }
  const secret = isSecretName(row.name);
  const placeholder = !editable
    ? row.stored
      ? "Stored · never shown"
      : "Not set"
    : row.stored
      ? "Stored · paste a new key to replace it"
      : secret
        ? "Paste the key"
        : "Value";
  return (
    <TextField
      fullWidth
      size="small"
      type={secret ? "password" : "text"}
      disabled={!editable || draft.remove.includes(row.name)}
      value={draft.set[row.name] ?? ""}
      onChange={(e) => onValue(row.name, e.target.value)}
      placeholder={placeholder}
      autoComplete="new-password"
      error={rejected || (!!row.problem && !draft.set[row.name])}
      inputProps={{
        spellCheck: false,
        "aria-label": row.name,
        "aria-required": Boolean(row.required),
        "data-testid": `agent-env-value-${row.name}`,
      }}
      sx={monoInputSx}
    />
  );
}

ValueInput.propTypes = {
  row: PropTypes.object.isRequired,
  rejected: PropTypes.bool,
  draft: PropTypes.object.isRequired,
  editable: PropTypes.bool,
  onValue: PropTypes.func.isRequired,
};

function ValueRow({ row, draft, editable, checkLabel, setDraft, rejected }) {
  const removed = draft.remove.includes(row.name);
  const typed = row.name in draft.set;
  const fixed = typed || (row.file && Object.keys(draft.files ?? {}).length);
  const canRemove = editable && row.stored && !row.providerKey;
  return (
    <Box
      data-testid={`agent-env-row-${row.name}`}
      sx={{
        px: 1.5,
        py: 0.75,
        borderTop: "1px solid",
        borderColor: "divider",
        "&:first-of-type": { borderTop: "none" },
      }}
    >
      <Stack
        direction={{ xs: "column", sm: "row" }}
        alignItems={{ sm: "center" }}
        spacing={{ xs: 0.5, sm: 1.5 }}
      >
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.5}
          sx={{ width: { sm: KEY_W }, flexShrink: 0, minWidth: 0 }}
        >
          <Typography
            noWrap
            sx={{
              typography: "s2",
              fontWeight: 600,
              fontFamily: MONO,
              minWidth: 0,
              textDecoration: removed ? "line-through" : "none",
              color: removed ? "text.disabled" : "text.primary",
            }}
          >
            {row.name}
          </Typography>
          {row.required && (
            <Box
              component="span"
              aria-hidden="true"
              data-testid="required-mark"
              sx={{
                color: "status.danger.fg",
                typography: "s2",
                flexShrink: 0,
              }}
            >
              *
            </Box>
          )}
          {row.required && row.file && (
            <Box component="span" sx={visuallyHidden}>
              (required)
            </Box>
          )}
        </Stack>
        <Box flex={1} minWidth={0}>
          <ValueInput
            row={row}
            rejected={rejected}
            draft={draft}
            editable={editable}
            onValue={(name, value) =>
              setDraft((current) =>
                value
                  ? setValue(current, name, value)
                  : undoName(current, name),
              )
            }
          />
        </Box>
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="flex-end"
          sx={{ width: 56, flexShrink: 0 }}
        >
          {((row.problem && !fixed) || rejected) && (
            <Iconify
              icon="solar:danger-circle-linear"
              width={14}
              aria-label={rejected ? "Rejected" : row.problem}
              sx={{ color: "status.danger.fg", mr: 0.5 }}
            />
          )}
          {removed ? (
            <Button
              size="small"
              color="inherit"
              onClick={() => setDraft((current) => undoName(current, row.name))}
            >
              Undo
            </Button>
          ) : canRemove ? (
            <IconButton
              size="small"
              aria-label={`Remove ${row.name}`}
              onClick={() =>
                setDraft((current) => removeName(current, row.name))
              }
            >
              <Iconify
                icon="solar:trash-bin-trash-linear"
                width={14}
                sx={{ color: "text.secondary" }}
              />
            </IconButton>
          ) : row.added && editable ? (
            <IconButton
              size="small"
              aria-label={`Remove ${row.name}`}
              onClick={() => setDraft((current) => undoName(current, row.name))}
            >
              <Iconify
                icon="solar:trash-bin-trash-linear"
                width={14}
                sx={{ color: "text.secondary" }}
              />
            </IconButton>
          ) : null}
        </Stack>
      </Stack>
      {rejected && (
        <Typography
          role="alert"
          sx={{
            typography: "s2",
            color: "status.danger.fg",
            mt: 0.5,
            pl: { sm: `${KEY_W + 12}px` },
          }}
        >
          The provider rejected this value. Paste a new one.
        </Typography>
      )}
      {row.problem && !fixed && !removed && (
        <Typography
          role="alert"
          sx={{
            typography: "s2",
            color: "status.danger.fg",
            mt: 0.5,
            pl: { sm: `${KEY_W + 12}px` },
          }}
        >
          {`${row.problem} in ${checkLabel}'s check. ${
            row.file
              ? "Upload a new credential file."
              : row.stored
                ? "Paste a new value."
                : "Add a value."
          }`}
        </Typography>
      )}
      {row.choice && !removed && (
        <Typography
          data-testid={`agent-env-choice-${row.name}`}
          sx={{
            typography: "s2",
            color: "text.secondary",
            mt: 0.5,
            pl: { sm: `${KEY_W + 12}px` },
          }}
        >
          {choiceNeededText(row.choice)}
        </Typography>
      )}
      {row.madeByEnvironment && !removed && (
        <Typography
          sx={{
            typography: "s2",
            color: "status.warning.fg",
            mt: 0.5,
            pl: { sm: `${KEY_W + 12}px` },
          }}
        >
          The test environment makes this value itself, so builds and runs are
          refused while the agent has one of its own. Remove it.
        </Typography>
      )}
      {removed && row.required && (
        <Typography
          sx={{
            typography: "s2",
            color: "status.warning.fg",
            mt: 0.5,
            pl: { sm: `${KEY_W + 12}px` },
          }}
        >
          The agent needs this value: builds and runs warn that it is missing
          until it has one again.
        </Typography>
      )}
    </Box>
  );
}

ValueRow.propTypes = {
  row: PropTypes.shape({
    name: PropTypes.string.isRequired,
    required: PropTypes.bool,
    stored: PropTypes.bool,
    added: PropTypes.bool,
    file: PropTypes.bool,
    problem: PropTypes.string,
    providerKey: PropTypes.bool,
    madeByEnvironment: PropTypes.bool,
    choice: PropTypes.shape({
      names: PropTypes.arrayOf(PropTypes.string).isRequired,
      label: PropTypes.string.isRequired,
    }),
  }).isRequired,
  draft: PropTypes.object.isRequired,
  editable: PropTypes.bool,
  checkLabel: PropTypes.string,
  setDraft: PropTypes.func.isRequired,
  rejected: PropTypes.bool,
};

function CredentialFile({ editable, onFile }) {
  const inputRef = useRef(null);
  const [problem, setProblem] = useState(null);
  const upload = useUploadSecretFile({ gcTime: 0 });
  const pick = (file) => {
    if (!file) return;
    if (!/\.json$/i.test(file.name)) {
      setProblem("Google service-account JSON only.");
      return;
    }
    if (file.size > MAX_FILE) {
      setProblem("Up to 5 MiB.");
      return;
    }
    setProblem(null);
    upload.mutate({ file }, { onSuccess: onFile });
  };
  const error = problem || (upload.isError ? errorMessage(upload.error) : null);
  return (
    <Stack direction="row" alignItems="center" spacing={1} sx={{ mt: 1 }}>
      <Typography
        role={error ? "alert" : undefined}
        sx={{
          typography: "s2",
          color: error ? "status.danger.fg" : "text.secondary",
          flex: 1,
          minWidth: 0,
        }}
      >
        {error ||
          (upload.isPending
            ? "Uploading…"
            : "Credential file: Google service-account JSON only, up to 5 MiB.")}
      </Typography>
      {editable && (
        <>
          <Button
            variant="outlined"
            size="small"
            disabled={upload.isPending}
            onClick={() => inputRef.current?.click()}
            startIcon={<Iconify icon="solar:upload-linear" width={11} />}
            sx={shortcutSx}
          >
            Upload credential file
          </Button>
          <input
            ref={inputRef}
            type="file"
            hidden
            accept="application/json,.json"
            aria-label="Upload credential file"
            onChange={(e) => {
              pick(e.target.files?.[0]);
              e.target.value = "";
            }}
          />
        </>
      )}
    </Stack>
  );
}

CredentialFile.propTypes = {
  editable: PropTypes.bool,
  onFile: PropTypes.func.isRequired,
};

function PasteEnv({ onText, onClose }) {
  const [text, setText] = useState("");
  return (
    <Box sx={{ mb: 1.25 }}>
      <TextField
        fullWidth
        multiline
        minRows={3}
        autoFocus
        value={text}
        onChange={(e) => setText(e.target.value)}
        placeholder={"ANTHROPIC_API_KEY=…\nLOG_LEVEL=info"}
        inputProps={{
          spellCheck: false,
          autoComplete: "off",
          "aria-label": "Paste .env contents",
        }}
        sx={monoInputSx}
      />
      <Stack
        direction="row"
        justifyContent="flex-end"
        spacing={1}
        sx={{ mt: 0.75 }}
      >
        <Button size="small" color="inherit" onClick={onClose}>
          Cancel
        </Button>
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          disabled={!text.trim()}
          onClick={() => {
            onText(text);
            onClose();
          }}
        >
          Fill values
        </Button>
      </Stack>
    </Box>
  );
}

PasteEnv.propTypes = {
  onText: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

export default function AgentEnvValues({ agentId, agent, versionId, canEdit }) {
  const { enqueueSnackbar } = useSnackbar();
  const productionId = agent?.activeVersionId ?? null;
  const change = useChangeVersion(agentId);
  const versions = useAgentDefinitionVersions({
    selectedAgentId: agentId,
    refetchInterval: pollWhileChecking,
  });
  const recent = useMemo(
    () => (versions.data?.pages?.[0]?.results ?? []).map(toVersion),
    [versions.data],
  );
  const newest = recent.find((v) => v.isLatest) ?? recent[0] ?? null;
  const baseId = productionId ?? newest?.id ?? null;
  const baseLabel = productionId
    ? agent?.activeVersionNumber != null
      ? `v${agent.activeVersionNumber}`
      : "the production version"
    : newest?.label ?? "the newest version";
  const shownId = versionId ?? baseId;
  const onBase = !!shownId && shownId === baseId;
  const listed = recent.find((v) => v.id === shownId) ?? null;
  const older = useAgentVersion(agentId, onBase || listed ? null : shownId);
  const shownVersion = listed ?? older.data ?? null;
  const shownLabel = onBase ? baseLabel : shownVersion?.label ?? "this version";
  const promotes = !productionId || shownId === productionId;
  const values = useAgentVersionValues(agentId, shownId);
  const checking = recent.find((v) => v.check === "pending") ?? null;
  const [draft, setDraft] = useDraft(agentId, versionId ?? null);
  const [pasting, setPasting] = useState(false);
  const [note, setNote] = useState(null);
  const [saveError, setSaveError] = useState(null);
  const [rejected, setRejected] = useState(null);
  const envFileRef = useRef(null);

  const managed = !!agent?.managedByEnvironment;
  const loading =
    !agent || values.isLoading || (!productionId && versions.isLoading);
  const failed = values.isError && !values.data;
  const editable = canEdit && !managed && !!shownId && !loading && !failed;
  const toUpdate = onBase
    ? valuesToUpdate(newest)
    : valuesToUpdate(shownVersion);
  const madeByEnvironment = values.data?.madeByEnvironment ?? [];
  const requiredChoices = values.data?.requiredChoices ?? [];
  const missingRequiredChoices = values.data?.missingRequiredChoices ?? [];
  const rows = envValueRows({
    stored: values.data?.names ?? [],
    missingRequired: values.data?.missingRequired ?? [],
    requiredChoices,
    missingRequiredChoices,
    toUpdate,
    draft: editable ? draft : emptyDraft(),
  });
  const count = requiredCount(
    rows,
    editable ? draft : emptyDraft(),
    valueChoices(requiredChoices, missingRequiredChoices),
  );
  const summary = draftSummary(draft, values.data?.names ?? []);

  const takeEnv = (raw) => {
    let parsed;
    try {
      parsed = parseDotEnv(raw);
    } catch (e) {
      setNote({ text: e.message, error: true });
      return;
    }
    const result = pasteValues(draft, parsed, madeByEnvironment);
    if (!result.filled) {
      setNote({ text: "No NAME=value lines found.", error: true });
      return;
    }
    setDraft(() => result.draft);
    const skipped = result.skipped.length
      ? ` Skipped ${result.skipped.join(", ")}: the test environment makes ${
          result.skipped.length === 1 ? "it" : "them"
        } itself.`
      : "";
    setNote({
      text: `Filled ${result.filled} value${result.filled === 1 ? "" : "s"}.${skipped}`,
      error: false,
    });
  };

  const onEnvFile = (file) => {
    if (!file) return;
    if (file.size > MAX_FILE) {
      setNote({ text: "A .env file up to 5 MiB.", error: true });
      return;
    }
    file
      .text()
      .then(takeEnv)
      .catch(() => setNote({ text: "Couldn't read that file.", error: true }));
  };

  const save = () => {
    const saved = draft;
    setSaveError(null);
    setRejected(null);
    change.mutate(changeBody(saved, onBase ? undefined : shownId), {
      onSuccess: (data) => {
        setDraft((current) => withoutSaved(current, saved));
        setNote(null);
        enqueueSnackbar(savedMessage(data, productionId), {
          variant: "success",
        });
        const leftBehind = leftBehindMessage(data?.followers_to_rebuild);
        if (leftBehind) enqueueSnackbar(leftBehind, { variant: "warning" });
      },
      onError: (e) => {
        const held = rejectedOnSave(e, saved);
        if (held) setRejected(held);
        else setSaveError(errorMessage(e));
      },
    });
  };

  let empty = null;
  if (!loading && !shownId)
    empty =
      "This agent has no version yet. Its values can be set once it has one.";
  else if (failed) empty = "Couldn't load this agent's values";
  else if (!loading && !rows.length)
    empty = editable
      ? "No values yet. Paste or upload a .env to add them."
      : "No values";

  return (
    <Box data-testid="agent-env-values">
      <Stack direction="row" alignItems="center" spacing={0.5}>
        <Typography
          sx={{ typography: "m3", fontWeight: 600, flex: 1, minWidth: 0 }}
        >
          Environment values
          {count.total > 0 && (
            <Box
              component="span"
              data-testid="agent-env-required-count"
              sx={{
                typography: "s2",
                fontWeight: 400,
                color: count.missing.length
                  ? "status.danger.fg"
                  : "status.success.fg",
                ml: 0.75,
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {`${count.set} of ${count.total} required set`}
            </Box>
          )}
        </Typography>
        {editable && (
          <>
            <Button
              variant="outlined"
              size="small"
              onClick={() => setPasting((open) => !open)}
              startIcon={
                <Iconify icon="solar:clipboard-text-linear" width={11} />
              }
              sx={shortcutSx}
            >
              Paste .env
            </Button>
            <Button
              variant="outlined"
              size="small"
              onClick={() => envFileRef.current?.click()}
              startIcon={<Iconify icon="solar:upload-linear" width={11} />}
              sx={shortcutSx}
            >
              Upload .env
            </Button>
            <input
              ref={envFileRef}
              type="file"
              hidden
              aria-label="Upload .env"
              onChange={(e) => {
                onEnvFile(e.target.files?.[0]);
                e.target.value = "";
              }}
            />
          </>
        )}
      </Stack>
      <Typography component="div" sx={{ ...noteSx, mb: 1 }}>
        <HintLine
          text="What this agent's code reads. Test credentials only, never a production key."
          hint="Values are stored encrypted and never shown again. Saving a change makes a new version, and that version is checked."
        />
      </Typography>

      {managed && (
        <Alert severity="info" sx={{ mb: 1 }}>
          An environment manages this agent; change its values from{" "}
          {agent.managedBy?.name ?? "that environment"}.
        </Alert>
      )}
      {!loading && shownId && !onBase && (
        <Typography sx={{ ...noteSx, mb: 1 }}>
          {`Saving changes here makes a new version from ${shownLabel} with these values.`}
        </Typography>
      )}
      {values.isError && (
        <Alert
          severity="error"
          sx={{ mb: 1 }}
          action={
            <Button size="small" onClick={() => values.refetch()}>
              Try again
            </Button>
          }
        >
          {errorMessage(values.error)}
        </Alert>
      )}
      {pasting && (
        <PasteEnv
          onText={(text) => takeEnv(text)}
          onClose={() => setPasting(false)}
        />
      )}
      {note && (
        <Typography
          role={note.error ? "alert" : undefined}
          sx={{
            typography: "s2",
            color: note.error ? "status.danger.fg" : "text.secondary",
            mb: 1,
          }}
        >
          {note.text}
        </Typography>
      )}

      {loading ? (
        <StockDensity>
          <Box
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              px: 1.5,
              py: 1,
            }}
          >
            <LineSkeleton width={200} />
          </Box>
        </StockDensity>
      ) : empty ? (
        <Typography
          sx={{
            ...noteSx,
            px: 1.5,
            py: 1,
            border: "1px dashed",
            borderColor: "divider",
            borderRadius: 1,
          }}
        >
          {empty}
        </Typography>
      ) : (
        <Box
          sx={{ border: "1px solid", borderColor: "divider", borderRadius: 1 }}
        >
          {rows.map((row) => (
            <ValueRow
              key={row.name}
              row={row}
              draft={editable ? draft : emptyDraft()}
              editable={editable}
              checkLabel={(onBase ? newest : shownVersion)?.label ?? "the last"}
              setDraft={setDraft}
              rejected={editable && stillRejected(rejected, draft, row.name)}
            />
          ))}
        </Box>
      )}

      {!loading && count.missing.length > 0 && (
        <Typography
          role="alert"
          data-testid="agent-env-missing-summary"
          sx={{ typography: "s2", color: "status.danger.fg", mt: 0.75 }}
        >
          Missing required:{" "}
          <Box component="span" sx={{ fontFamily: MONO, fontWeight: 600 }}>
            {count.missing.join(", ")}
          </Box>
        </Typography>
      )}

      {(editable || rows.some((row) => row.file)) && (
        <CredentialFile
          editable={editable}
          onFile={(file) =>
            setDraft((current) => setFile(current, file.environment_name, file))
          }
        />
      )}

      {editable && !draftEmpty(draft) && (
        <Box
          data-testid="agent-env-save"
          sx={{
            mt: 1.5,
            p: 1.5,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
          }}
        >
          <Stack spacing={0.75}>
            {summaryLines(summary).map((line) => (
              <Typography key={line} sx={{ typography: "s2", fontWeight: 500 }}>
                {line}
              </Typography>
            ))}
            <Typography sx={noteSx}>
              Saving makes a new version from {shownLabel}, and it is checked.
              {promotes
                ? " Once its check passes it becomes the production version, and the environments that follow production move to it."
                : ` Production stays on ${baseLabel}: once the check passes, the environments are offered the new version, and it becomes production only when you set it as production.`}
              {summary.namesChange
                ? " A name added or removed: each environment is prepared again before its next run."
                : ""}
            </Typography>
            {checking && (
              <Typography sx={{ typography: "s2", color: "status.warning.fg" }}>
                {checking.label} is still being checked. Save once its check
                ends, so this change starts from it.
              </Typography>
            )}
            {saveError && (
              <Typography
                role="alert"
                sx={{ typography: "s2", color: "status.danger.fg" }}
              >
                {saveError}
              </Typography>
            )}
            <Stack direction="row" spacing={1} sx={{ pt: 0.5 }}>
              <Button
                size="small"
                variant="contained"
                color="primary"
                disabled={change.isPending || !!checking}
                onClick={save}
              >
                Save as a new version
              </Button>
              <Button
                size="small"
                color="inherit"
                onClick={() => {
                  setDraft(() => emptyDraft());
                  setSaveError(null);
                  setRejected(null);
                }}
              >
                Discard changes
              </Button>
            </Stack>
          </Stack>
        </Box>
      )}
    </Box>
  );
}

AgentEnvValues.propTypes = {
  agentId: PropTypes.string,
  agent: PropTypes.object,
  versionId: PropTypes.string,
  canEdit: PropTypes.bool,
};
