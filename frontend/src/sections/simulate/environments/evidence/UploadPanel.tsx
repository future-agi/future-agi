import { useEffect, useState } from "react";
import { useQueryClient } from "@tanstack/react-query";
import type { ComponentType, ReactNode } from "react";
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
import ErrorState from "src/components/error-state";
import { Upload as UploadJs } from "src/components/upload";
import {
  MAX_TRANSCRIPTS,
  MAX_TRANSCRIPT_CHARS,
  TRANSCRIPT_NAME_CHARS,
} from "src/api/simulate-environments/evidenceImports";
import {
  EVIDENCE_DATASETS_KEY,
  useDatasetCreationProgress,
  useUploadDatasetFile,
} from "src/api/simulate-environments/evidenceDatasets";
import { EVIDENCE_COPY, errorText, guessFormat } from "./evidence.constants";
import DraftSettings from "./DraftSettings";
import PanelFooter from "./PanelFooter";
import PanelHeader from "./PanelHeader";
import { SETTINGS_COPY, UPLOAD_COPY } from "./importCopy";
import type { SourcePanelProps, TranscriptInput } from "./sourcePanel";

type Mode = "transcript" | "file";
type Format = TranscriptInput["format"];

interface UploadPreselect {
  mode?: Mode;
}

const FORMATS = Object.keys(EVIDENCE_COPY.formats) as Format[];
const TRANSCRIPT_ACCEPT = {
  "application/json": [".json"],
  "text/plain": [".txt"],
  "text/csv": [".csv"],
};
const FILE_ACCEPT = {
  "text/csv": [".csv"],
  "application/json": [".json"],
};

interface Rejected {
  file: File;
}

// The drop zone is JS: these are the props this panel gives it.
const Upload = UploadJs as unknown as ComponentType<{
  multiple?: boolean;
  hidePreview?: boolean;
  showIllustration?: boolean;
  showDropRejection?: boolean;
  accept: Record<string, string[]>;
  onDrop: (accepted: File[], rejected: Rejected[]) => void;
  uploadIcon: ReactNode;
  heading: string;
  description: string[];
  actionButton: ReactNode;
  sx?: object;
}>;

// Upload transcript or file: transcripts become an import of their own; a
// CSV or JSON of rows becomes a dataset, and the dataset panel takes over.
// Neither leaves the drawer.
export default function UploadPanel({
  env,
  preselected,
  allowProductionScenarios = true,
  onCreated,
  onSelectSource,
  footer,
}: SourcePanelProps<UploadPreselect>) {
  const [mode, setMode] = useState<Mode>(preselected?.mode ?? "transcript");
  return (
    <Box>
      <PanelHeader
        title={UPLOAD_COPY.title}
        subtitle={
          mode === "transcript"
            ? UPLOAD_COPY.transcriptSub
            : UPLOAD_COPY.fileSub
        }
      >
        <ToggleButtonGroup
          exclusive
          size="small"
          value={mode}
          onChange={(_, next: Mode | null) => next && setMode(next)}
        >
          <ToggleButton value="transcript">
            {UPLOAD_COPY.modeTranscript}
          </ToggleButton>
          <ToggleButton value="file">{UPLOAD_COPY.modeFile}</ToggleButton>
        </ToggleButtonGroup>
      </PanelHeader>
      {mode === "transcript" ? (
        <TranscriptMode
          env={env}
          allowProductionScenarios={allowProductionScenarios}
          onCreated={onCreated}
          footer={footer}
        />
      ) : (
        <FileMode
          onDataset={(datasetId) =>
            onSelectSource("dataset", { datasetId, selectedAllRows: true })
          }
        />
      )}
    </Box>
  );
}

function FormatSelect({
  value,
  onChange,
  fileName,
}: {
  value: Format;
  onChange: (value: Format) => void;
  fileName?: string;
}) {
  return (
    <TextField
      select
      size="small"
      label={fileName ? undefined : EVIDENCE_COPY.formatLabel}
      value={value}
      onChange={(event) => onChange(event.target.value as Format)}
      SelectProps={
        fileName
          ? {
              inputProps: {
                "aria-label": `${EVIDENCE_COPY.formatLabel} of ${fileName}`,
              },
            }
          : undefined
      }
      sx={{ minWidth: 200 }}
    >
      {FORMATS.map((one) => (
        <MenuItem key={one} value={one}>
          {EVIDENCE_COPY.formats[one]}
        </MenuItem>
      ))}
    </TextField>
  );
}

// A pasted transcript, or files (one case each), then the Draft settings.
// Production is what the person says, for this import.
function TranscriptMode({
  env,
  allowProductionScenarios = true,
  onCreated,
  footer,
}: Pick<
  SourcePanelProps,
  "env" | "allowProductionScenarios" | "onCreated" | "footer"
>) {
  const [step, setStep] = useState<"pick" | "settings">("pick");
  const [pasted, setPasted] = useState("");
  const [name, setName] = useState(EVIDENCE_COPY.pastedName);
  // Null until the person picks one: then it is guessed from the text.
  const [format, setFormat] = useState<Format | null>(null);
  const [files, setFiles] = useState<TranscriptInput[]>([]);
  const [production, setProduction] = useState(false);
  const [fileProblem, setFileProblem] = useState("");

  const pastedName = name.trim() || EVIDENCE_COPY.pastedName;
  const pastedTooLong = !files.length && pasted.length > MAX_TRANSCRIPT_CHARS;
  // A refused file was never added, so only what is here can stop Continue.
  const problem =
    fileProblem ||
    (pastedTooLong ? EVIDENCE_COPY.transcriptTooLong(pastedName) : "");
  let transcripts = files;
  if (!files.length) {
    transcripts = pasted.trim()
      ? [
          {
            name: pastedName,
            format: format ?? (guessFormat("", pasted) as Format),
            text: pasted,
          },
        ]
      : [];
  }

  // Dropped or browsed files join the ones already added, up to the limit.
  // A file of the wrong type is refused on its own: the others in the same
  // drop are still added.
  const addFiles = async (picked: File[], rejected: Rejected[] = []) => {
    const refused = rejected.length
      ? EVIDENCE_COPY.wrongType(rejected[0].file.name)
      : "";
    if (!picked.length) {
      if (refused) setFileProblem(refused);
      return;
    }
    if (files.length + picked.length > MAX_TRANSCRIPTS) {
      setFileProblem(EVIDENCE_COPY.transcriptsTooMany);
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
      setFileProblem(EVIDENCE_COPY.transcriptTooLong(long.name));
      return;
    }
    setFileProblem(refused);
    setFiles((current) => [
      ...current,
      ...read.map((one) => ({
        ...one,
        format: guessFormat(one.name, one.text) as Format,
      })),
    ]);
  };

  const removeFile = (index: number) => {
    setFiles((current) => current.filter((_, at) => at !== index));
    setFileProblem("");
  };

  const setFileFormat = (index: number, value: Format) =>
    setFiles((current) =>
      current.map((one, at) =>
        at === index ? { ...one, format: value } : one,
      ),
    );

  if (step === "settings")
    return (
      <DraftSettings
        env={env}
        allowProductionScenarios={allowProductionScenarios}
        kind="transcript"
        picks={{
          count: transcripts.length,
          transcripts,
          names: transcripts.map((one) => one.name),
          production: allowProductionScenarios ? production : false,
        }}
        onCreated={onCreated}
        onBack={() => setStep("pick")}
        footer={footer}
      />
    );

  return (
    <Stack>
      <Stack spacing={2} sx={{ p: 2 }}>
        {files.length ? (
          <Stack spacing={1} data-testid="transcript-files">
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
                  width={14}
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
                  onChange={(value) => setFileFormat(index, value)}
                  fileName={one.name}
                />
                <IconButton
                  size="small"
                  aria-label={EVIDENCE_COPY.removeFile(one.name)}
                  onClick={() => removeFile(index)}
                >
                  <Iconify icon="solar:close-circle-linear" width={14} />
                </IconButton>
              </Stack>
            ))}
            <Box>
              <Button variant="outlined"
                size="small"
                color="inherit"
                onClick={() => {
                  setFiles([]);
                  setFileProblem("");
                }}
              >
                {EVIDENCE_COPY.usePaste}
              </Button>
            </Box>
          </Stack>
        ) : (
          <>
            <TextField
              label={EVIDENCE_COPY.pasteLabel}
              multiline
              minRows={5}
              maxRows={14}
              size="small"
              fullWidth
              value={pasted}
              onChange={(event) => {
                setPasted(event.target.value);
                setFileProblem("");
              }}
            />
            <Stack direction="row" spacing={1}>
              <TextField
                size="small"
                label={EVIDENCE_COPY.nameLabel}
                value={name}
                onChange={(event) => setName(event.target.value)}
                inputProps={{ maxLength: TRANSCRIPT_NAME_CHARS }}
                sx={{ flex: 1 }}
              />
              <FormatSelect
                value={format ?? (guessFormat("", pasted) as Format)}
                onChange={setFormat}
              />
            </Stack>
            <Divider>
              <Typography sx={{ typography: "s2", color: "text.disabled" }}>
                {EVIDENCE_COPY.or}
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
            onDrop={(accepted: File[], rejected: Rejected[]) =>
              addFiles(accepted, rejected)
            }
            uploadIcon={
              <Iconify
                icon="solar:upload-minimalistic-linear"
                width={22}
                sx={{ color: "primary.main" }}
              />
            }
            heading={EVIDENCE_COPY.dropHeading}
            description={[EVIDENCE_COPY.dropFormats, EVIDENCE_COPY.dropLimits]}
            actionButton={
              <Button size="small" variant="outlined" color="inherit">
                {EVIDENCE_COPY.browseFiles}
              </Button>
            }
            sx={{ py: files.length ? 1.5 : 2.5 }}
          />
        )}
        <Typography sx={{ typography: "s2", color: "text.secondary" }}>
          {EVIDENCE_COPY.transcriptPrivacy}
        </Typography>
        <Box>
          <FormControlLabel
            control={
              <Checkbox
                checked={allowProductionScenarios ? production : false}
                disabled={!allowProductionScenarios}
                onChange={(event) => setProduction(event.target.checked)}
              />
            }
            label={EVIDENCE_COPY.production}
          />
          <FormHelperText sx={{ mt: 0 }}>
            {allowProductionScenarios
              ? EVIDENCE_COPY.productionHelp
              : SETTINGS_COPY.productionDisabledHelp}
          </FormHelperText>
        </Box>
        {problem ? <Alert severity="error">{problem}</Alert> : null}
      </Stack>
      <PanelFooter slot={footer}>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={!transcripts.length || pastedTooLong}
          onClick={() => setStep("settings")}
        >
          {UPLOAD_COPY.continue(transcripts.length)}
        </Button>
      </PanelFooter>
    </Stack>
  );
}

// A CSV or JSON of rows becomes a dataset named after the file; once its rows
// are in, the dataset panel opens on it with every row ticked.
function FileMode({ onDataset }: { onDataset: (datasetId: string) => void }) {
  const queryClient = useQueryClient();
  const upload = useUploadDatasetFile();
  const [problem, setProblem] = useState("");
  const [fileName, setFileName] = useState("");
  const datasetId = upload.data?.dataset_id ?? null;
  const progress = useDatasetCreationProgress(datasetId);
  const done = progress.data?.is_completed;
  const partial = progress.data?.processing_status === "partial";
  const failed = progress.data?.is_failed;

  useEffect(() => {
    if (!datasetId || !done) return;
    // The dataset list shows beside the rows: read it again so the new one is on it.
    queryClient.invalidateQueries({ queryKey: [EVIDENCE_DATASETS_KEY] });
    onDataset(datasetId);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [datasetId, done]);

  const onDrop = (accepted: File[], rejected: Rejected[]) => {
    if (rejected.length) {
      setProblem(UPLOAD_COPY.wrongFile(rejected[0].file.name));
      return;
    }
    const [file] = accepted;
    if (!file) return;
    setProblem("");
    setFileName(file.name);
    upload.mutate(file);
  };

  if (
    upload.isPending ||
    (datasetId && !done && !partial && !failed && !progress.isError)
  )
    return (
      <Box sx={{ p: 2 }}>
        <ContentSkeleton variant="rows" rows={3} label={UPLOAD_COPY.reading} />
        <Typography sx={{ typography: "s3", color: "text.tertiary", mt: 1 }}>
          {UPLOAD_COPY.fileNote(fileName)}
        </Typography>
      </Box>
    );
  if (upload.isError || partial || failed || progress.isError)
    return (
      <Box sx={{ p: 2 }}>
        <ErrorState
          title={UPLOAD_COPY.fileError}
          detail={
            progress.data?.error_message ||
            (partial
              ? "Dataset import completed partially. Some rows could not be saved."
              : upload.error
                ? errorText(upload.error)
                : undefined)
          }
          onRetry={() => {
            upload.reset();
            setFileName("");
          }}
          sx={undefined}
        />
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
            width={22}
            sx={{ color: "primary.main" }}
          />
        }
        heading={UPLOAD_COPY.fileDrop}
        description={[UPLOAD_COPY.fileFormats]}
        actionButton={
          <Button size="small" variant="outlined" color="inherit">
            {EVIDENCE_COPY.browseFiles}
          </Button>
        }
        sx={{ py: 2.5 }}
      />
      {problem ? <Alert severity="error">{problem}</Alert> : null}
    </Stack>
  );
}
