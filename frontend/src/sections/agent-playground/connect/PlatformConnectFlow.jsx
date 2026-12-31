import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { useSnackbar } from "notistack";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { Alert, Box, Button, Stack, Tab, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { SegmentedTabs } from "src/components/tabs/tabs";
import { useCapabilities } from "src/hooks/useCapabilities";
import axios, { endpoints } from "src/utils/axios";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import { AGENT_TYPES, connectPromptError } from "src/api/agents/agentConstants";
import Field from "src/sections/simulate/environments/components/Field";
import { COUNTRY_BY_ISO } from "src/sections/simulate/environments/components/countryCodes";
import {
  isValidPhoneNumber,
  nationalDigits,
  phoneNumberError,
} from "src/sections/simulate/environments/components/phoneNumber";
import { livekitUrlErrorOf } from "src/sections/simulate/environments/components/livekitUrl";
import { HOSTED_PLATFORMS_BY_TYPE } from "src/sections/simulate/environments/hostedPlatforms";
import { refreshAgentLinks } from "src/api/agents/agentLinks";
import { mapConnectedAgent } from "src/api/agents/connectedAgents";
import ContactInformation from "src/sections/simulate/environments/panels/ContactInformation";
import DisabledReason from "src/sections/simulate/environments/components/DisabledReason";
import { DISABLED_FALLBACK } from "src/sections/common/agents/preflightCopy";
import { CONNECTED_AGENTS_PATH } from "../agentsTabs";
import { ACTION_SX } from "./connectStyles";
import ConnectTracingProjectLine, {
  HostedObservabilityRow,
} from "./ConnectTracingProjectLine";
import {
  ChatTransportMapping,
  ChatTransportPicker,
  ConnectionCheck,
} from "./ChatTransportFields";
import {
  EMPTY_MAPPING,
  URL_PLACEHOLDERS,
  buildChatTransport,
  endpointUrlErrorOf,
} from "./chatTransport";
import {
  PROJECT_KEPT_ON_RECONNECT,
  parseProjectLinkConflict,
  tracingProjectRequestFields,
} from "../connected/detail/autoTracerCatalog";

// How each way saves its agent. Vapi, Retell and LiveKit take the labels the
// build drawer uses for them; a phone number is the "others" provider.
const rosterEntry = (id) =>
  (HOSTED_PLATFORMS_BY_TYPE[AGENT_TYPES.VOICE] || []).find(
    (p) => p.id === id,
  ) || {};
const PLATFORMS = {
  vapi: { provider: "vapi", ...rosterEntry("vapi") },
  retell: { provider: "retell", ...rosterEntry("retell") },
  livekit: {
    provider: "livekit_bridge",
    livekit: true,
    needsPrompt: true,
    ...rosterEntry("livekit"),
    idLabel: "LiveKit agent name",
    promptHelper:
      "LiveKit doesn't expose your agent's prompt, so paste it here. It seeds scenarios only; it never changes the live agent.",
  },
  phone: {
    provider: "others",
    phoneOnly: true,
    needsPrompt: true,
    promptHelper:
      "We can't read the prompt of an agent behind a phone number, so paste it here. It seeds scenarios only; it never changes the live agent.",
  },
  chat_endpoint: {
    provider: "others",
    chatEndpoint: true,
    needsPrompt: true,
    keyLabel: "API key (optional)",
    keyPlaceholder: "Bearer token or leave blank if unauthenticated",
    promptHelper:
      "Describe how this chat agent behaves so scenarios can test it. It never changes the live endpoint.",
  },
};

const ENDPOINT_HELPERS = {
  http: "OpenAI-compatible or HTTP chat endpoint URL reachable from this workspace.",
  sse: "An endpoint that streams its reply as server-sent events.",
  websocket:
    "A WebSocket the agent listens on. One socket stays open for the whole conversation.",
};

const DEFAULT_CONCURRENCY = 5;
const COMMIT_MESSAGE = "Connected from Agents";
const VIEWER_CONNECT_LOCK = "You don't have permission to connect agents.";

// "+14155551234" from the country picker and the typed number.
const fullNumber = (dial, number) => {
  const raw = String(number || "").trim();
  if (!raw) return "";
  return raw.startsWith("+")
    ? `+${nationalDigits(dial, raw)}`
    : `${dial}${nationalDigits(dial, raw)}`;
};

// The create API's refusal, as one line: a field's error, or its own message.
const refusalText = (error) => {
  const body = error?.response?.data || error;
  if (body?.details?.non_field_errors?.length)
    return body.details.non_field_errors.join(" ");
  if (body?.details) {
    const fields = Object.values(body.details).flat().join(" ");
    if (fields) return fields;
  }
  return (
    body?.error || body?.message || "We couldn't save this agent. Try again."
  );
};

const REFUSAL_FIELDS = {
  provider_agent_not_found: "agentId",
  provider_key_rejected: "apiKey",
};
const BANNER_CODES = new Set(["provider_unreachable", "provider_rate_limited"]);
const refusalOf = (error) => {
  const body = error?.response?.data || error;
  const code = body?.code;
  if (REFUSAL_FIELDS[code])
    return { field: REFUSAL_FIELDS[code], text: refusalText(error) };
  if (BANNER_CODES.has(code)) return { banner: true, text: refusalText(error) };
  return null;
};

/**
 * Connect an agent that runs on Vapi, Retell AI, a LiveKit project or a phone
 * number: voice, or chat on Retell. Standalone connections open Agents;
 * embedded callers receive the mapped saved agent via `onConnected`.
 *
 * @param {Object} props
 * @param {"vapi" | "retell" | "livekit" | "phone" | "chat_endpoint"} props.platform
 * @param {"voice" | "text"} [props.agentType]
 * @param {"voice" | "text"} [props.modality]
 * @param {(agent: ReturnType<typeof import("src/api/agents/connectedAgents").mapConnectedAgent>) => void} [props.onConnected]
 * @param {(busy: boolean) => void} [props.onBusyChange]
 * @param {string | null} [props.prefillProjectId]
 * @param {string | null} [props.prefillProjectName]
 */
export default function PlatformConnectFlow({
  platform,
  agentType,
  modality = "voice",
  onConnected,
  onBusyChange,
  prefillProjectId = null,
  prefillProjectName = null,
}) {
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const { enqueueSnackbar } = useSnackbar();
  const { canEdit: canConnect } = useSimulationAccess();
  const canPickRetellChannel = platform === "retell" && !agentType;
  const [selectedModality, setSelectedModality] = useState(modality);
  const resolvedType =
    agentType ??
    ((canPickRetellChannel ? selectedModality : modality) === "text"
      ? AGENT_TYPES.CHAT
      : AGENT_TYPES.VOICE);
  const isChatEndpoint = platform === "chat_endpoint";
  const chat =
    isChatEndpoint ||
    (resolvedType === AGENT_TYPES.CHAT && platform === "retell");
  const spec =
    chat && platform === "retell"
      ? {
          ...PLATFORMS.retell,
          ...HOSTED_PLATFORMS_BY_TYPE[AGENT_TYPES.CHAT].find(
            (entry) => entry.id === "retell_chat",
          ),
        }
      : PLATFORMS[platform];
  const isHostedPlatform = platform === "vapi" || platform === "retell";
  const isPhone = platform === "phone";
  const [form, setForm] = useState({
    name: "",
    agentId: "",
    endpointUrl: "",
    modelName: "",
    apiKey: "",
    livekitUrl: "",
    apiSecret: "",
    simMode: spec.phoneOnly ? "phone" : "web",
    countryIso: "US",
    contactNumber: "",
    inboundCalls: true,
    agentSpeaksFirst: false,
    systemPrompt: "",
    observabilityEnabled: true,
    transport: "http",
  });
  const { data: capabilities } = useCapabilities({ enabled: isHostedPlatform });
  // Where call import can't be turned on, the server refuses an agent sent with
  // observability on, so the switch is off there.
  const importUnavailable =
    capabilities?.voice_provider_import_enabled === false;
  const observabilityEnabled = form.observabilityEnabled && !importUnavailable;
  const [mapping, setMapping] = useState(EMPTY_MAPPING);
  const [connectionCheck, setConnectionCheck] = useState(null);
  const [tracingProject, setTracingProject] = useState(() =>
    prefillProjectId
      ? {
          mode: "existing",
          projectId: prefillProjectId,
          existingName: prefillProjectName || undefined,
        }
      : { mode: "create", projectName: "" },
  );
  const [projectConflict, setProjectConflict] = useState(null);
  const [refusal, setRefusal] = useState(null);
  const submitting = useRef(false);
  const set = (field) => (value) => {
    setForm((prev) => ({ ...prev, [field]: value }));
    setRefusal((prev) => (prev?.field === field ? null : prev));
    setConnectionCheck(null);
  };
  const setChatMapping = (next) => {
    setMapping(next);
    setConnectionCheck(null);
  };
  const fieldError = (field) =>
    refusal?.field === field ? refusal.text : undefined;

  const dial = COUNTRY_BY_ISO[form.countryIso]?.dial || "";
  const byPhone = !chat && (spec.phoneOnly || form.simMode === "phone");
  const phoneError = byPhone
    ? phoneNumberError(dial, form.contactNumber)
    : null;
  const phoneOk = !byPhone || isValidPhoneNumber(dial, form.contactNumber);
  const livekitUrlError = spec.livekit
    ? livekitUrlErrorOf(form.livekitUrl)
    : null;
  const isProcess = spec.chatEndpoint && form.transport === "process";
  const endpointUrlError =
    spec.chatEndpoint && !isProcess
      ? endpointUrlErrorOf(form.transport, form.endpointUrl)
      : null;
  const chatTransport = spec.chatEndpoint
    ? buildChatTransport(form.transport, mapping)
    : { value: null };
  // A blank prompt is asked for below; past the limit the server refuses it.
  const promptTooLong =
    spec.needsPrompt && form.systemPrompt.trim()
      ? connectPromptError(form.systemPrompt)
      : null;
  const projectMissing =
    !isPhone &&
    tracingProject?.mode === "existing" &&
    !tracingProject.projectId;
  const missing = [
    !form.name.trim() && "Name the agent",
    chatTransport.error,
    spec.chatEndpoint && !form.endpointUrl.trim() && "Add the endpoint URL",
    endpointUrlError,
    !spec.phoneOnly &&
      !spec.chatEndpoint &&
      !form.agentId.trim() &&
      `Add the ${(spec.idLabel || "agent ID").toLowerCase()}`,
    !spec.phoneOnly &&
      !spec.chatEndpoint &&
      !form.apiKey.trim() &&
      `Add the ${spec.keyLabel || "API key"}`,
    spec.livekit && !form.livekitUrl.trim() && "Add the LiveKit URL",
    livekitUrlError,
    spec.livekit && !form.apiSecret.trim() && "Add the LiveKit API secret",
    !phoneOk && (phoneError || "Add a valid contact number"),
    spec.needsPrompt && !form.systemPrompt.trim() && "Add the system prompt",
    promptTooLong,
    projectMissing && "Pick a tracing project",
  ].filter(Boolean);

  const inbound = spec.phoneOnly || spec.livekit ? true : form.inboundCalls;
  // How a call is placed means nothing to a chat agent.
  const calls = chat
    ? {}
    : {
        inbound,
        target_speaks_first: form.agentSpeaksFirst,
        contact_number: byPhone ? fullNumber(dial, form.contactNumber) : "",
      };
  const payload = (confirmMove = false) =>
    Object.fromEntries(
      Object.entries({
        agent_type: chat ? AGENT_TYPES.CHAT : AGENT_TYPES.VOICE,
        agent_name: form.name.trim(),
        provider: spec.provider,
        languages: ["en"],
        commit_message: COMMIT_MESSAGE,
        ...calls,
        ...(spec.chatEndpoint
          ? {
              description: form.systemPrompt.trim(),
              websocket_url: form.endpointUrl.trim(),
              ...(chatTransport.value
                ? { chat_transport: chatTransport.value }
                : {}),
              ...(form.modelName.trim()
                ? { model: form.modelName.trim() }
                : {}),
              ...(form.apiKey.trim()
                ? {
                    authentication_method: "api_key",
                    api_key: form.apiKey.trim(),
                  }
                : {}),
            }
          : {
              system_prompt: spec.needsPrompt ? form.systemPrompt.trim() : "",
            }),
        ...(isHostedPlatform
          ? { observability_enabled: observabilityEnabled }
          : {}),
        ...(isPhone
          ? {}
          : tracingProjectRequestFields(tracingProject, { confirmMove })),
        ...(spec.livekit
          ? {
              livekit_agent_name: form.agentId.trim(),
              livekit_url: form.livekitUrl.trim(),
              livekit_api_key: form.apiKey.trim(),
              livekit_api_secret: form.apiSecret.trim(),
              livekit_config_json: {},
              livekit_max_concurrency: DEFAULT_CONCURRENCY,
            }
          : {}),
        ...(!spec.livekit && !spec.phoneOnly && !spec.chatEndpoint
          ? {
              authentication_method: "api_key",
              api_key: form.apiKey.trim(),
              assistant_id: form.agentId.trim(),
              livekit_max_concurrency: DEFAULT_CONCURRENCY,
            }
          : {}),
      }).filter(([, value]) => value !== "" && value != null),
    );

  const save = useMutation({
    meta: { errorHandled: true },
    mutationFn: async ({ confirmMove = false } = {}) =>
      (
        await axios.post(
          endpoints.agentDefinitions.create,
          payload(confirmMove),
        )
      ).data,
    onSuccess: (data) => {
      const agentId = data?.agent?.id;
      refreshAgentLinks(queryClient);
      enqueueSnackbar(
        data?.exists
          ? !isPhone && tracingProject?.mode === "none"
            ? PROJECT_KEPT_ON_RECONNECT
            : data.message || "This agent is already connected"
          : `${form.name.trim()} connected`,
        { variant: data?.exists ? "info" : "success" },
      );
      if (agentId && onConnected) onConnected(mapConnectedAgent(data.agent));
      else if (agentId)
        navigate(`${CONNECTED_AGENTS_PATH}/${agentId}/overview`);
      else if (!onConnected) navigate(CONNECTED_AGENTS_PATH);
      else
        enqueueSnackbar(
          "Your agent was saved, but its ID was missing. Close this panel and refresh the agent list.",
          { variant: "error" },
        );
    },
    onError: (error) => {
      const conflict = parseProjectLinkConflict(error);
      if (conflict) {
        setProjectConflict(conflict);
        return;
      }
      const shown = refusalOf(error);
      if (shown) setRefusal(shown);
      else enqueueSnackbar(refusalText(error), { variant: "error" });
    },
  });

  const check = useMutation({
    meta: { errorHandled: true },
    mutationFn: async () =>
      (
        await axios.post(endpoints.agentDefinitions.create, {
          ...payload(false),
          check_connection: true,
        })
      ).data,
    onSuccess: (data) => setConnectionCheck(data?.connection_check || null),
    onError: () => setConnectionCheck(null),
  });
  // The check sends the create request with check_connection, so it needs what that
  // request requires (the agent name) plus everything the endpoint itself needs. The
  // prompt is optional there.
  const checkBlocked =
    !canConnect ||
    !form.name.trim() ||
    !form.endpointUrl.trim() ||
    Boolean(endpointUrlError) ||
    Boolean(chatTransport.error);

  useEffect(() => {
    onBusyChange?.(save.isPending);
    return () => onBusyChange?.(false);
  }, [save.isPending, onBusyChange]);

  const submit = (confirmMove = false) => {
    if (!canConnect || submitting.current) return;
    submitting.current = true;
    setRefusal(null);
    setProjectConflict(null);
    save.mutate(
      { confirmMove },
      {
        onSettled: () => {
          submitting.current = false;
        },
      },
    );
  };

  const hint = !canConnect
    ? "You don't have permission to connect agents"
    : missing[0] || "It's saved to Agents";

  return (
    <Box sx={{ display: "flex", flexDirection: "column", minHeight: "100%" }}>
      <Stack spacing={1.75} sx={{ p: 2.5, flex: 1 }}>
        {canPickRetellChannel && (
          <Stack spacing={0.5}>
            <Typography sx={{ typography: "s2", color: "text.secondary" }}>
              Channel
            </Typography>
            <SegmentedTabs
              value={selectedModality}
              onChange={(_, next) => {
                if (next) setSelectedModality(next);
              }}
              aria-label="Retell agent channel"
            >
              <Tab value="voice" label="Voice" />
              <Tab value="text" label="Chat" />
            </SegmentedTabs>
          </Stack>
        )}
        <Field
          label="Agent name"
          required
          placeholder="Returns line"
          value={form.name}
          onChange={set("name")}
          inputProps={{ "aria-label": "Agent name" }}
        />
        {!spec.phoneOnly && !spec.chatEndpoint && (
          <Field
            label={spec.idLabel || "Agent ID"}
            required
            placeholder={spec.idPlaceholder}
            value={form.agentId}
            onChange={set("agentId")}
            autoComplete="new-password"
            mono
            helper={spec.idHelper}
            error={fieldError("agentId")}
            inputProps={{ "aria-label": spec.idLabel || "Agent ID" }}
          />
        )}
        {spec.chatEndpoint && (
          <ChatTransportPicker
            value={form.transport}
            onChange={set("transport")}
          />
        )}
        {spec.chatEndpoint && !isProcess && (
          <>
            <Field
              label="Endpoint URL"
              required
              placeholder={URL_PLACEHOLDERS[form.transport]}
              value={form.endpointUrl}
              onChange={set("endpointUrl")}
              error={endpointUrlError || fieldError("endpointUrl")}
              mono
              helper={ENDPOINT_HELPERS[form.transport]}
              inputProps={{ "aria-label": "Endpoint URL" }}
            />
            {form.transport === "http" && (
              <Field
                label="Model name (optional)"
                placeholder="gpt-4o-mini"
                value={form.modelName}
                onChange={set("modelName")}
                mono
                inputProps={{ "aria-label": "Model name (optional)" }}
              />
            )}
          </>
        )}
        {spec.chatEndpoint && (
          <ChatTransportMapping
            transport={form.transport}
            mapping={mapping}
            onChange={setChatMapping}
          />
        )}
        {spec.livekit && (
          <Field
            label="LiveKit URL"
            required
            placeholder="wss://your-project.livekit.cloud"
            value={form.livekitUrl}
            onChange={set("livekitUrl")}
            error={livekitUrlError || fieldError("livekitUrl")}
            mono
            inputProps={{ "aria-label": "LiveKit URL" }}
          />
        )}
        {!spec.phoneOnly && !isProcess && (
          <Field
            label={spec.keyLabel || "API key"}
            required={!spec.chatEndpoint}
            placeholder={spec.keyPlaceholder || "sk-…"}
            value={form.apiKey}
            onChange={set("apiKey")}
            type="password"
            autoComplete="new-password"
            mono
            helper={
              isHostedPlatform && observabilityEnabled
                ? "Used to call the agent and pull its production calls."
                : spec.chatEndpoint
                  ? "Optional bearer token or API key if your chat endpoint requires authentication."
                  : "Used only to call the agent on your behalf."
            }
            error={fieldError("apiKey")}
            inputProps={{ "aria-label": spec.keyLabel || "API key" }}
          />
        )}
        {spec.livekit && (
          <Field
            label="LiveKit API secret"
            required
            placeholder="secret…"
            value={form.apiSecret}
            onChange={set("apiSecret")}
            type="password"
            autoComplete="new-password"
            mono
            inputProps={{ "aria-label": "LiveKit API secret" }}
          />
        )}
        {spec.needsPrompt && !isProcess && (
          <Field
            label="System prompt"
            required
            placeholder="You are a friendly returns agent for Acme…"
            value={form.systemPrompt}
            onChange={set("systemPrompt")}
            multiline
            helper={spec.promptHelper}
            error={promptTooLong || undefined}
            inputProps={{ "aria-label": "System prompt" }}
          />
        )}
        {spec.chatEndpoint && !isProcess && (
          <ConnectionCheck
            disabled={checkBlocked}
            pending={check.isPending}
            result={connectionCheck}
            error={check.isError ? refusalText(check.error) : null}
            onCheck={() => check.mutate()}
          />
        )}
        {!chat && (
          <ContactInformation
            mode={form.simMode}
            onMode={set("simMode")}
            countryIso={form.countryIso}
            onCountryIso={set("countryIso")}
            contactNumber={form.contactNumber}
            onContactNumber={set("contactNumber")}
            inboundCalls={inbound}
            onInboundCalls={set("inboundCalls")}
            agentSpeaksFirst={form.agentSpeaksFirst}
            onAgentSpeaksFirst={set("agentSpeaksFirst")}
            phoneOnly={!!spec.phoneOnly}
            inboundOnly={!!spec.livekit}
          />
        )}
        {isHostedPlatform ? (
          <HostedObservabilityRow
            agentName={form.name}
            observabilityEnabled={observabilityEnabled}
            importUnavailable={importUnavailable}
            onObservabilityChange={set("observabilityEnabled")}
            value={tracingProject}
            onChange={(next) => {
              setTracingProject(next);
              setProjectConflict(null);
            }}
            prefillProjectId={prefillProjectId}
            prefillProjectName={prefillProjectName}
            disabled={save.isPending}
            conflict={projectConflict}
            busy={save.isPending}
            onConfirmMove={() => submit(true)}
          />
        ) : (
          !isPhone && (
            <ConnectTracingProjectLine
              agentName={form.name}
              agentKind="livekit"
              value={tracingProject}
              onChange={(next) => {
                setTracingProject(next);
                setProjectConflict(null);
              }}
              prefillProjectId={prefillProjectId}
              prefillProjectName={prefillProjectName}
              disabled={save.isPending}
              conflict={projectConflict}
              busy={save.isPending}
              onConfirmMove={() => submit(true)}
            />
          )
        )}
      </Stack>
      {refusal?.banner && (
        <Alert severity="error" sx={{ mx: 2.5, mb: 1.5 }}>
          {refusal.text}
        </Alert>
      )}
      <Stack
        direction="row"
        alignItems="center"
        spacing={2}
        sx={{
          px: 2.5,
          py: 1.5,
          borderTop: "1px solid",
          borderColor: "divider",
          position: "sticky",
          bottom: 0,
          bgcolor: "background.paper",
        }}
      >
        <Box flex={1} />
        <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
          {hint}
        </Typography>
        {!canConnect ? (
          <ViewerLock locked title={VIEWER_CONNECT_LOCK}>
            <Button
              variant="contained"
              color="primary"
              disabled
              endIcon={
                <Iconify icon="solar:alt-arrow-right-linear" width={13} />
              }
              sx={ACTION_SX}
            >
              Connect agent
            </Button>
          </ViewerLock>
        ) : (
          <DisabledReason
            disabled={
              !save.isPending &&
              (missing.length > 0 || Boolean(projectConflict?.activePoller))
            }
            reason={missing.length > 0 ? hint : DISABLED_FALLBACK}
          >
            <Button
              variant="contained"
              color="primary"
              disabled={
                missing.length > 0 ||
                save.isPending ||
                Boolean(projectConflict?.activePoller)
              }
              onClick={() => submit(false)}
              endIcon={
                <Iconify icon="solar:alt-arrow-right-linear" width={13} />
              }
              sx={ACTION_SX}
            >
              Connect agent
            </Button>
          </DisabledReason>
        )}
      </Stack>
    </Box>
  );
}

PlatformConnectFlow.propTypes = {
  platform: PropTypes.oneOf([
    "vapi",
    "retell",
    "livekit",
    "phone",
    "chat_endpoint",
  ]).isRequired,
  agentType: PropTypes.oneOf([AGENT_TYPES.VOICE, AGENT_TYPES.CHAT]),
  modality: PropTypes.oneOf(["voice", "text"]),
  // Embedded drawers take the new agent back instead of opening it.
  onConnected: PropTypes.func,
  onBusyChange: PropTypes.func,
  prefillProjectId: PropTypes.string,
  prefillProjectName: PropTypes.string,
};
