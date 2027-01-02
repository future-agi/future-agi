import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import {
  Alert,
  Box,
  CircularProgress,
  Radio,
  Stack,
  Typography,
} from "@mui/material";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import ErrorState from "src/components/error-state";
import { useAgentScanLogs } from "src/api/simulate-environments/sandboxLogs";
import { normalizeSubfolder } from "src/api/simulate-environments/preflightPayload";
import { LogsDrawer } from "src/sections/simulate/components/logs";
import Field from "src/sections/simulate/environments/components/Field";
import CodeEnvValues from "src/sections/simulate/environments/buildDrawer/forms/CodeEnvValues";
import { Field as FormField } from "src/sections/simulate/environments/buildDrawer/forms/formBits";
import { TextLink } from "./connectBits";
import { frameworkLabel } from "src/sections/common/agents/frameworkLabels";
import { MONO } from "./connectStyles";

const SEARCH_FROM = 6;

const searchText = (agent) =>
  [
    agent.name,
    frameworkLabel(agent.framework, agent.entry),
    agent.subfolder,
    agent.entry,
  ]
    .filter(Boolean)
    .join(" ")
    .toLowerCase();

const UNCOUNTED_TOOL_FRAMEWORKS = new Set([
  "unknown",
  "none",
  "other",
  "custom_loop",
]);

const hasUncountedTools = (agent) => {
  const tools = agent?.estimates?.tools;
  if (tools == null || agent?.estimates?.tools_counted === false) return true;
  if (tools !== 0) return false;
  const frameworkName = agent?.framework?.name;
  return (
    !frameworkName ||
    UNCOUNTED_TOOL_FRAMEWORKS.has(frameworkName) ||
    agent.confidence === "low"
  );
};

const estimateLine = (agent) => {
  const parts = [];
  if (agent?.estimates) {
    const { tools, prompt_files: prompts } = agent.estimates;
    if (hasUncountedTools(agent)) {
      parts.push("tools not counted yet");
    } else {
      parts.push(`about ${tools} tool${tools === 1 ? "" : "s"}`);
    }
    if (prompts != null)
      parts.push(`${prompts} prompt file${prompts === 1 ? "" : "s"}`);
  }
  return parts.join(" · ");
};

/** The agents a scan found: pick one, or name a folder the scan missed. */
export function FoundAgents({
  scan,
  scanId = null,
  sourceLabel = null,
  picked,
  onPick,
  onManual,
  manualLabel = "Not in the list? Name its folder",
  failedManualLabel = "Name the agent's folder yourself",
  rootLabel = "repository root",
  readingLabel = "Reading the upload for agents",
  loadError = null,
  onRetry,
}) {
  const [query, setQuery] = useState("");
  const [logsOpen, setLogsOpen] = useState(false);
  const agents = useMemo(() => scan?.agents || [], [scan?.agents]);
  const needle = query.trim().toLowerCase();
  const shown = useMemo(
    () =>
      needle
        ? agents.filter((agent) => searchText(agent).includes(needle))
        : agents,
    [agents, needle],
  );
  const isScanLive =
    !scan || scan.status === "pending" || scan.status === "running";
  const scanLogQuery = useAgentScanLogs(scanId, {
    enabled: Boolean(logsOpen && scanId),
    live: Boolean(isScanLive && logsOpen),
  });
  const scanLog = scanLogQuery.data ?? null;
  const logSubtitle =
    sourceLabel ||
    (scan?.repository
      ? `${scan.repository}${scan.ref ? ` @ ${scan.ref}` : ""}`
      : "Uploaded archive");
  const logsDrawer = scanId ? (
    <LogsDrawer
      open={logsOpen}
      onClose={() => setLogsOpen(false)}
      log={scanLog}
      loading={scanLogQuery.isLoading}
      error={scanLogQuery.error}
      onRetry={scanLogQuery.refetch}
      retrying={Boolean(scanLogQuery.isFetching)}
      title={scanLog?.title || "Code scan"}
      subtitle={logSubtitle}
      backLabel="Back to connect agent"
      emptyText="No sandbox log recorded for this scan yet."
      onDownload={scanLog ? scanLogQuery.download : undefined}
      onLoadMore={scanLogQuery.hasMore ? scanLogQuery.loadMore : undefined}
      loadingMore={Boolean(scanLogQuery.loadingMore)}
    />
  ) : null;
  const logsLink = scanId ? (
    <TextLink onClick={() => setLogsOpen(true)}>Logs</TextLink>
  ) : null;

  if (!scan && loadError) {
    return (
      <ErrorState
        title="Couldn't check on the scan"
        detail={loadError.message || "The request failed."}
        onRetry={onRetry}
        sx={{ py: 2 }}
        data-testid="scan-load-error"
      />
    );
  }
  if (isScanLive) {
    return (
      <>
        <Stack
          direction="row"
          alignItems="center"
          spacing={1.25}
          sx={{ py: 1 }}
        >
          <CircularProgress size={16} />
          <Typography sx={{ typography: "s1", flex: 1, minWidth: 0 }}>
            {scan?.repository
              ? `Reading ${scan.repository}${scan.ref ? ` at ${scan.ref}` : ""} for agents`
              : readingLabel}
          </Typography>
          {logsLink}
        </Stack>
        {logsDrawer}
      </>
    );
  }
  if (scan.status === "failed" || scan.status === "error") {
    const reason =
      scan.failure?.message ||
      scan.error?.message ||
      "The scan couldn't finish.";
    return (
      <>
        <Stack spacing={1}>
          <Alert severity="warning">{`Couldn't find the agents: ${reason}`}</Alert>
          <Stack direction="row" alignItems="center" spacing={1.5}>
            <TextLink onClick={onManual}>{failedManualLabel}</TextLink>
            {logsLink}
          </Stack>
        </Stack>
        {logsDrawer}
      </>
    );
  }
  return (
    <>
      <Stack spacing={1}>
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
        >
          <Typography sx={{ typography: "s1", fontWeight: 600 }}>
            {agents.length > 1
              ? `We found ${agents.length} agents. Which one do you mean?`
              : agents.length === 1
                ? "We found 1 agent"
                : "We found no agent in this source"}
          </Typography>
          {logsLink}
        </Stack>
        {agents.length >= SEARCH_FROM && (
          <FormSearchField
            fullWidth
            size="small"
            searchQuery={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder={`Search ${agents.length} agents by name, framework or folder`}
            inputProps={{ "aria-label": "Search the agents found" }}
          />
        )}
        {needle && !shown.length && (
          <Typography sx={{ typography: "s1", color: "text.secondary" }}>
            {`No agent here matches "${query.trim()}".`}
          </Typography>
        )}
        {shown.length > 0 && (
          <Stack role="radiogroup" aria-label="Agents found" spacing={1}>
            {shown.map((agent) => {
              const selected =
                picked?.subfolder === agent.subfolder &&
                picked?.name === agent.name &&
                picked?.entry === agent.entry;
              const value = `${agent.subfolder}:${agent.entry}:${agent.name}`;
              return (
                <Stack
                  key={value}
                  component="label"
                  direction="row"
                  spacing={1.25}
                  alignItems="flex-start"
                  data-testid={`found-agent-${agent.name}`}
                  sx={{
                    px: 1.5,
                    py: 1.25,
                    borderRadius: "6px",
                    border: "1px solid",
                    cursor: "pointer",
                    borderColor: selected ? "text.primary" : "divider",
                    bgcolor: selected ? "action.selected" : "transparent",
                  }}
                >
                  <Radio
                    size="small"
                    name="found-agent"
                    value={value}
                    checked={selected}
                    onChange={() => onPick(agent)}
                    inputProps={{ "aria-label": agent.name }}
                    sx={{ p: 0, mt: 0.25 }}
                  />
                  <Box flex={1} minWidth={0}>
                    <Stack direction="row" alignItems="baseline" spacing={1}>
                      <Typography sx={{ typography: "s1", fontWeight: 500 }}>
                        {agent.name}
                      </Typography>
                      <Typography
                        sx={{ typography: "s3", color: "text.secondary" }}
                      >
                        {frameworkLabel(agent.framework, agent.entry)}
                      </Typography>
                    </Stack>
                    <Typography
                      sx={{
                        typography: "s3",
                        color: "text.secondary",
                        fontFamily: MONO,
                      }}
                    >
                      {agent.subfolder ? `${agent.subfolder}/` : rootLabel}
                      {agent.entry ? ` · ${agent.entry}` : ""}
                    </Typography>
                    {estimateLine(agent) && (
                      <Typography
                        sx={{ typography: "s3", color: "text.secondary" }}
                      >
                        {`${estimateLine(agent)} · ${agent.confidence} confidence`}
                      </Typography>
                    )}
                  </Box>
                </Stack>
              );
            })}
          </Stack>
        )}
        {needle && shown.length > 0 && (
          <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
            {`${shown.length} of ${agents.length}`}
          </Typography>
        )}
        {scan.truncated && (
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {agents.length >= 50
              ? "Only the first 50 are listed."
              : "Some agents may be missing from this list."}
          </Typography>
        )}
        <TextLink onClick={onManual} sx={{ alignSelf: "flex-start" }}>
          {manualLabel}
        </TextLink>
      </Stack>
      {logsDrawer}
    </>
  );
}
FoundAgents.propTypes = {
  scan: PropTypes.object,
  scanId: PropTypes.string,
  sourceLabel: PropTypes.string,
  picked: PropTypes.object,
  onPick: PropTypes.func.isRequired,
  onManual: PropTypes.func.isRequired,
  manualLabel: PropTypes.string,
  failedManualLabel: PropTypes.string,
  rootLabel: PropTypes.string,
  readingLabel: PropTypes.string,
  loadError: PropTypes.object,
  onRetry: PropTypes.func,
};

/** A folder the scan missed, named by hand, and the file that starts it. */
export function ManualAgent({
  subfolder,
  onSubfolder,
  onBack,
  error = null,
  entry = "",
  onEntry,
  entryError = null,
}) {
  const folder = normalizeSubfolder(subfolder);
  return (
    <Stack spacing={1}>
      <Field
        label="Folder of the agent"
        mono
        placeholder="agents/support (empty for the repository root)"
        value={subfolder}
        onChange={onSubfolder}
        helper="Relative to the repository root."
        error={error}
      />
      {onEntry && (
        <Field
          label="Entry file"
          mono
          placeholder={folder ? `${folder}/main.py` : "main.py"}
          value={entry}
          onChange={onEntry}
          helper="Optional. The file that starts the agent, relative to the repository root."
          error={entryError}
        />
      )}
      <TextLink onClick={onBack} sx={{ alignSelf: "flex-start" }}>
        Back to the agents we found
      </TextLink>
    </Stack>
  );
}
ManualAgent.propTypes = {
  subfolder: PropTypes.string.isRequired,
  onSubfolder: PropTypes.func.isRequired,
  onBack: PropTypes.func.isRequired,
  error: PropTypes.node,
  entry: PropTypes.string,
  onEntry: PropTypes.func,
  entryError: PropTypes.node,
};

/**
 * What the agent is called and the environment values its code reads. Values
 * are kept as the agent's credentials; a name left blank is simply not set.
 */
export function AgentDetails({
  name,
  onName,
  envNames,
  requiredEnvNames = [],
  missingEnvNames = [],
  rejectedEnvNames = [],
  choiceGroups = [],
  requiredChoices = [],
  values,
  onValue,
  extra,
  onExtra,
  secretFiles = [],
  onSecretFiles,
  credentialFileMissing = false,
  envSources = {},
}) {
  const onValues = (next) => {
    Object.entries(next).forEach(([envName, value]) => {
      if ((values[envName] ?? "") !== value) onValue(envName, value);
    });
    Object.keys(values)
      .filter((envName) => !(envName in next))
      .forEach((envName) => onValue(envName, ""));
  };
  return (
    <Stack spacing={1.75}>
      <FormField
        label="Name"
        required
        value={name}
        onChange={onName}
        placeholder="Support agent"
      />
      <CodeEnvValues
        names={envNames}
        requiredNames={requiredEnvNames}
        missingNames={missingEnvNames}
        rejectedNames={rejectedEnvNames}
        choiceGroups={choiceGroups}
        requiredChoices={requiredChoices}
        values={values}
        onValues={onValues}
        extra={extra}
        onExtra={onExtra}
        secretFiles={secretFiles}
        onSecretFiles={onSecretFiles}
        credentialFileMissing={credentialFileMissing}
        envSources={envSources}
      />
    </Stack>
  );
}
AgentDetails.propTypes = {
  name: PropTypes.string.isRequired,
  onName: PropTypes.func.isRequired,
  envNames: PropTypes.arrayOf(PropTypes.string).isRequired,
  requiredEnvNames: PropTypes.arrayOf(PropTypes.string),
  missingEnvNames: PropTypes.arrayOf(PropTypes.string),
  rejectedEnvNames: PropTypes.arrayOf(PropTypes.string),
  choiceGroups: PropTypes.array,
  requiredChoices: PropTypes.array,
  values: PropTypes.object.isRequired,
  onValue: PropTypes.func.isRequired,
  extra: PropTypes.arrayOf(PropTypes.string).isRequired,
  onExtra: PropTypes.func.isRequired,
  secretFiles: PropTypes.array,
  onSecretFiles: PropTypes.func,
  credentialFileMissing: PropTypes.bool,
  envSources: PropTypes.objectOf(
    PropTypes.oneOfType([
      PropTypes.string,
      PropTypes.arrayOf(PropTypes.string),
    ]),
  ),
};
