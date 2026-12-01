import PropTypes from "prop-types";
import { useState } from "react";
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Divider,
  FormControlLabel,
  FormHelperText,
  IconButton,
  MenuItem,
  Stack,
  TextField,
  ToggleButton,
  ToggleButtonGroup,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import ContentSkeleton from "src/components/content-skeleton";
import { Upload } from "src/components/upload";
import { applyDraftSettings } from "../../_mock/draftSettingsApply";
import DraftSettings from "./DraftSettings";
import { PanelFooter, PanelHeader } from "./ImportPanelBits";
import { useEnvState } from "../../store";
import { asProposal } from "../../_mock/scenarioSources";
import { parseTranscript } from "../../_mock/evidenceSources";
import { rangeOf, traceDraftsOf } from "../../_mock/traceImport";
import {
  MAX_IMPORT_KEPT_CHARS,
  MAX_TRANSCRIPTS,
  MAX_TRANSCRIPT_CHARS,
  TRANSCRIPT_FORMATS,
  TRANSCRIPT_NAME_CHARS,
  datasetFromFile,
  guessFormat,
  rowsOfFile,
  transcriptLinesOf,
} from "../../_mock/transcriptFormats";

const FORMATS = Object.keys(TRANSCRIPT_FORMATS);
const TRANSCRIPT_ACCEPT = {
  "application/json": [".json"],
  "text/plain": [".txt"],
  "text/csv": [".csv"],
};
const FILE_ACCEPT = { "text/csv": [".csv"], "application/json": [".json"] };
const n = (x) => x.toLocaleString("en-US");

/**
 * Upload transcript or file — the real panel's layout and words
 * (feat/TH-10711-imports-in-drawer, UploadPanel.tsx). Transcripts become an
 * import of their own: drafts, then the review (what they are is set there).
 * A CSV or JSON of rows becomes a dataset, and From a dataset takes over with
 * every row ticked. Neither leaves the drawer.
 */
export default function UploadTranscriptPanel({
  env,
  envState,
  onAdd,
  onDataset,
  footer,
  initialMode = "transcript",
}) {
  const [mode, setMode] = useState(initialMode);
  return (
    <Box>
      <PanelHeader
        title="Upload transcript or file"
        subtitle={
          mode === "transcript"
            ? "Upload transcripts with Customer: / Agent: lines — personal data is replaced at review"
            : "Upload CSV or JSON with a prompt column (and expected, if you have it) — a row isn't a whole conversation"
        }
      >
        <ToggleButtonGroup
          exclusive
          size="small"
          value={mode}
          onChange={(_, next) => next && setMode(next)}
        >
          <ToggleButton value="transcript">Transcript</ToggleButton>
          <ToggleButton value="file">CSV / JSON</ToggleButton>
        </ToggleButtonGroup>
      </PanelHeader>
      {mode === "transcript" ? (
        <TranscriptMode
          env={env}
          envState={envState}
          onAdd={onAdd}
          footer={footer}
        />
      ) : (
        <FileMode envState={envState} env={env} onDataset={onDataset} />
      )}
    </Box>
  );
}
UploadTranscriptPanel.propTypes = {
  footer: PropTypes.any,
  initialMode: PropTypes.oneOf(["transcript", "file"]),
  env: PropTypes.object,
  envState: PropTypes.object,
  onAdd: PropTypes.func.isRequired,
  onDataset: PropTypes.func.isRequired,
};

function FormatSelect({ value, onChange, fileName }) {
  return (
    <TextField
      select
      size="small"
      label={fileName ? undefined : "Format"}
      value={value}
      onChange={(e) => onChange(e.target.value)}
      SelectProps={
        fileName
          ? { inputProps: { "aria-label": `Format of ${fileName}` } }
          : undefined
      }
      sx={{ minWidth: 200 }}
    >
      {FORMATS.map((one) => (
        <MenuItem key={one} value={one}>
          {TRANSCRIPT_FORMATS[one]}
        </MenuItem>
      ))}
    </TextField>
  );
}
FormatSelect.propTypes = {
  value: PropTypes.string,
  onChange: PropTypes.func,
  fileName: PropTypes.string,
};

/* A pasted transcript, or files (one case each). Production is what the
   person says: a transcript has no project to tell. */
function TranscriptMode({ env, envState, onAdd, footer }) {
  const [step, setStep] = useState("pick");
  const { patch } = useEnvState(env?.id);
  const [pasted, setPasted] = useState("");
  const [name, setName] = useState("Pasted transcript");
  const [format, setFormat] = useState(null);
  const [files, setFiles] = useState([]);
  const [production, setProduction] = useState(false);
  const [fileProblem, setFileProblem] = useState("");

  const pastedName = name.trim() || "Pasted transcript";
  const pastedTooLong = !files.length && pasted.length > MAX_TRANSCRIPT_CHARS;
  const tooLong = (nm) =>
    `${nm} is longer than ${n(MAX_TRANSCRIPT_CHARS)} characters.`;
  const transcripts = files.length
    ? files
    : pasted.trim()
      ? [
          {
            name: pastedName,
            format: format ?? guessFormat("", pasted),
            text: pasted,
          },
        ]
      : [];
  /* Each becomes "Customer: / Agent:" lines; one with no caller line can't
     become a scenario, and says so before anything is made. */
  const parsed = transcripts.map((t, i) =>
    parseTranscript(
      transcriptLinesOf(t.format, t.text),
      t.name,
      (envState?.evidenceUploads || []).length + i + 1,
    ),
  );
  const unreadable = transcripts.find((_, i) => !parsed[i]);
  const problem =
    fileProblem ||
    (pastedTooLong ? tooLong(pastedName) : "") ||
    (unreadable
      ? `${unreadable.name} has no caller lines in this format — pick its format or check the text.`
      : "");

  const addFiles = async (picked, rejected = []) => {
    if (rejected.length) {
      setFileProblem(
        `${rejected[0].file.name} isn't a .json, .txt or .csv file.`,
      );
      return;
    }
    if (!picked.length) return;
    if (files.length + picked.length > MAX_TRANSCRIPTS) {
      setFileProblem(`Pick at most ${MAX_TRANSCRIPTS} files.`);
      return;
    }
    const read = await Promise.all(
      picked.map(async (file) => ({
        name: file.name.slice(0, TRANSCRIPT_NAME_CHARS),
        text: await file.text(),
      })),
    );
    const long = read.find((one) => one.text.length > MAX_TRANSCRIPT_CHARS);
    if (long) {
      setFileProblem(tooLong(long.name));
      return;
    }
    setFileProblem("");
    setFiles((cur) => [
      ...cur,
      ...read.map((one) => ({
        ...one,
        format: guessFormat(one.name, one.text),
      })),
    ]);
  };

  /* The Draft settings' choices: what they become, starting data, suite and
     tags. The transcripts stay with the import. */
  const create = ({ goal, ...settings }) => {
    const items = parsed.filter(Boolean);
    const at = new Date().toISOString();
    const importInfo = {
      sourceKind: "transcript",
      id: `imp_${Date.now().toString(36)}`,
      at,
      project: null,
      range: rangeOf(items),
      ids: items.map((t) => t.traceId),
      goals: [goal],
      ...(production && { production: true }),
    };
    const applied = applyDraftSettings(
      traceDraftsOf(items, goal, env, importInfo).map((r) =>
        asProposal(r, production ? "production" : "transcript"),
      ),
      settings,
      envState,
    );
    patch({
      ...(applied.patch || {}),
      evidenceUploads: [...(envState?.evidenceUploads || []), ...items],
      importTraces: {
        ...Object.fromEntries(
          Object.entries(envState?.importTraces || {}).slice(-11),
        ),
        [importInfo.id]: items,
      },
    });
    onAdd(applied.rows);
  };

  if (step === "settings")
    return (
      <DraftSettings
        env={env}
        kind="transcript"
        picks={{
          count: transcripts.length,
          names: transcripts.map((t) => t.name),
        }}
        onBack={() => setStep("pick")}
        onCreate={create}
        footer={footer}
      />
    );

  return (
    <Stack sx={{ flex: 1, minHeight: 0 }}>
      <Stack
        spacing={2}
        sx={{
          p: 2,
          flex: 1,
          minHeight: 0,
          overflow: "auto",
          "& > *": { flexShrink: 0 },
        }}
      >
        {files.length ? (
          <Stack spacing={1}>
            {files.map((one, index) => (
              <Stack
                key={`${one.name}-${index}`}
                direction="row"
                spacing={1}
                alignItems="center"
                sx={{
                  pl: 1.25,
                  pr: 0.5,
                  py: 0.75,
                  border: "1px solid",
                  borderColor: "divider",
                  borderRadius: 1,
                }}
              >
                <Iconify
                  icon="solar:document-text-linear"
                  width={16}
                  sx={{ color: "text.secondary", flexShrink: 0 }}
                />
                <Typography
                  noWrap
                  sx={{ typography: "s1", flex: 1, minWidth: 0 }}
                >
                  {one.name}
                </Typography>
                <FormatSelect
                  value={one.format}
                  onChange={(v) =>
                    setFiles((cur) =>
                      cur.map((f, at) =>
                        at === index ? { ...f, format: v } : f,
                      ),
                    )
                  }
                  fileName={one.name}
                />
                <IconButton
                  size="small"
                  aria-label={`Remove ${one.name}`}
                  onClick={() => {
                    setFiles((cur) => cur.filter((_, at) => at !== index));
                    setFileProblem("");
                  }}
                >
                  <Iconify icon="solar:close-circle-linear" width={16} />
                </IconButton>
              </Stack>
            ))}
            <Box>
              <Button
                size="small"
                color="inherit"
                onClick={() => {
                  setFiles([]);
                  setFileProblem("");
                }}
              >
                Paste instead
              </Button>
            </Box>
          </Stack>
        ) : (
          <>
            <TextField
              label="Transcript"
              multiline
              minRows={5}
              maxRows={14}
              size="small"
              fullWidth
              value={pasted}
              onChange={(e) => setPasted(e.target.value)}
            />
            <Stack direction="row" spacing={1}>
              <TextField
                size="small"
                label="Name"
                value={name}
                onChange={(e) => setName(e.target.value)}
                inputProps={{ maxLength: TRANSCRIPT_NAME_CHARS }}
                sx={{ flex: 1 }}
              />
              <FormatSelect
                value={format ?? guessFormat("", pasted)}
                onChange={setFormat}
              />
            </Stack>
            <Divider>
              <Typography sx={{ typography: "s2", color: "text.disabled" }}>
                or
              </Typography>
            </Divider>
          </>
        )}
        {files.length < MAX_TRANSCRIPTS && (
          <Upload
            multiple
            hidePreview
            showIllustration={false}
            showDropRejection={false}
            accept={TRANSCRIPT_ACCEPT}
            onDrop={(accepted, rejected) => addFiles(accepted, rejected)}
            uploadIcon={
              <Iconify
                icon="solar:upload-minimalistic-linear"
                width={24}
                sx={{ color: "primary.main" }}
              />
            }
            heading="Choose files or drag & drop them here"
            description={[
              "JSON messages (.json), User: / Agent: lines (.txt) or CSV with role and text (.csv)",
              `Up to ${MAX_TRANSCRIPTS} files, ${n(MAX_TRANSCRIPT_CHARS)} characters each`,
            ]}
            actionButton={
              <Button size="small" variant="outlined" color="inherit">
                Browse files
              </Button>
            }
            sx={{ py: files.length ? 1.5 : 2.5 }}
          />
        )}
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {`Emails, phone and card numbers, SSNs and API keys become placeholders. Up to ${n(MAX_IMPORT_KEPT_CHARS)} characters per import.`}
        </Typography>
        <Box>
          <FormControlLabel
            control={
              <Checkbox
                checked={production}
                onChange={(e) => setProduction(e.target.checked)}
              />
            }
            label="From production"
          />
          <FormHelperText sx={{ mt: 0 }}>
            Makes them regression tests. Can&apos;t be changed later.
          </FormHelperText>
        </Box>
        {problem ? <Alert severity="error">{problem}</Alert> : null}
      </Stack>
      <PanelFooter slot={footer}>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!transcripts.length || Boolean(problem)}
          onClick={() => setStep("settings")}
        >
          {transcripts.length
            ? `Continue with ${n(transcripts.length)} transcript${transcripts.length === 1 ? "" : "s"}`
            : "Add a transcript"}
        </Button>
      </PanelFooter>
    </Stack>
  );
}
TranscriptMode.propTypes = {
  footer: PropTypes.any,
  env: PropTypes.object,
  envState: PropTypes.object,
  onAdd: PropTypes.func.isRequired,
};

/* A CSV or JSON of rows becomes a dataset named after the file; once its
   rows are read, From a dataset opens on it with every row ticked. */
function FileMode({ env, envState, onDataset }) {
  const { patch } = useEnvState(env?.id);
  const [problem, setProblem] = useState("");
  const [reading, setReading] = useState("");

  const onDrop = async (accepted, rejected) => {
    if (rejected?.length) {
      setProblem(`${rejected[0].file.name} isn't a .csv or .json file.`);
      return;
    }
    const [file] = accepted;
    if (!file) return;
    setProblem("");
    setReading(file.name);
    const dataset = datasetFromFile(file.name, rowsOfFile(await file.text()));
    setTimeout(() => {
      setReading("");
      if (!dataset) {
        setProblem(
          `Couldn't read ${file.name}: it needs a column with the caller's request (prompt, input, question or message).`,
        );
        return;
      }
      patch({
        uploadedDatasets: [...(envState?.uploadedDatasets || []), dataset],
      });
      onDataset(dataset);
    }, 700);
  };

  if (reading)
    return (
      <Box sx={{ p: 2 }}>
        <ContentSkeleton variant="rows" rows={3} label="Reading the file" />
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 1 }}>
          {`The file becomes a dataset named ${reading}, so you can reuse it.`}
        </Typography>
      </Box>
    );

  return (
    <Stack spacing={1.5} sx={{ p: 2 }}>
      <Upload
        hidePreview
        showIllustration={false}
        showDropRejection={false}
        accept={FILE_ACCEPT}
        onDrop={onDrop}
        uploadIcon={
          <Iconify
            icon="solar:upload-minimalistic-linear"
            width={24}
            sx={{ color: "primary.main" }}
          />
        }
        heading="Choose a CSV or JSON file, or drag & drop it here"
        description={[
          "One row per scenario: a column with the caller's request, and the expected outcome if you have it",
        ]}
        actionButton={
          <Button size="small" variant="outlined" color="inherit">
            Browse files
          </Button>
        }
        sx={{ py: 2.5 }}
      />
      {problem ? <Alert severity="error">{problem}</Alert> : null}
    </Stack>
  );
}
FileMode.propTypes = {
  env: PropTypes.object,
  envState: PropTypes.object,
  onDataset: PropTypes.func.isRequired,
};
