import { parseGitHubInput, parseEgressDomains } from "src/pages/dashboard/harness/requestMapper";

/**
 * Maps a redacted Phase-1 source draft to a schema-valid `HarnessPreflight`
 * body (or `{ skipped: reason }` when the draft cannot be preflighted for
 * real). Contract: `HarnessSource.kind ∈ {github, archive, remote, provider}`,
 * `HarnessAgent.connector ∈ {livekit, vapi, retell, retell_chat, phone, auto}`
 * (openapi-contract.generated.js HarnessSource / HarnessAgent). The body is
 * runtime-validated client-side, so undefined keys are never emitted.
 *
 * This module imports nothing from `sections/`; `DEFAULT_BRANCH` is duplicated
 * here rather than pulled from the panel constants for that reason.
 */

// Fixed envelope every preflight body carries, regardless of source kind:
// the payload schema version, the default git branch when the draft names none,
// how many scenarios to plan for, and the artifact-retention block.
const SCHEMA_VERSION = "futureagi.harness-job.v1";
const DEFAULT_BRANCH = "main";
const SCENARIO_COUNT = 10;
// The backend's `runtime.cpu_units`, which this payload never sends and which
// therefore takes HarnessRuntimeSerializer's default of 4. Above it the request
// is rejected as "voice parallelism must not exceed cpu_units" for every
// connector this module emits, `auto` (repo and upload) included. Duplicated
// from sections/parallelism.constants.js for the no-sections-imports rule in the
// module docstring above — keep the two in step.
const MAX_PARALLELISM = 4;

const ARTIFACTS = {
  level: "full",
  retention_days: 30,
  allow_bundle_download: false,
};

export const PREFLIGHT_CONNECTOR = {
  AUTO: "auto",
  VAPI: "vapi",
  RETELL: "retell",
  RETELL_CHAT: "retell_chat",
  CHAT_ENDPOINT: "http",
  LIVEKIT: "livekit",
  PHONE: "phone",
  CUA_ENDPOINT: "cua_endpoint",
};

// The roster providers that exist in the HarnessAgent.connector enum. `retell`
// is the voice connector; `retell_chat` and `http` (`others` chat endpoint) are
// the chat connectors. "other" (phone) is an agent that answers a phone number.
export const PROVIDER_TO_CONNECTOR = {
  vapi: PREFLIGHT_CONNECTOR.VAPI,
  retell: PREFLIGHT_CONNECTOR.RETELL,
  retell_chat: PREFLIGHT_CONNECTOR.RETELL_CHAT,
  chat_endpoint: PREFLIGHT_CONNECTOR.CHAT_ENDPOINT,
  others: PREFLIGHT_CONNECTOR.CHAT_ENDPOINT,
  livekit: PREFLIGHT_CONNECTOR.LIVEKIT,
  other: PREFLIGHT_CONNECTOR.PHONE,
};

export const PROVIDER_EXECUTION_MODE = {
  CONNECT_ONLY: "connect_only",
  PROVIDER_IMPORT: "provider_import",
  ENVIRONMENT_BACKED: "environment_backed",
};

// Modes each hosted platform connector supports in backend + ALK:
// - Vapi & Retell voice: connect_only, provider_import (repo webhooks), environment_backed (repo lifecycle)
// - Retell chat: connect_only, provider_import (repo webhooks); environment_backed is voice-only
// - LiveKit & Phone: connect_only only
export const SUPPORTED_PROVIDER_MODES = {
  [PREFLIGHT_CONNECTOR.VAPI]: [
    PROVIDER_EXECUTION_MODE.CONNECT_ONLY,
    PROVIDER_EXECUTION_MODE.PROVIDER_IMPORT,
    PROVIDER_EXECUTION_MODE.ENVIRONMENT_BACKED,
  ],
  [PREFLIGHT_CONNECTOR.RETELL]: [
    PROVIDER_EXECUTION_MODE.CONNECT_ONLY,
    PROVIDER_EXECUTION_MODE.PROVIDER_IMPORT,
    PROVIDER_EXECUTION_MODE.ENVIRONMENT_BACKED,
  ],
  [PREFLIGHT_CONNECTOR.RETELL_CHAT]: [
    PROVIDER_EXECUTION_MODE.CONNECT_ONLY,
    PROVIDER_EXECUTION_MODE.PROVIDER_IMPORT,
  ],
  [PREFLIGHT_CONNECTOR.LIVEKIT]: [PROVIDER_EXECUTION_MODE.CONNECT_ONLY],
  [PREFLIGHT_CONNECTOR.PHONE]: [PROVIDER_EXECUTION_MODE.CONNECT_ONLY],
};

const PUBLIC_CAPABILITY_PATTERN = /^[a-z][a-z0-9_]*$/;

export const isValidWebhookPath = (value) => {
  const path = String(value || "").trim();
  if (!path) return true;
  return path.startsWith("/") && !path.startsWith("//") && !path.split("/").includes("..");
};

export const isValidPublicCapability = (value) => {
  const capability = String(value || "").trim();
  return !capability || PUBLIC_CAPABILITY_PATTERN.test(capability);
};

export const isValidLifecycleManifest = (value) => {
  const manifest = String(value || "").trim();
  if (!manifest) return true;
  return !manifest.startsWith("/") && !manifest.split("/").includes("..");
};

// The contact panel keeps the dial code and the local number apart; the
// backend wants one E.164 string. Empty when the draft has no usable number.
//
// Treat the number as already-international only when it is written that way — a
// leading `+`. Never infer a prefix from the national digits: a national number
// whose leading digits coincide with the dial code (India +91, 9123456789) would
// otherwise be sent as +9123456789 instead of +919123456789.
//
// A national number written with its trunk prefix (UK 07911 123456) drops that
// one leading 0 once the dial code goes on, or it dials +4407911… — a number
// that doesn't exist. Italy keeps its 0 in international form.
const KEEPS_TRUNK_ZERO = new Set(["39"]);

export function e164(contact) {
  const dial = String(contact?.countryCode || "").replace(/\D/g, "");
  const raw = String(contact?.number || "").trim();
  const local = raw.replace(/\D/g, "");
  if (!local) return "";
  if (raw.startsWith("+")) return `+${local}`;
  if (!dial) return `+${local}`;
  const national = local.startsWith("0") && !KEEPS_TRUNK_ZERO.has(dial) ? local.slice(1) : local;
  return `+${dial}${national}`;
}

// Who calls whom and who opens, as the backend's two config booleans. Only
// emitted when the panel collected them, so a draft without contact details
// keeps the schema defaults.
function callBehaviour(contact, usesPhone) {
  if (!contact) return {};
  return {
    inbound: usesPhone || contact.inboundCalls !== false,
    target_speaks_first: Boolean(contact.agentSpeaksFirst),
  };
}

const lastSegment = (value) =>
  (value || "")
    .replace(/\/+$/, "")
    .split("/")
    .filter(Boolean)
    .at(-1) || "";

export function environmentNameFor(draft) {
  if (!draft) return "agent";
  if (draft.kind === "repo") {
    const repository = parseGitHubInput(draft.value)?.repository || draft.value;
    return lastSegment(repository) || "agent";
  }
  if (draft.kind === "platform") {
    if (draft.agentId) return draft.agentId;
    if (
      draft.executionMode === PROVIDER_EXECUTION_MODE.ENVIRONMENT_BACKED &&
      draft.repoUrl
    ) {
      const repository = parseGitHubInput(draft.repoUrl)?.repository || draft.repoUrl;
      return lastSegment(repository) || "agent";
    }
    return draft.agentMode === "prompt" ? "phone-agent" : "agent";
  }
  // An upload is a folder, so name it after the folder — not the entry path or
  // some file inside it (which produced names like "requirements.txt").
  if (draft.kind === "upload") {
    return draft.folderName || draft.entry || draft.files?.[0]?.name || "agent";
  }
  if (draft.kind === "cua_endpoint") {
    try {
      return new URL(String(draft.endpoint || "").trim()).hostname || "cua-endpoint";
    } catch {
      return "cua-endpoint";
    }
  }
  if (draft.kind === "website") {
    try {
      return new URL(String(draft.url || "").trim()).hostname || "website";
    } catch {
      return "website";
    }
  }
  return "agent";
}

export const SUBFOLDER_PATTERN = /^(?!.*(^|\/)\.{1,2}(\/|$))[A-Za-z0-9._-]+(\/[A-Za-z0-9._-]+)*$/;
export const SUBFOLDER_MAX_LENGTH = 512;

export const normalizeSubfolder = (value) =>
  String(value || "").trim().replace(/^\.\/+/, "").replace(/\/+$/, "");

export const isValidSubfolder = (value) => {
  const folder = normalizeSubfolder(value);
  return !folder || (folder.length <= SUBFOLDER_MAX_LENGTH && SUBFOLDER_PATTERN.test(folder));
};

// parsed.ref (from a pasted tree URL) beats the panel's default "main"; an
// explicitly typed non-default branch beats both. Empty on both sides → omit.
function resolveRef(parsedRef, draftRef) {
  const typed = (draftRef || "").trim();
  if (!typed || typed === DEFAULT_BRANCH) return parsedRef || typed || undefined;
  return typed;
}

// Common envelope. `security` is emitted only when egress yields ≥1 public
// domain — otherwise the schema default applies.
function envelope(draft, name) {
  const payload = {
    schema_version: SCHEMA_VERSION,
    // The count the user chose in the build form (validated 1–500); falls back
    // to the default when a draft predates the field.
    scenario_count: draft.scenarioCount ?? SCENARIO_COUNT,
    artifacts: { ...ARTIFACTS },
    metadata: {
      name: String(draft.displayName || "").trim() || name,
      authoring_key: name,
    },
  };
  const parallelism = Math.min(
    MAX_PARALLELISM,
    Math.max(1, Math.trunc(Number(draft.parallelism) || 1)),
  );
  if (parallelism > 1) payload.runtime = { parallelism };
  // Only code sources have an agent the platform can observe once it reads it.
  if (draft.observabilityEnabled === true && (draft.kind === "repo" || draft.kind === "upload")) {
    payload.metadata.observability_enabled = true;
  }
  if (draft.browserSurface?.enabled === true) {
    const bs = draft.browserSurface;
    const worksBy = bs.worksBy === "screen" ? "screen" : "page";
    const vp = bs.viewport && bs.viewport.width && bs.viewport.height
      ? { width: Number(bs.viewport.width), height: Number(bs.viewport.height) }
      : { width: 1280, height: 800 };
    payload.metadata.surface_works_by = worksBy;
    payload.metadata.browser_viewport = vp;
    if (worksBy === "screen") {
      payload.metadata.desktop_environment = vp;
    }
    if (typeof bs.firstPage === "string" && bs.firstPage.trim()) {
      payload.metadata.browser_first_page = bs.firstPage.trim();
    }
    const sites = String(bs.allowedSitesText || "")
      .split(",")
      .map((s) => s.trim().toLowerCase().replace(/\.$/, ""))
      .filter(Boolean);
    if (sites.length) {
      payload.browser = { allowed_sites: sites };
    }
    payload.metadata.browser_local_world = Boolean(bs.localWorld);
    payload.metadata.browser_read_only_writes = Boolean(bs.readOnlyWrites);
  }
  const domains = parseEgressDomains(draft.egress);
  if (domains.length) {
    payload.security = {
      untrusted_source: true,
      read_only_source: true,
      allow_privileged: false,
      allow_host_runtime_control: false,
      allowed_egress_domains: domains,
    };
  }
  return payload;
}

const VALID_INPUT_MODALITIES = new Set([
  "text",
  "ocr_document",
  "speech_asr",
  "multimodal_vqa",
  "procedural_sim",
]);

function codeEnvelope(draft, name) {
  const base = envelope(draft, name);
  const entry = String(draft.entry || "").trim();
  if (entry) base.metadata.agent_entry = entry;
  const inputModality = String(
    draft.inputModality ?? draft.input_modality ?? "",
  ).trim();
  if (
    inputModality &&
    inputModality !== "auto" &&
    VALID_INPUT_MODALITIES.has(inputModality)
  ) {
    base.metadata.input_modality = inputModality;
  }
  return base;
}

function repoPayload(draft, name) {
  const parsed = parseGitHubInput(draft.value);
  if (!parsed) return { skipped: "Repository must be owner/repo" };

  const source = {
    kind: "github",
    repository: parsed.repository,
    visibility: draft.visibility || "public",
  };
  const ref = resolveRef(parsed.ref, draft.ref);
  if (ref) source.ref = ref;
  const subfolder = normalizeSubfolder(draft.subfolder);
  if (subfolder && !isValidSubfolder(subfolder)) {
    return { skipped: "Subfolder must be a relative path inside the repository" };
  }
  if (subfolder) source.subfolder = subfolder;
  if (/^[0-9a-f]{40}$/i.test(draft.commitSha || "")) {
    source.commit_sha = draft.commitSha;
  }
  if (draft.visibility === "private" && String(draft.installationId || "").trim()) {
    source.installation_id = String(draft.installationId).trim();
  }

  const base = codeEnvelope(draft, name);

  return {
    payload: {
      ...base,
      source,
      // Source detection uses these refs to report credential readiness.
      agent: {
        connector: PREFLIGHT_CONNECTOR.AUTO,
        config: {},
        secret_refs: draft.secret_refs || {},
      },
    },
  };
}

export const OUTBOUND_PHONE_UNSUPPORTED =
  "The platform can only call your agent's number. Outbound phone tests aren't supported. Switch this draft to inbound or use Web.";

function platformPayload(draft, name) {
  const connector = PROVIDER_TO_CONNECTOR[draft.provider];
  if (!connector) return { skipped: `\`${draft.provider}\` is not a preflight connector yet` };

  const supportedModes =
    SUPPORTED_PROVIDER_MODES[connector] || [PROVIDER_EXECUTION_MODE.CONNECT_ONLY];
  const executionMode = draft.executionMode || PROVIDER_EXECUTION_MODE.CONNECT_ONLY;
  if (!supportedModes.includes(executionMode)) {
    return { skipped: `${connector} does not support ${executionMode} mode` };
  }
  const needsRepo =
    executionMode === PROVIDER_EXECUTION_MODE.PROVIDER_IMPORT ||
    executionMode === PROVIDER_EXECUTION_MODE.ENVIRONMENT_BACKED;

  const contact = draft.contact;
  if (needsRepo && contact?.mode === "phone") {
    return { skipped: "Phone simulation is supported only in Connect only mode" };
  }
  const usesPhone =
    connector === PREFLIGHT_CONNECTOR.PHONE || (!needsRepo && contact?.mode === "phone");
  const phoneNumber = usesPhone ? e164(contact) : "";
  if (usesPhone && !phoneNumber) {
    return { skipped: "A phone call needs the agent's number" };
  }

  if (
    phoneNumber &&
    (connector === PREFLIGHT_CONNECTOR.VAPI || connector === PREFLIGHT_CONNECTOR.RETELL) &&
    (draft.callDirection === "outbound" || contact.inboundCalls === false)
  ) {
    return { skipped: OUTBOUND_PHONE_UNSUPPORTED };
  }

  let source;
  if (needsRepo) {
    const parsed = parseGitHubInput(draft.repoUrl);
    if (!parsed) {
      return { skipped: "Repository must be owner/repo or a GitHub URL" };
    }
    if (!isValidSubfolder(draft.repoSubfolder)) {
      return { skipped: "Enter a path inside the repository, like agents/support" };
    }
    source = {
      kind: "github",
      repository: parsed.repository,
      visibility: draft.repoVisibility || "public",
    };
    const ref = resolveRef(parsed.ref, draft.repoRef);
    if (ref) source.ref = ref;
    const subfolder = normalizeSubfolder(draft.repoSubfolder);
    if (subfolder) source.subfolder = subfolder;
    if (source.visibility === "private" && String(draft.repoInstallationId || "").trim()) {
      source.installation_id = String(draft.repoInstallationId).trim();
    }
  }

  let config;
  if (connector === PREFLIGHT_CONNECTOR.PHONE) {
    const prompt = String(draft.prompt || "").trim();
    if (!prompt) return { skipped: "Others needs the agent's system prompt" };
    config = {
      phone_number: phoneNumber,
      target_system_prompt: prompt,
    };
  } else if (connector === PREFLIGHT_CONNECTOR.LIVEKIT) {
    const prompt = String(draft.prompt || "").trim();
    if (!prompt) return { skipped: "LiveKit needs the agent's system prompt" };
    config = phoneNumber
      ? {
          phone_number: phoneNumber,
          target_system_prompt: prompt,
        }
      : {
          agent_name: draft.agentId,
          livekit_url: String(draft.livekitUrl || "").trim(),
          target_system_prompt: prompt,
        };
  } else if (executionMode === PROVIDER_EXECUTION_MODE.ENVIRONMENT_BACKED) {
    const manifest = String(draft.lifecycleManifest || "").trim();
    if (!isValidLifecycleManifest(manifest)) {
      return { skipped: "Lifecycle manifest must be repository-relative" };
    }
    config = {
      ...(manifest ? { lifecycle_manifest: manifest } : {}),
    };
  } else if (executionMode === PROVIDER_EXECUTION_MODE.PROVIDER_IMPORT) {
    const idKey = connector === PREFLIGHT_CONNECTOR.VAPI ? "assistant_id" : "agent_id";
    const targetId = String(draft.agentId || "").trim();
    if (!targetId) {
      return { skipped: `${idKey} is required for Clone & rewire` };
    }
    const toolPath = String(draft.toolPath || "").trim();
    if (!isValidWebhookPath(toolPath)) {
      return { skipped: "tool_path must be an absolute safe URL path" };
    }
    const eventPath = String(draft.eventPath || "").trim();
    if (!isValidWebhookPath(eventPath)) {
      return { skipped: "event_path must be an absolute safe URL path" };
    }
    const publicCapability = String(draft.publicCapability || "").trim();
    if (!isValidPublicCapability(publicCapability)) {
      return { skipped: "public_capability must be a lowercase identifier" };
    }
    config = {
      [idKey]: targetId,
      ...(toolPath ? { tool_path: toolPath } : {}),
      ...(eventPath ? { event_path: eventPath } : {}),
      ...(publicCapability ? { public_capability: publicCapability } : {}),
    };
  } else {
    const idKey = connector === PREFLIGHT_CONNECTOR.VAPI ? "assistant_id" : "agent_id";
    config = {
      [idKey]: draft.agentId,
      ...(phoneNumber ? { phone_number: phoneNumber } : {}),
    };
  }
  // Supported phone tests dial the agent; Web keeps the selected direction.
  const callDirection = usesPhone ? "inbound" : draft.callDirection;
  const base = envelope(draft, name);
  // The provider's own name for the agent (read back by preflight) labels the
  // environment; `name`/`authoring_key` keep the ID as the stable identity.
  if (draft.agentName) base.metadata.agent_name = draft.agentName;
  return {
    payload: {
      ...base,
      ...(source ? { source } : {}),
      agent: {
        connector,
        mode: executionMode,
        config: { ...config, ...callBehaviour(contact, usesPhone) },
        // The plaintext key never reaches here — the handoff exchanges it for an
        // opaque `{alias: reference}` map before the draft is persisted. Absent
        // (a provider with no single-key exchange), the schema default applies.
        secret_refs: draft.secret_refs || {},
        // The direction as the panel collected it. The backend honours
        // `config.inbound` first and this second, before the authored guess.
        ...(callDirection ? { call_direction: callDirection } : {}),
      },
    },
  };
}

function uploadPayload(draft, name) {
  if (!draft.archive_artifact_id) {
    return { skipped: "Code upload preflight needs the uploaded archive" };
  }
  const base = codeEnvelope(draft, name);
  return {
    payload: {
      ...base,
      source: { kind: "archive", archive_artifact_id: draft.archive_artifact_id },
      // Source detection uses these refs to report credential readiness.
      agent: {
        connector: PREFLIGHT_CONNECTOR.AUTO,
        config: {},
        secret_refs: draft.secret_refs || {},
      },
    },
  };
}

function cuaEndpointPayload(draft, name) {
  const endpoint = String(draft.endpoint || "").trim();
  if (!endpoint) {
    return { skipped: "Remote CUA endpoint needs an https:// URL" };
  }
  let parsed;
  try {
    parsed = new URL(endpoint);
  } catch {
    return { skipped: "Remote CUA endpoint must be a valid https:// URL" };
  }
  if (parsed.protocol !== "https:" || !parsed.hostname) {
    return { skipped: "Remote CUA endpoint must use https://" };
  }
  const surface = draft.surface === "desktop" ? "desktop" : "browser";
  const worksBy = surface === "desktop" ? "screen" : "page";
  const base = envelope(
    {
      ...draft,
      browserSurface: {
        viewport: { width: 1280, height: 800 },
        localWorld: true,
        readOnlyWrites: true,
        ...(draft.browserSurface || {}),
        enabled: true,
        worksBy,
      },
    },
    name,
  );
  return {
    payload: {
      ...base,
      source: {
        kind: "remote",
        endpoint,
      },
      agent: {
        connector: PREFLIGHT_CONNECTOR.CUA_ENDPOINT,
        config: {},
        secret_refs: draft.secret_refs || {},
      },
    },
  };
}

const WEBSITE_MODES = new Set(["auto", "replay", "hybrid", "clone"]);

function websitePayload(draft, name) {
  const url = String(draft.url || "").trim();
  if (!url) {
    return { skipped: "Website capture needs an https:// URL" };
  }
  let parsed;
  try {
    parsed = new URL(url);
  } catch {
    return { skipped: "Website URL must be a valid https:// URL" };
  }
  if (parsed.protocol !== "https:" || !parsed.hostname) {
    return { skipped: "Website URL must use https://" };
  }
  if (draft.authorizationAttested !== true) {
    return {
      skipped: "Confirm that you own or are authorized to test this website",
    };
  }

  const mode = WEBSITE_MODES.has(draft.mode) ? draft.mode : "auto";
  const authSecretAlias = String(draft.authSecretAlias || "").trim();
  const openapiSpec = String(draft.openapiSpec || "").trim();
  const extraOrigins = Array.isArray(draft.extraOrigins)
    ? draft.extraOrigins
        .map((origin) => String(origin || "").trim().toLowerCase())
        .filter(Boolean)
        .slice(0, 10)
    : [];
  const parsedMaxStates = Number.parseInt(String(draft.maxStates ?? ""), 10);
  const maxStates = Number.isFinite(parsedMaxStates)
    ? Math.min(50, Math.max(5, parsedMaxStates))
    : 50;
  const targetIsTestTenant = Boolean(
    authSecretAlias && draft.targetIsTestTenant === true,
  );
  const captureWritePolicy =
    targetIsTestTenant && draft.captureWritePolicy === "sandbox_tenant"
      ? "sandbox_tenant"
      : "block";

  const website = {
    url,
    mode,
    ...(authSecretAlias ? { auth_secret_alias: authSecretAlias } : {}),
    ...(openapiSpec ? { openapi_spec: openapiSpec } : {}),
    ...(extraOrigins.length ? { extra_origins: extraOrigins } : {}),
    max_states: maxStates,
    capture_write_policy: captureWritePolicy,
    authorization_attested: true,
    target_is_test_tenant: targetIsTestTenant,
  };

  return {
    payload: {
      ...envelope(draft, name),
      source: {
        kind: "website",
        website,
      },
      agent: {
        connector: PREFLIGHT_CONNECTOR.AUTO,
        config: {},
        secret_refs: draft.secret_refs || {},
      },
    },
  };
}

export function draftToPreflightPayload(draft) {
  if (!draft) return { skipped: "No source to preflight" };
  const name = environmentNameFor(draft);
  if (draft.kind === "repo") return repoPayload(draft, name);
  if (draft.kind === "platform") return platformPayload(draft, name);
  if (draft.kind === "upload") return uploadPayload(draft, name);
  if (draft.kind === "cua_endpoint") return cuaEndpointPayload(draft, name);
  if (draft.kind === "website") return websitePayload(draft, name);
  return { skipped: `\`${draft.kind}\` is not a preflightable source` };
}
