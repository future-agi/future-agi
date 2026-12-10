import PropTypes from "prop-types";
import { useEffect, useState } from "react";
import { Link as RouterLink, useLocation } from "react-router-dom";
import { Box, Link, Typography } from "@mui/material";
import { codeSelectionError } from "src/api/simulate-environments/preflightPayload";
import GitHubConnectFlow from "src/sections/agent-playground/connect/GitHubConnectFlow";
import UploadConnectFlow from "src/sections/agent-playground/connect/UploadConnectFlow";
import {
  preflightMissingFileNames,
  preflightMissingNames,
  preflightRejectedNames,
  preflightRequiredNames,
  shownEnvValues,
} from "src/sections/agent-playground/connect/connectDraft";
import { CONNECTED_AGENTS_PATH } from "src/sections/agent-playground/agentsTabs";
import usePanelBuild from "../../hooks/usePanelBuild";
import { buildDraftKey, readBuildDraft, saveBuildDraft } from "../buildDraft";
import { DEFAULT_SCENARIOS } from "../../panels/scenarioCountRules";
import { T12 } from "../drawerStyles";
import CodeEnvValues from "./CodeEnvValues";
import BrowserSurfaceFields from "./BrowserSurfaceFields";
import { Field, FormCard, MONO, ToggleRow } from "./formBits";
import TextLink from "./shared/TextLink";

const connectedAgentOf = (kind, picked) =>
  kind === "github" ? picked?.connectedAgentId || null : null;

const draftFor = (kind, picked, form, requiredNames = []) => {
  const connected = !!connectedAgentOf(kind, picked);
  const shared = {
    scannedEntry: picked.scannedEntry,
    displayName: form.name.trim(),
    envValues: connected
      ? {}
      : shownEnvValues({ values: form.values, extra: form.extra }, [
          ...(picked.envNames || []),
          ...requiredNames,
        ]),
    egress: connected ? null : form.egress.trim() || null,
    secretFiles: connected ? [] : form.secretFiles,
    scenarioCount: Number(form.scenarioCount) || undefined,
    observabilityEnabled: form.observabilityEnabled,
    browserSurface: form.browserSurface,
  };
  if (kind === "upload") {
    return {
      ...shared,
      kind: "upload",
      folderName: picked.folderName,
      entry: picked.entry,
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
    entry: picked.entry,
    visibility: source.visibility || "public",
    installationId: source.installation_id || null,
  };
};

const whereOf = (kind, picked) => {
  if (kind === "upload") return picked.folderName || "Uploaded folder";
  const { source } = picked;
  const folder = source.subfolder ? ` · ${source.subfolder}/` : "";
  return `${source.repository}${source.ref ? ` at ${source.ref}` : ""}${folder}`;
};

const formFor = (picked) => {
  const kind = String(picked?.agentType || picked?.modality || "").toLowerCase();
  const isScreen = ["computer", "computer_use", "cua", "desktop"].includes(kind);
  const isVisual = kind === "browser" || isScreen;
  return {
    name: picked.name || "",
    values: {},
    extra: [],
    egress: "",
    secretFiles: [],
    scenarioCount: DEFAULT_SCENARIOS,
    observabilityEnabled: false,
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
  saved?.form ? { ...formFor(saved.picked), ...saved.form, values: {} } : null;

export default function ConnectCodeForm({
  kind,
  item,
  onBusyChange,
  layerAt,
  onBackStep,
}) {
  const way = item?.id || kind;
  const formKey = buildDraftKey(way, "form");
  const [saved] = useState(() => readBuildDraft(formKey));
  const [picked, setPicked] = useState(saved?.picked || null);
  const [form, setForm] = useState(() => restoredForm(saved));
  const [preflightRequired, setPreflightRequired] = useState([]);
  const [preflightFeedback, setPreflightFeedback] = useState({
    missing: [],
    missingFiles: [],
    rejected: [],
  });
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
  }, [build.result]);

  useEffect(() => {
    if (!picked || !form) {
      saveBuildDraft(formKey, {});
      return;
    }
    const { values: _values, ...kept } = form;
    saveBuildDraft(formKey, { picked, form: kept });
  }, [formKey, picked, form]);

  const resetPreflight = build.resetPreflight;
  useEffect(() => {
    if (!picked || !onBackStep || layerAt == null) return undefined;
    onBackStep(layerAt, () => {
      resetPreflight();
      setPreflightRequired([]);
      setPreflightFeedback({ missing: [], missingFiles: [], rejected: [] });
      setPicked(null);
      setForm(null);
    });
    return () => onBackStep(layerAt, null);
  }, [picked, onBackStep, layerAt, resetPreflight]);

  if (!picked) {
    const Flow = kind === "upload" ? UploadConnectFlow : GitHubConnectFlow;
    return (
      <Flow
        draftKey={buildDraftKey(way, "flow")}
        outcome={outcome}
        onComplete={(next) => {
          build.resetPreflight();
          setPreflightRequired([]);
          setPreflightFeedback({
            missing: [],
            missingFiles: [],
            rejected: [],
          });
          setPicked(next);
          setForm(formFor(next));
        }}
      />
    );
  }

  const selectionError = codeSelectionError(picked);
  const connectedAgentId = connectedAgentOf(kind, picked);
  const requiredNames = [
    ...new Set([
      ...(picked.requiredEnvNames || []),
      ...preflightRequired,
      ...preflightRequiredNames(build.result),
    ]),
  ];
  const missingNames = [
    ...new Set([
      ...preflightFeedback.missing,
      ...preflightMissingNames(build.result),
    ]),
  ];
  const missingFileNames = [
    ...new Set([
      ...preflightFeedback.missingFiles,
      ...preflightMissingFileNames(build.result),
    ]),
  ];
  const credentialFileMissing =
    missingFileNames.length > 0 && !(form.secretFiles?.length > 0);
  const rejectedNames = [
    ...new Set([
      ...preflightFeedback.rejected,
      ...preflightRejectedNames(build.result),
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
      intro={
        connectedAgentId
          ? "This agent is connected already, so the environment is built from it in our sandbox."
          : "We build the environment from this agent in our sandbox. Its agent is made with it, so there's nothing to wait for."
      }
      build={build}
      scenarioCount={form.scenarioCount}
      onScenarioCount={set("scenarioCount")}
      canRun={!selectionError && !!form.name.trim()}
      blockedReason={
        selectionError ||
        "Name the agent, then preflight checks it and its values."
      }
      onRun={() =>
        build.runPreflight(draftFor(kind, picked, form, requiredNames))
      }
      onBusyChange={onBusyChange}
    >
      <Typography component="div" sx={{ ...T12, color: "text.secondary" }}>
        <Box component="span" sx={{ fontFamily: MONO, color: "text.primary" }}>
          {whereOf(kind, picked)}
        </Box>
        {" · "}
        <TextLink
          onClick={() => {
            build.resetPreflight();
            setPreflightRequired([]);
            setPreflightFeedback({
              missing: [],
              missingFiles: [],
              rejected: [],
            });
            setPicked(null);
            setForm(null);
          }}
        >
          Change
        </TextLink>
      </Typography>
      <Field
        label="Name"
        required
        value={form.name}
        onChange={set("name")}
        placeholder="Support agent"
      />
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
          values={form.values}
          onValues={set("values")}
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
    </FormCard>
  );
}

ConnectCodeForm.propTypes = {
  kind: PropTypes.oneOf(["github", "upload"]).isRequired,
  item: PropTypes.object,
  onBusyChange: PropTypes.func,
  layerAt: PropTypes.number,
  onBackStep: PropTypes.func,
};

export function GitHubCodeForm(props) {
  return <ConnectCodeForm kind="github" {...props} />;
}

export function UploadCodeForm(props) {
  return <ConnectCodeForm kind="upload" {...props} />;
}
