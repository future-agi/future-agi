import PropTypes from "prop-types";
import { useEffect, useMemo, useReducer } from "react";
import { Link as RouterLink } from "react-router-dom";
import {
  OUTBOUND_PHONE_UNSUPPORTED,
  PROVIDER_TO_CONNECTOR,
  e164,
} from "src/api/simulate-environments/preflightPayload";
import { useConnectedAgent } from "src/api/agents/agentConnect";
import { useDebounce } from "src/hooks/use-debounce";
import { CONNECTED_AGENTS_PATH } from "src/sections/agent-playground/agentsTabs";
import { connectorLabel } from "src/sections/agent-playground/connect/frameworkLabels";
import { readBuildDraft, saveBuildDraft } from "../buildDrawer/buildDraft";
import { Box, Button, Link, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { AGENT_TYPES } from "src/sections/agents/constants";
import Field from "../components/Field";
import Label from "../components/Label";
import ChipCard from "../components/ChipCard";
import PlatformLogo from "../components/PlatformLogo";
import { PLATFORM_LOGOS } from "../components/platformLogos";
import { COUNTRY_BY_ISO } from "../components/countryCodes";
import ContactInformation from "./ContactInformation";
import { isValidPhoneNumber, phoneNumberError } from "../components/phoneNumber";
import { livekitUrlErrorOf } from "../components/livekitUrl";
import ScenarioCount from "./ScenarioCount";
import { DEFAULT_SCENARIOS, isValidScenarioCount } from "./scenarioCountRules";
import { PREFLIGHT_FIELD } from "./preflightChecks";
import KeysNotChecked from "../components/KeysNotChecked";
import DisabledReason from "../components/DisabledReason";
import { FormFooter, PreflightRow } from "../buildDrawer/forms/formBits";
import { BTN_SX, FILL_SX } from "../buildDrawer/drawerStyles";
import { CreditExhaustionBanner } from "src/components/CreditExhaustionBanner";
import ParallelismField from "./ParallelismField";
import { isParallelismOverLimit } from "../parallelism.constants";
import BuildTestField from "../buildDrawer/forms/shared/BuildTestField";
import BuildSourceFields from "../buildDrawer/forms/shared/BuildSourceFields";
import usePanelBuild from "../hooks/usePanelBuild";
import useSimulationAccess from "../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace/workspace.constants";
import { ENTRY_AGENT_TYPES } from "../agentTypes";
import { HOSTED_PLATFORMS_BY_TYPE, HOSTED_EMPTY_ROSTER_COPY } from "../hostedPlatforms";

/* Type gate first — the platform roster only makes sense once we know what kind
   of agent is being connected. Default to voice (what we integrate with today)
   and seed the platform to that type's first entry. `simMode` is web (WebRTC) or
   phone (PSTN); `inboundCalls` is the old call-direction binary (on = inbound);
   `agentSpeaksFirst` waits for the agent's greeting. `systemPrompt` is the
   pasted prompt Others and LiveKit need, since neither exposes one to fetch;
   `livekitUrl` and `apiSecret` are LiveKit-only. */
const initial = {
  agentType: AGENT_TYPES.VOICE,
  platform: (HOSTED_PLATFORMS_BY_TYPE[AGENT_TYPES.VOICE] || [])[0]?.id || "",
  id: "",
  key: "",
  apiSecret: "",
  livekitUrl: "",
  repoUrl: "",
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

const UNSAVED_FIELDS = ["key", "apiSecret"];

const LOOKUP_CONNECTORS = ["vapi", "retell", "retell_chat", "livekit"];

// What the connected-agent lookup is asked: the assistant, or a LiveKit agent's
// name and URL, and the number a phone test dials. Null until they are filled.
const connectedQueryOf = ({ chosen, promptOnly, id, livekitUrl, phoneNumber }) => {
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

export default function PanelHostedPlatform({ platformByType, onBusyChange, draftKey }) {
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
    return saved ? { ...start, ...withoutSecrets(saved) } : start;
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
  // Any edit invalidates a prior preflight result, so re-disable Build.
  const set = (field) => (value) => {
    dispatch({ field, value });
    build.resetPreflight();
  };
  const {
    agentType, platform, id, key, apiSecret, livekitUrl, repoUrl,
    simMode, countryIso, contactNumber, inboundCalls, agentSpeaksFirst, systemPrompt,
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
    set("id")("");
    set("key")("");
    set("apiSecret")("");
    set("livekitUrl")("");
    set("repoUrl")("");
    set("systemPrompt")("");
  };

  const chosen = platforms.find((p) => p.id === platform) || platforms[0];
  const isOther = !!chosen?.isOther;
  const isLiveKit = !!chosen?.isLiveKit;
  const livekitPhone = isLiveKit && simMode === "phone";
  const promptOnly = isOther || livekitPhone;
  // Others has no WebRTC path, so it requires a number regardless of simMode;
  // other voice envs only require it in Phone mode.
  const phoneRequired =
    agentType === AGENT_TYPES.VOICE && (isOther || simMode === "phone");
  const phoneOk =
    !phoneRequired || isValidPhoneNumber(COUNTRY_BY_ISO[countryIso]?.dial, contactNumber);
  const phoneError = phoneRequired
    ? phoneNumberError(COUNTRY_BY_ISO[countryIso]?.dial, contactNumber)
    : null;
  const hasPrompt = !!systemPrompt.trim();
  const lookupPhone =
    agentType === AGENT_TYPES.VOICE && simMode === "phone"
      ? e164({
          countryCode: COUNTRY_BY_ISO[countryIso]?.dial,
          number: contactNumber,
        })
      : "";
  const connectedKey = useDebounce(
    JSON.stringify(
      connectedQueryOf({
        chosen,
        promptOnly,
        id,
        livekitUrl,
        phoneNumber: lookupPhone,
      }),
    ),
    400,
  );
  const connectedQuery = useMemo(() => JSON.parse(connectedKey), [connectedKey]);
  const { data: connectedAgent } = useConnectedAgent(connectedQuery);
  const connected = connectedQuery ? connectedAgent : null;
  const routingFields = [id, livekitUrl, key, apiSecret].map((value) => value.trim());
  const routingStarted = livekitPhone && routingFields.some(Boolean);
  const routingComplete = livekitPhone && routingFields.every(Boolean);
  const routingError =
    routingStarted && !routingComplete
      ? "Fill all four fields to run the check, or clear them to skip it"
      : null;
  const legacyOutboundPhone =
    phoneRequired && (chosen?.id === "vapi" || chosen?.id === "retell") && !inboundCalls;
  const livekitUrlError =
    (isLiveKit || livekitPhone) ? livekitUrlErrorOf(livekitUrl) : null;
  const preflightBlockedReason = phoneError
    ? `Contact number: ${phoneError}`
    : livekitUrlError
      ? livekitUrlError
      : legacyOutboundPhone
        ? OUTBOUND_PHONE_UNSUPPORTED
        : routingError
          ? `LiveKit check: ${routingError}`
          : null;
  const credsOk = promptOnly
    ? hasPrompt && (!routingStarted || (routingComplete && !livekitUrlError))
    : !!id.trim() &&
      (!!connected || !!key.trim()) &&
      (!isLiveKit ||
        ((!!connected || !!apiSecret.trim()) &&
          !!livekitUrl.trim() &&
          !livekitUrlError &&
          hasPrompt));
  const canGo = !!chosen && credsOk && phoneOk && !legacyOutboundPhone;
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
    scenarioCount: Number(scenarioCount) || undefined,
    ...(promptOnly
      ? { agentMode: "prompt", prompt: systemPrompt.trim() }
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
    ...(repoUrl.trim() ? { repoUrl: repoUrl.trim() } : {}),
    ...(agentType === AGENT_TYPES.VOICE
      ? (() => {
          const contactMode = isOther ? "phone" : simMode;
          const inbound = promptOnly || inboundCalls;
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
          <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75, mt: 0.75 }}>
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
            <Typography sx={{ typography: "s3", color: "text.subtitle", mt: 1 }}>
              {HOSTED_EMPTY_ROSTER_COPY}
            </Typography>
          ) : (
            <Box sx={{ display: "flex", flexWrap: "wrap", gap: 0.75, mt: 0.75 }}>
              {orderedPlatforms.map((p) => (
                <ChipCard
                  key={p.id}
                  /* "Others" has no brand logo — render its Solar icon instead. */
                  icon={p.isOther ? p.icon : undefined}
                  logo={p.isOther ? undefined : <PlatformLogo id={p.id} name={p.name} />}
                  /* Wordmark logos already spell the name — don't repeat it. */
                  label={PLATFORM_LOGOS[p.id]?.type === "wordmark" ? null : p.name}
                  comingSoon={p.comingSoon}
                  on={platform === p.id}
                  onClick={() => set("platform")(p.id)}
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
                  value={systemPrompt} onChange={set("systemPrompt")}
                  multiline
                  helper={livekitPhone
                    ? "LiveKit doesn't expose your agent's prompt, so paste it here. We call the number below from our own line, and your LiveKit dispatch rule picks the agent that answers. The prompt only seeds scenarios; it never changes the live agent."
                    : "The platform dials the number below with its own telephony. The prompt only seeds scenarios; it never changes the live agent."}
                />
                {livekitPhone && (
                  <Stack spacing={1.5} sx={{ p: 1.5, borderRadius: "8px", border: "1px solid", borderColor: "divider" }}>
                    <Box>
                      <Typography sx={{ typography: "s1", fontWeight: 500 }}>
                        Check the number reaches your agent (optional)
                      </Typography>
                      <Typography sx={{ typography: "s3", color: "text.subtitle", mt: 0.25 }}>
                        Fill all four and preflight checks, read-only, that your LiveKit project routes this number to this agent and no other. They are used for that check only and are not saved.
                      </Typography>
                    </Box>
                    <Field
                      id={PREFLIGHT_FIELD.agent}
                      label={chosen.idLabel || "Agent name"}
                      placeholder={chosen.idPlaceholder}
                      value={id} onChange={set("id")}
                      autoComplete="new-password"
                      mono
                      helper={chosen.idHelper}
                    />
                    <Field
                      id={PREFLIGHT_FIELD.livekitUrl}
                      label="LiveKit URL"
                      placeholder="wss://your-project.livekit.cloud"
                      value={livekitUrl} onChange={set("livekitUrl")}
                      error={livekitUrlError}
                      mono
                    />
                    <Field
                      id={PREFLIGHT_FIELD.key}
                      label={chosen.keyLabel || "API key"}
                      placeholder={chosen.keyPlaceholder || "sk-…"}
                      value={key} onChange={set("key")}
                      type="password"
                      autoComplete="new-password"
                      mono
                    />
                    <Field
                      id={PREFLIGHT_FIELD.secret}
                      label="LiveKit API secret"
                      placeholder="secret…"
                      value={apiSecret} onChange={set("apiSecret")}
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
                <Field
                  id={PREFLIGHT_FIELD.agent}
                  label={chosen.idLabel || "Agent ID"}
                  required
                  placeholder={chosen.idPlaceholder}
                  value={id} onChange={set("id")}
                  autoComplete="new-password"
                  mono
                  helper={chosen.idHelper}
                />
                {isLiveKit && (
                  <Field
                    id={PREFLIGHT_FIELD.livekitUrl}
                    label="LiveKit URL"
                    required
                    placeholder="wss://your-project.livekit.cloud"
                    value={livekitUrl} onChange={set("livekitUrl")}
                    error={livekitUrlError}
                    mono
                  />
                )}
                {connected ? (
                  <Typography
                    data-testid="connected-agent-keys"
                    sx={{ typography: "s3", color: "text.subtitle" }}
                  >
                    {"This agent is connected already, so the environment runs with the keys stored on "}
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
                    value={key} onChange={set("key")}
                    type="password"
                    autoComplete="new-password"
                    mono
                    helper="Stored encrypted; used only to invoke the agent on your behalf."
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
                        value={apiSecret} onChange={set("apiSecret")}
                        type="password"
                        autoComplete="new-password"
                        mono
                      />
                    )}
                    <Field
                      label="System prompt"
                      required
                      placeholder="You are a friendly returns agent for Acme…"
                      value={systemPrompt} onChange={set("systemPrompt")}
                      multiline
                      helper="LiveKit doesn't expose your agent's prompt, so paste it here. It only seeds scenarios; it never changes the live agent."
                    />
                  </>
                )}
              </>
            )}
            {agentType === AGENT_TYPES.VOICE && (
              <ContactInformation
                mode={simMode} onMode={set("simMode")}
                countryIso={countryIso} onCountryIso={set("countryIso")}
                contactNumber={contactNumber} onContactNumber={set("contactNumber")}
                inboundCalls={inboundCalls} onInboundCalls={set("inboundCalls")}
                agentSpeaksFirst={agentSpeaksFirst} onAgentSpeaksFirst={set("agentSpeaksFirst")}
                phoneOnly={isOther}
                // Let an old outbound draft opt in explicitly; new phone drafts start inbound.
                inboundOnly={phoneRequired && (promptOnly || inboundCalls)}
              />
            )}
            <Field
              id={PREFLIGHT_FIELD.repo}
              label="GitHub repo"
              placeholder="https://github.com/your-org/your-agent"
              value={repoUrl} onChange={set("repoUrl")}
              mono
              helper="Optional. Lets us read the agent's tools + prompts to seed matching scenarios."
            />
          </>
        )}
        <ScenarioCount value={scenarioCount} onChange={set("scenarioCount")} />
        <ParallelismField
          value={build.parallelism}
          input={build.parallelismInput}
          onChange={build.setParallelism}
          enabled={build.parallelismEnabled}
          admitted={build.admittedParallelism}
        />
        <BuildTestField value={form.testFocus} onChange={set("testFocus")} />
        {canEdit && build.sources && (
          <BuildSourceFields sources={build.sources} disabled={build.committing} />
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
            startIcon={<Iconify icon="solar:magic-stick-3-linear" width={14} />}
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
  onBusyChange: PropTypes.func,
  draftKey: PropTypes.string,
};
