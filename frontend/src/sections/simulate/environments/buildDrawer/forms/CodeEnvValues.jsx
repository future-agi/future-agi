import PropTypes from "prop-types";
import { useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  IconButton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { parseDotEnv } from "src/pages/dashboard/harness/dotenv";
import { isSecretEnvName } from "../buildDraft";
import { T12 } from "../drawerStyles";
import DrawerEnvValues from "./DrawerEnvValues";
import { HintLine, MONO } from "./formBits";
import {
  ENV_ACTION_LABELS,
  LIVEKIT_NAME,
  envValuesNote,
  livekitValuesNote,
} from "../../panels/preflightCopy";
import {
  choiceKey,
  choiceNeededText,
  choiceOf,
  choiceSatisfied,
  mergeChoices,
  normaliseChoices,
} from "src/sections/agent-playground/connect/envChoices";
import { replayBlockProps } from "src/utils/replay-block";

const KEY_W = 210;
const MAX_FILE = 5 * 1024 * 1024;
const NAME = /^[A-Za-z_][A-Za-z0-9_]*$/;

const shortcutSx = {
  ...T12,
  fontWeight: 600,
  color: "text.secondary",
  px: 0.75,
  minWidth: 0,
  flexShrink: 0,
};

const monoInputSx = {
  "& .MuiInputBase-input": { typography: "s2", fontFamily: MONO },
};

const sourceFilesFor = (envSources, name) => {
  const raw = envSources?.[name];
  const list = Array.isArray(raw) ? raw : typeof raw === "string" ? [raw] : [];
  return [
    ...new Set(list.map((path) => String(path ?? "").trim()).filter(Boolean)),
  ];
};

const formatEnvSources = (files) => {
  if (files.length <= 2) return `From ${files.join(", ")}`;
  return `From ${files.slice(0, 2).join(", ")} +${files.length - 2} more`;
};

export default function CodeEnvValues({
  names,
  requiredNames = [],
  missingNames = [],
  rejectedNames = [],
  reenterNames = [],
  choiceGroups = [],
  requiredChoices = [],
  values,
  onValues,
  extra,
  onExtra,
  egress,
  onEgress,
  secretFiles,
  onSecretFiles,
  credentialFileMissing = false,
  envSources = {},
}) {
  const [pasting, setPasting] = useState(false);
  const [text, setText] = useState("");
  const [draftName, setDraftName] = useState("");
  const [note, setNote] = useState(null);
  const envFileRef = useRef(null);

  const groups = mergeChoices(requiredChoices, choiceGroups);
  const flaggedKeys = new Set(normaliseChoices(choiceGroups).map(choiceKey));
  const groupedSet = new Set(groups.flatMap((group) => group.names));
  const missingSet = new Set(missingNames.filter((n) => !groupedSet.has(n)));
  const rejectedSet = new Set(rejectedNames);
  const reenterSet = new Set(reenterNames);
  const requiredSet = new Set(
    [...requiredNames, ...missingNames].filter((n) => !groupedSet.has(n)),
  );
  const firstSet = new Set([...requiredSet, ...groupedSet]);
  const baseNames = [
    ...names,
    ...[...firstSet].filter((n) => !names.includes(n)),
  ];
  const scannedSet = new Set(baseNames);
  const rows = [
    ...baseNames.filter((n) => firstSet.has(n)),
    ...baseNames.filter((n) => !firstSet.has(n)),
    ...extra.filter((n) => !scannedSet.has(n)),
  ];
  const filled = rows.filter((n) => String(values[n] ?? "").trim()).length;
  const requiredRows = rows.filter((n) => requiredSet.has(n));
  const openGroups = groups.filter((group) => !choiceSatisfied(group, values));
  const flaggedOpen = openGroups.some((group) =>
    flaggedKeys.has(choiceKey(group)),
  );
  const missingRequired = [
    ...requiredRows.filter((n) => !String(values[n] ?? "").trim()),
    ...openGroups.map((group) => group.label),
  ];
  const requiredTotal = requiredRows.length + groups.length;
  const requiredFilled = requiredTotal - missingRequired.length;
  const preflightMissingOpen = rows.filter(
    (n) => missingSet.has(n) && !String(values[n] ?? "").trim(),
  );
  const missingAlarm = preflightMissingOpen.length > 0 || flaggedOpen;

  const takeEnv = (raw) => {
    let parsed;
    try {
      parsed = parseDotEnv(raw);
    } catch (e) {
      setNote({ text: e.message, error: true });
      return;
    }
    const entries = Object.entries(parsed).filter(([, v]) => v !== "");
    if (!entries.length) {
      setNote({ text: "No NAME=value lines found.", error: true });
      return;
    }
    onValues({ ...values, ...Object.fromEntries(entries) });
    const added = entries.map(([n]) => n).filter((n) => !rows.includes(n));
    if (added.length) onExtra([...extra, ...added]);
    setNote({
      text: `Filled ${entries.length} value${entries.length === 1 ? "" : "s"}.`,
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

  const addName = () => {
    const name = draftName.trim().toUpperCase();
    if (!NAME.test(name) || rows.includes(name)) return;
    onExtra([...extra, name]);
    setDraftName("");
  };

  const removeRow = (name) => {
    onExtra(extra.filter((n) => n !== name));
    const next = { ...values };
    delete next[name];
    onValues(next);
  };

  return (
    <Box>
      <Stack direction="row" alignItems="center" spacing={0.5}>
        <Typography sx={{ ...T12, fontWeight: 600, flex: 1, minWidth: 0 }}>
          Environment values
          {requiredTotal > 0 ? (
            <Box
              component="span"
              data-testid="env-required-count"
              sx={{
                fontWeight: 400,
                color:
                  missingRequired.length === 0
                    ? "status.success.fg"
                    : missingAlarm
                      ? "status.danger.fg"
                      : "status.warning.fg",
                ml: 0.75,
                fontVariantNumeric: "tabular-nums",
              }}
            >
              {`${requiredFilled} of ${requiredTotal} required set`}
            </Box>
          ) : (
            rows.length > 0 && (
              <Box
                component="span"
                sx={{
                  fontWeight: 400,
                  color: "text.secondary",
                  ml: 0.75,
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {`${filled} of ${rows.length} set`}
              </Box>
            )
          )}
        </Typography>
        <Button
          variant="outlined"
          size="small"
          onClick={() => setPasting((open) => !open)}
          startIcon={<Iconify icon="solar:clipboard-text-linear" width={11} />}
          sx={shortcutSx}
        >
          {ENV_ACTION_LABELS.paste}
        </Button>
        <Button
          variant="outlined"
          size="small"
          onClick={() => envFileRef.current?.click()}
          startIcon={<Iconify icon="solar:upload-linear" width={11} />}
          sx={shortcutSx}
        >
          {ENV_ACTION_LABELS.upload}
        </Button>
        <input
          ref={envFileRef}
          type="file"
          hidden
          aria-label="Upload .env"
          data-testid="env-file-input"
          onChange={(e) => {
            onEnvFile(e.target.files?.[0]);
            e.target.value = "";
          }}
        />
      </Stack>
      <Typography
        component="div"
        sx={{ ...T12, color: "text.secondary", mb: 1 }}
      >
        <HintLine
          text={
            baseNames.length
              ? "What this agent's code reads. Test credentials only, never a production key."
              : "Test credentials and settings our sandbox runs your code with. Never a production key."
          }
          hint="Values are sent only for preflight and runs, and never written to jobs, logs or artifacts."
        />
      </Typography>

      {pasting && (
        <Box sx={{ mb: 1.25 }}>
          <TextField
            {...replayBlockProps()}
            fullWidth
            multiline
            minRows={3}
            autoFocus
            value={text}
            onChange={(e) => {
              setText(e.target.value);
              setNote(null);
            }}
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
            <Button
              size="small"
              color="inherit"
              onClick={() => {
                setPasting(false);
                setText("");
              }}
            >
              Cancel
            </Button>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={!text.trim()}
              onClick={() => {
                takeEnv(text);
                setText("");
                setPasting(false);
              }}
            >
              Fill values
            </Button>
          </Stack>
        </Box>
      )}
      {note && (
        <Typography
          role={note.error ? "alert" : undefined}
          sx={{
            ...T12,
            color: note.error ? "error.main" : "text.secondary",
            mb: 1,
          }}
        >
          {note.text}
        </Typography>
      )}

      <Alert
        severity="info"
        role="note"
        data-testid="env-scan-note"
        sx={{ ...T12, mb: 1 }}
      >
        {envValuesNote({
          found: baseNames.length > 0,
          withCredentialFile: Boolean(onSecretFiles),
        })}
      </Alert>

      {baseNames.some((name) => LIVEKIT_NAME.test(name)) && (
        <Alert
          severity="info"
          role="note"
          data-testid="env-livekit-note"
          sx={{ ...T12, mb: 1 }}
        >
          {livekitValuesNote}
        </Alert>
      )}

      {rows.length > 0 && (
        <Box
          sx={{ border: "1px solid", borderColor: "divider", borderRadius: 1 }}
        >
          {rows.map((name, i) => {
            const secret = isSecretEnvName(name);
            const rowReenter =
              reenterSet.has(name) && !String(values[name] ?? "").trim();
            const scanned = scannedSet.has(name);
            const required = requiredSet.has(name);
            const rowMissing =
              missingSet.has(name) && !String(values[name] ?? "").trim();
            const rowRejected = rejectedSet.has(name);
            const rowGroup = choiceOf(groups, name);
            const rowChoice =
              rowGroup &&
              flaggedKeys.has(choiceKey(rowGroup)) &&
              !choiceSatisfied(rowGroup, values)
                ? rowGroup
                : null;
            const rowError = rowMissing || rowRejected || Boolean(rowChoice);
            const sources = sourceFilesFor(envSources, name);
            return (
              <Box
                key={name}
                data-testid={`env-row-${name}`}
                sx={{
                  px: 1.5,
                  py: 0.75,
                  borderTop: i ? "1px solid" : "none",
                  borderColor: "divider",
                }}
              >
                <Stack
                  direction={{ xs: "column", sm: "row" }}
                  alignItems={{ sm: "center" }}
                  spacing={{ xs: 0.5, sm: 1.5 }}
                >
                  <Stack
                    sx={{ width: { sm: KEY_W }, flexShrink: 0, minWidth: 0 }}
                  >
                    <Stack direction="row" alignItems="center" spacing={0.5}>
                      <Typography
                        noWrap
                        sx={{
                          typography: "s2",
                          fontWeight: 600,
                          fontFamily: MONO,
                          minWidth: 0,
                        }}
                      >
                        {name}
                      </Typography>
                      {required && (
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
                    </Stack>
                    {sources.length > 0 && (
                      <Typography
                        noWrap
                        title={sources.join(", ")}
                        data-testid={`env-source-${name}`}
                        sx={{
                          ...T12,
                          color: "text.secondary",
                          fontFamily: MONO,
                          minWidth: 0,
                        }}
                      >
                        {formatEnvSources(sources)}
                      </Typography>
                    )}
                  </Stack>
                  <Box flex={1} minWidth={0}>
                    <TextField
                      {...replayBlockProps()}
                      fullWidth
                      size="small"
                      type={secret ? "password" : "text"}
                      value={values[name] ?? ""}
                      onChange={(e) =>
                        onValues({ ...values, [name]: e.target.value })
                      }
                      error={rowError}
                      placeholder={secret ? "Paste the key" : "Value"}
                      autoComplete={secret ? "new-password" : "off"}
                      inputProps={{
                        id: `env-value-${name}`,
                        spellCheck: false,
                        "aria-label": name,
                        "aria-required": required,
                        "data-testid": `env-value-${name}`,
                      }}
                      sx={monoInputSx}
                    />
                  </Box>
                  <Stack
                    direction="row"
                    alignItems="center"
                    justifyContent="flex-end"
                    sx={{
                      width: 28,
                      flexShrink: 0,
                      display:
                        !scanned || rowError
                          ? "flex"
                          : { xs: "none", sm: "flex" },
                    }}
                  >
                    {rowError && (
                      <Iconify
                        icon="solar:danger-circle-linear"
                        width={14}
                        aria-label={rowRejected ? "Rejected" : "Missing"}
                        sx={{
                          color: "status.danger.fg",
                          mr: !scanned ? 0.25 : 0,
                        }}
                      />
                    )}
                    {!scanned && (
                      <IconButton
                        size="small"
                        aria-label={`Remove ${name}`}
                        onClick={() => removeRow(name)}
                      >
                        <Iconify
                          icon="solar:trash-bin-trash-linear"
                          width={14}
                          sx={{ color: "text.secondary" }}
                        />
                      </IconButton>
                    )}
                  </Stack>
                </Stack>
                {rowReenter && !rowRejected && !rowMissing && (
                  <Typography
                    role="status"
                    data-testid={`env-reenter-${name}`}
                    sx={{
                      ...T12,
                      color: "status.warning.fg",
                      mt: 0.5,
                      pl: { sm: `${KEY_W + 12}px` },
                    }}
                  >
                    {`Re-enter: ${name}`}
                  </Typography>
                )}
                {rowRejected && (
                  <Typography
                    role="alert"
                    data-testid={`env-error-${name}`}
                    sx={{
                      ...T12,
                      color: "status.danger.fg",
                      mt: 0.5,
                      pl: { sm: `${KEY_W + 12}px` },
                    }}
                  >
                    The provider rejected this value. Paste a new one.
                  </Typography>
                )}
                {rowChoice && !rowRejected && !rowMissing && (
                  <Typography
                    role="alert"
                    data-testid={`env-error-${name}`}
                    sx={{
                      ...T12,
                      color: "status.danger.fg",
                      mt: 0.5,
                      pl: { sm: `${KEY_W + 12}px` },
                    }}
                  >
                    {choiceNeededText(rowChoice)}
                  </Typography>
                )}
                {rowGroup && !rowChoice && !rowRejected && (
                  <Typography
                    data-testid={`env-choice-${name}`}
                    sx={{
                      ...T12,
                      color: "text.secondary",
                      mt: 0.5,
                      pl: { sm: `${KEY_W + 12}px` },
                    }}
                  >
                    {choiceNeededText(rowGroup)}
                  </Typography>
                )}
                {rowMissing && !rowRejected && (
                  <Typography
                    role="alert"
                    data-testid={`env-error-${name}`}
                    sx={{
                      ...T12,
                      color: "status.danger.fg",
                      mt: 0.5,
                      pl: { sm: `${KEY_W + 12}px` },
                    }}
                  >
                    Missing required value. Add it before continuing.
                  </Typography>
                )}
              </Box>
            );
          })}
        </Box>
      )}

      {missingRequired.length > 0 && (
        <Typography
          role={missingAlarm ? "alert" : "status"}
          data-testid="env-missing-summary"
          sx={{
            ...T12,
            color: missingAlarm ? "status.danger.fg" : "status.warning.fg",
            mt: 0.75,
          }}
        >
          Missing required:{" "}
          <Box component="span" sx={{ fontFamily: MONO, fontWeight: 600 }}>
            {missingRequired.join(", ")}
          </Box>
        </Typography>
      )}

      <Stack direction="row" spacing={1} alignItems="center" sx={{ mt: 1 }}>
        <TextField
          size="small"
          placeholder="ANOTHER_NAME"
          value={draftName}
          onChange={(e) => setDraftName(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") {
              e.preventDefault();
              addName();
            }
          }}
          inputProps={{
            spellCheck: false,
            "aria-label": "Another name",
            "data-testid": "env-name-draft",
          }}
          sx={{ maxWidth: 260, ...monoInputSx }}
        />
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={addName}
          startIcon={<Iconify icon="solar:add-circle-linear" width={13} />}
        >
          {ENV_ACTION_LABELS.add}
        </Button>
      </Stack>

      {(onEgress || onSecretFiles) && (
        <Box sx={{ mt: 1.5 }}>
          <DrawerEnvValues
            bare
            egress={egress}
            onEgress={onEgress}
            secretFiles={secretFiles}
            onSecretFiles={onSecretFiles}
            credentialFileMissing={credentialFileMissing}
          />
        </Box>
      )}
    </Box>
  );
}

CodeEnvValues.propTypes = {
  names: PropTypes.arrayOf(PropTypes.string).isRequired,
  requiredNames: PropTypes.arrayOf(PropTypes.string),
  missingNames: PropTypes.arrayOf(PropTypes.string),
  rejectedNames: PropTypes.arrayOf(PropTypes.string),
  reenterNames: PropTypes.arrayOf(PropTypes.string),
  choiceGroups: PropTypes.arrayOf(
    PropTypes.shape({
      names: PropTypes.arrayOf(PropTypes.string).isRequired,
      label: PropTypes.string.isRequired,
    }),
  ),
  requiredChoices: PropTypes.arrayOf(
    PropTypes.oneOfType([
      PropTypes.arrayOf(PropTypes.string),
      PropTypes.shape({
        names: PropTypes.arrayOf(PropTypes.string).isRequired,
        label: PropTypes.string,
      }),
    ]),
  ),
  values: PropTypes.object.isRequired,
  onValues: PropTypes.func.isRequired,
  extra: PropTypes.arrayOf(PropTypes.string).isRequired,
  onExtra: PropTypes.func.isRequired,
  egress: PropTypes.string,
  onEgress: PropTypes.func,
  secretFiles: PropTypes.array,
  onSecretFiles: PropTypes.func,
  credentialFileMissing: PropTypes.bool,
  envSources: PropTypes.objectOf(
    PropTypes.oneOfType([PropTypes.string, PropTypes.arrayOf(PropTypes.string)]),
  ),
};
