import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { Link as RouterLink, useLocation } from "react-router-dom";
import {
  Box,
  Chip,
  Link,
  MenuItem,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { MODALITY } from "../../agentTypes";
import GitHubConnectFlow from "src/sections/agent-playground/connect/GitHubConnectFlow";
import UploadConnectFlow from "src/sections/agent-playground/connect/UploadConnectFlow";
import {
  preflightMissingFileNames,
  preflightMissingNames,
  preflightRejectedNames,
  preflightChoiceGroups,
  preflightRequiredNames,
  shownEnvValues,
} from "src/sections/agent-playground/connect/connectDraft";
import {
  choiceNames,
  choicesPayload,
  mergeChoices,
} from "src/sections/agent-playground/connect/envChoices";
import { CONNECTED_AGENTS_PATH } from "src/sections/agent-playground/agentsTabs";
import EntryPicker from "src/sections/agent-playground/connect/EntryPicker";
import {
  REPO_ENTRY_HELP,
  UPLOAD_ENTRY_HELP,
  entryError,
  entryOptionsOf,
  pickedEntry,
} from "src/sections/agent-playground/connect/entryFile";
import {
  kindOf,
  uploadTitleFor,
} from "src/sections/agent-playground/connect/uploadKind";
import usePanelBuild from "../../hooks/usePanelBuild";
import {
  buildDraftKey,
  readBuildDraft,
  saveBuildDraft,
  splitEnvDraftValues,
} from "../buildDraft";
import { DEFAULT_SCENARIOS } from "../../panels/scenarioCountRules";
import { INPUT_SX, T12 } from "../drawerStyles";
import CodeEnvValues from "./CodeEnvValues";
import { VALUE_KIND, VALUE_REASON } from "./refusedValues";
import { NAME_FIRST_REASON } from "../../panels/preflightCopy";
import BrowserSurfaceFields from "./BrowserSurfaceFields";
import { Field, FormCard, SourceLine, ToggleRow } from "./formBits";
import RunWithAlk from "./shared/RunWithAlk";
import {
  DEFAULT_BUNDLE_PATH,
  alkRepoPath,
} from "./shared/runWithAlk.constants";

const INPUT_MODALITY_OPTIONS = [
  { value: "auto", label: "Auto (detected)" },
  { value: "text", label: "Text / Chat" },
  { value: "ocr_document", label: MODALITY.ocr_document.label },
  { value: "speech_asr", label: MODALITY.speech_asr.label },
  { value: "multimodal_vqa", label: MODALITY.multimodal_vqa.label },
  { value: "procedural_sim", label: MODALITY.procedural_sim.label },
];

const detectedModalityMeta = (modality) => {
  if (!modality) return null;
  const meta = MODALITY[modality];
  if (meta) return meta;
  return { id: modality, label: modality, icon: "solar:cpu-bolt-linear" };
};

const entryOf = (picked, form) => pickedEntry(form?.entry, picked?.entry);

const connectedAgentOf = (kind, picked, form) =>
  kind === "github" && entryOf(picked, form) === (picked?.entry || "")
    ? picked?.connectedAgentId || null
    : null;

const entryFolderOf = (kind, picked) =>
  kind === "github" ? picked?.source?.subfolder || "" : "";

const draftFor = (
  kind,
  picked,
  form,
  requiredNames = [],
  shownChoiceNames = [],
) => {
  const connected = !!connectedAgentOf(kind, picked, form);
  const entry = entryOf(picked, form);
  const requiredChoices = choicesPayload(picked.requiredEnvChoices);
  const shared = {
    displayName: form.name.trim(),
    envValues: connected
      ? {}
      : shownEnvValues({ values: form.values, extra: form.extra }, [
          ...(picked.envNames || []),
          ...requiredNames,
          ...shownChoiceNames,
        ]),
    egress: connected ? null : form.egress.trim() || null,
    secretFiles: connected ? [] : form.secretFiles,
    requiredEnvNames: connected ? [] : requiredNames,
    requiredEnvChoices: connected ? [] : requiredChoices,
    scenarioCount: Number(form.scenarioCount) || undefined,
    observabilityEnabled: form.observabilityEnabled,
    browserSurface: form.browserSurface,
    inputModality: form.inputModality || "auto",
  };
  if (kind === "upload") {
    return {
      ...shared,
      kind: "upload",
      folderName: picked.folderName,
      entry,
      archive_artifact_id: picked.source?.archive_artifact_id,
    };
  }
  const { source } = picked;
  return {
    ...shared,
    kind: "repo",
    provider: "github",
    value: source.repository,
    ref: source.ref || "",
    subfolder: source.subfolder || "",
    commitSha: source.commitSha || "",
    entry,
    visibility: source.visibility || "public",
    installationId: source.installation_id || null,
  };
};

const whereOf = (kind, picked, entry) => {
  const file = entry ? ` · ${entry}` : "";
  if (kind === "upload")
    return `${picked.folderName || "Uploaded folder"}${file}`;
  const { source } = picked;
  const folder = source.subfolder ? ` · ${source.subfolder}/` : "";
  return `${source.repository}${source.ref ? ` at ${source.ref}` : ""}${folder}${file}`;
};

const formFor = (picked) => {
  const kind = String(
    picked?.agentType || picked?.modality || "",
  ).toLowerCase();
  const isScreen = ["computer", "computer_use", "cua", "desktop"].includes(
    kind,
  );
  const isVisual = kind === "browser" || isScreen;
  return {
    name: picked.name || "",
    entry: picked.entry || "",
    values: {},
    extra: [],
    egress: "",
    secretFiles: [],
    scenarioCount: DEFAULT_SCENARIOS,
    observabilityEnabled: false,
    inputModality: "auto",
    browserSurface: {
      enabled: isVisual,
      worksBy: isScreen ? "screen" : "page",
      viewport: { width: 1280, height: 800 },
      firstPage: "",
      allowedSitesText: "",
      localWorld: true,
      readOnlyWrites: true,
    },
  };
};

const restoredForm = (saved) =>
  saved?.form
    ? {
        ...formFor(saved.picked),
        ...saved.form,
        values: splitEnvDraftValues(saved.form.values).plainValues,
      }
    : null;

const restoredDroppedSecrets = (saved) =>
  Array.isArray(saved?.droppedSecrets)
    ? saved.droppedSecrets.filter((n) => typeof n === "string" && n.trim())
    : [];

export default function ConnectCodeForm({
  kind,
  item,
  onBusyChange,
  layerAt,
  onBackStep,
  onTitle,
}) {
  const way = item?.id || kind;
  const formKey = buildDraftKey(way, "form");
  const [saved] = useState(() => readBuildDraft(formKey));
  const [picked, setPicked] = useState(saved?.picked || null);
  const [form, setForm] = useState(() => restoredForm(saved));
  const [droppedSecrets, setDroppedSecrets] = useState(() =>
    restoredDroppedSecrets(saved),
  );
  const [flowKind, setFlowKind] = useState(null);
  const [preflightRequired, setPreflightRequired] = useState([]);
  const [preflightFeedback, setPreflightFeedback] = useState({
    missing: [],
    missingFiles: [],
    rejected: [],
  });
  const [detectedInputModality, setDetectedInputModality] = useState(null);
  const build = usePanelBuild();
  const { search } = useLocation();
  const outcome = new URLSearchParams(search).get("github") || undefined;

  useEffect(() => {
    if (!build.result) return;
    const found = preflightRequiredNames(build.result);
    if (found.length) {
      setPreflightRequired((prev) => [...new Set([...prev, ...found])]);
    }
    setPreflightFeedback({
      missing: preflightMissingNames(build.result),
      missingFiles: preflightMissingFileNames(build.result),
      rejected: preflightRejectedNames(build.result),
    });
    if (build.result.detected_input_modality !== undefined) {
      setDetectedInputModality(build.result.detected_input_modality || null);
    }
  }, [build.result]);

  useEffect(() => {
    if (!picked || !form) {
      saveBuildDraft(formKey, {});
      return;
    }
    const { values, ...kept } = form;
    const { plainValues, filledSecretNames } = splitEnvDraftValues(values);
    const reenterSecrets = [
      ...new Set([
        ...filledSecretNames,
        ...droppedSecrets.filter(
          (name) => !String(values?.[name] ?? "").trim(),
        ),
      ]),
    ];
    saveBuildDraft(formKey, {
      picked,
      form: { ...kept, values: plainValues },
      droppedSecrets: reenterSecrets,
    });
  }, [formKey, picked, form, droppedSecrets]);

  const { resetPreflight } = build;
  useEffect(() => {
    if (!picked || !onBackStep || layerAt == null) return undefined;
    onBackStep(layerAt, () => {
      resetPreflight();
      setPicked(null);
      setForm(null);
      setDetectedInputModality(null);
      setDroppedSecrets([]);
    });
    return () => onBackStep(layerAt, null);
  }, [picked, onBackStep, layerAt, resetPreflight]);

  const titleKind =
    kind === "upload"
      ? picked
        ? kindOf({ kind: picked.sourceKind, name: picked.folderName })
        : flowKind
      : null;
  useEffect(() => {
    if (!titleKind || !onTitle || layerAt == null) return undefined;
    onTitle(layerAt, uploadTitleFor(titleKind));
    return () => onTitle(layerAt, null);
  }, [titleKind, onTitle, layerAt]);

  if (!picked) {
    const Flow = kind === "upload" ? UploadConnectFlow : GitHubConnectFlow;
    return (
      <Flow
        draftKey={buildDraftKey(way, "flow")}
        outcome={outcome}
        {...(kind === "upload" ? { onSourceKind: setFlowKind } : {})}
        showLocalAlk
        onComplete={(next) => {
          build.resetPreflight();
          setPreflightRequired([]);
          setPreflightFeedback({
            missing: [],
            missingFiles: [],
            rejected: [],
          });
          setDetectedInputModality(null);
          setPicked(next);
          setForm(formFor(next));
          setDroppedSecrets([]);
        }}
      />
    );
  }

  const connectedAgentId = connectedAgentOf(kind, picked, form);
  const typedEntry = form.entry ?? picked.entry ?? "";
  const entryOptions = entryOptionsOf(picked);
  const entryProblem = entryError(typedEntry, {
    folder: entryFolderOf(kind, picked),
    options: entryOptions,
  });
  const toFix = connectedAgentId ? [] : build.valuesToFix || [];
  const toFixNames = (reason, fileRows) =>
    toFix
      .filter(
        (row) =>
          (reason === null || row.reason === reason) &&
          (row.kind === VALUE_KIND.FILE) === fileRows,
      )
      .map((row) => row.name);
  const requiredNames = [
    ...new Set([
      ...(picked.requiredEnvNames || []),
      ...preflightRequired,
      ...preflightRequiredNames(build.result),
    ]),
  ];
  const scanChoices = choicesPayload(picked.requiredEnvChoices);
  const preflightChoices = preflightChoiceGroups(build.result);
  const shownChoiceNames = choiceNames(
    mergeChoices(scanChoices, preflightChoices),
  );
  const missingNames = [
    ...new Set([
      ...preflightFeedback.missing,
      ...preflightMissingNames(build.result),
      ...toFixNames(VALUE_REASON.MISSING, false),
    ]),
  ];
  const missingFileNames = [
    ...new Set([
      ...preflightFeedback.missingFiles,
      ...preflightMissingFileNames(build.result),
      ...toFixNames(null, true),
    ]),
  ];
  const credentialFileMissing =
    missingFileNames.length > 0 && !(form.secretFiles?.length > 0);
  const rejectedNames = [
    ...new Set([
      ...preflightFeedback.rejected,
      ...preflightRejectedNames(build.result),
      ...toFixNames(VALUE_REASON.REJECTED, false),
    ]),
  ];
  const set = (field) => (value) => {
    if (field === "values") {
      setPreflightFeedback((prev) => {
        if (!prev.rejected.length) return prev;
        const nextValues =
          typeof value === "function" ? value(form.values) : value;
        const remaining = prev.rejected.filter(
          (name) => (nextValues?.[name] ?? "") === (form.values?.[name] ?? ""),
        );
        return remaining.length === prev.rejected.length
          ? prev
          : { ...prev, rejected: remaining };
      });
    }
    setForm((f) => ({
      ...f,
      [field]: typeof value === "function" ? value(f[field]) : value,
    }));
    build.resetPreflight();
  };

  return (
    <FormCard
      fill
      intro={
        connectedAgentId
          ? "This agent is connected already, so the environment is built from it in our sandbox."
          : "We build the environment from this agent in our sandbox. Its agent is made with it, so there's nothing to wait for."
      }
      build={build}
      valuesInline={!connectedAgentId}
      scenarioCount={form.scenarioCount}
      onScenarioCount={set("scenarioCount")}
      canRun={!!form.name.trim() && !entryProblem}
      blockedReason={entryProblem || NAME_FIRST_REASON}
      onRun={() =>
        build.runPreflight(
          draftFor(kind, picked, form, requiredNames, shownChoiceNames),
        )
      }
      onSelectSubfolder={
        kind === "github"
          ? (folder) => {
              build.resetPreflight();
              setDetectedInputModality(null);
              setPicked((prev) =>
                prev
                  ? {
                      ...prev,
                      entry: "",
                      connectedAgentId: null,
                      source: { ...prev.source, subfolder: folder },
                    }
                  : prev,
              );
            }
          : undefined
      }
      onBusyChange={onBusyChange}
    >
      <SourceLine
        where={whereOf(kind, picked, entryOf(picked, form))}
        onChange={() => {
          build.resetPreflight();
          setPreflightRequired([]);
          setPreflightFeedback({
            missing: [],
            missingFiles: [],
            rejected: [],
          });
          setDetectedInputModality(null);
          setPicked(null);
          setForm(null);
        }}
      />
      <EntryPicker
        value={typedEntry}
        onChange={set("entry")}
        options={entryOptions}
        error={entryProblem}
        helper={kind === "upload" ? UPLOAD_ENTRY_HELP : REPO_ENTRY_HELP}
      />
      <Field
        label="Name"
        required
        value={form.name}
        onChange={set("name")}
        placeholder="Support agent"
      />
      <Box data-testid="agent-input-modality-section">
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
          sx={{ mb: 0.5 }}
        >
          <Typography
            sx={{
              ...T12,
              fontWeight: 600,
              color: "text.secondary",
              letterSpacing: 0.4,
            }}
          >
            Agent input
          </Typography>
          {(() => {
            const activeDetected =
              build.result?.detected_input_modality ?? detectedInputModality;
            const meta = detectedModalityMeta(activeDetected);
            const label = meta
              ? `Agent input: ${meta.label}`
              : "Agent input: Auto";
            return (
              <Chip
                size="small"
                variant="outlined"
                data-testid="agent-input-detected-chip"
                icon={
                  meta?.icon ? (
                    <Iconify icon={meta.icon} width={13} />
                  ) : undefined
                }
                label={label}
                sx={{ height: 22, "& .MuiChip-label": { fontSize: 11, px: 0.75 } }}
              />
            );
          })()}
        </Stack>
        <TextField
          select
          fullWidth
          size="small"
          value={form.inputModality || "auto"}
          onChange={(e) => set("inputModality")(e.target.value)}
          inputProps={{
            "aria-label": "Agent input modality",
            "data-testid": "agent-input-modality-select",
          }}
          sx={INPUT_SX}
        >
          {INPUT_MODALITY_OPTIONS.map((opt) => (
            <MenuItem key={opt.value} value={opt.value}>
              {opt.label}
            </MenuItem>
          ))}
        </TextField>
      </Box>
      {connectedAgentId ? (
        <Typography
          data-testid="connected-agent-keys"
          sx={{ ...T12, color: "text.secondary" }}
        >
          {"It runs with the values and keys stored on "}
          <Link
            component={RouterLink}
            to={`${CONNECTED_AGENTS_PATH}/${connectedAgentId}/overview`}
          >
            the connected agent
          </Link>
          {". Change them there."}
        </Typography>
      ) : (
        <CodeEnvValues
          names={picked.envNames || []}
          requiredNames={requiredNames}
          missingNames={missingNames}
          rejectedNames={rejectedNames}
          choiceGroups={preflightChoices}
          requiredChoices={scanChoices}
          values={form.values}
          onValues={(nextValues) => {
            set("values")(nextValues);
            setDroppedSecrets((prev) =>
              prev.filter((name) => !String(nextValues?.[name] ?? "").trim()),
            );
          }}
          reenterNames={droppedSecrets}
          extra={form.extra}
          onExtra={set("extra")}
          egress={form.egress}
          onEgress={set("egress")}
          secretFiles={form.secretFiles}
          onSecretFiles={set("secretFiles")}
          credentialFileMissing={credentialFileMissing}
        />
      )}
      <BrowserSurfaceFields
        value={form.browserSurface}
        onChange={set("browserSurface")}
      />
      <ToggleRow
        title="Enable observability"
        body={
          form.observabilityEnabled
            ? "Its traces come into Observe once the code sends them."
            : "Off. Its traces stay out of Observe."
        }
        hint="We can observe the agent only if its code already sends telemetry (OpenTelemetry or traceAI). Without it the environment still builds."
        checked={form.observabilityEnabled}
        onChange={set("observabilityEnabled")}
      />
      <RunWithAlk
        path={
          kind === "upload"
            ? DEFAULT_BUNDLE_PATH
            : alkRepoPath(picked.source?.repository, picked.source?.subfolder)
        }
      />
    </FormCard>
  );
}

ConnectCodeForm.propTypes = {
  kind: PropTypes.oneOf(["github", "upload"]).isRequired,
  item: PropTypes.object,
  onBusyChange: PropTypes.func,
  layerAt: PropTypes.number,
  onBackStep: PropTypes.func,
  onTitle: PropTypes.func,
};

export function GitHubCodeForm(props) {
  return <ConnectCodeForm kind="github" {...props} />;
}

export function UploadCodeForm(props) {
  return <ConnectCodeForm kind="upload" {...props} />;
}
