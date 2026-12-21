import PropTypes from "prop-types";
import { useEffect, useMemo, useReducer } from "react";
import { Link as RouterLink } from "react-router-dom";
import {
  OUTBOUND_PHONE_UNSUPPORTED,
  PROVIDER_EXECUTION_MODE,
  PROVIDER_TO_CONNECTOR,
  SUPPORTED_PROVIDER_MODES,
  e164,
  isValidLifecycleManifest,
  isValidPublicCapability,
  isValidSubfolder,
  isValidWebhookPath,
  normalizeSubfolder,
} from "src/api/simulate-environments/preflightPayload";
import { parseGitHubInput } from "src/pages/dashboard/harness/requestMapper";
import { useConnectedAgent } from "src/api/agents/agentConnect";
import { useDebounce } from "src/hooks/use-debounce";
import { CONNECTED_AGENTS_PATH } from "src/sections/agent-playground/agentsTabs";
import { connectorLabel } from "src/sections/agent-playground/connect/frameworkLabels";
import { readBuildDraft, saveBuildDraft } from "../buildDrawer/buildDraft";
import { Box, Button, Collapse, Link, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { AGENT_TYPES } from "src/sections/agents/constants";
import Field from "../components/Field";
import Label from "../components/Label";
import ChipCard from "../components/ChipCard";
import PlatformLogo from "../components/PlatformLogo";
import { PLATFORM_LOGOS } from "../components/platformLogos";
import { COUNTRY_BY_ISO } from "../components/countryCodes";
import ContactInformation from "./ContactInformation";
import ExecutionModeChoice from "./ExecutionModeChoice";
import usePrefersReducedMotion from "../components/usePrefersReducedMotion";
import {
  isValidPhoneNumber,
  phoneNumberError,
} from "../components/phoneNumber";
import { livekitUrlErrorOf } from "../components/livekitUrl";
import { DEFAULT_SCENARIOS, isValidScenarioCount } from "./scenarioCountRules";
import { PREFLIGHT_FIELD } from "./preflightChecks";
import KeysNotChecked from "../components/KeysNotChecked";
import DisabledReason from "../components/DisabledReason";
import {
  ChipToggle,
  FormFooter,
  ParallelRow,
  PreflightRow,
  ScenarioRow,
} from "../buildDrawer/forms/formBits";
import DrawerEnvValues from "../buildDrawer/forms/DrawerEnvValues";
import { DEFAULT_BRANCH, REPO_VISIBILITY } from "../repoProviders";
import { BTN_SX, FILL_SX } from "../buildDrawer/drawerStyles";
import { CreditExhaustionBanner } from "src/components/CreditExhaustionBanner";
import { isParallelismOverLimit } from "../parallelism.constants";
import BuildTestField from "../buildDrawer/forms/shared/BuildTestField";
import BuildSourceFields from "../buildDrawer/forms/shared/BuildSourceFields";
import usePanelBuild from "../hooks/usePanelBuild";
import useSimulationAccess from "../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace/workspace.constants";
import { ENTRY_AGENT_TYPES } from "../agentTypes";
import {
  HOSTED_PLATFORMS_BY_TYPE,
  HOSTED_EMPTY_ROSTER_COPY,
} from "../hostedPlatforms";

/* Type gate first — the platform roster only makes sense once we know what kind
   of agent is being connected. Default to voice (what we integrate with today)
   and seed the platform to that type's first entry. `simMode` is web (WebRTC) or
   phone (PSTN); `inboundCalls` is the old call-direction binary (on = inbound);
   `agentSpeaksFirst` waits for the agent's greeting. `systemPrompt` is the
   pasted prompt Others and LiveKit need, since neither exposes one to fetch;
   `livekitUrl` and `apiSecret` are LiveKit-only. */
const TWO_COLUMNS_SX = {
  display: "grid",
  gap: 1.5,
  gridTemplateColumns: "1fr 1fr",
};

// Clone & rewire is the default wherever a platform offers it, so the build gets a seeded DB.
const defaultModeFor = (modes) =>
  modes.includes(PROVIDER_EXECUTION_MODE.PROVIDER_IMPORT)
    ? PROVIDER_EXECUTION_MODE.PROVIDER_IMPORT
    : PROVIDER_EXECUTION_MODE.CONNECT_ONLY;

const initial = {
  agentType: AGENT_TYPES.VOICE,
  platform: (HOSTED_PLATFORMS_BY_TYPE[AGENT_TYPES.VOICE] || [])[0]?.id || "",
  executionMode: PROVIDER_EXECUTION_MODE.PROVIDER_IMPORT,
  id: "",
  key: "",
  apiSecret: "",
  livekitUrl: "",
  repoUrl: "",
  repoRef: DEFAULT_BRANCH,
  repoSubfolder: "",
  repoVisibility: REPO_VISIBILITY.PUBLIC,
  repoInstallationId: "",
  toolPath: "",
  eventPath: "",
  publicCapability: "",
  lifecycleManifest: "",
  envText: "",
  egress: "",
  secretFiles: [],
  simMode: "web",
  countryIso: "US",
  contactNumber: "",
  inboundCalls: true,
  agentSpeaksFirst: false,
  systemPrompt: "",
  testFocus: "",
  scenarioCount: DEFAULT_SCENARIOS,
};

function reducer(s, a) {
  if (a.type === "reset") return initial;
  const value = typeof a.value === "function" ? a.value(s[a.field]) : a.value;
  return { ...s, [a.field]: value };
}

const UNSAVED_FIELDS = ["key", "apiSecret", "envText"];

const LOOKUP_CONNECTORS = ["vapi", "retell", "retell_chat", "livekit"];

// What the connected-agent lookup is asked: the assistant, or a LiveKit agent's
// name and URL, and the number a phone test dials. Null until they are filled.
const connectedQueryOf = ({
  chosen,
  promptOnly,
  id,
  livekitUrl,
  phoneNumber,
}) => {
  const connector = PROVIDER_TO_CONNECTOR[chosen?.id];
  if (promptOnly || !LOOKUP_CONNECTORS.includes(connector) || !id.trim()) {
    return null;
  }
  const phone = phoneNumber ? { phone_number: phoneNumber } : {};
  if (connector === "livekit") {
    if (!livekitUrl.trim()) return null;
    return {
      connector,
      agent_name: id.trim(),
      livekit_url: livekitUrl.trim(),
      ...phone,
    };
  }
  return { connector, assistant_id: id.trim(), ...phone };
};

const withoutSecrets = (form) =>
  Object.fromEntries(
    Object.entries(form).filter(([field]) => !UNSAVED_FIELDS.includes(field)),
  );

export default function PanelHostedPlatform({
  platformByType,
  initialAgentType = null,
  onBusyChange,
  draftKey,
}) {
  const lockedTypes = platformByType ? Object.keys(platformByType) : null;
  const [form, dispatch] = useReducer(reducer, lockedTypes, (types) => {
    const start = types?.length
      ? {
          ...initial,
          agentType: types[0],
          platform: platformByType[types[0]],
        }
      : initial;
    const saved = draftKey ? readBuildDraft(draftKey) : null;
    // A draft saved before the mode choice existed was Connect only.
    const restored = saved
      ? {
          ...start,
          executionMode: PROVIDER_EXECUTION_MODE.CONNECT_ONLY,
          ...withoutSecrets(saved),
        }
      : start;
    // A New build link names the agent type it rebuilds, over any saved draft's.
    const linked = platformByType?.[initialAgentType];
    return linked
      ? { ...restored, agentType: initialAgentType, platform: linked }
      : restored;
  });
  useEffect(() => {
    if (draftKey) saveBuildDraft(draftKey, withoutSecrets(form));
  }, [draftKey, form]);
  const build = usePanelBuild();
  useEffect(() => {
    onBusyChange?.(build.committing);
  }, [build.committing, onBusyChange]);
  useEffect(() => () => onBusyChange?.(false), [onBusyChange]);
  const { canEdit } = useSimulationAccess();
  const collapseTimeout = usePrefersReducedMotion() ? 0 : "auto";
  // Any edit invalidates a prior preflight result, so re-disable Build.
  const set = (field) => (value) => {
    dispatch({ field, value });
    build.resetPreflight();
  };
  const {
    agentType,
    platform,
    executionMode,
    id,
    key,
    apiSecret,
    livekitUrl,
    repoUrl,
    repoRef,
    repoSubfolder,
    repoVisibility,
    repoInstallationId,
    toolPath,
    eventPath,
    publicCapability,
    lifecycleManifest,
    envText,
    egress,
    secretFiles,
    simMode,
    countryIso,
    contactNumber,
    inboundCalls,
    agentSpeaksFirst,
    systemPrompt,
    scenarioCount,
  } = form;
  const platforms = HOSTED_PLATFORMS_BY_TYPE[agentType] || [];
  // Coming-soon (not-yet-a-connector) platforms sort to the end, so the
  // selectable ones lead the row. Stable, so each group keeps its roster order.
  const orderedPlatforms = [...platforms].sort(
    (a, b) => Number(!!a.comingSoon) - Number(!!b.comingSoon),
  );

  /* When agent type flips, snap to the first platform of the new type and clear
     the credentials so we do not carry a key into another provider's form. */
  const pickAgentType = (nextType) => {
    const first = platformByType
      ? { id: platformByType[nextType] }
      : (HOSTED_PLATFORMS_BY_TYPE[nextType] || [])[0];
    set("agentType")(nextType);
    set("platform")(first?.id || "");
    set("executionMode")(PROVIDER_EXECUTION_MODE.PROVIDER_IMPORT);
    set("id")("");
    set("key")("");
    set("apiSecret")("");
    set("livekitUrl")("");
    set("repoUrl")("");
    set("repoRef")(DEFAULT_BRANCH);
    set("repoSubfolder")("");
    set("repoVisibility")(REPO_VISIBILITY.PUBLIC);
    set("repoInstallationId")("");
    set("toolPath")("");
    set("eventPath")("");
    set("publicCapability")("");
    set("lifecycleManifest")("");
    set("envText")("");
    set("egress")("");
    set("secretFiles")([]);
    set("systemPrompt")("");
  };

  const chosen = platforms.find((p) => p.id === platform) || platforms[0];
  const connector = PROVIDER_TO_CONNECTOR[chosen?.id];
  const supportedModes = SUPPORTED_PROVIDER_MODES[connector] || [
    PROVIDER_EXECUTION_MODE.CONNECT_ONLY,
  ];
  const effectiveExecutionMode = supportedModes.includes(executionMode)
    ? executionMode
    : defaultModeFor(supportedModes);
  const showModeSelector = supportedModes.length > 1;
  const isProviderImport =
    effectiveExecutionMode === PROVIDER_EXECUTION_MODE.PROVIDER_IMPORT;
  const isEnvironmentBacked =
    effectiveExecutionMode === PROVIDER_EXECUTION_MODE.ENVIRONMENT_BACKED;
  const needsRepo = isProviderImport || isEnvironmentBacked;
  const isPrivateRepo = repoVisibility === REPO_VISIBILITY.PRIVATE;

  // The picked mode is kept across platforms; one a platform lacks falls back to its default.
  const pickPlatform = set("platform");

  const pickExecutionMode = (nextMode) => {
    set("executionMode")(nextMode);
    if (
      nextMode !== PROVIDER_EXECUTION_MODE.CONNECT_ONLY &&
      simMode === "phone"
    ) {
      set("simMode")("web");
    }
  };

  const isOther = !!chosen?.isOther;
  const isLiveKit = !!chosen?.isLiveKit;
  const livekitPhone = isLiveKit && simMode === "phone";
  const promptOnly = isOther || livekitPhone;
  // Others has no WebRTC path, so it requires a number regardless of simMode;
  // other voice envs only require it in Phone mode (and Connect only).
  const phoneRequired =
    agentType === AGENT_TYPES.VOICE &&
    !needsRepo &&
    (isOther || simMode === "phone");
  const phoneOk =
    !phoneRequired ||
    isValidPhoneNumber(COUNTRY_BY_ISO[countryIso]?.dial, contactNumber);
  const phoneError = phoneRequired
    ? phoneNumberError(COUNTRY_BY_ISO[countryIso]?.dial, contactNumber)
    : null;
  const hasPrompt = !!systemPrompt.trim();
  const lookupPhone =
    agentType === AGENT_TYPES.VOICE && !needsRepo && simMode === "phone"
      ? e164({
          countryCode: COUNTRY_BY_ISO[countryIso]?.dial,
          number: contactNumber,
        })
      : "";
  const connectedKey = useDebounce(
    JSON.stringify(
      isEnvironmentBacked
        ? null
        : connectedQueryOf({
            chosen,
            promptOnly,
            id,
            livekitUrl,
            phoneNumber: lookupPhone,
          }),
    ),
    400,
  );
  const connectedQuery = useMemo(
    () => JSON.parse(connectedKey),
    [connectedKey],
  );
  const { data: connectedAgent } = useConnectedAgent(connectedQuery);
  const connected = connectedQuery ? connectedAgent : null;
  const routingFields = [id, livekitUrl, key, apiSecret].map((value) =>
    value.trim(),
  );
  const routingStarted = livekitPhone && routingFields.some(Boolean);
  const routingComplete = livekitPhone && routingFields.every(Boolean);
  const routingError =
    routingStarted && !routingComplete
      ? "Fill all four fields to run the check, or clear them to skip it"
      : null;
  const legacyOutboundPhone =
    phoneRequired &&
    (chosen?.id === "vapi" || chosen?.id === "retell") &&
    !inboundCalls;
  const livekitUrlError =
    isLiveKit || livekitPhone ? livekitUrlErrorOf(livekitUrl) : null;
  const parsedRepo = needsRepo ? parseGitHubInput(repoUrl) : null;
  const repoError =
    needsRepo && repoUrl.trim() && !parsedRepo
      ? "Enter a repository as owner/repo or a GitHub URL."
      : null;
  const subfolderError =
    needsRepo && !isValidSubfolder(repoSubfolder)
      ? "Enter a path inside the repository, like agents/support."
      : null;
  const toolPathError =
    isProviderImport && !isValidWebhookPath(toolPath)
      ? "Use an absolute path like /provider/tools."
      : null;
  const eventPathError =
    isProviderImport && !isValidWebhookPath(eventPath)
      ? "Use an absolute path like /provider/events."
      : null;
  const capabilityError =
    isProviderImport && !isValidPublicCapability(publicCapability)
      ? "Use a lowercase identifier like tools or tools_api."
      : null;
  const manifestError =
    isEnvironmentBacked && !isValidLifecycleManifest(lifecycleManifest)
      ? "Use a repository-relative path like alk.yaml."
      : null;
  const repoOk =
    !needsRepo ||
    (!!parsedRepo &&
      !subfolderError &&
      !toolPathError &&
      !eventPathError &&
      !capabilityError &&
      !manifestError);
  const preflightBlockedReason = phoneError
    ? `Contact number: ${phoneError}`
    : livekitUrlError
      ? livekitUrlError
      : legacyOutboundPhone
        ? OUTBOUND_PHONE_UNSUPPORTED
        : routingError
          ? `LiveKit check: ${routingError}`
          : repoError ||
            subfolderError ||
            toolPathError ||
            eventPathError ||
            capabilityError ||
            manifestError ||
            (needsRepo && !repoUrl.trim()
              ? "Add the GitHub repository link to run preflight."
              : null);
  const credsOk = promptOnly
    ? hasPrompt && (!routingStarted || (routingComplete && !livekitUrlError))
    : isEnvironmentBacked
      ? !!key.trim()
      : !!id.trim() &&
        (!!connected || !!key.trim()) &&
        (!isLiveKit ||
          ((!!connected || !!apiSecret.trim()) &&
            !!livekitUrl.trim() &&
            !livekitUrlError &&
            hasPrompt));
  const canGo =
    !!chosen && credsOk && repoOk && phoneOk && !legacyOutboundPhone;
  const parallelOk = !(
    build.parallelismEnabled !== false &&
    isParallelismOverLimit(build.parallelismInput)
  );
  const reviewingSources = Boolean(build.sources?.selection);
  const buildDisabled =
    !canEdit ||
    !build.canCommit ||
    !!build.sources?.blocked ||
    !isValidScenarioCount(scenarioCount);
  const buildHint = !canEdit
    ? WORKSPACE_COPY.viewer.create
    : build.status === "done"
      ? (build.keys?.blocked && build.keys.reason) ||
        "Resolve the failed preflight checks above to continue"
      : "Run preflight to check your setup before building";

  const buildSource = () => ({
    kind: "platform",
    testFocus: form.testFocus.trim(),
    agentType,
    provider: chosen?.id,
    ...(effectiveExecutionMode !== PROVIDER_EXECUTION_MODE.CONNECT_ONLY
      ? { executionMode: effectiveExecutionMode }
      : {}),
    scenarioCount: Number(scenarioCount) || undefined,
    ...(promptOnly
      ? { agentMode: "prompt", prompt: systemPrompt.trim() }
      : isEnvironmentBacked
        ? { apiKey: key.trim() }
        : connected
          ? { agentId: id.trim(), secret_refs: connected.secretRefs }
          : { agentId: id.trim(), apiKey: key.trim() }),
    ...(livekitPhone ? { preflightOnlyCredentials: true } : {}),
    ...(routingComplete
      ? {
          apiKey: key.trim(),
          apiSecret: apiSecret.trim(),
          verifyLivekitUrl: livekitUrl.trim(),
          verifyAgentName: id.trim(),
        }
      : {}),
    ...(isLiveKit && !livekitPhone
      ? {
          ...(connected ? {} : { apiSecret: apiSecret.trim() }),
          livekitUrl: livekitUrl.trim(),
          prompt: systemPrompt.trim(),
        }
      : {}),
    ...(needsRepo
      ? {
          repoUrl: repoUrl.trim(),
          repoRef: repoRef.trim() || DEFAULT_BRANCH,
          repoSubfolder: normalizeSubfolder(repoSubfolder),
          repoVisibility,
          repoInstallationId: isPrivateRepo
            ? repoInstallationId.trim() || null
            : null,
          envText: envText.trim() || null,
          egress: egress.trim() || null,
          secretFiles,
          ...(isProviderImport
            ? {
                ...(toolPath.trim() ? { toolPath: toolPath.trim() } : {}),
                ...(eventPath.trim() ? { eventPath: eventPath.trim() } : {}),
                ...(publicCapability.trim()
                  ? { publicCapability: publicCapability.trim() }
                  : {}),
              }
            : {}),
          ...(isEnvironmentBacked && lifecycleManifest.trim()
            ? { lifecycleManifest: lifecycleManifest.trim() }
            : {}),
        }
      : {}),
    ...(agentType === AGENT_TYPES.VOICE
      ? (() => {
          const contactMode = isOther ? "phone" : needsRepo ? "web" : simMode;
          const inbound = promptOnly || needsRepo || inboundCalls;
          return {
            callDirection: inbound ? "inbound" : "outbound",
            contact: {
              mode: contactMode,
              inboundCalls: inbound,
              agentSpeaksFirst,
              ...(contactMode === "phone"
                ? {
                    countryIso,
                    countryCode: COUNTRY_BY_ISO[countryIso]?.dial || "",
                    number: contactNumber.trim(),
                  }
                : {}),
            },
          };
        })()
      : {}),
  });

  return (
    <Box sx={platformByType ? FILL_SX : undefined}>
      <Stack
        spacing={1.5}
        useFlexGap={!!platformByType}
        sx={platformByType ? { p: 2.5, flex: 1 } : { p: 1.5 }}
      >
        {(!lockedTypes || lockedTypes.length > 1) && (
          <Box>
            <Label>Agent type</Label>
            <Box
              sx={{ display: "flex", flexWrap: "wrap", gap: 0.75, mt: 0.75 }}
            >
              {ENTRY_AGENT_TYPES.filter(
                (t) => !lockedTypes || lockedTypes.includes(t.id),
              ).map((t) => (
                <ChipCard
                  key={t.id}
                  icon={t.icon}
                  label={t.label}
                  comingSoon={t.comingSoon}
                  on={agentType === t.id}
                  onClick={() => pickAgentType(t.id)}
                />
              ))}
            </Box>
          </Box>
        )}
        {!platformByType && (
          <Box>
            <Label>Platform</Label>
            {platforms.length === 0 ? (
              <Typography
                sx={{ typography: "s3", color: "text.subtitle", mt: 1 }}
              >
                {HOSTED_EMPTY_ROSTER_COPY}
              </Typography>
            ) : (
              <Box
                sx={{ display: "flex", flexWrap: "wrap", gap: 0.75, mt: 0.75 }}
              >
                {orderedPlatforms.map((p) => (
                  <ChipCard
                    key={p.id}
                    /* "Others" has no brand logo — render its Solar icon instead. */
                    icon={p.isOther ? p.icon : undefined}
                    logo={
                      p.isOther ? undefined : (
                        <PlatformLogo id={p.id} name={p.name} />
                      )
                    }
                    /* Wordmark logos already spell the name — don't repeat it. */
                    label={
                      PLATFORM_LOGOS[p.id]?.type === "wordmark" ? null : p.name
                    }
                    comingSoon={p.comingSoon}
                    on={platform === p.id}
                    onClick={() => pickPlatform(p.id)}
                  />
                ))}
              </Box>
            )}
          </Box>
        )}
        {chosen && (
          <>
            {promptOnly ? (
              <>
                <Field
                  label="System prompt"
                  required
                  placeholder="You are a friendly returns agent for Acme…"
                  value={systemPrompt}
                  onChange={set("systemPrompt")}
                  multiline
                  helper={
                    livekitPhone
                      ? "LiveKit doesn't expose your agent's prompt, so paste it here. We call the number below from our own line, and your LiveKit dispatch rule picks the agent that answers. The prompt only seeds scenarios; it never changes the live agent."
                      : "The platform dials the number below with its own telephony. The prompt only seeds scenarios; it never changes the live agent."
                  }
                />
                {livekitPhone && (
                  <Stack
                    spacing={1.5}
                    sx={{
                      p: 1.5,
                      borderRadius: "8px",
                      border: "1px solid",
                      borderColor: "divider",
                    }}
                  >
                    <Box>
                      <Typography sx={{ typography: "s1", fontWeight: 500 }}>
                        Check the number reaches your agent (optional)
                      </Typography>
                      <Typography
                        sx={{
                          typography: "s3",
                          color: "text.subtitle",
                          mt: 0.25,
                        }}
                      >
                        Fill all four and preflight checks, read-only, that your
                        LiveKit project routes this number to this agent and no
                        other. They are used for that check only and are not
                        saved.
                      </Typography>
                    </Box>
                    <Field
                      id={PREFLIGHT_FIELD.agent}
                      label={chosen.idLabel || "Agent name"}
                      placeholder={chosen.idPlaceholder}
                      value={id}
                      onChange={set("id")}
                      autoComplete="new-password"
                      mono
                      helper={chosen.idHelper}
                    />
                    <Field
                      id={PREFLIGHT_FIELD.livekitUrl}
                      label="LiveKit URL"
                      placeholder="wss://your-project.livekit.cloud"
                      value={livekitUrl}
                      onChange={set("livekitUrl")}
                      error={livekitUrlError}
                      mono
                    />
                    <Field
                      id={PREFLIGHT_FIELD.key}
                      label={chosen.keyLabel || "API key"}
                      placeholder={chosen.keyPlaceholder || "sk-…"}
                      value={key}
                      onChange={set("key")}
                      type="password"
                      autoComplete="new-password"
                      mono
                    />
                    <Field
                      id={PREFLIGHT_FIELD.secret}
                      label="LiveKit API secret"
                      placeholder="secret…"
                      value={apiSecret}
                      onChange={set("apiSecret")}
                      type="password"
                      autoComplete="new-password"
                      mono
                      error={routingError}
                    />
                  </Stack>
                )}
              </>
            ) : (
              <>
                <Collapse
                  in={!isEnvironmentBacked}
                  timeout={collapseTimeout}
                  unmountOnExit
                >
                  <Field
                    id={PREFLIGHT_FIELD.agent}
                    label={chosen.idLabel || "Agent ID"}
                    required
                    placeholder={chosen.idPlaceholder}
                    value={id}
                    onChange={set("id")}
                    autoComplete="new-password"
                    mono
                    helper={chosen.idHelper}
                  />
                </Collapse>
                {isLiveKit && (
                  <Field
                    id={PREFLIGHT_FIELD.livekitUrl}
                    label="LiveKit URL"
                    required
                    placeholder="wss://your-project.livekit.cloud"
                    value={livekitUrl}
                    onChange={set("livekitUrl")}
                    error={livekitUrlError}
                    mono
                  />
                )}
                {connected ? (
                  <Typography
                    data-testid="connected-agent-keys"
                    sx={{ typography: "s3", color: "text.subtitle" }}
                  >
                    {
                      "This agent is connected already, so the environment runs with the keys stored on "
                    }
                    <Link
                      id={PREFLIGHT_FIELD.agentKeys}
                      component={RouterLink}
                      to={`${CONNECTED_AGENTS_PATH}/${connected.id}/overview`}
                    >
                      {connected.name || "the connected agent"}
                    </Link>
                    {". Change them there."}
                  </Typography>
                ) : (
                  <Field
                    id={PREFLIGHT_FIELD.key}
                    label={chosen.keyLabel || "API key"}
                    required
                    placeholder={chosen.keyPlaceholder || "sk-…"}
                    value={key}
                    onChange={set("key")}
                    type="password"
                    autoComplete="new-password"
                    mono
                    helper={
                      isEnvironmentBacked
                        ? "Stored encrypted; used by your repository lifecycle to provision an ephemeral test agent."
                        : "Stored encrypted; used only to invoke the agent on your behalf."
                    }
                  />
                )}
                {isLiveKit && (
                  <>
                    {!connected && (
                      <Field
                        id={PREFLIGHT_FIELD.secret}
                        label="LiveKit API secret"
                        required
                        placeholder="secret…"
                        value={apiSecret}
                        onChange={set("apiSecret")}
                        type="password"
                        autoComplete="new-password"
                        mono
                      />
                    )}
                    <Field
                      label="System prompt"
                      required
                      placeholder="You are a friendly returns agent for Acme…"
                      value={systemPrompt}
                      onChange={set("systemPrompt")}
                      multiline
                      helper="LiveKit doesn't expose your agent's prompt, so paste it here. It only seeds scenarios; it never changes the live agent."
                    />
                  </>
                )}
              </>
            )}
            {showModeSelector ? (
              <ExecutionModeChoice
                modes={supportedModes}
                value={effectiveExecutionMode}
                onChange={pickExecutionMode}
              />
            ) : (
              <Typography sx={{ typography: "s3", color: "text.secondary" }}>
                {isLiveKit
                  ? "Hosted LiveKit runs in Connect only mode against your live worker (no seeded sandbox DB). For an isolated seeded DB, build your LiveKit repository from GitHub or Code upload."
                  : "Phone runs in Connect only mode against your live number (no seeded sandbox DB)."}
              </Typography>
            )}
            {agentType === AGENT_TYPES.VOICE && (
              <ContactInformation
                mode={needsRepo ? "web" : simMode}
                onMode={set("simMode")}
                countryIso={countryIso}
                onCountryIso={set("countryIso")}
                contactNumber={contactNumber}
                onContactNumber={set("contactNumber")}
                inboundCalls={inboundCalls}
                onInboundCalls={set("inboundCalls")}
                agentSpeaksFirst={agentSpeaksFirst}
                onAgentSpeaksFirst={set("agentSpeaksFirst")}
                phoneOnly={isOther}
                webOnly={needsRepo}
                // Let an old outbound draft opt in explicitly; new phone drafts start inbound.
                inboundOnly={phoneRequired && (promptOnly || inboundCalls)}
              />
            )}
            <Collapse in={needsRepo} timeout={collapseTimeout} unmountOnExit>
              <Stack
                spacing={1.5}
                sx={{
                  p: 1.5,
                  borderRadius: 1,
                  border: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Box>
                  <Typography sx={{ typography: "s1", fontWeight: 500 }}>
                    {isProviderImport
                      ? "Tool webhook repository"
                      : "Agent lifecycle repository"}
                  </Typography>
                  <Typography
                    sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
                  >
                    {isProviderImport
                      ? "Required. The sandbox compiles and seeds this repository's DB and rewires cloned tool webhooks to it."
                      : "Required. The sandbox compiles this repository's backend, seeds its DB, and provisions an ephemeral agent via its lifecycle manifest."}
                  </Typography>
                </Box>
                <Field
                  id={PREFLIGHT_FIELD.repo}
                  label="GitHub repository"
                  required
                  placeholder="https://github.com/your-org/your-agent"
                  value={repoUrl}
                  onChange={set("repoUrl")}
                  error={repoError}
                  mono
                />
                <Box sx={TWO_COLUMNS_SX}>
                  <Field
                    label="Branch or tag"
                    placeholder="main"
                    value={repoRef}
                    onChange={set("repoRef")}
                    mono
                  />
                  <Field
                    label="Agent folder (optional)"
                    placeholder="agents/support"
                    value={repoSubfolder}
                    onChange={set("repoSubfolder")}
                    error={subfolderError}
                    mono
                  />
                </Box>
                <Box>
                  <Label>Visibility</Label>
                  <Box sx={{ ...TWO_COLUMNS_SX, gap: 0.75, mt: 0.75 }}>
                    <ChipToggle
                      label="Public"
                      on={!isPrivateRepo}
                      onClick={() =>
                        set("repoVisibility")(REPO_VISIBILITY.PUBLIC)
                      }
                      fullWidth
                    />
                    <ChipToggle
                      label="Private"
                      on={isPrivateRepo}
                      onClick={() =>
                        set("repoVisibility")(REPO_VISIBILITY.PRIVATE)
                      }
                      fullWidth
                    />
                  </Box>
                </Box>
                <Collapse
                  in={isPrivateRepo}
                  timeout={collapseTimeout}
                  unmountOnExit
                >
                  <Field
                    label="GitHub App installation ID"
                    placeholder="12345678"
                    value={repoInstallationId}
                    onChange={set("repoInstallationId")}
                    mono
                    helper="The installation that grants the runner access to this repository."
                  />
                </Collapse>
                <Collapse
                  in={isProviderImport}
                  timeout={collapseTimeout}
                  unmountOnExit
                >
                  <Stack spacing={1.5}>
                    <Box sx={TWO_COLUMNS_SX}>
                      <Field
                        label="Tool webhook path (optional)"
                        placeholder="/provider/tools"
                        value={toolPath}
                        onChange={set("toolPath")}
                        error={toolPathError}
                        mono
                      />
                      <Field
                        label="Event webhook path (optional)"
                        placeholder="/provider/events"
                        value={eventPath}
                        onChange={set("eventPath")}
                        error={eventPathError}
                        mono
                      />
                    </Box>
                    <Field
                      label="Public HTTP capability (optional)"
                      placeholder="tools"
                      value={publicCapability}
                      onChange={set("publicCapability")}
                      error={capabilityError}
                      mono
                      helper="Only needed if the repository exposes more than one HTTP service."
                    />
                  </Stack>
                </Collapse>
                <Collapse
                  in={isEnvironmentBacked}
                  timeout={collapseTimeout}
                  unmountOnExit
                >
                  <Field
                    label="Lifecycle manifest (optional)"
                    placeholder="alk.yaml"
                    value={lifecycleManifest}
                    onChange={set("lifecycleManifest")}
                    error={manifestError}
                    mono
                    helper="Repository-relative path to the provider lifecycle manifest (defaults to alk.yaml)."
                  />
                </Collapse>
                <DrawerEnvValues
                  envText={envText}
                  onEnvText={set("envText")}
                  egress={egress}
                  onEgress={set("egress")}
                  secretFiles={secretFiles}
                  onSecretFiles={set("secretFiles")}
                />
              </Stack>
            </Collapse>
          </>
        )}
        <ScenarioRow value={scenarioCount} onChange={set("scenarioCount")} />
        <ParallelRow build={build} />
        <BuildTestField value={form.testFocus} onChange={set("testFocus")} />
        {canEdit && build.sources && (
          <BuildSourceFields
            sources={build.sources}
            disabled={build.committing}
          />
        )}
        <PreflightRow
          build={{
            status: build.status,
            result: build.result,
            error: build.error,
            readyToSubmit: build.readyToSubmit,
          }}
          canRun={canEdit && canGo && parallelOk}
          blockedReason={
            !canEdit ? WORKSPACE_COPY.viewer.create : preflightBlockedReason
          }
          onRun={() => build.runPreflight(buildSource())}
          readyTitle="Ready to build"
          probeOutcomes
          connectorName={connectorLabel}
        />
        {build.status === "done" &&
          !build.readyToSubmit &&
          build.canCommit &&
          build.keys?.unchecked.length > 0 && (
            <KeysNotChecked names={build.keys.unchecked} />
          )}
        <CreditExhaustionBanner
          error={build.creditExhaustion.error}
          onUpgrade={build.creditExhaustion.onUpgrade}
          onDismiss={build.creditExhaustion.onDismiss}
        />
      </Stack>
      <FormFooter
        hint={buildDisabled ? buildHint : null}
        busyLabel={
          build.committing
            ? reviewingSources
              ? "Preparing source review…"
              : "Building the environment…"
            : null
        }
      >
        <DisabledReason
          disabled={buildDisabled && !build.committing}
          reason={buildHint}
        >
          <Button
            size="medium"
            variant="contained"
            color="primary"
            disabled={buildDisabled || build.committing}
            onClick={build.commitBuild}
            startIcon={<Iconify icon="solar:magic-stick-3-linear" width={13} />}
            sx={{ ...BTN_SX, flexShrink: 0 }}
          >
            {reviewingSources ? "Review sources" : "Build environment"}
          </Button>
        </DisabledReason>
      </FormFooter>
    </Box>
  );
}

PanelHostedPlatform.propTypes = {
  platformByType: PropTypes.objectOf(PropTypes.string),
  initialAgentType: PropTypes.string,
  onBusyChange: PropTypes.func,
  draftKey: PropTypes.string,
};
