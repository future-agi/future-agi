import React, {
  useState,
  useEffect,
  useCallback,
  useMemo,
  useRef,
} from "react";
import PropTypes from "prop-types";
import {
  Dialog,
  DialogTitle,
  DialogContent,
  DialogActions,
  Button,
  TextField,
  Stack,
  Alert,
  AlertTitle,
  Chip,
  Autocomplete,
  MenuItem,
  Checkbox,
  CircularProgress,
  Typography,
  Box,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { useQueryClient } from "@tanstack/react-query";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import {
  gatewayConfigRefreshFailed,
  useUpdateProvider,
  useFetchProviderModels,
} from "./hooks/useGatewayConfig";
import {
  DEFAULT_API_PATH_PREFIX,
  DEEPGRAM_API_FORMAT,
  SYSTEMONE_API_FORMAT,
  apiFormatLabel,
  getApiPathPrefix,
  isSystemOneFormat,
  normalizeApiFormat,
  parseTimeoutSeconds,
  withApiPathPrefix,
} from "./utils";
import {
  DECISIONS_ONLY_HELP,
  DECISIONS_ONLY_TAG,
  MODEL_LIST_SOURCE_HELP,
  RESPONSES_ONLY_HELP,
  RESPONSES_ONLY_TAG,
  SYSTEM_ONE_MODELS_HELP,
  decisionModelsFor,
  defaultSelectableModels,
  responsesOnlyModelSet,
  withDecisionModels,
} from "./modelCompatibility";

// Each named preset's label is also in PROVIDER_LABELS (providerDisplayName.js).
const PROVIDER_PRESETS = {
  openai: {
    label: "OpenAI",
    baseUrl: "https://api.openai.com/v1",
    apiFormat: "openai",
    keyPlaceholder: "sk-...",
    supportedFormats: ["openai", "anthropic"],
  },
  anthropic: {
    label: "Anthropic",
    baseUrl: "https://api.anthropic.com",
    apiFormat: "anthropic",
    keyPlaceholder: "sk-ant-...",
    supportedFormats: ["openai", "anthropic"],
  },
  google: {
    label: "Google (Gemini)",
    baseUrl: "https://generativelanguage.googleapis.com",
    apiFormat: "google",
    keyPlaceholder: "AIza...",
    supportedFormats: ["openai", "google"],
  },
  vertex: {
    label: "Google Vertex AI",
    baseUrl: "",
    apiFormat: "gemini",
    authType: "gcp",
    supportedFormats: ["gemini"],
  },
  azure: {
    label: "Azure OpenAI",
    baseUrl: "",
    apiFormat: "azure",
    keyPlaceholder: "Enter your Azure API key",
    supportedFormats: ["azure"],
  },
  cohere: {
    label: "Cohere",
    baseUrl: "https://api.cohere.ai/compatibility/v1",
    apiFormat: "openai",
    keyPlaceholder: "Enter your Cohere API key",
    supportedFormats: ["openai"],
  },
  bedrock: {
    label: "AWS Bedrock",
    baseUrl: "",
    apiFormat: "bedrock",
    authType: "aws",
    supportedFormats: ["anthropic"],
  },
  groq: {
    label: "Groq",
    baseUrl: "https://api.groq.com/openai/v1",
    apiFormat: "openai",
    keyPlaceholder: "gsk_...",
    supportedFormats: ["openai"],
  },
  together: {
    label: "Together AI",
    baseUrl: "https://api.together.xyz/v1",
    apiFormat: "openai",
    keyPlaceholder: "Enter your Together API key",
    supportedFormats: ["openai"],
  },
  fireworks: {
    label: "Fireworks AI",
    baseUrl: "https://api.fireworks.ai/inference/v1",
    apiFormat: "openai",
    keyPlaceholder: "Enter your Fireworks API key",
    supportedFormats: ["openai"],
  },
  mistral: {
    label: "Mistral AI",
    baseUrl: "https://api.mistral.ai/v1",
    apiFormat: "openai",
    keyPlaceholder: "Enter your Mistral API key",
    supportedFormats: ["openai"],
  },
  // Perplexity's Agent API (/v1/responses).
  perplexity: {
    label: "Perplexity",
    baseUrl: "https://api.perplexity.ai/v1",
    apiFormat: "openai",
    keyPlaceholder: "pplx-...",
    supportedFormats: ["openai"],
  },
  // Perplexity Sonar chat completions (/chat/completions without /v1 prefix).
  "perplexity-chat": {
    label: "Perplexity Sonar (Chat)",
    baseUrl: "https://api.perplexity.ai",
    apiFormat: "openai",
    pathPrefix: "",
    keyPlaceholder: "pplx-...",
    supportedFormats: ["openai"],
  },
  deepgram: {
    label: "Deepgram",
    baseUrl: "https://api.deepgram.com",
    apiFormat: DEEPGRAM_API_FORMAT,
    keyPlaceholder: "Enter your Deepgram API key",
    supportedFormats: [DEEPGRAM_API_FORMAT],
  },
  // OpenAI-compatible. Public base URL: https://www.api-route.com/integrations
  "api-route": {
    label: "API Route",
    baseUrl: "https://global.api-route.com/v1",
    apiFormat: "openai",
    keyPlaceholder: "Enter your API Route API key",
    supportedFormats: ["openai"],
  },
  // OpenAI-compatible; the gateway presets these too
  // (agentcc-gateway/internal/config/provider_presets.go). Each base URL is
  // the gateway's preset base URL with its path prefix (pathPrefix, /v1 when
  // unstated), which picking the preset fills in. DeepInfra serves chat
  // completions and its model list under /v1/openai, so its host takes that
  // prefix. Replicate is left out: its model list and inference API are not
  // OpenAI-compatible.
  // A custom provider could take one of these IDs before it was a preset
  // (formerlyCustomId), so editing one does not narrow its API formats.
  cerebras: {
    label: "Cerebras",
    baseUrl: "https://api.cerebras.ai/v1",
    apiFormat: "openai",
    keyPlaceholder: "csk-...",
    supportedFormats: ["openai"],
    formerlyCustomId: true,
  },
  deepinfra: {
    label: "DeepInfra",
    baseUrl: "https://api.deepinfra.com",
    pathPrefix: "/v1/openai",
    apiFormat: "openai",
    keyPlaceholder: "Enter your DeepInfra API key",
    supportedFormats: ["openai"],
    formerlyCustomId: true,
  },
  huggingface: {
    label: "Hugging Face",
    baseUrl: "https://router.huggingface.co/v1",
    apiFormat: "openai",
    keyPlaceholder: "hf_...",
    supportedFormats: ["openai"],
    formerlyCustomId: true,
  },
  anyscale: {
    label: "Anyscale",
    baseUrl: "https://api.endpoints.anyscale.com/v1",
    apiFormat: "openai",
    keyPlaceholder: "Enter your Anyscale API key",
    supportedFormats: ["openai"],
    formerlyCustomId: true,
  },
  xai: {
    label: "xAI",
    baseUrl: "https://api.x.ai/v1",
    apiFormat: "openai",
    keyPlaceholder: "xai-...",
    supportedFormats: ["openai"],
    formerlyCustomId: true,
  },
  openrouter: {
    label: "OpenRouter",
    baseUrl: "https://openrouter.ai/api/v1",
    apiFormat: "openai",
    keyPlaceholder: "sk-or-...",
    supportedFormats: ["openai"],
    formerlyCustomId: true,
  },
  telnyx: {
    label: "Telnyx",
    baseUrl: "https://api.telnyx.com/v2/ai/openai",
    pathPrefix: "/openai",
    apiFormat: "openai",
    keyPlaceholder: "Enter your Telnyx API key",
    supportedFormats: ["openai"],
    formerlyCustomId: true,
  },
  custom: {
    label: "Custom / Self-hosted",
    baseUrl: "",
    apiFormat: "openai",
    keyPlaceholder: "Enter API key",
    supportedFormats: ["openai", "anthropic", "google"],
  },
  // Decision-model providers. They speak System One and carry a static model
  // list, because they are never probed for models. Each key is the provider
  // ID, so the Decider must not take "perplexity": that names the chat API.
  typesafe: {
    label: "TypeSafe",
    baseUrl: "https://api.typesafe.ai",
    apiFormat: SYSTEMONE_API_FORMAT,
    keyPlaceholder: "Enter your TypeSafe API key",
    supportedFormats: [SYSTEMONE_API_FORMAT],
    models: ["jev-1.13.0", "jev-latest"],
  },
  "perplexity-decider": {
    label: "Perplexity Decider",
    baseUrl: "https://api.perplexity.ai",
    apiFormat: SYSTEMONE_API_FORMAT,
    keyPlaceholder: "pplx-...",
    supportedFormats: [SYSTEMONE_API_FORMAT],
    models: ["pplx-decider-v1.1-27b", "pplx-decider-v1-27b"],
  },
  "custom-systemone": {
    label: "Custom System One endpoint",
    baseUrl: "",
    apiFormat: SYSTEMONE_API_FORMAT,
    keyPlaceholder: "Enter API key",
    supportedFormats: [SYSTEMONE_API_FORMAT],
    baseUrlHelp: "Required — the gateway posts to this URL plus /v1/systemone",
    models: [],
  },
};

// Saved custom provider names can also be names inherited from Object.
const providerPresetFor = (name) =>
  Object.hasOwn(PROVIDER_PRESETS, name) ? PROVIDER_PRESETS[name] : undefined;

// The built-in models of a System One preset, or none for any other provider.
// A copy, so state never aliases the preset.
const systemOneModelsFor = (providerName) => {
  const preset = providerPresetFor(providerName);
  return isSystemOneFormat(preset?.apiFormat) ? [...preset.models] : [];
};

const parseProviderBaseUrl = (value) => {
  const url = value.trim();
  if (!/^https?:\/\//i.test(url) || /\s/.test(url)) return null;
  try {
    const parsed = new URL(url);
    return parsed.hostname ? parsed : null;
  } catch {
    return null;
  }
};

// Mirror the gateway's vendor recognition: a custom label cannot turn a
// TypeSafe, Perplexity or OpenAI endpoint into a keyless self-hosted provider.
const allowsKeylessSystemOne = (name, apiFormat, baseUrl) => {
  if (!isSystemOneFormat(apiFormat)) return false;
  const url = parseProviderBaseUrl(baseUrl);
  if (!url || /^(typesafe|perplexity|openai)/i.test(name)) return false;
  const host = url.hostname.toLowerCase().replace(/\.$/, "");
  return !["typesafe.ai", "perplexity.ai", "openai.com"].some(
    (vendor) => host === vendor || host.endsWith(`.${vendor}`),
  );
};

const AWS_REGIONS = [
  { value: "us-east-1", label: "US East (N. Virginia)" },
  { value: "us-west-2", label: "US West (Oregon)" },
  { value: "eu-west-1", label: "Europe (Ireland)" },
  { value: "eu-central-1", label: "Europe (Frankfurt)" },
  { value: "ap-southeast-1", label: "Asia Pacific (Singapore)" },
  { value: "ap-northeast-1", label: "Asia Pacific (Tokyo)" },
  { value: "ap-south-1", label: "Asia Pacific (Mumbai)" },
  { value: "ca-central-1", label: "Canada (Central)" },
  { value: "sa-east-1", label: "South America (São Paulo)" },
];

// A custom provider's name is its ID: model IDs are prefixed with it, keys
// allow it by name, and saving under a name that exists replaces that provider.
const customNameError = (value, existingNames) => {
  if (!value) return "Name is required";
  if (!/^[a-z0-9][a-z0-9_-]{0,62}$/.test(value)) {
    return "Use lowercase letters, digits, - and _, starting with a letter or digit";
  }
  if (value !== "custom" && Object.hasOwn(PROVIDER_PRESETS, value)) {
    return `"${value}" is a built-in provider. Choose it from the Provider list, or use another name`;
  }
  if (existingNames.includes(value)) {
    return `A provider named "${value}" already exists. Use another name, or edit that provider`;
  }
  return "";
};

const PROVIDER_OPTIONS = Object.entries(PROVIDER_PRESETS).map(
  ([key, preset]) => ({
    value: key,
    label: preset.label,
  }),
);

const API_FORMATS = [
  "openai",
  "anthropic",
  "cohere",
  "google",
  "gemini",
  "azure",
  "bedrock",
  SYSTEMONE_API_FORMAT,
];

// Reads project and location back from the endpoint the backend built: the
// global or a regional host, or the eu/us multi-region host
// aiplatform.{eu|us}.rep.googleapis.com.
const vertexSettingsFromUrl = (url) => {
  const match = String(url || "").match(
    /^https:\/\/(?:(?:[a-z0-9-]+-)?aiplatform\.googleapis\.com|aiplatform\.[a-z0-9-]+\.rep\.googleapis\.com)\/v1beta1\/projects\/([^/]+)\/locations\/([^/]+)\/?$/,
  );
  return { project: match?.[1] || "", location: match?.[2] || "us-central1" };
};

// The region a saved Bedrock base URL names, as the dialog builds it
// (https://bedrock-runtime.<region>.amazonaws.com); "us-east-1" otherwise.
const bedrockRegionFromUrl = (url) => {
  const match = String(url || "").match(
    /^https:\/\/bedrock-runtime\.([a-z0-9-]+)\.amazonaws\.com\/?$/,
  );
  return match?.[1] || "us-east-1";
};

// The API types a provider's models as free-form JSON, so an entry need not be
// a string — and a non-string one takes the dialog down when it reaches state.
const toModelId = (value) => {
  if (typeof value === "string") return value.trim();
  if (value && typeof value === "object") {
    return String(value.id ?? value.name ?? value.model ?? "").trim();
  }
  return value == null ? "" : String(value).trim();
};

const splitModelTokens = (raw) =>
  String(raw ?? "")
    .split(/[,\n]/)
    .map((s) => s.trim())
    .filter(Boolean);

const normalizeModels = (list) =>
  Array.isArray(list)
    ? Array.from(
        new Set(
          list.flatMap((item) => {
            const id = toModelId(item);
            if (!id) return [];
            return /[,\n]/.test(id) ? splitModelTokens(id) : [id];
          }),
        ),
      )
    : [];

const KEY_FETCH_FAILED =
  "Couldn't load any models with this key. Check that it is valid for this " +
  "provider, or add model IDs manually below.";

const STORED_KEY_UNVERIFIED =
  "Couldn't list this provider's models with the stored key. Enter a new API " +
  "key, or add model IDs manually below, to save changes.";

const REENTER_KEY_FOR_DESTINATION =
  "The provider address, API path prefix or API format changed, so the " +
  "saved key is not reused. Re-enter the API key to save this change.";

const REENTER_AWS_KEYS_FOR_DESTINATION =
  "The provider address changed (new region or API format), so the saved " +
  "keys are not reused. Re-enter the AWS keys to save this change.";

const NEW_AWS_KEY_ID_NEEDS_SECRET =
  "A new access key ID needs its secret access key. Enter both, or clear " +
  "the access key ID to keep the saved keys.";

const REENTER_VERTEX_KEY_FOR_DESTINATION =
  "The provider address changed (new project or location), so the saved " +
  "key is not reused. Paste the service-account JSON again to save this change.";

const KEYLESS_MOVE_DROPS_KEY =
  "A saved key is not kept for a new endpoint. Enter it again, or leave " +
  "blank for an endpoint that does not require authentication.";

// A base URL as the backend compares it for a move: surrounding blanks and
// trailing slashes dropped, scheme and host lowercased, the path as typed.
const comparableBaseUrl = (value) => {
  const trimmed = String(value ?? "").trim();
  const url = trimmed.replace(/\/+$/, "");
  const match = /^([a-z][a-z0-9+.-]*:\/\/)([^/?#]*)(.*)$/i.exec(url);
  if (!match) return url;
  const [, scheme, authority, rest] = match;
  const at = authority.lastIndexOf("@");
  return (
    scheme.toLowerCase() +
    authority.slice(0, at + 1) +
    authority.slice(at + 1).toLowerCase() +
    rest
  );
};

// The formats whose requests the gateway builds with the API path prefix:
// openai and System One. Every other format ignores it (anthropic always uses
// /v1), so a prefix cannot move their key.
const appliesPathPrefix = (apiFormat) =>
  apiFormat === "openai" || isSystemOneFormat(apiFormat);

// An API path prefix as the gateway applies it: none stated is the default
// segment; otherwise blanks and trailing slashes are dropped and a leading
// slash added. Empty stays empty: no version segment at all.
const normalizedPathPrefix = (value) => {
  if (value === undefined || value === null) return DEFAULT_API_PATH_PREFIX;
  const trimmed = String(value).trim().replace(/\/+$/, "");
  return trimmed && !trimmed.startsWith("/") ? `/${trimmed}` : trimmed;
};

// An API path prefix as the backend compares it for a move in a format: as
// applied for a format that applies it, and all alike for any other.
const comparablePathPrefix = (value, apiFormat) =>
  appliesPathPrefix(apiFormat) ? normalizedPathPrefix(value) : null;

// The Weight field's error for blank or non-numeric text, once the user has
// edited the field and the refusal's own message is no longer the error.
const WEIGHT_NOT_A_NUMBER = "Enter a finite number.";

// The message of a 400 from update-provider that refuses the stored weight
// (a field error on weight), or null for any other failure.
const weightRefusalMessage = (error) => {
  const message = error?.details?.weight?.[0];
  return error?.statusCode === 400 && typeof message === "string"
    ? message
    : null;
};

// Whether the Weight field's text is a finite number. Blank is ruled out
// first, since Number("") is 0.
const isFiniteNumberText = (text) =>
  text !== "" && Number.isFinite(Number(text));

// A replacement weight as the request carries it: a JSON number when that
// number reads back as exactly the typed text, otherwise the text itself, so
// a value a number would round (9007199254740993, say) goes out as typed.
const weightPayload = (text) => {
  const parsed = Number(text);
  return String(parsed) === text ? parsed : text;
};

// Summary labels, in form order so the summary reads like the dialog.
const FIELD_LABELS = {
  name: "Provider Name",
  customName: "Name",
  awsAccessKeyId: "AWS Access Key ID",
  awsSecretAccessKey: "AWS Secret Access Key",
  baseUrl: "Base URL",
  apiKey: "API Key",
  timeout: "Timeout",
  weight: "Weight",
};

// Names the endpoint a model is served on. It rides with the ID so the warning
// follows the model from the dropdown into the selected chip.
const EndpointTag = ({ label }) => (
  <Typography
    component="span"
    variant="caption"
    sx={{
      ml: 0.75,
      px: 0.5,
      borderRadius: 0.5,
      bgcolor: "warning.lighter",
      color: "warning.darker",
      whiteSpace: "nowrap",
    }}
  >
    {label}
  </Typography>
);

EndpointTag.propTypes = {
  label: PropTypes.string.isRequired,
};

const AddProviderDialog = ({
  open,
  onClose,
  gatewayId,
  provider,
  existingNames = [],
}) => {
  const isEditMode = Boolean(provider);

  const [name, setName] = useState("openai");
  // The saved name of a custom provider; `name` holds the preset key.
  const [customName, setCustomName] = useState("custom");
  const [baseUrl, setBaseUrl] = useState(PROVIDER_PRESETS.openai.baseUrl);
  const [apiKey, setApiKey] = useState("");
  const [apiFormat, setApiFormat] = useState("openai");
  const [apiPathPrefix, setApiPathPrefix] = useState(DEFAULT_API_PATH_PREFIX);
  const [models, setModels] = useState([]);
  const [modelInput, setModelInput] = useState("");
  const [timeoutVal, setTimeoutVal] = useState("");
  const [maxConcurrent, setMaxConcurrent] = useState("");
  // Null while an edit asks the server to keep the provider's stored weight,
  // and the form shows no Weight field. Once a save is refused for that
  // weight it holds the text typed in its place and the refusal's message,
  // which stays as the field's hint while the user corrects it.
  const [weightRepair, setWeightRepair] = useState(null);

  // AWS Bedrock credentials
  const [awsAccessKeyId, setAwsAccessKeyId] = useState("");
  const [awsSecretAccessKey, setAwsSecretAccessKey] = useState("");
  const [awsRegion, setAwsRegion] = useState("us-east-1");
  const [awsSessionToken, setAwsSessionToken] = useState("");
  const [gcpProject, setGcpProject] = useState("");
  const [gcpLocation, setGcpLocation] = useState("us-central1");
  const [serviceAccountJSON, setServiceAccountJSON] = useState("");

  // Validation state
  const [errors, setErrors] = useState({});
  const [summaryDismissed, setSummaryDismissed] = useState(false);
  // Every model ID a listing has offered in this dialog, plus the ones already
  // stored on the provider. Anything selected outside it was typed by hand.
  const offeredModels = useRef(new Set());
  // The body scrolls, so a failed Save has to bring the summary back into view.
  const contentRef = useRef(null);

  const queryClient = useQueryClient();
  const updateProvider = useUpdateProvider();
  const fetchModels = useFetchProviderModels();
  const [modelOptions, setModelOptions] = useState([]);
  const [fetchError, setFetchError] = useState("");
  const [hasFetched, setHasFetched] = useState(false);
  // Kept out of `errors` so a failed fetch does not raise the Save-time summary.
  const [keyFetchError, setKeyFetchError] = useState("");
  // A debounced fetch is armed but has not fired yet.
  const [fetchScheduled, setFetchScheduled] = useState(false);
  const fetchSeqRef = useRef(0);

  // What the fetch-by-name concluded, so clearing a typed key restores it.
  const storedKeyResult = useRef(null);

  // The last fetch made with a key typed into the form.
  const typedFetchSeqRef = useRef(0);

  // The prefix the stored-credential listing was fetched with, so editing the
  // field is told apart from the dialog hydrating it.
  const byNameFetchPrefix = useRef(null);

  // The base URL and API format the stored key was saved for, as the dialog
  // opened them. Moving away from either needs the key typed again.
  const savedDestination = useRef(null);

  // The timeout the dialog opened with. A saved value of 0 or below does not
  // parse, but an edit that leaves its text alone sends it back unchanged.
  const savedTimeout = useRef(null);

  const doFetchModels = useCallback(
    ({ providerName, url, key, format, prefix }) => {
      const seq = fetchSeqRef.current + 1;
      fetchSeqRef.current = seq;
      if (!providerName) typedFetchSeqRef.current = seq;
      else byNameFetchPrefix.current = prefix;
      const isStale = () => fetchSeqRef.current !== seq;
      setFetchError("");
      setKeyFetchError("");
      setHasFetched(false);
      // A by-name fetch uses the stored credential; no key here to blame.
      const blameKey = !providerName;
      fetchModels.mutate(
        providerName
          ? { providerName, apiFormat: format, apiPathPrefix: prefix }
          : {
              baseUrl: url,
              apiKey: key,
              apiFormat: format,
              apiPathPrefix: prefix,
            },
        {
          onSuccess: (result) => {
            if (isStale()) return;
            const fetched = normalizeModels(result?.models);
            const emptyReason =
              fetched.length === 0
                ? result?.error || "Provider returned no models"
                : "";
            setFetchError(emptyReason);
            if (emptyReason && blameKey) setKeyFetchError(KEY_FETCH_FAILED);
            fetched.forEach((m) => offeredModels.current.add(m));
            setModelOptions(fetched);
            setHasFetched(true);
            if (providerName) {
              storedKeyResult.current = {
                options: fetched,
                error: emptyReason,
                hasFetched: true,
              };
            }
          },
          onError: (err) => {
            if (isStale()) return;
            // Only an explicit rejection from the provider is a key verdict.
            const rejected = err?.code === "provider_auth_rejected";
            const message = err?.message || "Failed to fetch models";
            setFetchError(message);
            setModelOptions([]);
            setHasFetched(rejected);
            if (rejected && blameKey) setKeyFetchError(KEY_FETCH_FAILED);
            if (providerName) {
              storedKeyResult.current = {
                options: [],
                error: message,
                hasFetched: rejected,
              };
            }
          },
        },
      );
    },
    [fetchModels],
  );

  // Edit mode: populate form from existing provider
  useEffect(() => {
    if (open && isEditMode && provider) {
      const c = provider.config || {};
      setName(provider.name || "");
      setBaseUrl(c.base_url ?? c.baseUrl ?? "");
      setApiKey("");
      // "typesafe" is the gateway's alias for System One; the select only
      // offers the canonical name. A decision preset's name only ever means
      // System One, so a credential pushed under it with another format (the
      // admin API defaults to openai) is shown, and saved, as System One rather
      // than with a blank, locked format.
      const storedFormat = isSystemOneFormat(
        providerPresetFor(provider.name)?.apiFormat,
      )
        ? SYSTEMONE_API_FORMAT
        : normalizeApiFormat(c.api_format ?? c.apiFormat ?? "openai");
      setApiFormat(storedFormat);
      // The format the key was saved for, not the repaired one shown: saving
      // a decision preset's chat format as System One moves the key too.
      const storedPrefix = getApiPathPrefix(c);
      // The config read carries no region, so it is read from the saved
      // base URL: a Save that changes nothing else sends no region, and the
      // one the credentials hold is kept.
      const storedRegion = bedrockRegionFromUrl(c.base_url ?? c.baseUrl);
      savedDestination.current = {
        baseUrl: c.base_url ?? c.baseUrl ?? "",
        apiFormat: normalizeApiFormat(c.api_format ?? c.apiFormat ?? "openai"),
        apiPathPrefix: storedPrefix,
        awsRegion: storedRegion,
      };
      setApiPathPrefix(storedPrefix);
      setAwsRegion(storedRegion);
      setModels(normalizeModels(c.models));
      setModelInput("");
      const timeoutRaw = c.default_timeout ?? c.defaultTimeout;
      setTimeoutVal(timeoutRaw != null ? String(timeoutRaw) : "");
      savedTimeout.current = timeoutRaw != null ? Number(timeoutRaw) : null;
      // Stored negative concurrency already inherits the gateway's base limit.
      const storedLimit = c.max_concurrent;
      setMaxConcurrent(String(storedLimit < 0 ? 0 : storedLimit ?? ""));
      setWeightRepair(null);
      const vertexSettings = vertexSettingsFromUrl(c.base_url ?? c.baseUrl);
      setGcpProject(vertexSettings.project);
      setGcpLocation(vertexSettings.location);
      setServiceAccountJSON("");
      setErrors({});
      setSummaryDismissed(false);
      offeredModels.current = new Set(normalizeModels(c.models));
      storedKeyResult.current = null;
      byNameFetchPrefix.current = null;
      if (isSystemOneFormat(storedFormat)) {
        // Never probed; the preset's list stands in for a listing.
        const builtIn = systemOneModelsFor(provider.name);
        builtIn.forEach((m) => offeredModels.current.add(m));
        setModelOptions(builtIn);
        setFetchError("");
        setKeyFetchError("");
        setHasFetched(false);
      } else if (provider.name !== "vertex" && storedFormat !== "azure") {
        doFetchModels({
          providerName: provider.name,
          format: storedFormat,
          prefix: storedPrefix,
        });
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, isEditMode, provider]);

  // Create mode: set defaults when dialog opens
  useEffect(() => {
    if (open && !isEditMode) {
      resetForm();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, isEditMode]);

  const isAwsAuth = providerPresetFor(name)?.authType === "aws";
  const isVertexAuth = providerPresetFor(name)?.authType === "gcp";
  const requiresDeploymentIds = apiFormat === "azure";
  const isSystemOne = isSystemOneFormat(apiFormat);
  const keyIsOptional = allowsKeylessSystemOne(name, apiFormat, baseUrl);
  const savedFor = isEditMode ? savedDestination.current : null;
  // Vertex's endpoint is built from the project and location on save.
  const savedVertex = savedFor
    ? vertexSettingsFromUrl(savedFor.baseUrl)
    : null;
  // The prefix field is shown, and edited, for the openai format only. For
  // any other format a Save that keeps the format sends back the saved
  // prefix, so it keeps the address; the default the config read shows for a
  // provider that states none is left unstated, as it was saved.
  const keptPathPrefix =
    savedFor !== null &&
    apiFormat === savedFor.apiFormat &&
    normalizedPathPrefix(savedFor.apiPathPrefix) !== DEFAULT_API_PATH_PREFIX
      ? savedFor.apiPathPrefix
      : undefined;
  const sentPathPrefix =
    apiFormat === "openai" ? apiPathPrefix : keptPathPrefix;
  const movesStoredKey =
    savedFor !== null &&
    (comparablePathPrefix(sentPathPrefix, apiFormat) !==
      comparablePathPrefix(savedFor.apiPathPrefix, savedFor.apiFormat) ||
      (isVertexAuth
        ? gcpProject.trim() !== savedVertex.project ||
          gcpLocation.trim() !== savedVertex.location
        : comparableBaseUrl(baseUrl) !== comparableBaseUrl(savedFor.baseUrl) ||
          apiFormat !== savedFor.apiFormat));

  // A key only goes to a base URL stated here: left blank, a listing falls
  // back to a default host, not this provider's. Only an edit that keeps a
  // saved blank URL and types no key sends no key anywhere new.
  const keepsSavedBlankUrl =
    savedFor !== null &&
    !apiKey.trim() &&
    !baseUrl.trim() &&
    !String(savedFor.baseUrl ?? "").trim();

  // Auto-fetch when an API key is entered (debounced). Edit mode included: a
  // typed key replaces the stored one, so it has to list models before Save.
  // Skip auto-fetch for AWS providers (Bedrock models must be entered manually)
  useEffect(() => {
    if (isAwsAuth || isVertexAuth || requiresDeploymentIds) {
      // Azure's model catalogue is not a list of callable deployment names.
      if (requiresDeploymentIds) setModelOptions([]);
      fetchSeqRef.current += 1;
      setFetchScheduled(false);
      setFetchError("");
      setKeyFetchError("");
      setHasFetched(false);
      return;
    }
    // System One providers are never probed, so a key cannot start a billed
    // call from this dialog. Their model list is the preset's, set when the
    // preset is picked or the dialog opens on a saved one.
    if (isSystemOne) {
      fetchSeqRef.current += 1;
      setFetchScheduled(false);
      setFetchError("");
      setKeyFetchError("");
      setHasFetched(false);
      return;
    }
    if (!apiKey.trim()) {
      setFetchScheduled(false);
      // Blank in edit mode means "keep the stored key", so restore its verdict:
      // a typed key's result left standing blames the stored one for it.
      if (isEditMode) {
        // Abandon a typed-key fetch still in flight, whose late response would
        // overwrite the restore. Only that one: this also runs on mount, where
        // the request in flight is the by-name fetch just made.
        if (fetchSeqRef.current === typedFetchSeqRef.current) {
          fetchSeqRef.current += 1;
        }
        const snapshot = storedKeyResult.current;
        if (snapshot) {
          setModelOptions(snapshot.options);
          setFetchError(snapshot.error);
          setHasFetched(snapshot.hasFetched);
          setKeyFetchError("");
        }
        return;
      }
      setModelOptions([]);
      setFetchError("");
      setKeyFetchError("");
      setHasFetched(false);
      return;
    }
    // Never without a base URL, a preset's included: a cleared preset URL is
    // only a placeholder, and the listing would go to a default host instead.
    if (!baseUrl.trim()) {
      setFetchScheduled(false);
      return;
    }

    // Held from the first keystroke: the debounce is long enough to click in.
    setFetchScheduled(true);
    const timer = setTimeout(() => {
      setFetchScheduled(false);
      doFetchModels({
        url: baseUrl,
        key: apiKey,
        format: apiFormat,
        prefix: apiPathPrefix,
      });
    }, 600);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    apiKey,
    baseUrl,
    apiFormat,
    apiPathPrefix,
    isEditMode,
    isAwsAuth,
    isVertexAuth,
    requiresDeploymentIds,
  ]);

  // Editing the prefix moves the discovery URL, so the stored-credential
  // listing has to be fetched again. The effect above cannot do it: a blank key
  // in edit mode means "keep the stored one", which returns before any fetch.
  useEffect(() => {
    if (!open || !isEditMode || !provider) return;
    if (apiKey.trim()) return;
    if (
      isAwsAuth ||
      isVertexAuth ||
      requiresDeploymentIds ||
      provider.name === "vertex"
    )
      return;
    // null until the hydrating fetch records one, so opening the dialog is not
    // mistaken for a change.
    if (byNameFetchPrefix.current === null) return;
    if (byNameFetchPrefix.current === apiPathPrefix) return;
    // The stored key is only listed at the prefix it was saved with; a new
    // prefix is listed once a key is typed (the effect above).
    if (
      comparablePathPrefix(apiPathPrefix, apiFormat) !==
      comparablePathPrefix(savedDestination.current?.apiPathPrefix, apiFormat)
    )
      return;
    // Nor at a new base URL or API format, which move the key as a new prefix
    // does, nor in a format without the prefix field (System One is never
    // probed). A by-name fetch lists at the saved base URL and format, so it
    // would show their models under the new ones.
    const saved = savedDestination.current;
    if (
      !saved ||
      apiFormat !== "openai" ||
      apiFormat !== saved.apiFormat ||
      comparableBaseUrl(baseUrl) !== comparableBaseUrl(saved.baseUrl)
    )
      return;

    // Held from the edit, as a typed key is: a Save clicked inside the debounce
    // would land on the button just as the refetch disables it. The returns
    // above leave the flag alone, since it may be the key effect's hold; this
    // effect's own hold is dropped by the cleanup, which runs before either
    // effect does again.
    setFetchScheduled(true);
    const timer = setTimeout(() => {
      setFetchScheduled(false);
      doFetchModels({
        providerName: provider.name,
        format: apiFormat,
        prefix: apiPathPrefix,
      });
    }, 600);
    return () => {
      clearTimeout(timer);
      setFetchScheduled(false);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    apiPathPrefix,
    apiKey,
    open,
    isEditMode,
    isAwsAuth,
    isVertexAuth,
    requiresDeploymentIds,
    // The key effect clears the flag whenever it runs with a blank key, so
    // this one runs on all of its deps too, after it, and holds again while
    // the refetch is still due.
    baseUrl,
    apiFormat,
  ]);

  const resetForm = () => {
    fetchSeqRef.current += 1;
    const defaultPreset = PROVIDER_PRESETS.openai;
    setName("openai");
    setCustomName("custom");
    setBaseUrl(defaultPreset.baseUrl);
    setApiKey("");
    setApiFormat(defaultPreset.apiFormat);
    setApiPathPrefix(DEFAULT_API_PATH_PREFIX);
    setModels([]);
    setModelInput("");
    setModelOptions([]);
    setFetchError("");
    setKeyFetchError("");
    setFetchScheduled(false);
    setHasFetched(false);
    setTimeoutVal("");
    setMaxConcurrent("");
    setWeightRepair(null);
    setAwsAccessKeyId("");
    setAwsSecretAccessKey("");
    setAwsRegion("us-east-1");
    setAwsSessionToken("");
    setGcpProject("");
    setGcpLocation("us-central1");
    setServiceAccountJSON("");
    setErrors({});
    setSummaryDismissed(false);
    offeredModels.current = new Set();
    storedKeyResult.current = null;
    savedDestination.current = null;
    savedTimeout.current = null;
  };

  const handleClose = () => {
    resetForm();
    onClose();
  };

  const handleProviderChange = (newName) => {
    fetchSeqRef.current += 1;
    setName(newName);
    const preset = providerPresetFor(newName);
    if (preset) {
      if (preset.authType === "aws") {
        setBaseUrl(`https://bedrock-runtime.${awsRegion}.amazonaws.com`);
      } else {
        setBaseUrl(preset.baseUrl);
      }
      if (newName === "custom") {
        // Custom is the one multi-format preset — keep whatever format the
        // user already had if custom still supports it, instead of
        // snapping back to openai. Named presets below stay deterministic.
        setApiFormat((prev) =>
          preset.supportedFormats?.includes(prev) ? prev : preset.apiFormat,
        );
      } else {
        // Named presets pick their upstream adapter deterministically — the
        // previous provider's format must never carry over (see issue #2281).
        setApiFormat(preset.apiFormat);
      }
    }
    setApiKey("");
    setGcpProject("");
    setGcpLocation("us-central1");
    setServiceAccountJSON("");
    setApiPathPrefix(preset?.pathPrefix ?? DEFAULT_API_PATH_PREFIX);
    // Clear models since provider changed. A System One preset brings its own
    // list, offered and selected, since nothing will fetch one.
    const builtIn = systemOneModelsFor(newName);
    setModels(builtIn);
    setModelInput("");
    setModelOptions(builtIn);
    setFetchError("");
    setKeyFetchError("");
    setHasFetched(false);
    setErrors({});
    setSummaryDismissed(false);
    offeredModels.current = new Set(builtIn);
    storedKeyResult.current = null;
  };

  const handleAwsRegionChange = (region) => {
    setAwsRegion(region);
    setBaseUrl(`https://bedrock-runtime.${region}.amazonaws.com`);
  };

  // Editing the replacement weight clears its error; the refusal's message
  // stays as the field's hint.
  const handleWeightChange = (e) => {
    const text = e.target.value;
    setWeightRepair((repair) => ({ ...repair, text }));
    setErrors((current) => ({ ...current, weight: undefined }));
  };

  // What the model rules below match on. The format rides along so the
  // Perplexity Decider, on Perplexity's host, is not read as its chat API.
  const modelContext = useMemo(
    () => ({ providerName: name, baseUrl, apiFormat }),
    [name, baseUrl, apiFormat],
  );

  // Which listed models this provider serves on /v1/responses rather than chat
  // completions. Built from the live catalogue only: `models` can hold an ID
  // the user typed by hand (e.g. Perplexity's `sonar`, which chat completions
  // serves and the catalogue never lists), and that must never be tagged.
  const responsesOnly = useMemo(
    () => responsesOnlyModelSet(modelOptions, modelContext),
    [modelOptions, modelContext],
  );

  // Decision models this chat provider also serves (OpenAI's gpt-6-luna). The
  // ID means the same model however it got here, so a typed one is tagged too.
  const decisionsOnly = useMemo(
    () => new Set(decisionModelsFor(modelContext)),
    [modelContext],
  );

  // The live listing plus any of those it left out.
  const pickerOptions = useMemo(
    () => withDecisionModels(modelOptions, modelContext),
    [modelOptions, modelContext],
  );

  // A built-in option counts as offered, like a listed one: picking it is not
  // a hand-typed override of a listing that later comes back empty.
  useEffect(() => {
    pickerOptions.forEach((m) => offeredModels.current.add(m));
  }, [pickerOptions]);

  // What "Select All" covers. Tagged models stay out, which is what keeps them
  // unselected by default; they remain individually selectable.
  const bulkSelectable = useMemo(
    () => defaultSelectableModels(pickerOptions, modelContext),
    [pickerOptions, modelContext],
  );

  const allSelected =
    bulkSelectable.length > 0 &&
    bulkSelectable.every((m) => models.includes(m));

  const handleSelectAll = () => {
    if (allSelected) {
      setModels([]);
    } else {
      // Union, not replacement: a tagged model the user picked on purpose, or
      // one restored from the saved config, must survive this.
      setModels((prev) => Array.from(new Set([...prev, ...bulkSelectable])));
    }
  };

  // A hand-entered model overrides an empty listing: a working custom endpoint
  // need not serve a model catalogue. Removing the chip re-arms the gate.
  const manualModels = models.some((m) => !offeredModels.current.has(m));

  const validate = (timeoutSeconds) => {
    const newErrors = {};

    if (!name.trim()) {
      newErrors.name = "Provider name is required";
    }
    if (!isEditMode && name === "custom") {
      const nameError = customNameError(customName.trim(), existingNames);
      if (nameError) newErrors.customName = nameError;
    } else if (!isEditMode && existingNames.includes(name)) {
      // Adding under an ID that exists would replace that provider and its key.
      newErrors.name = `A provider named "${name}" already exists. Edit that provider instead`;
    }

    if (isVertexAuth) {
      if (!/^[a-z][a-z0-9-]{4,62}$/.test(gcpProject.trim())) {
        newErrors.gcpProject = "Enter a valid Google Cloud project ID";
      }
      if (!/^[a-z][a-z0-9-]{1,62}$/.test(gcpLocation.trim())) {
        newErrors.gcpLocation = "Enter a valid Vertex AI location";
      }
      if (!isEditMode && !serviceAccountJSON) {
        newErrors.serviceAccountJSON = "Paste the Google service-account JSON";
      } else if (movesStoredKey && !serviceAccountJSON) {
        // The saved key only goes to the project and location it was for.
        newErrors.serviceAccountJSON = REENTER_VERTEX_KEY_FOR_DESTINATION;
      } else if (serviceAccountJSON) {
        try {
          const parsed = JSON.parse(serviceAccountJSON);
          if (
            parsed?.type !== "service_account" ||
            !parsed.client_email ||
            !parsed.private_key ||
            !parsed.project_id ||
            parsed.token_uri !== "https://oauth2.googleapis.com/token"
          ) {
            newErrors.serviceAccountJSON =
              "Paste a complete Google service-account JSON key";
          }
        } catch {
          newErrors.serviceAccountJSON = "Paste valid JSON";
        }
      }
    } else if (isAwsAuth) {
      // AWS-specific validation
      if (!isEditMode && !awsAccessKeyId.trim()) {
        newErrors.awsAccessKeyId = "AWS Access Key ID is required";
      }
      if (!isEditMode && !awsSecretAccessKey.trim()) {
        newErrors.awsSecretAccessKey = "AWS Secret Access Key is required";
      }
      // The saved keys only go to the region and format they were saved for.
      if (movesStoredKey && !awsAccessKeyId.trim()) {
        newErrors.awsAccessKeyId = REENTER_AWS_KEYS_FOR_DESTINATION;
      }
      if (movesStoredKey && !awsSecretAccessKey.trim()) {
        newErrors.awsSecretAccessKey = REENTER_AWS_KEYS_FOR_DESTINATION;
      }
      // A new access key ID never pairs with the saved secret. A secret or
      // session token alone is kept beside the saved access key ID.
      if (
        isEditMode &&
        awsAccessKeyId.trim() &&
        !awsSecretAccessKey.trim() &&
        !newErrors.awsSecretAccessKey
      ) {
        newErrors.awsSecretAccessKey = NEW_AWS_KEY_ID_NEEDS_SECRET;
      }
    } else {
      // Base URL validation — required for providers without a preset URL,
      // and for a preset's too whenever a key would go to it.
      const preset = providerPresetFor(name);
      if (!baseUrl.trim() && !preset?.baseUrl) {
        newErrors.baseUrl =
          "This provider has no preset endpoint — enter its base URL, e.g. https://your-endpoint.com";
      } else if (!baseUrl.trim() && !keepsSavedBlankUrl) {
        newErrors.baseUrl = `Enter the provider's base URL, e.g. ${preset.baseUrl}`;
      }
      if (baseUrl.trim() && !/^https?:\/\//i.test(baseUrl.trim())) {
        newErrors.baseUrl = `Base URL must start with http:// or https:// (got "${baseUrl.trim()}")`;
      } else if (baseUrl.trim() && !parseProviderBaseUrl(baseUrl)) {
        newErrors.baseUrl =
          "Enter a valid http(s) base URL with a host and valid port";
      }

      // Only Generic System One with an explicit valid endpoint may be keyless.
      if (!isEditMode && !keyIsOptional && !apiKey.trim()) {
        newErrors.apiKey = "API key is required";
      }

      // The stored key only goes where it was saved for, so a valid new base
      // URL or API format needs the key typed again.
      if (
        movesStoredKey &&
        !keyIsOptional &&
        !apiKey.trim() &&
        !newErrors.baseUrl
      ) {
        newErrors.apiKey = REENTER_KEY_FOR_DESTINATION;
      }

      // An empty list or an explicit key rejection needs a manual model. Any
      // other failed lookup, such as a timeout, says nothing about the key, and
      // System One is never listed.
      if (
        !isSystemOne &&
        apiKey.trim() &&
        hasFetched &&
        modelOptions.length === 0 &&
        !manualModels
      ) {
        newErrors.apiKey = KEY_FETCH_FAILED;
      }
    }

    if (timeoutVal.trim() && timeoutSeconds === null) {
      newErrors.timeout = `Timeout must be a whole number of seconds, e.g. 30 or 30s (got "${timeoutVal.trim()}")`;
    }

    // Until the field is edited, the refusal's own message stays the error.
    if (weightRepair && !isFiniteNumberText(weightRepair.text)) {
      newErrors.weight = errors.weight || WEIGHT_NOT_A_NUMBER;
    }

    setErrors(newErrors);
    setSummaryDismissed(false);
    return Object.keys(newErrors).length === 0;
  };

  const handleSave = () => {
    // An unchanged saved timeout of 0 or below goes back as it was. Leaving it
    // out would not keep it: update-provider resets an omitted timeout.
    const storedTimeout = savedTimeout.current;
    const keepsStoredTimeout =
      isEditMode &&
      storedTimeout !== null &&
      storedTimeout <= 0 &&
      timeoutVal.trim() === String(storedTimeout);
    const timeoutSeconds = keepsStoredTimeout
      ? storedTimeout
      : parseTimeoutSeconds(timeoutVal);
    if (!validate(timeoutSeconds)) {
      // scrollTo is missing in jsdom — never throw on a cosmetic scroll.
      contentRef.current?.scrollTo?.({ top: 0, behavior: "smooth" });
      return;
    }

    const config = withApiPathPrefix(
      { base_url: baseUrl.trim(), api_format: apiFormat },
      apiFormat,
      apiPathPrefix,
    );
    // update-provider replaces the saved config whole: a prefix this dialog
    // does not edit goes back as it was saved.
    if (apiFormat !== "openai" && keptPathPrefix !== undefined) {
      config.api_path_prefix = keptPathPrefix;
    }
    if (isVertexAuth) {
      config.gcp_project = gcpProject.trim();
      config.gcp_location = gcpLocation.trim();
      if (serviceAccountJSON) config.service_account_json = serviceAccountJSON;
    } else if (isAwsAuth) {
      if (awsAccessKeyId) config.aws_access_key_id = awsAccessKeyId;
      if (awsSecretAccessKey) config.aws_secret_access_key = awsSecretAccessKey;
      if (awsSessionToken) config.aws_session_token = awsSessionToken;
      // An edit that keeps the region sends none, so the saved one stays:
      // update-provider sets what is typed over the saved credentials, and
      // keeps the saved region beside new keys.
      if (awsRegion && (!savedFor || awsRegion !== savedFor.awsRegion)) {
        config.aws_region = awsRegion;
      }
    } else if (apiKey.trim()) {
      config.api_key = apiKey.trim();
    } else if (movesStoredKey) {
      // Reached only for an endpoint that may be keyless (validate asks for
      // the key otherwise): an empty key clears the saved one, so it is not
      // carried to the new endpoint.
      config.api_key = "";
    }
    // No display name is sent: update-provider keeps the saved one, where the
    // config read shows a blank name as the provider name.
    if (models.length > 0) config.models = models;
    if (timeoutSeconds !== null) config.default_timeout = timeoutSeconds;
    if (maxConcurrent) config.max_concurrent = Number(maxConcurrent);
    if (isEditMode) {
      // The pool size has no input, and update-provider resets one left out.
      // An edit asks it to keep the pool size the provider stores when the
      // save lands, not the one read when the dialog opened.
      config.keep_conn_pool_size = true;
      // The weight is never read into this dialog, so an edit likewise asks
      // to keep the stored one. Only after the server refused that weight
      // does the replacement typed in the Weight field go instead.
      if (weightRepair) config.weight = weightPayload(weightRepair.text);
      else config.keep_weight = true;
    }
    // An add never replaces a saved provider: the backend refuses one whose
    // ID exists, a turned-off one this dialog is not told about included.
    if (!isEditMode) config.create_only = true;

    const providerName =
      !isEditMode && name === "custom" ? customName.trim() : name;
    updateProvider.mutate(
      { gatewayId, name: providerName, config },
      {
        onSuccess: () => {
          // The write landed. Only the re-read that follows it can still have
          // failed, and that is a stale screen, not a lost save — say which.
          const saved = isEditMode
            ? `Provider "${providerName}" updated`
            : `Provider "${providerName}" added`;
          if (gatewayConfigRefreshFailed(queryClient)) {
            enqueueSnackbar(
              `${saved}, but the provider list could not be reloaded — refresh the page to see it.`,
              { variant: "warning" },
            );
          } else {
            enqueueSnackbar(saved, { variant: "success" });
          }
          handleClose();
        },
        onError: (err) => {
          // A refused stored weight opens the Weight field in place, with
          // the server's message as its error, instead of a toast. Text
          // already typed there is kept.
          const refusal = isEditMode ? weightRefusalMessage(err) : null;
          if (refusal !== null) {
            setWeightRepair((repair) => ({
              text: repair?.text ?? "",
              rule: refusal,
            }));
            setErrors((current) => ({ ...current, weight: refusal }));
            setSummaryDismissed(false);
            return;
          }
          enqueueSnackbar(
            getSafeActionErrorMessage(
              err,
              isEditMode
                ? "Failed to update provider"
                : "Failed to add provider",
            ),
            { variant: "error" },
          );
        },
      },
    );
  };

  // A failed save shows in the banner at the foot of the form, except a
  // refusal of the weight alone while the Weight field already shows it.
  const saveFailureDetails = updateProvider.error?.details;
  const weightOnlyFailure =
    Boolean(saveFailureDetails?.weight) &&
    Object.keys(saveFailureDetails).length === 1;
  const showSaveFailure =
    updateProvider.isError && !(weightRepair && weightOnlyFailure);
  const modelsLoading = fetchScheduled || fetchModels.isPending;
  // A hand-entered model needs no listing, so a slow lookup does not hold it.
  const waitingForModels = modelsLoading && !manualModels;

  // A typed key answered with an empty list or rejected by the provider;
  // hand-entered models lift it.
  const typedKeyUnverified = !!keyFetchError && !manualModels;

  // The stored credential listed nothing and no replacement key has been typed.
  // AWS is exempt: Bedrock has no list endpoint and no API Key field to explain
  // a block on, so gating there would lock those providers out of editing.
  // System One is exempt the same way: it is never listed at all.
  const savedKeyUnverified =
    isEditMode &&
    !isAwsAuth &&
    !isVertexAuth &&
    !isSystemOne &&
    hasFetched &&
    modelOptions.length === 0 &&
    !apiKey.trim() &&
    !manualModels;

  const preset = providerPresetFor(name) || PROVIDER_PRESETS.custom;

  // A key FIELD_LABELS does not know goes last rather than dropping silently.
  const errorKeys = Object.keys(errors).filter((key) => errors[key]);
  const errorList = [
    ...Object.keys(FIELD_LABELS).filter((key) => errors[key]),
    ...errorKeys.filter((key) => !(key in FIELD_LABELS)),
  ].map((key) => ({
    key,
    label: FIELD_LABELS[key] || key,
    message: errors[key],
  }));

  return (
    <Dialog
      open={open}
      onClose={handleClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720 } }}
      fullWidth
    >
      <DialogTitle>{isEditMode ? "Edit Provider" : "Add Provider"}</DialogTitle>
      <DialogContent ref={contentRef}>
        <Stack spacing={2} mt={1}>
          {errorList.length > 0 && !summaryDismissed && (
            <Alert severity="error" onClose={() => setSummaryDismissed(true)}>
              <AlertTitle>
                {errorList.length === 1
                  ? "Fix this before saving"
                  : `Fix ${errorList.length} issues before saving`}
              </AlertTitle>
              <Box component="ul" sx={{ m: 0, pl: 2.5 }}>
                {errorList.map(({ key, label, message }) => (
                  <li key={key}>
                    <Typography variant="body2" component="span">
                      <strong>{label}:</strong> {message}
                    </Typography>
                  </li>
                ))}
              </Box>
            </Alert>
          )}

          {/* Provider Name — dropdown for common providers */}
          {isEditMode ? (
            <TextField
              label="Provider Name"
              fullWidth
              required
              value={name}
              disabled
              error={!!errors.name}
              helperText={errors.name || "Provider name cannot be changed"}
            />
          ) : (
            <TextField
              label="Provider"
              select
              fullWidth
              required
              value={name}
              onChange={(e) => handleProviderChange(e.target.value)}
              error={!!errors.name}
              helperText={errors.name}
            >
              {PROVIDER_OPTIONS.map((opt) => (
                <MenuItem key={opt.value} value={opt.value}>
                  {opt.label}
                </MenuItem>
              ))}
            </TextField>
          )}

          {!isEditMode && name === "custom" && (
            <TextField
              label="Name"
              fullWidth
              required
              value={customName}
              onChange={(e) => {
                setCustomName(e.target.value);
                setErrors((prev) => ({ ...prev, customName: undefined }));
              }}
              error={!!errors.customName}
              helperText={
                errors.customName ||
                "Model IDs and key permissions use this name. It cannot be changed later."
              }
            />
          )}

          {isVertexAuth ? (
            <>
              <TextField
                label="Google Cloud project ID"
                fullWidth
                required
                value={gcpProject}
                onChange={(e) => {
                  setGcpProject(e.target.value);
                  setErrors((prev) => ({ ...prev, gcpProject: undefined }));
                }}
                error={!!errors.gcpProject}
                helperText={errors.gcpProject}
              />
              <TextField
                label="Vertex AI location"
                fullWidth
                required
                value={gcpLocation}
                onChange={(e) => {
                  setGcpLocation(e.target.value);
                  setErrors((prev) => ({ ...prev, gcpLocation: undefined }));
                }}
                error={!!errors.gcpLocation}
                helperText={
                  errors.gcpLocation ||
                  "A region such as us-central1, global, or the eu or us multi-region"
                }
              />
              <TextField
                label="Service-account JSON"
                fullWidth
                required={!isEditMode || movesStoredKey}
                type="password"
                autoComplete="off"
                value={serviceAccountJSON}
                onChange={(e) => {
                  setServiceAccountJSON(e.target.value);
                  setErrors((prev) => ({
                    ...prev,
                    serviceAccountJSON: undefined,
                  }));
                }}
                placeholder={
                  isEditMode && !movesStoredKey
                    ? "Leave blank to keep current key"
                    : "Paste the entire JSON key"
                }
                error={!!errors.serviceAccountJSON}
                helperText={
                  errors.serviceAccountJSON ||
                  "Encrypted at rest. Never returned to the browser after saving."
                }
              />
            </>
          ) : isAwsAuth ? (
            <>
              <TextField
                label="AWS Region"
                select
                fullWidth
                required
                value={awsRegion}
                onChange={(e) => handleAwsRegionChange(e.target.value)}
              >
                {AWS_REGIONS.map((r) => (
                  <MenuItem key={r.value} value={r.value}>
                    {r.label} ({r.value})
                  </MenuItem>
                ))}
              </TextField>

              <TextField
                label="AWS Access Key ID"
                fullWidth
                required={!isEditMode || movesStoredKey}
                value={awsAccessKeyId}
                onChange={(e) => {
                  setAwsAccessKeyId(e.target.value);
                  setErrors((prev) => ({ ...prev, awsAccessKeyId: undefined }));
                }}
                placeholder={
                  isEditMode && !movesStoredKey
                    ? "Leave blank to keep current"
                    : "AKIA..."
                }
                error={!!errors.awsAccessKeyId}
                helperText={errors.awsAccessKeyId}
              />

              <TextField
                label="AWS Secret Access Key"
                fullWidth
                required={!isEditMode || movesStoredKey}
                type="password"
                autoComplete="off"
                value={awsSecretAccessKey}
                onChange={(e) => {
                  setAwsSecretAccessKey(e.target.value);
                  setErrors((prev) => ({
                    ...prev,
                    awsSecretAccessKey: undefined,
                  }));
                }}
                placeholder={
                  isEditMode && !movesStoredKey
                    ? "Leave blank to keep current"
                    : "Enter secret key"
                }
                error={!!errors.awsSecretAccessKey}
                helperText={errors.awsSecretAccessKey}
              />

              <TextField
                label="AWS Session Token (optional)"
                fullWidth
                type="password"
                autoComplete="off"
                value={awsSessionToken}
                onChange={(e) => setAwsSessionToken(e.target.value)}
                placeholder="For temporary credentials only"
                helperText="Only needed for temporary AWS credentials (STS)"
              />
            </>
          ) : (
            <>
              <TextField
                label="Base URL"
                fullWidth
                required={!preset.baseUrl || !keepsSavedBlankUrl}
                value={baseUrl}
                onChange={(e) => {
                  setBaseUrl(e.target.value);
                  setErrors((prev) => ({ ...prev, baseUrl: undefined }));
                }}
                placeholder={preset.baseUrl || "https://your-endpoint.com"}
                error={!!errors.baseUrl}
                helperText={
                  errors.baseUrl ||
                  preset.baseUrlHelp ||
                  (preset.baseUrl
                    ? "Auto-filled from provider preset"
                    : "Required — enter your endpoint URL")
                }
              />

              <TextField
                label="API Key"
                fullWidth
                required={(!isEditMode || movesStoredKey) && !keyIsOptional}
                type="password"
                value={apiKey}
                onChange={(e) => {
                  setApiKey(e.target.value);
                  setErrors((prev) => ({ ...prev, apiKey: undefined }));
                  // The refetch is debounced; drop the stale verdict now.
                  setKeyFetchError("");
                }}
                placeholder={
                  isEditMode && !movesStoredKey
                    ? "Leave blank to keep current key"
                    : preset.keyPlaceholder
                }
                error={
                  !!errors.apiKey || typedKeyUnverified || savedKeyUnverified
                }
                helperText={
                  errors.apiKey ||
                  keyFetchError ||
                  (savedKeyUnverified ? STORED_KEY_UNVERIFIED : undefined) ||
                  (movesStoredKey && !apiKey.trim()
                    ? keyIsOptional
                      ? KEYLESS_MOVE_DROPS_KEY
                      : REENTER_KEY_FOR_DESTINATION
                    : undefined) ||
                  (keyIsOptional
                    ? "Optional for a self-hosted System One endpoint that does not require authentication. Known vendors still require an API key."
                    : undefined)
                }
              />
            </>
          )}

          {(() => {
            // A saved provider whose ID a custom one could have taken keeps
            // every format, as a custom one does: the ID alone does not say it
            // was added from the preset.
            const currentPreset =
              isEditMode && providerPresetFor(name)?.formerlyCustomId
                ? undefined
                : providerPresetFor(name);
            // Keep a saved adapter until the user explicitly chooses the native one.
            const visibleFormats =
              currentPreset && name !== "custom"
                ? [...new Set([apiFormat, currentPreset.apiFormat])]
                : currentPreset?.supportedFormats?.length
                  ? API_FORMATS.filter((f) =>
                      currentPreset.supportedFormats.includes(f),
                    )
                  : API_FORMATS;
            const isFiltered = visibleFormats.length < API_FORMATS.length;
            const isSingleOption = visibleFormats.length === 1;
            return (
              <TextField
                label="API Format"
                select
                fullWidth
                value={apiFormat}
                onChange={(e) => setApiFormat(e.target.value)}
                disabled={isSingleOption}
                helperText={
                  isSingleOption
                    ? "Use Custom / Self-hosted to choose a different API format"
                    : isFiltered
                      ? "Restricted to compatible formats for this provider"
                      : undefined
                }
              >
                {visibleFormats.map((f) => (
                  <MenuItem key={f} value={f}>
                    {apiFormatLabel(f)}
                  </MenuItem>
                ))}
              </TextField>
            );
          })()}

          {apiFormat === "openai" && (
            <TextField
              label="API Path Prefix"
              fullWidth
              value={apiPathPrefix}
              onChange={(e) => setApiPathPrefix(e.target.value)}
              helperText="Leave blank when the provider endpoint is not versioned, such as Perplexity Sonar."
            />
          )}

          <Box>
            <Stack
              direction="row"
              justifyContent="space-between"
              alignItems="center"
              mb={0.5}
            >
              <Typography variant="subtitle2" color="text.secondary">
                Models
                {modelsLoading && <CircularProgress size={14} sx={{ ml: 1 }} />}
                {hasFetched && modelOptions.length > 0 && (
                  <Typography
                    component="span"
                    variant="caption"
                    color="text.disabled"
                    sx={{ ml: 1 }}
                  >
                    ({modelOptions.length} available)
                  </Typography>
                )}
              </Typography>
              {modelOptions.length > 0 && (
                <Button size="small" onClick={handleSelectAll}>
                  {allSelected ? "Deselect All" : "Select All"}
                </Button>
              )}
            </Stack>

            <Autocomplete
              multiple
              freeSolo
              disableCloseOnSelect
              size="small"
              sx={{
                "&:hover .MuiAutocomplete-input, &.Mui-focused .MuiAutocomplete-input":
                  { minWidth: 30 },
              }}
              options={pickerOptions}
              value={models}
              inputValue={modelInput}
              onInputChange={(_, value) => setModelInput(value)}
              onBlur={() => {
                // Commit only typed text, never the option highlighted by hover.
                const tokens = splitModelTokens(modelInput);
                if (tokens.length > 0) {
                  setModels((prev) =>
                    Array.from(new Set([...prev, ...tokens])),
                  );
                }
                setModelInput("");
              }}
              onChange={(_, val) => {
                setModels(normalizeModels(val));
              }}
              renderOption={(props, option, { selected }) => (
                <li {...props} key={option}>
                  <Checkbox size="small" checked={selected} sx={{ mr: 1 }} />
                  <span>{option}</span>
                  {responsesOnly.has(option) && (
                    <EndpointTag label={RESPONSES_ONLY_TAG} />
                  )}
                  {decisionsOnly.has(option) && (
                    <EndpointTag label={DECISIONS_ONLY_TAG} />
                  )}
                </li>
              )}
              renderTags={(value, getTagProps) =>
                value.map((option, index) => (
                  <Chip
                    label={
                      <>
                        <span>{option}</span>
                        {responsesOnly.has(option) && (
                          <EndpointTag label={RESPONSES_ONLY_TAG} />
                        )}
                        {decisionsOnly.has(option) && (
                          <EndpointTag label={DECISIONS_ONLY_TAG} />
                        )}
                      </>
                    }
                    size="small"
                    {...getTagProps({ index })}
                    key={option}
                  />
                ))
              }
              renderInput={(params) => (
                <TextField
                  {...params}
                  helperText={
                    requiresDeploymentIds
                      ? "Enter the deployment names from your Azure resource, not catalogue model IDs."
                      : undefined
                  }
                  placeholder={
                    modelsLoading
                      ? "Fetching models..."
                      : requiresDeploymentIds
                        ? "Type or paste Azure deployment names"
                        : modelOptions.length > 0
                          ? "Select models..."
                          : isAwsAuth || isVertexAuth || isSystemOne
                            ? "Type or paste comma-separated model IDs"
                            : "Enter API key to load models, or type manually"
                  }
                  onKeyDown={(e) => {
                    if (e.key === "Enter" && /[,\n]/.test(modelInput)) {
                      const tokens = splitModelTokens(modelInput);
                      if (tokens.length > 0) {
                        e.preventDefault();
                        e.stopPropagation();
                        setModels((prev) =>
                          Array.from(new Set([...prev, ...tokens])),
                        );
                        setModelInput("");
                      }
                    }
                  }}
                  onPaste={(e) => {
                    const pasted = e.clipboardData.getData("text");
                    if (!/[,\n]/.test(pasted)) return;
                    e.preventDefault();
                    const tokens = splitModelTokens(pasted);
                    if (tokens.length === 0) return;
                    setModels((prev) =>
                      Array.from(new Set([...prev, ...tokens])),
                    );
                  }}
                />
              )}
            />
            {fetchError && (
              <Alert severity="warning" variant="outlined" sx={{ mt: 1 }}>
                {fetchError}
              </Alert>
            )}
            {!isAwsAuth && !isVertexAuth && !requiresDeploymentIds && (
              // Manual-entry providers have no live list. System One uses its
              // preset list instead; other providers offer live discovery.
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ mt: 0.5, display: "block" }}
              >
                {isSystemOne ? SYSTEM_ONE_MODELS_HELP : MODEL_LIST_SOURCE_HELP}
                {responsesOnly.size > 0 ? ` ${RESPONSES_ONLY_HELP}` : ""}
                {pickerOptions.some((m) => decisionsOnly.has(m))
                  ? ` ${DECISIONS_ONLY_HELP}`
                  : ""}
              </Typography>
            )}
            {models.length === 0 && (
              // Save is held until a model is picked, so say so here.
              <Typography
                variant="caption"
                color="text.secondary"
                sx={{ mt: 0.5, display: "block" }}
              >
                Select at least one model to enable Save
                {modelOptions.length === 0
                  ? " — type a model ID and press Enter to add one manually."
                  : "."}
              </Typography>
            )}
          </Box>

          <Stack direction="row" spacing={2}>
            <TextField
              label="Timeout"
              value={timeoutVal}
              onChange={(e) => {
                setTimeoutVal(e.target.value);
                setErrors((prev) => ({ ...prev, timeout: undefined }));
              }}
              placeholder="30s"
              error={!!errors.timeout}
              helperText={errors.timeout || "Seconds; accepts 30 or 30s"}
              sx={{ flex: 1 }}
            />
            <TextField
              label="Max Concurrent"
              type="number"
              value={maxConcurrent}
              onChange={(e) => setMaxConcurrent(e.target.value)}
              placeholder="10"
              sx={{ flex: 1 }}
            />
          </Stack>

          {/* Shown only after a save was refused for the stored weight. */}
          {isEditMode && weightRepair ? (
            <TextField
              label="Weight"
              type="number"
              inputProps={{ step: "any" }}
              value={weightRepair.text}
              onChange={handleWeightChange}
              error={!!errors.weight}
              helperText={errors.weight || weightRepair.rule}
            />
          ) : null}

          {showSaveFailure && (
            <Alert severity="error">
              {updateProvider.error?.message ||
                (isEditMode
                  ? "Failed to update provider"
                  : "Failed to add provider")}
            </Alert>
          )}
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={handleClose}>Cancel</Button>
        {/* Held for the states a click could never get past. Each is explained
            on its own field, and each has a way out — pick or type a model, or
            enter a key that lists them. */}
        <Button
          variant="contained"
          onClick={handleSave}
          disabled={
            !name.trim() ||
            updateProvider.isPending ||
            waitingForModels ||
            typedKeyUnverified ||
            savedKeyUnverified ||
            models.length === 0
          }
        >
          {waitingForModels
            ? "Loading models..."
            : updateProvider.isPending
              ? isEditMode
                ? "Saving..."
                : "Adding..."
              : isEditMode
                ? "Save Changes"
                : "Add Provider"}
        </Button>
      </DialogActions>
    </Dialog>
  );
};

AddProviderDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  gatewayId: PropTypes.string,
  provider: PropTypes.shape({
    name: PropTypes.string.isRequired,
    config: PropTypes.object,
  }),
  existingNames: PropTypes.arrayOf(PropTypes.string),
};

export default AddProviderDialog;
