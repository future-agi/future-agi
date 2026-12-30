import React, {
  useContext,
  useState,
  useEffect,
  useCallback,
  useMemo,
  useRef,
  useId,
} from "react";
import PropTypes from "prop-types";
import {
  DialogTitle,
  DialogContent,
  DialogContentText,
  DialogActions,
  Button,
  TextField,
  Stack,
  Alert,
  AlertTitle,
  Chip,
  Autocomplete,
  createFilterOptions,
  MenuItem,
  Checkbox,
  CircularProgress,
  Typography,
  Box,
  Link,
  ListSubheader,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { useTheme } from "@mui/material/styles";
import { useQueryClient } from "@tanstack/react-query";
import { ClosableDialog } from "src/components/custom-dialog";
import ConfirmDialog from "../components/ConfirmDialog";
import SwitchComponent from "src/components/Switch/SwitchComponent";
import Iconify from "src/components/iconify";
import { LogoMark } from "../components/frame";
import { groupHeadingSx } from "../components/groupHeadingSx";
import {
  FIELD_LABEL_OFFSET,
  atFieldSx,
  smallFieldSx,
} from "../components/frame/fieldRow";
import { maskedKey } from "./maskedKey";
import { providerBrandFor, providerBrandSrc } from "./providerBrands";
import { getSafeActionErrorMessage } from "src/utils/errorUtils";
import { AUTH_REPLAY_MASK_CLASS } from "src/utils/sessionReplayPolicy";
import {
  gatewayConfigRefreshFailed,
  useUpdateProvider,
  useFetchProviderModels,
} from "./hooks/useGatewayConfig";
import {
  DEFAULT_API_PATH_PREFIX,
  DEEPGRAM_API_FORMAT,
  SYSTEMONE_API_FORMAT,
  apiFormatDisplayName,
  getApiPathPrefix,
  isSystemOneFormat,
  MAX_PROVIDER_TIMEOUT_SECONDS,
  normalizeApiFormat,
  parseTimeoutSeconds,
  PROVIDER_FIELD_DEFAULTS,
  withApiPathPrefix,
} from "./utils";
import {
  bedrockBaseUrl,
  bedrockRegionFromConfig,
  PROVIDER_GROUPS,
  PROVIDER_PRESETS,
  resolvePresetId,
} from "./byok-presets";
import { GATEWAY_CONFIG_QUERY_KEY } from "./hooks/gatewayConfigCache";
import { serverModelIds, droppedModelCount } from "./modelIdSafety";
import { GatewayContext } from "../context/GatewayContext";
import { useManagedCatalog } from "../models/hooks/useManagedModels";
import { PROVIDER_MODEL_DISCOVERY_ENABLED } from "./providerDiscovery";
import useModelListRoom from "./useModelListRoom";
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

// The model IDs the gateway's model catalog knows for a provider: catalog
// models are "<vendor>/<model>", and a provider whose ID is that vendor
// serves "<model>" (models/catalogRows.js ownKeyRoutes). Deprecated models
// are left out. Suggestions only: any typed ID is still accepted.
const knownModelIdsFor = (catalog, providerName) => {
  const list = Array.isArray(catalog?.models) ? catalog.models : [];
  const prefix = `${providerName}/`;
  const ids = list
    .filter(
      (m) =>
        m?.vendor === providerName &&
        typeof m.id === "string" &&
        m.id.startsWith(prefix) &&
        m.state !== "deprecated",
    )
    .map((m) => m.id.slice(prefix.length))
    .filter(Boolean);
  return Array.from(new Set(ids)).sort();
};

// The built-in models of a System One preset, or none for any other provider.
// A copy, so state never aliases the preset.
const systemOneModelsFor = (providerName) => {
  const preset = PROVIDER_PRESETS[providerName];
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
const customNameError = (
  value,
  existingNames,
  existingProviders = EMPTY_PROVIDERS,
) => {
  if (!value) return "Name is required";
  if (!/^[a-z0-9][a-z0-9_-]{0,62}$/.test(value)) {
    return "Use lowercase letters, digits, - and _, starting with a letter or digit";
  }
  if (value !== "custom" && Object.hasOwn(PROVIDER_PRESETS, value)) {
    return `"${value}" is a built-in provider. Choose it from the Provider list, or use another name`;
  }
  const lowered = value.toLowerCase();
  const matchedName = existingNames.find(
    (entry) => String(entry).toLowerCase() === lowered,
  );
  if (matchedName) {
    if (existingProviders[matchedName]?.enabled === false) {
      return `A turned-off provider named "${value}" already exists. Use another name to avoid overwriting its saved key`;
    }
    return `A provider named "${value}" already exists. Use another name, or edit that provider`;
  }
  return "";
};

const API_FORMATS = [
  "openai",
  "anthropic",
  "cohere",
  "google",
  "gemini",
  "azure",
  "bedrock",
  DEEPGRAM_API_FORMAT,
  SYSTEMONE_API_FORMAT,
];

const vertexSettingsFromUrl = (url) => {
  const match = String(url || "").match(
    /^https:\/\/(?:[a-z0-9-]+-)?aiplatform\.googleapis\.com\/v1beta1\/projects\/([^/]+)\/locations\/([^/]+)\/?$/,
  );
  return { project: match?.[1] || "", location: match?.[2] || "us-central1" };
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

// Split comma- or newline-separated model IDs consistently across paste,
// Add model button, and Autocomplete freeSolo Enter commits.
const splitModelTokens = (value) =>
  toModelId(value)
    .split(/[,\r\n]/)
    .map((id) => id.trim())
    .filter(Boolean);

// Manual input is explicit user text; discovered and saved lists use only the
// server-admitted response via serverModelIds. No second admission regex here.
const normalizeModels = (list) =>
  Array.isArray(list) ? list.flatMap(splitModelTokens) : [];

const filterModelIds = createFilterOptions();

const VISIBLE_MODEL_CHIPS = 3;

// A message as a sentence: it ends with a full stop unless it already ends
// with one, a question mark or an exclamation mark.
const asSentence = (text) => {
  const trimmed = String(text || "").trim();
  return /[.!?]$/.test(trimmed) ? trimmed : `${trimmed}.`;
};

const KEY_FETCH_FAILED =
  "Couldn't load any models with this key. Check that it is valid for this " +
  "provider, or add model IDs manually below.";

// The code a model lookup is answered with when the provider itself refused
// the key (its 401 or 403), as opposed to a lookup that could not be made.
const PROVIDER_REFUSED_KEY_CODE = "provider_auth_rejected";

// How long Save waits for the provider's answer about a key that replaces a
// saved one. A lookup that takes longer says nothing about the key, and does
// not hold the save.
const KEY_ANSWER_WAIT_MS = 10000;

const KEY_REFUSED =
  "The provider refused this key. Check that it is complete and has the " +
  "right permissions.";

const KEY_REFUSED_SAVED_KEY_KEPT = `${KEY_REFUSED} The saved key stays in use until you save a new one.`;

const SAVED_BASE_URL_MODEL_NOTE =
  "Model loading uses the saved Base URL. Save the URL change, then reopen this dialog to load models, or enter an API key to test the edited URL before saving.";

// Google-name discovery ignores the configured URL in its compatibility mode.
// The native Anthropic branch takes precedence over the Google-name branch.
const listsAtDefaultGoogleUrl = (providerName, format) =>
  ["google", "gemini", "google_gemini"].includes(providerName.toLowerCase()) &&
  !["anthropic", "gemini", "google"].includes(format);

const REENTER_KEY_FOR_DESTINATION =
  "Re-enter the API key to change the base URL or API format.";

const REENTER_AWS_KEYS_FOR_DESTINATION =
  "Re-enter the AWS keys to change the region or API format.";

const REENTER_VERTEX_KEY_FOR_DESTINATION =
  "Paste the service-account JSON again to change the project or location.";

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

// Summary labels, in form order so the summary reads like the dialog.
const FIELD_LABELS = {
  name: "Provider name",
  customName: "Name",
  awsRegion: "AWS region",
  awsAccessKeyId: "Access key ID",
  awsSecretAccessKey: "Secret access key",
  baseUrl: "Base URL",
  apiKey: "API key",
  timeout: "Timeout",
  maxConcurrent: "Max concurrent",
};

const PASS_UNKNOWN_OPTIONS_HELP =
  "For a proxy or a server of your own, such as LiteLLM. Each field of a picture, speech or transcription request is sent as it came, and the gateway tries no call again without one that is refused. When this is off, only OpenAI and Azure get such options, and only those that they document.";

// Names the endpoint a model is served on. It rides with the ID so the warning
// follows the model from the dropdown into the selected chip.
const EndpointTag = ({ label }) => (
  <Typography
    component="span"
    typography="s3"
    sx={{
      ml: 0.75,
      px: 0.5,
      borderRadius: 0.5,
      bgcolor: "status.warning.bg",
      color: "status.warning.fg",
      whiteSpace: "nowrap",
    }}
  >
    {label}
  </Typography>
);

EndpointTag.propTypes = {
  label: PropTypes.string.isRequired,
};

// Under the provider picker: the key used for requests and, for a named
// vendor, a link to its API docs.
const PresetNote = ({ preset }) => {
  const vendor = preset.source === "custom" ? null : preset.label;
  return (
    <>
      {vendor
        ? `Requests use your own ${vendor} key.`
        : "Requests use your own provider key."}
      {preset.docsUrl && (
        <>
          {" "}
          <Link
            color="text.link"
            href={preset.docsUrl}
            target="_blank"
            rel="noopener noreferrer"
            underline="hover"
          >
            {vendor} docs
          </Link>
        </>
      )}
    </>
  );
};

PresetNote.propTypes = {
  preset: PropTypes.shape({
    label: PropTypes.string,
    source: PropTypes.string,
    docsUrl: PropTypes.string,
  }).isRequired,
};

const EMPTY_PROVIDERS = Object.freeze({});

const findExistingProviderKey = (existingProviders, targetName) => {
  if (!targetName || targetName === "custom") return null;
  if (Object.hasOwn(existingProviders, targetName)) return targetName;
  const lowered = String(targetName).trim().toLowerCase();
  return (
    Object.keys(existingProviders).find(
      (key) => String(key).trim().toLowerCase() === lowered,
    ) ?? null
  );
};

const firstUnconnectedPreset = (connected) => {
  const connectedLower = new Set(
    connected.map((entry) => String(entry).trim().toLowerCase()),
  );
  return (
    Object.keys(PROVIDER_PRESETS).find(
      (key) =>
        key !== "custom" &&
        key !== "custom-systemone" &&
        !connectedLower.has(key.toLowerCase()),
    ) ?? "custom"
  );
};

const AddProviderDialog = ({
  open,
  onClose,
  gatewayId,
  provider: editTarget,
  initialPreset: requestedPreset,
  maxRequestTimeoutMs,
  existingNames = [],
  existingProviders = EMPTY_PROVIDERS,
}) => {
  const initialPreset = requestedPreset
    ? resolvePresetId(requestedPreset)
    : requestedPreset;
  // An Add opens on a provider that is not connected yet, never on one that
  // is (that would read as an edit). Every preset connected: Custom.
  const connectedForAdd = Array.from(
    new Set([...existingNames, ...Object.keys(existingProviders)]),
  );
  // An explicit unknown card/preset id must never silently substitute another
  // provider (e.g. OpenAI); keep the selection empty until the user chooses one.
  const unknownInitialPreset = Boolean(
    initialPreset && !PROVIDER_PRESETS[initialPreset],
  );
  // A preset chosen from the Providers hub wins; otherwise the first
  // provider that is not connected yet.
  const addDefaultName = initialPreset
    ? PROVIDER_PRESETS[initialPreset]
      ? initialPreset
      : ""
    : firstUnconnectedPreset(connectedForAdd);
  const [name, setName] = useState(addDefaultName);
  // Keep the picker available when arriving from Add, but hydrate the actual
  // connection and label its action as an edit. No write occurs on selection.
  const matchedExistingKey = findExistingProviderKey(existingProviders, name);
  const disabledExistingProvider =
    !editTarget &&
    Boolean(matchedExistingKey) &&
    existingProviders[matchedExistingKey]?.enabled === false;
  const provider = useMemo(
    () =>
      editTarget ||
      (matchedExistingKey &&
      existingProviders[matchedExistingKey] &&
      existingProviders[matchedExistingKey].enabled !== false
        ? {
            name: matchedExistingKey,
            config: existingProviders[matchedExistingKey],
          }
        : null),
    [editTarget, existingProviders, matchedExistingKey],
  );
  const isEditMode = Boolean(provider);
  // Sent with every model lookup, also one with a typed key: the server knows
  // a vendor's quirks by its name, and answers when it refuses the key.
  const presetName = name && name !== "custom" ? name : undefined;
  const lookupProviderName = isEditMode ? provider?.name : presetName;
  const connectedNames = Array.from(
    new Set([...existingNames, ...Object.keys(existingProviders)]),
  );
  const connectedNamesLower = new Set(
    connectedNames.map((entry) => String(entry).trim().toLowerCase()),
  );
  const missingConnectedConfig =
    !isEditMode &&
    !disabledExistingProvider &&
    name !== "custom" &&
    connectedNames.some(
      (entry) => String(entry).toLowerCase() === name.toLowerCase(),
    );
  const [modelInput, setModelInput] = useState("");
  const [pickedDuringInput, setPickedDuringInput] = useState(false);
  const [showAllModelChips, setShowAllModelChips] = useState(false);
  const modelFieldRef = useRef(null);
  // The saved name of a custom provider; `name` holds the preset key.
  const [customName, setCustomName] = useState("custom");
  const [baseUrl, setBaseUrl] = useState(
    PROVIDER_PRESETS[addDefaultName]?.baseUrl ?? "",
  );
  const [apiKey, setApiKey] = useState("");
  // Set once the API key field is left, so an empty required key says so
  // under the field without waiting for a save attempt.
  const [apiKeyTouched, setApiKeyTouched] = useState(false);
  const [isUpdatingKey, setIsUpdatingKey] = useState(false);
  const [isKeyDeleted, setIsKeyDeleted] = useState(false);
  const [deleteKeyConfirmOpen, setDeleteKeyConfirmOpen] = useState(false);
  const [apiFormat, setApiFormat] = useState(
    PROVIDER_PRESETS[addDefaultName]?.apiFormat ?? "openai",
  );
  const [apiPathPrefix, setApiPathPrefix] = useState(
    PROVIDER_PRESETS[addDefaultName]?.apiPathPrefix ?? DEFAULT_API_PATH_PREFIX,
  );
  const [models, setModels] = useState([]);
  const [timeoutVal, setTimeoutVal] = useState("");
  const [maxConcurrent, setMaxConcurrent] = useState("");
  const [passUnknownOptions, setPassUnknownOptions] = useState(false);
  const [advancedExpanded, setAdvancedExpanded] = useState(false);
  const [advancedFocus, setAdvancedFocus] = useState(null);
  const advancedInputRefs = useRef({});
  const advancedId = useId();

  // Focus only after the hidden field has become visible in the committed DOM.
  useEffect(() => {
    if (!open || !advancedExpanded || !advancedFocus) return;
    const input = advancedInputRefs.current[advancedFocus];
    input?.focus();
    input?.scrollIntoView?.({ block: "nearest" });
    setAdvancedFocus(null);
  }, [open, advancedExpanded, advancedFocus]);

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
  const modelList = useModelListRoom({ contentRef, fieldRef: modelFieldRef });

  const queryClient = useQueryClient();
  const updateProvider = useUpdateProvider();
  const fetchModels = useFetchProviderModels();
  const projectSavedModels = useFetchProviderModels();
  const hydrationSeqRef = useRef(0);
  const [savedModelsPending, setSavedModelsPending] = useState(false);
  const [savedModelsFailed, setSavedModelsFailed] = useState(false);
  const [modelOptions, setModelOptions] = useState([]);
  const [fetchError, setFetchError] = useState("");
  const [currentOmittedCount, setCurrentOmittedCount] = useState(0);
  const [savedOmittedCount, setSavedOmittedCount] = useState(0);
  const [savedLoadedCount, setSavedLoadedCount] = useState(0);
  const omittedModelCount = currentOmittedCount + savedOmittedCount;
  const [saveOmittedCount, setSaveOmittedCount] = useState(0);
  const savedWriteOmittedCount =
    droppedModelCount(updateProvider.error?.response?.dropped_model_count) ||
    saveOmittedCount;
  const [hasFetched, setHasFetched] = useState(false);
  // Kept out of `errors` so a failed fetch does not raise the Save-time summary.
  const [keyFetchError, setKeyFetchError] = useState("");
  // The connection whose typed key the provider refused, or null. Compared
  // with the fields as they are now, so an edited key is never blamed.
  const [refusedLookup, setRefusedLookup] = useState(null);
  const [refusedKeyConfirmOpen, setRefusedKeyConfirmOpen] = useState(false);
  // Save was pressed while the lookup with the typed key was still open.
  const [saveWaitsForKey, setSaveWaitsForKey] = useState(false);
  // The lookup with the typed key was answered with a reason instead of a list,
  // not with a plain empty list.
  const [keyRefused, setKeyRefused] = useState(false);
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

  const doFetchModels = useCallback(
    ({ providerName, url, key, format, prefix }) => {
      // Every discovery path, including edits to a saved path prefix, is inert
      // for a decision wire format: discovery must never make a billed call.
      if (!PROVIDER_MODEL_DISCOVERY_ENABLED || isSystemOneFormat(format))
        return;
      const seq = fetchSeqRef.current + 1;
      fetchSeqRef.current = seq;
      const usingSavedKey = Boolean(providerName) && !key;
      if (!usingSavedKey) typedFetchSeqRef.current = seq;
      else byNameFetchPrefix.current = prefix;
      const isStale = () => fetchSeqRef.current !== seq;
      setCurrentOmittedCount(0);
      setFetchError("");
      setKeyFetchError("");
      setKeyRefused(false);
      setHasFetched(false);
      setRefusedLookup(null);
      // A by-name fetch uses the stored credential; no key here to blame.
      const blameKey = !usingSavedKey;
      fetchModels.mutate(
        {
          ...(providerName ? { providerName } : {}),
          ...(url !== undefined ? { baseUrl: url } : {}),
          ...(key !== undefined ? { apiKey: key } : {}),
          apiFormat: format,
          apiPathPrefix: prefix,
        },
        {
          onSuccess: (result) => {
            if (isStale()) return;
            const authRejected =
              result?.code === "provider_authentication_failed";
            const fetched = authRejected ? [] : serverModelIds(result?.models);
            const omitted = droppedModelCount(result?.dropped_model_count);
            setCurrentOmittedCount(omitted);
            // A typed authentication refusal wins over every omission count.
            const emptyReason = authRejected
              ? KEY_FETCH_FAILED
              : fetched.length === 0 && omitted === 0
                ? result?.error || "Provider returned no models"
                : "";
            setFetchError(emptyReason);
            if (emptyReason && blameKey) {
              setKeyFetchError(KEY_FETCH_FAILED);
              setKeyRefused(authRejected || Boolean(result?.error));
            }
            if (authRejected && blameKey)
              setRefusedLookup({ key, url, format, prefix });
            fetched.forEach((m) => offeredModels.current.add(m));
            setModelOptions(fetched);
            const hasVerdict =
              authRejected || fetched.length > 0 || omitted === 0;
            setHasFetched(hasVerdict);
            if (usingSavedKey) {
              storedKeyResult.current = {
                options: fetched,
                error: emptyReason,
                omitted,
                hasFetched: hasVerdict,
              };
            }
          },
          onError: (err) => {
            if (isStale()) return;
            // A request that failed reached no verdict on the key, so
            // `hasFetched` stays false and the API Key field is left alone.
            const message = err?.message || "Failed to fetch models";
            // Unless the provider answered that it does not accept the key
            // typed here: Save then asks before it replaces a working one.
            if (blameKey && err?.code === PROVIDER_REFUSED_KEY_CODE) {
              setRefusedLookup({ key, url, format, prefix });
            }
            setFetchError(message);
            setModelOptions([]);
            setHasFetched(false);
            if (usingSavedKey) {
              storedKeyResult.current = {
                options: [],
                error: message,
                omitted: 0,
                hasFetched: false,
              };
            }
          },
        },
      );
    },
    [fetchModels],
  );

  const loadSavedModels = (providerName) => {
    setSavedModelsPending(true);
    setSavedModelsFailed(false);
    const hydrationSeq = ++hydrationSeqRef.current;
    const fail = () => {
      if (hydrationSeq !== hydrationSeqRef.current) return;
      setSavedModelsFailed(true);
      setSavedModelsPending(false);
    };
    projectSavedModels.mutate(
      { providerName, savedModelsOnly: true },
      {
        onSuccess: (result) => {
          if (hydrationSeq !== hydrationSeqRef.current) return;
          if (!Array.isArray(result?.models)) {
            fail();
            return;
          }
          const admitted = serverModelIds(result.models);
          setModels((current) =>
            Array.from(new Set([...current, ...admitted])),
          );
          admitted.forEach((m) => offeredModels.current.add(m));
          setSavedOmittedCount(droppedModelCount(result?.dropped_model_count));
          setSavedLoadedCount(admitted.length);
          setSavedModelsPending(false);
        },
        onError: fail,
      },
    );
  };

  // Edit mode: populate form from existing provider
  useEffect(() => {
    if (open && isEditMode && provider) {
      const c = provider.config || {};
      // A different connection must not inherit drafts or asynchronous results
      // from the previous one. Saved credentials are never put into inputs.
      fetchSeqRef.current += 1;
      setModelInput("");
      setPickedDuringInput(false);
      setShowAllModelChips(false);
      setModelOptions([]);
      setFetchError("");
      setKeyFetchError("");
      setHasFetched(false);
      setFetchScheduled(false);
      setSaveOmittedCount(0);
      setAwsAccessKeyId("");
      setAwsSecretAccessKey("");
      setAwsSessionToken("");
      setAwsRegion(
        PROVIDER_PRESETS[provider.name]?.authType === "aws"
          ? bedrockRegionFromConfig(c)
          : "us-east-1",
      );
      setName(provider.name || "");
      setBaseUrl(c.base_url ?? c.baseUrl ?? "");
      setApiKey("");
      setApiKeyTouched(false);
      setIsUpdatingKey(false);
      setIsKeyDeleted(false);
      setDeleteKeyConfirmOpen(false);
      setRefusedLookup(null);
      setRefusedKeyConfirmOpen(false);
      setSaveWaitsForKey(false);
      // "typesafe" is the gateway's alias for System One; the select only
      // offers the canonical name. A decision preset's name only ever means
      // System One, so a credential pushed under it with another format (the
      // admin API defaults to openai) is shown, and saved, as System One rather
      // than with a blank, locked format.
      const storedFormat = isSystemOneFormat(
        PROVIDER_PRESETS[provider.name]?.apiFormat,
      )
        ? SYSTEMONE_API_FORMAT
        : provider.name === "bedrock"
          ? "bedrock" // Legacy dialogs could save Anthropic here; Bedrock needs SigV4.
          : normalizeApiFormat(c.api_format ?? c.apiFormat ?? "openai");
      setApiFormat(storedFormat);
      // The format the key was saved for, not the repaired one shown: saving
      // a decision preset's chat format as System One moves the key too.
      savedDestination.current = {
        baseUrl: c.base_url ?? c.baseUrl ?? "",
        apiFormat: normalizeApiFormat(c.api_format ?? c.apiFormat ?? "openai"),
      };
      const storedPrefix = getApiPathPrefix(c);
      setApiPathPrefix(storedPrefix);
      // Legacy gateway reads are not an admission authority. Hydrate from the
      // organization-scoped server projection, without probing the provider.
      setModels([]);
      offeredModels.current = new Set();
      setSavedOmittedCount(0);
      setSavedLoadedCount(0);
      setCurrentOmittedCount(0);
      loadSavedModels(provider.name);
      const timeoutRaw = c.default_timeout ?? c.defaultTimeout;
      const parsedSavedTimeout =
        typeof timeoutRaw === "number"
          ? timeoutRaw
          : parseTimeoutSeconds(timeoutRaw);
      setTimeoutVal(
        timeoutRaw != null &&
          Number.isFinite(parsedSavedTimeout) &&
          parsedSavedTimeout > 0
          ? String(timeoutRaw)
          : "",
      );
      const maxConcurrentRaw = c.max_concurrent ?? c.maxConcurrent;
      const parsedSavedMaxConcurrent = Number(maxConcurrentRaw);
      setMaxConcurrent(
        maxConcurrentRaw != null &&
          String(maxConcurrentRaw).trim() !== "" &&
          Number.isInteger(parsedSavedMaxConcurrent) &&
          parsedSavedMaxConcurrent > 0
          ? String(maxConcurrentRaw)
          : "",
      );
      setPassUnknownOptions(
        (c.pass_unknown_options ?? c.passUnknownOptions) === true,
      );
      const vertexSettings = vertexSettingsFromUrl(c.base_url ?? c.baseUrl);
      setGcpProject(vertexSettings.project);
      setGcpLocation(vertexSettings.location);
      setServiceAccountJSON("");
      setErrors({});
      setSummaryDismissed(false);
      setAdvancedExpanded(false);
      setAdvancedFocus(null);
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
        // Azure deployments are not a catalogue listing; its saved names
        // above are all the dialog shows.
        doFetchModels({
          providerName: provider.name,
          format: storedFormat,
          prefix: storedPrefix,
        });
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, isEditMode, provider]);

  // Reset on close as well as an initial Add. Switching presets resets in its
  // handler, not an isEditMode effect that would put the picker back on OpenAI.
  useEffect(() => {
    if (!open || (!editTarget && (!initialPreset || !isEditMode))) resetForm();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, initialPreset]);

  // Clear a previous mutation error once the user edits any form input.
  const prevInputKeyRef = useRef(null);
  const inputSignature = JSON.stringify([
    name,
    customName,
    baseUrl,
    apiKey,
    apiFormat,
    apiPathPrefix,
    models,
    timeoutVal,
    maxConcurrent,
    passUnknownOptions,
    awsAccessKeyId,
    awsSecretAccessKey,
    awsRegion,
    awsSessionToken,
    gcpProject,
    gcpLocation,
    serviceAccountJSON,
  ]);
  useEffect(() => {
    if (
      prevInputKeyRef.current !== null &&
      prevInputKeyRef.current !== inputSignature &&
      updateProvider.isError
    ) {
      updateProvider.reset?.();
    }
    // What is saved is what stood there when Save was pressed.
    if (
      prevInputKeyRef.current !== null &&
      prevInputKeyRef.current !== inputSignature
    ) {
      setSaveWaitsForKey(false);
    }
    prevInputKeyRef.current = inputSignature;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [inputSignature]);

  const isAwsAuth = PROVIDER_PRESETS[name]?.authType === "aws";
  const isVertexAuth = PROVIDER_PRESETS[name]?.authType === "gcp";
  // The other formats have no such request, or none with options.
  const canPassUnknownOptions = apiFormat === "openai" || apiFormat === "azure";
  const isSystemOne = isSystemOneFormat(apiFormat);
  // Azure lists catalogue models, not the deployment names a call must use.
  const requiresDeploymentIds = apiFormat === "azure";
  const keyIsOptional = allowsKeylessSystemOne(name, apiFormat, baseUrl);
  const savedKeyMask = useMemo(
    () => maskedKey(provider?.config?.key_hint),
    [provider?.config?.key_hint],
  );
  const hasSavedApiKey =
    isEditMode &&
    !isAwsAuth &&
    !isVertexAuth &&
    (!keyIsOptional ||
      Boolean(
        savedKeyMask ||
          provider?.config?.api_key ||
          provider?.config?.has_api_key,
      ));
  const savedFor = isEditMode ? savedDestination.current : null;
  // Vertex's endpoint is built from the project and location on save.
  const savedVertex = savedFor ? vertexSettingsFromUrl(savedFor.baseUrl) : null;
  const movesStoredKey =
    savedFor !== null &&
    (isVertexAuth
      ? gcpProject.trim() !== savedVertex.project ||
        gcpLocation.trim() !== savedVertex.location
      : comparableBaseUrl(baseUrl) !== comparableBaseUrl(savedFor.baseUrl) ||
        apiFormat !== savedFor.apiFormat);
  const apiKeyBlurError =
    apiKeyTouched && !isEditMode && !keyIsOptional && !apiKey.trim()
      ? "Enter an API key to continue"
      : "";

  const typedKeyRefused =
    refusedLookup !== null &&
    Boolean(apiKey.trim()) &&
    refusedLookup.key === apiKey.trim() &&
    comparableBaseUrl(refusedLookup.url) === comparableBaseUrl(baseUrl) &&
    refusedLookup.format === apiFormat &&
    String(refusedLookup.prefix ?? "").trim() ===
      String(apiPathPrefix ?? "").trim();

  // Auto-fetch when an API key is entered (debounced). Edit mode included: a
  // typed key replaces the stored one, so it has to list models before Save.
  // Skip auto-fetch for AWS providers (Bedrock models must be entered manually)
  useEffect(() => {
    if (!PROVIDER_MODEL_DISCOVERY_ENABLED || isAwsAuth || isVertexAuth) {
      setFetchScheduled(false);
      return;
    }
    // Azure deployments are typed by hand; its catalogue is never offered.
    if (requiresDeploymentIds) {
      setModelOptions([]);
      fetchSeqRef.current += 1;
      setFetchScheduled(false);
      setFetchError("");
      setKeyFetchError("");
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
          setCurrentOmittedCount(snapshot.omitted || 0);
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
    // Don't fetch if base URL is required but empty (azure, custom)
    const preset = PROVIDER_PRESETS[name];
    if (preset && !preset.baseUrl && !baseUrl.trim()) {
      setFetchScheduled(false);
      return;
    }

    // Held from the first keystroke: the debounce is long enough to click in.
    setFetchScheduled(true);
    const timer = setTimeout(() => {
      setFetchScheduled(false);
      doFetchModels({
        providerName: lookupProviderName,
        url: baseUrl,
        key: apiKey.trim(),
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
    isSystemOne,
    requiresDeploymentIds,
  ]);

  // Editing the prefix moves the discovery URL, so the stored-credential
  // listing has to be fetched again. The effect above cannot do it: a blank key
  // in edit mode means "keep the stored one", which returns before any fetch.
  useEffect(() => {
    if (!PROVIDER_MODEL_DISCOVERY_ENABLED || !open || !isEditMode || !provider)
      return;
    if (apiKey.trim() || movesStoredKey) return;
    if (
      isAwsAuth ||
      isVertexAuth ||
      isSystemOne ||
      requiresDeploymentIds ||
      provider.name === "vertex"
    )
      return;
    // null until the hydrating fetch records one, so opening the dialog is not
    // mistaken for a change.
    if (byNameFetchPrefix.current === null) return;
    if (byNameFetchPrefix.current === apiPathPrefix) return;

    const timer = setTimeout(() => {
      doFetchModels({
        providerName: provider.name,
        format: apiFormat,
        prefix: apiPathPrefix,
      });
    }, 600);
    return () => clearTimeout(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    apiPathPrefix,
    apiKey,
    apiFormat,
    movesStoredKey,
    open,
    isEditMode,
    isAwsAuth,
    isVertexAuth,
    isSystemOne,
  ]);

  const resetForm = () => {
    fetchSeqRef.current += 1;
    setModelInput("");
    setPickedDuringInput(false);
    setShowAllModelChips(false);
    const defaultPreset = PROVIDER_PRESETS[addDefaultName];
    setName(addDefaultName);
    setCustomName("custom");
    setBaseUrl(
      defaultPreset?.authType === "aws"
        ? bedrockBaseUrl("us-east-1")
        : defaultPreset?.baseUrl ?? "",
    );
    setApiKey("");
    setApiKeyTouched(false);
    setIsUpdatingKey(false);
    setIsKeyDeleted(false);
    setDeleteKeyConfirmOpen(false);
    setApiFormat(defaultPreset?.apiFormat ?? "openai");
    setApiPathPrefix(defaultPreset?.apiPathPrefix ?? DEFAULT_API_PATH_PREFIX);
    const builtIn = systemOneModelsFor(addDefaultName);
    setModels(builtIn);
    setModelOptions(builtIn);
    hydrationSeqRef.current += 1;
    setSavedModelsPending(false);
    setSavedModelsFailed(false);
    setSavedOmittedCount(0);
    setSavedLoadedCount(0);
    setCurrentOmittedCount(0);
    setSaveOmittedCount(0);
    setFetchError("");
    setKeyFetchError("");
    setRefusedLookup(null);
    setRefusedKeyConfirmOpen(false);
    setSaveWaitsForKey(false);
    setFetchScheduled(false);
    setHasFetched(false);
    setTimeoutVal("");
    setMaxConcurrent("");
    setPassUnknownOptions(false);
    setAwsAccessKeyId("");
    setAwsSecretAccessKey("");
    setAwsRegion("us-east-1");
    setAwsSessionToken("");
    setGcpProject("");
    setGcpLocation("us-central1");
    setServiceAccountJSON("");
    setErrors({});
    setSummaryDismissed(false);
    updateProvider.reset?.();
    setAdvancedExpanded(false);
    setAdvancedFocus(null);
    offeredModels.current = new Set();
    storedKeyResult.current = null;
    byNameFetchPrefix.current = null;
    savedDestination.current = null;
  };

  const closeDialog = () => {
    resetForm();
    onClose();
  };

  const handleClose = () => {
    if (updateProvider.isPending) return;
    closeDialog();
  };

  const handleProviderChange = (newName) => {
    resetForm();
    setName(newName);
    const preset = PROVIDER_PRESETS[newName];
    if (preset) {
      setBaseUrl(
        preset.authType === "aws"
          ? bedrockBaseUrl("us-east-1")
          : preset.baseUrl,
      );
      // Format and endpoint are one preset, not independent defaults.
      setApiFormat(preset.apiFormat);
    }
    setApiPathPrefix(preset?.apiPathPrefix ?? DEFAULT_API_PATH_PREFIX);
    // System One brings its static list; it is never probed. A connected
    // preset is subsequently hydrated by the edit effect instead.
    const builtIn = systemOneModelsFor(newName);
    setModels(builtIn);
    setModelOptions(builtIn);
    offeredModels.current = new Set(builtIn);
  };

  const handleApiFormatChange = (format) => {
    setApiFormat(format);
    const preset = PROVIDER_PRESETS[name];
    // Only an explicit format change selects a new endpoint tuple. Hydrating
    // an existing connection must preserve its saved URL and prefix.
    if (preset?.formatOverrides) {
      const endpoint = preset.formatOverrides[format] || preset;
      setBaseUrl(endpoint.baseUrl);
      setApiPathPrefix(endpoint.apiPathPrefix ?? DEFAULT_API_PATH_PREFIX);
    }
  };

  const handleAwsRegionChange = (region) => {
    setAwsRegion(region);
    setBaseUrl(bedrockBaseUrl(region));
    setErrors((prev) => ({ ...prev, awsRegion: undefined }));
  };

  const addManualModels = (text) => {
    const tokens = splitModelTokens(text);
    if (!tokens.length) return;
    setModels((prev) => Array.from(new Set([...prev, ...tokens])));
    setModelInput("");
    setPickedDuringInput(false);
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

  // The catalog's model IDs for this provider, read only where the deployment
  // offers a model catalog. They are options to pick from, not a listing:
  // Select all, the counts and the typed-model checks still go by the
  // provider's own list.
  const gatewayContext = useContext(GatewayContext);
  const managedOffered = gatewayContext?.managedOffered === true;
  // The longest any request may run on this gateway, when it reports one.
  const cachedConfig = gatewayId
    ? queryClient.getQueryData([GATEWAY_CONFIG_QUERY_KEY, gatewayId])
    : null;
  const maxTimeoutMs = Number(
    maxRequestTimeoutMs ??
      cachedConfig?.gateway?.max_request_timeout_ms ??
      gatewayContext?.gateway?.max_request_timeout_ms,
  );
  const maxTimeoutSeconds =
    maxTimeoutMs > 0 ? Math.floor(maxTimeoutMs / 1000) : null;
  const typedTimeout = parseTimeoutSeconds(timeoutVal);
  const timeoutExceedsMax =
    typedTimeout !== null &&
    maxTimeoutSeconds !== null &&
    typedTimeout > maxTimeoutSeconds;
  const catalogQuery = useManagedCatalog({ enabled: open && managedOffered });
  const knownModelIds = useMemo(
    () =>
      managedOffered && !isSystemOne
        ? knownModelIdsFor(catalogQuery.data, name)
        : [],
    [managedOffered, isSystemOne, catalogQuery.data, name],
  );
  const autocompleteOptions = useMemo(() => {
    if (knownModelIds.length === 0) return pickerOptions;
    const listed = new Set(pickerOptions);
    return [...pickerOptions, ...knownModelIds.filter((m) => !listed.has(m))];
  }, [pickerOptions, knownModelIds]);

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

  const isSearchingModels = modelInput.trim() !== "";
  const selectScope = useMemo(
    () =>
      isSearchingModels
        ? filterModelIds(bulkSelectable, {
            inputValue: modelInput,
            getOptionLabel: (option) => option,
          })
        : bulkSelectable,
    [isSearchingModels, bulkSelectable, modelInput],
  );

  const allSelected =
    selectScope.length > 0 && selectScope.every((m) => models.includes(m));

  const selectButtonLabel = isSearchingModels
    ? `${allSelected ? "Deselect" : "Select"} ${selectScope.length} matching`
    : allSelected
      ? "Deselect all"
      : `Select all ${selectScope.length}`;

  const handleSelectAll = () => {
    if (allSelected && isSearchingModels) {
      const matching = new Set(selectScope);
      setModels((prev) => prev.filter((m) => !matching.has(m)));
    } else if (allSelected) {
      setModels([]);
    } else {
      // Union, not replacement: a tagged model the user picked on purpose, or
      // one restored from the saved config, must survive this.
      setModels((prev) => Array.from(new Set([...prev, ...selectScope])));
    }
    setModelInput("");
    setPickedDuringInput(false);
  };

  // Pending typed text that is not an exact (case-insensitive) match to any
  // listed option and was not left over from picking an option during this
  // search. Using exact match (not substring filtering) ensures unlisted IDs
  // that are prefixes/substrings of listed IDs (e.g. `gpt-4` alongside
  // `gpt-4o`) are committed rather than silently dropped.
  const pendingUnlistedModels = useMemo(() => {
    const trimmed = modelInput.trim();
    if (!trimmed || pickedDuringInput) return [];
    const lowered = trimmed.toLowerCase();
    const exactMatch = autocompleteOptions.some(
      (option) => option.toLowerCase() === lowered,
    );
    return exactMatch ? [] : splitModelTokens(trimmed);
  }, [modelInput, pickedDuringInput, autocompleteOptions]);

  // A model the provider never offered was typed in by hand, overriding an
  // empty listing: the azure and custom presets are probed with a plain
  // `{base_url}/models` a working endpoint need not serve, so an empty list
  // there is no proof the key is bad. Derived, so removing the chip re-arms
  // the gate.
  const manualModels =
    models.some((m) => !offeredModels.current.has(m)) ||
    (PROVIDER_MODEL_DISCOVERY_ENABLED &&
      pendingUnlistedModels.some((m) => !offeredModels.current.has(m)));

  // Replacing the key of a provider that already has models: an address that
  // lists none (many self-hosted ones do not) says nothing about the new key,
  // so its models stand. A lookup answered with a reason still holds Save until
  // models are entered by hand; a refused key is asked about in handleSave.
  const savedModelsStand =
    isEditMode && savedLoadedCount > 0 && models.length > 0 && !keyRefused;

  const validate = (timeoutSeconds) => {
    const newErrors = {};

    if (!name.trim()) {
      newErrors.name = "Provider name is required";
    }
    if (!isEditMode && name === "custom") {
      const nameError = customNameError(
        customName.trim(),
        connectedNames,
        existingProviders,
      );
      if (nameError) newErrors.customName = nameError;
    }

    if (isVertexAuth) {
      if (!/^[a-z][a-z0-9-]{4,62}$/.test(gcpProject.trim())) {
        newErrors.gcpProject = "Enter a valid Google Cloud project ID";
      }
      if (!/^[a-z][a-z0-9-]{1,62}$/.test(gcpLocation.trim())) {
        newErrors.gcpLocation = "Enter a valid Vertex AI location";
      }
      if (!isEditMode && !serviceAccountJSON.trim()) {
        newErrors.serviceAccountJSON = "Paste the Google service-account JSON";
      } else if (movesStoredKey && !serviceAccountJSON.trim()) {
        // The saved key only goes to the project and location it was for.
        newErrors.serviceAccountJSON = REENTER_VERTEX_KEY_FOR_DESTINATION;
      } else if (serviceAccountJSON.trim()) {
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
      if (!awsRegion)
        newErrors.awsRegion = "Choose the AWS region before saving";
      // AWS-specific validation
      if (!isEditMode && !awsAccessKeyId.trim()) {
        newErrors.awsAccessKeyId = "Access key ID is required";
      }
      if (!isEditMode && !awsSecretAccessKey.trim()) {
        newErrors.awsSecretAccessKey = "Secret access key is required";
      }
      // The saved keys only go to the region and format they were saved for.
      if (movesStoredKey && !awsAccessKeyId.trim()) {
        newErrors.awsAccessKeyId = REENTER_AWS_KEYS_FOR_DESTINATION;
      }
      if (movesStoredKey && !awsSecretAccessKey.trim()) {
        newErrors.awsSecretAccessKey = REENTER_AWS_KEYS_FOR_DESTINATION;
      }
    } else {
      // Base URL validation — required for providers without a preset URL
      const preset = PROVIDER_PRESETS[name];
      const needsBaseUrl = !preset || !preset.baseUrl;
      if (needsBaseUrl && !baseUrl.trim()) {
        newErrors.baseUrl =
          "This provider has no preset endpoint — enter its base URL, e.g. https://your-endpoint.com";
      }
      if (baseUrl.trim() && !/^https?:\/\//i.test(baseUrl.trim())) {
        newErrors.baseUrl = `Base URL must start with http:// or https:// (got "${baseUrl.trim()}")`;
      } else if (baseUrl.trim() && !parseProviderBaseUrl(baseUrl)) {
        newErrors.baseUrl =
          "Enter a valid http(s) base URL with a host and valid port";
      }

      // Known vendors require a key; only valid self-hosted System One may omit it.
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

      // Only a listing that came back empty counts, and only until models are
      // entered by hand.
      if (
        !isSystemOne &&
        apiKey.trim() &&
        hasFetched &&
        modelOptions.length === 0 &&
        !manualModels &&
        !savedModelsStand
      ) {
        newErrors.apiKey = KEY_FETCH_FAILED;
      }
    }

    if (timeoutVal.trim() && timeoutSeconds === null) {
      newErrors.timeout = `Timeout must be a whole number of seconds, e.g. 30 or 30s (got "${timeoutVal.trim()}")`;
    } else if (timeoutExceedsMax) {
      newErrors.timeout = `Timeout cannot exceed this gateway's maximum request timeout (${maxTimeoutSeconds}s); got ${timeoutSeconds}s`;
    } else if (
      timeoutSeconds !== null &&
      timeoutSeconds > MAX_PROVIDER_TIMEOUT_SECONDS
    ) {
      newErrors.timeout = `Timeout must be ${MAX_PROVIDER_TIMEOUT_SECONDS}s or less`;
    }

    const maxConcurrentTrimmed = String(maxConcurrent ?? "").trim();
    if (maxConcurrentTrimmed) {
      const parsedMaxConcurrent = Number(maxConcurrentTrimmed);
      if (!Number.isInteger(parsedMaxConcurrent) || parsedMaxConcurrent < 1) {
        newErrors.maxConcurrent = `Max concurrent must be a whole number of at least 1 (got "${maxConcurrentTrimmed}")`;
      }
    }

    setErrors(newErrors);
    setSummaryDismissed(false);
    const advancedError =
      newErrors.baseUrl && optionalBaseUrl
        ? "baseUrl"
        : newErrors.timeout
          ? "timeout"
          : newErrors.maxConcurrent
            ? "maxConcurrent"
            : null;
    if (advancedError) {
      setAdvancedExpanded(true);
      setAdvancedFocus(advancedError);
    }
    return Object.keys(newErrors).length === 0;
  };

  const handleSave = ({
    saveRefusedKey = false,
    keyWasAwaited = false,
  } = {}) => {
    if (
      updateProvider.isPending ||
      disabledExistingProvider ||
      missingConnectedConfig ||
      savedModelsPending ||
      savedModelsFailed
    )
      return;
    const timeoutSeconds = parseTimeoutSeconds(timeoutVal);
    if (!validate(timeoutSeconds)) {
      // scrollTo is missing in jsdom — never throw on a cosmetic scroll.
      contentRef.current?.scrollTo?.({ top: 0, behavior: "smooth" });
      return;
    }
    // The answer about a key typed a moment ago is still on its way. A new
    // provider has no working key to lose, so its save does not wait.
    if (hasSavedApiKey && typedKeyLookupOpen && !keyWasAwaited) {
      setSaveWaitsForKey(true);
      return;
    }
    // A refused key can still be right (one limited to certain calls may not
    // list models), so this asks instead of holding Save.
    if (typedKeyRefused && !saveRefusedKey) {
      setRefusedKeyConfirmOpen(true);
      return;
    }

    const config = withApiPathPrefix(
      { base_url: baseUrl.trim(), api_format: apiFormat },
      apiFormat,
      apiPathPrefix,
    );
    if (isVertexAuth) {
      config.gcp_project = gcpProject.trim();
      config.gcp_location = gcpLocation.trim();
      if (serviceAccountJSON.trim())
        config.service_account_json = serviceAccountJSON;
    } else if (isAwsAuth) {
      if (awsAccessKeyId.trim()) config.aws_access_key_id = awsAccessKeyId;
      if (awsSecretAccessKey.trim())
        config.aws_secret_access_key = awsSecretAccessKey;
      if (awsRegion) config.aws_region = awsRegion;
      if (awsSessionToken.trim()) config.aws_session_token = awsSessionToken;
    } else if (apiKey.trim()) {
      config.api_key = apiKey.trim();
    } else if (isKeyDeleted || movesStoredKey) {
      // Reached only for an endpoint that may be keyless (validate asks for
      // the key otherwise): an empty key clears the saved one, so it is not
      // carried to the new endpoint.
      config.api_key = "";
    }
    // The endpoint replaces these metadata fields even when omitted. Preserve
    // only the represented non-secret settings, never arbitrary saved config.
    if (isEditMode) {
      const saved = provider.config || {};
      if (saved.display_name != null) config.display_name = saved.display_name;
      const savedConnPool = Number(saved.conn_pool_size);
      if (
        saved.conn_pool_size != null &&
        Number.isInteger(savedConnPool) &&
        savedConnPool > 0
      )
        config.conn_pool_size = saved.conn_pool_size;
      const savedWeight = Number(saved.weight);
      if (
        saved.weight != null &&
        Number.isFinite(savedWeight) &&
        savedWeight > 0
      )
        config.weight = saved.weight;
    }
    // Commit a typed unlisted model ID (e.g. a fine-tune or deployment alias)
    // when the user clicks Save without pressing Enter, while ignoring exact
    // matches to listed options and leftover search text after picking an option.
    const pendingManualModels = pendingUnlistedModels;
    const modelsToSave =
      pendingManualModels.length > 0
        ? Array.from(new Set([...models, ...pendingManualModels]))
        : models;
    if (pendingManualModels.length > 0) {
      setModels(modelsToSave);
      setModelInput("");
      setPickedDuringInput(false);
    }
    if (modelsToSave.length > 0) config.models = modelsToSave;
    if (timeoutSeconds !== null) config.default_timeout = timeoutSeconds;
    const maxConcurrentTrimmed = String(maxConcurrent ?? "").trim();
    if (maxConcurrentTrimmed) {
      const parsedMaxConcurrent = Number(maxConcurrentTrimmed);
      if (Number.isInteger(parsedMaxConcurrent) && parsedMaxConcurrent >= 1) {
        config.max_concurrent = parsedMaxConcurrent;
      }
    }
    // Left out is off: a save replaces the setting.
    if (canPassUnknownOptions && passUnknownOptions)
      config.pass_unknown_options = true;

    const providerName =
      !isEditMode && name === "custom" ? customName.trim() : name;
    updateProvider.mutate(
      { gatewayId, name: providerName, config },
      {
        // A save the gateway did not apply never reaches onSuccess:
        // useUpdateProvider reports it once, as a warning, and the dialog
        // stays open with the same sentence in its Alert.
        onSuccess: (result) => {
          const dropped = droppedModelCount(result?.dropped_model_count);
          setSaveOmittedCount(dropped);
          // The write landed, and the re-read that follows can still have
          // failed: a stale screen, not a lost save. Say which.
          // Named as the provider list names it, never by its raw key.
          const label =
            String(config.display_name ?? "").trim() ||
            PROVIDER_PRESETS[providerName]?.label ||
            providerName;
          const saved = isEditMode
            ? `Provider "${label}" updated`
            : `Provider "${label}" added`;
          const omissions = dropped
            ? ` ${dropped} model IDs were omitted for safety.`
            : "";
          if (gatewayConfigRefreshFailed(queryClient)) {
            enqueueSnackbar(
              `${saved}, but the provider list could not be reloaded — refresh the page to see it.${omissions}`,
              { variant: "warning" },
            );
          } else {
            enqueueSnackbar(dropped ? `${saved}.${omissions}` : saved, {
              variant: dropped ? "warning" : "success",
            });
          }
          // A partial model save needs an explicit visible notice, not an
          // unqualified success followed by a closed dialog.
          if (!dropped) closeDialog();
        },
        onError: (err) => {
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

  const modelsLoading =
    savedModelsPending ||
    (PROVIDER_MODEL_DISCOVERY_ENABLED &&
      !isSystemOne &&
      (fetchScheduled || fetchModels.isPending));

  // Once models have been entered by hand, a slow or hanging provider lookup
  // must not keep Save disabled; only initial saved-model hydration still blocks.
  const saveBlockedByModelLookup =
    savedModelsPending || (modelsLoading && !manualModels);

  const canRefreshModels =
    PROVIDER_MODEL_DISCOVERY_ENABLED &&
    !isAwsAuth &&
    !isVertexAuth &&
    !isSystemOne &&
    !requiresDeploymentIds &&
    (Boolean(apiKey.trim()) || (isEditMode && Boolean(provider?.name)));

  const typedKeyLookupOpen =
    canRefreshModels &&
    Boolean(apiKey.trim()) &&
    (fetchScheduled || fetchModels.isPending);

  const handleSaveRef = useRef(handleSave);
  handleSaveRef.current = handleSave;
  useEffect(() => {
    if (!saveWaitsForKey) return undefined;
    const save = () => {
      setSaveWaitsForKey(false);
      handleSaveRef.current({ keyWasAwaited: true });
    };
    if (!typedKeyLookupOpen) {
      save();
      return undefined;
    }
    const timer = setTimeout(save, KEY_ANSWER_WAIT_MS);
    return () => clearTimeout(timer);
  }, [saveWaitsForKey, typedKeyLookupOpen]);

  // A typed key answered with an empty list; hand-entered models lift it, and
  // so do the provider's saved ones unless the key was refused.
  const typedKeyUnverified =
    !isSystemOne && !!keyFetchError && !manualModels && !savedModelsStand;

  // Every saved model is held back (none could be loaded), so an edit may
  // save without models: the request leaves the list out and the server keeps
  // the saved IDs.
  const keepsHeldBackModels =
    isEditMode && savedOmittedCount > 0 && savedLoadedCount === 0;

  // The stored credential's model list failed or came back empty, and no
  // replacement key has been typed: that is no verdict on the key (the
  // provider's upstream may be down), so Save keeps the provider's current
  // models and the failure reads as a warning beside them.
  const storedListFailed =
    isEditMode &&
    !isAwsAuth &&
    !isVertexAuth &&
    !isSystemOne &&
    Boolean(fetchError) &&
    modelOptions.length === 0 &&
    !apiKey.trim() &&
    models.length > 0;

  const savedBaseUrl =
    provider?.config?.base_url ?? provider?.config?.baseUrl ?? "";
  const savedApiFormat =
    provider?.config?.api_format ?? provider?.config?.apiFormat ?? "openai";
  // Keep this guidance limited to the exactly empty key field.
  // Trimming here compares URLs; it never changes a fetch or save payload.
  const showSavedBaseUrlNote =
    PROVIDER_MODEL_DISCOVERY_ENABLED &&
    isEditMode &&
    !isAwsAuth &&
    !isVertexAuth &&
    !isSystemOne &&
    !isSystemOneFormat(savedApiFormat) &&
    apiKey === "" &&
    Boolean(savedBaseUrl.trim()) &&
    Boolean(baseUrl.trim()) &&
    baseUrl.trim() !== savedBaseUrl.trim() &&
    !listsAtDefaultGoogleUrl(name, savedApiFormat) &&
    !listsAtDefaultGoogleUrl(name, apiFormat);

  const preset = PROVIDER_PRESETS[name] || PROVIDER_PRESETS.custom;
  const optionalBaseUrl =
    !isAwsAuth && !isVertexAuth && Boolean(preset.baseUrl);
  const presetEndpoint = preset.formatOverrides?.[apiFormat] || preset;
  const customBaseUrl =
    optionalBaseUrl &&
    Boolean(baseUrl.trim()) &&
    baseUrl.trim() !== presetEndpoint.baseUrl;
  const customConnection =
    customBaseUrl ||
    apiFormat !== preset.apiFormat ||
    (apiFormat === "openai" &&
      apiPathPrefix !==
        (presetEndpoint.apiPathPrefix ?? DEFAULT_API_PATH_PREFIX)) ||
    Boolean(timeoutVal.trim()) ||
    Boolean(maxConcurrent) ||
    (canPassUnknownOptions && passUnknownOptions);
  const timeoutSeconds = parseTimeoutSeconds(timeoutVal);
  // An empty Timeout or Max concurrent reads as the number that gets saved.
  // Never repeat a possibly credentialed URL in the summary. Draft overrides
  // remain in state when the section is hidden.
  const connectionSummary = [
    customConnection ? "Custom settings" : "Default settings",
    ...(optionalBaseUrl
      ? [
          `Base URL: ${customBaseUrl ? "custom" : baseUrl.trim() ? "preset" : "gateway default"}`,
        ]
      : []),
    `API format: ${apiFormatDisplayName(apiFormat)}`,
    ...(apiFormat === "openai"
      ? [`Path prefix: ${apiPathPrefix || "none"}`]
      : []),
    `Timeout: ${timeoutVal.trim() ? (timeoutSeconds === null ? "needs correction" : `${timeoutSeconds}s`) : `${PROVIDER_FIELD_DEFAULTS.timeoutSeconds}s`}`,
    `Concurrency: ${maxConcurrent || PROVIDER_FIELD_DEFAULTS.maxConcurrent}`,
    ...(canPassUnknownOptions && passUnknownOptions
      ? ["All picture and sound options"]
      : []),
  ].join(" · ");

  const baseUrlField = (
    <TextField
      label="Base URL"
      fullWidth
      required={!preset.baseUrl}
      inputRef={(input) => {
        advancedInputRefs.current.baseUrl = input;
      }}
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
          : baseUrl.trim()
            ? undefined
            : "Required — enter your endpoint URL")
      }
    />
  );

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

  const theme = useTheme();
  const activeBrand = providerBrandFor(name, apiFormat);
  const activeBrandSrc = providerBrandSrc(activeBrand, theme.palette.mode);

  return (
    <>
      <ClosableDialog
        open={open}
        onClose={handleClose}
        maxWidth={false}
        PaperProps={{ sx: { maxWidth: 720, ...smallFieldSx } }}
        fullWidth
      >
        {/* MUI names the dialog by this title; the Close button sits outside
          it so the name stays the title alone. */}
        <DialogTitle
          sx={{
            pr: 7,
            display: "flex",
            alignItems: "center",
            gap: 1.25,
            pb: 1.5,
            borderBottom: "1px solid",
            borderColor: "divider",
          }}
        >
          {activeBrandSrc && (
            <LogoMark
              name={PROVIDER_PRESETS[name]?.label || name}
              src={activeBrandSrc}
              size={28}
              framed
              surface={
                !activeBrand?.darkSrc ? theme.palette.common.white : undefined
              }
              initials={activeBrand?.initials}
            />
          )}
          {isEditMode
            ? editTarget
              ? "Edit provider"
              : "Edit existing provider"
            : "Add provider"}
        </DialogTitle>
        <DialogContent
          ref={contentRef}
          onScroll={modelList.fitList}
          sx={{ pt: 2 }}
        >
          <Stack spacing={2.25} mt={0.5}>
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
                      <Typography typography="s1" component="span">
                        <strong>{label}:</strong> {message}
                      </Typography>
                    </li>
                  ))}
                </Box>
              </Alert>
            )}

            {!editTarget && unknownInitialPreset && !name && (
              <Alert severity="warning" data-testid="unknown-preset-alert">
                The &ldquo;{initialPreset}&rdquo; provider preset is not
                available on this deployment. Choose a supported provider below
                or select Custom / Self-hosted.
              </Alert>
            )}

            {!editTarget && disabledExistingProvider && (
              <Alert
                severity="warning"
                data-testid="disabled-provider-collision-alert"
              >
                A turned-off provider named &ldquo;{name}&rdquo; already exists
                with saved settings. Choose another provider or edit the
                existing entry from the list instead of overwriting its key.
              </Alert>
            )}

            {!editTarget && (isEditMode || missingConnectedConfig) && (
              <Alert severity="info">
                {isEditMode
                  ? "Already connected. You are editing the saved connection. Nothing changes until you save; leave credentials blank to keep them."
                  : "Already connected. Close this dialog and edit the existing provider from the list, or choose another provider."}
              </Alert>
            )}

            {/* Direct edits lock the name; Add keeps the picker to choose another provider. */}
            {editTarget ? (
              <TextField
                label="Provider name"
                fullWidth
                required
                value={PROVIDER_PRESETS[name]?.label || name}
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
                helperText={errors.name || <PresetNote preset={preset} />}
                SelectProps={{
                  MenuProps: { PaperProps: { sx: { maxHeight: 420, pt: 0 } } },
                }}
              >
                {PROVIDER_GROUPS.flatMap((group) => [
                  <ListSubheader
                    key={`group-${group.label}`}
                    sx={groupHeadingSx}
                  >
                    {group.label}
                  </ListSubheader>,
                  ...group.ids.map((id) => (
                    <MenuItem key={id} value={id}>
                      {PROVIDER_PRESETS[id].label}
                      {id !== "custom" &&
                        connectedNamesLower.has(id.toLowerCase()) && (
                          <Typography
                            component="span"
                            variant="caption"
                            color="text.secondary"
                            sx={{ ml: 1 }}
                          >
                            Already connected
                          </Typography>
                        )}
                    </MenuItem>
                  )),
                ])}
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
                  helperText={errors.gcpLocation || "For example, us-central1"}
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
                  label="AWS region"
                  select
                  fullWidth
                  required
                  value={awsRegion}
                  onChange={(e) => handleAwsRegionChange(e.target.value)}
                  error={!awsRegion || !!errors.awsRegion}
                  helperText={
                    errors.awsRegion ||
                    (!awsRegion
                      ? "Saved region could not be determined. Choose a region before saving; this will update the Bedrock endpoint."
                      : "Changing the region also changes the Bedrock endpoint.")
                  }
                >
                  {!awsRegion && (
                    <MenuItem value="" disabled>
                      Choose a region
                    </MenuItem>
                  )}
                  {awsRegion &&
                    !AWS_REGIONS.some((r) => r.value === awsRegion) && (
                      <MenuItem value={awsRegion}>{awsRegion}</MenuItem>
                    )}
                  {AWS_REGIONS.map((r) => (
                    <MenuItem key={r.value} value={r.value}>
                      {r.label} ({r.value})
                    </MenuItem>
                  ))}
                </TextField>

                <TextField
                  label="Access key ID"
                  fullWidth
                  required={!isEditMode || movesStoredKey}
                  autoComplete="off"
                  className={AUTH_REPLAY_MASK_CLASS}
                  value={awsAccessKeyId}
                  onChange={(e) => {
                    setAwsAccessKeyId(e.target.value);
                    setErrors((prev) => ({
                      ...prev,
                      awsAccessKeyId: undefined,
                    }));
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
                  label="Secret access key"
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
                  label="Session token (optional)"
                  fullWidth
                  type="password"
                  autoComplete="off"
                  value={awsSessionToken}
                  onChange={(e) => setAwsSessionToken(e.target.value)}
                  placeholder="For temporary credentials only"
                  helperText={
                    isEditMode
                      ? "Leave all credential fields blank to keep the saved credentials. Replacing both AWS keys with a blank session token removes the stored token. For temporary credentials (STS), enter the new token too."
                      : "Only needed for temporary AWS credentials (STS)"
                  }
                />
              </>
            ) : (
              <>
                {!optionalBaseUrl && baseUrlField}

                {hasSavedApiKey &&
                !isUpdatingKey &&
                !isKeyDeleted &&
                !movesStoredKey ? (
                  <Stack spacing={1}>
                    <TextField
                      label="API key"
                      fullWidth
                      type="text"
                      value={savedKeyMask ?? "••••••••"}
                      className={AUTH_REPLAY_MASK_CLASS}
                      InputProps={{
                        readOnly: true,
                      }}
                      inputProps={{
                        "aria-readonly": "true",
                        onCopy: (e) => e.preventDefault(),
                        onCut: (e) => e.preventDefault(),
                        style: {
                          userSelect: "none",
                        },
                      }}
                      error={!!keyFetchError}
                      helperText={
                        keyFetchError ||
                        "Saved API key cannot be edited, revealed, or copied."
                      }
                    />
                    <Stack direction="row" spacing={1}>
                      <Button
                        size="small"
                        variant="outlined"
                        onClick={() => {
                          setIsUpdatingKey(true);
                          setIsKeyDeleted(false);
                          setApiKey("");
                          setErrors((prev) => ({ ...prev, apiKey: undefined }));
                          setKeyFetchError("");
                        }}
                        data-testid="update-provider-key-btn"
                      >
                        Update key
                      </Button>
                      {keyIsOptional && (
                        <Button
                          size="small"
                          variant="outlined"
                          color="error"
                          onClick={() => setDeleteKeyConfirmOpen(true)}
                          data-testid="delete-provider-key-btn"
                        >
                          Delete key
                        </Button>
                      )}
                    </Stack>
                  </Stack>
                ) : (
                  <TextField
                    label="API key"
                    fullWidth
                    required={(!isEditMode || movesStoredKey) && !keyIsOptional}
                    type="password"
                    value={apiKey}
                    onChange={(e) => {
                      setApiKey(e.target.value);
                      if (isKeyDeleted && e.target.value.trim()) {
                        setIsKeyDeleted(false);
                      }
                      setErrors((prev) => ({ ...prev, apiKey: undefined }));
                      // The refetch is debounced; drop the stale verdict now.
                      setKeyFetchError("");
                    }}
                    placeholder={
                      isEditMode && !movesStoredKey
                        ? "Leave blank to keep current key"
                        : preset.keyPlaceholder
                    }
                    onBlur={() => setApiKeyTouched(true)}
                    error={
                      !!errors.apiKey ||
                      !!apiKeyBlurError ||
                      typedKeyUnverified ||
                      typedKeyRefused
                    }
                    helperText={
                      errors.apiKey ||
                      apiKeyBlurError ||
                      keyFetchError ||
                      (typedKeyRefused
                        ? hasSavedApiKey
                          ? KEY_REFUSED_SAVED_KEY_KEPT
                          : KEY_REFUSED
                        : undefined) ||
                      (isKeyDeleted && !apiKey.trim()
                        ? "Saved API key will be removed when you save changes."
                        : undefined) ||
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
                )}
              </>
            )}

            <Box>
              <Stack
                direction="row"
                justifyContent="space-between"
                alignItems="center"
                mb={0.5}
              >
                <Typography typography="s1" color="text.secondary">
                  Models
                  <Typography
                    component="span"
                    typography="s3"
                    role="status"
                    sx={{ ml: 1 }}
                  >
                    {models.length} selected
                  </Typography>
                  {modelsLoading && !canRefreshModels && (
                    <CircularProgress size={14} sx={{ ml: 1 }} />
                  )}
                  {hasFetched && modelOptions.length > 0 && (
                    <Typography
                      component="span"
                      typography="s3"
                      color="text.disabled"
                      sx={{ ml: 1 }}
                    >
                      ({modelOptions.length} available)
                    </Typography>
                  )}
                </Typography>
                <Stack direction="row" spacing={1} alignItems="center">
                  {canRefreshModels && (
                    <Button
                      size="small"
                      variant="outlined"
                      startIcon={
                        modelsLoading ? (
                          <CircularProgress size={14} color="inherit" />
                        ) : (
                          <Iconify icon="solar:refresh-linear" width={14} />
                        )
                      }
                      disabled={modelsLoading}
                      onMouseDown={(e) => e.preventDefault()}
                      onClick={() =>
                        doFetchModels({
                          providerName: lookupProviderName,
                          url: baseUrl.trim(),
                          key: apiKey.trim() || undefined,
                          format: apiFormat,
                          prefix: apiPathPrefix.trim(),
                        })
                      }
                      data-testid="refresh-provider-models-btn"
                    >
                      Refresh models
                    </Button>
                  )}
                  {modelOptions.length > 0 && (
                    <Button
                      size="small"
                      variant="outlined"
                      onMouseDown={(e) => e.preventDefault()}
                      onClick={handleSelectAll}
                      disabled={modelsLoading || selectScope.length === 0}
                    >
                      {selectButtonLabel}
                    </Button>
                  )}
                </Stack>
              </Stack>

              {!PROVIDER_MODEL_DISCOVERY_ENABLED && (
                <Alert severity="info" sx={{ mb: 1 }}>
                  Provider model discovery is disabled, so add model IDs
                  yourself. Adding an ID does not verify access.
                </Alert>
              )}
              {savedModelsFailed && (
                <Alert
                  severity="warning"
                  sx={{ mb: 1 }}
                  action={
                    <Button
                      variant="outlined"
                      color="inherit"
                      onClick={() => loadSavedModels(provider.name)}
                    >
                      Try again
                    </Button>
                  }
                >
                  Saved models could not be loaded, so saving is blocked to
                  avoid replacing routes with a partial list. Trying again
                  doesn&apos;t call the provider.
                </Alert>
              )}
              <Stack
                direction={{ xs: "column", sm: "row" }}
                spacing={1}
                alignItems="flex-start"
                // Flex gap, not child margins, so the button keeps atFieldSx's
                // margin.
                useFlexGap
              >
                <Autocomplete
                  ref={modelFieldRef}
                  multiple
                  freeSolo
                  fullWidth
                  autoSelect={
                    PROVIDER_MODEL_DISCOVERY_ENABLED &&
                    autocompleteOptions.length === 0
                  }
                  inputValue={modelInput}
                  onInputChange={(_, value, reason) => {
                    if (reason !== "reset") {
                      setPickedDuringInput(false);
                      setModelInput(value);
                    }
                  }}
                  onBlur={() => {
                    if (
                      PROVIDER_MODEL_DISCOVERY_ENABLED &&
                      pendingUnlistedModels.length > 0
                    ) {
                      addManualModels(modelInput);
                    }
                  }}
                  onKeyDown={(event) => {
                    const removesHiddenChip =
                      event.key === "Backspace" &&
                      !modelInput &&
                      !showAllModelChips &&
                      models.length > VISIBLE_MODEL_CHIPS;
                    if (removesHiddenChip) {
                      event.defaultMuiPrevented = true;
                      setShowAllModelChips(true);
                    }
                  }}
                  slotProps={modelList.slotProps}
                  ListboxProps={modelList.listboxProps}
                  disableCloseOnSelect
                  size="small"
                  sx={{
                    "&:hover .MuiAutocomplete-input, &.Mui-focused .MuiAutocomplete-input":
                      { minWidth: 30 },
                    ...(showAllModelChips && {
                      "& .MuiAutocomplete-inputRoot": {
                        maxHeight: 160,
                        overflowY: "auto",
                      },
                    }),
                  }}
                  options={autocompleteOptions}
                  value={models}
                  onChange={(_, val, reason) => {
                    if (reason === "selectOption") {
                      setPickedDuringInput(true);
                    }
                    setModels(Array.from(new Set(normalizeModels(val))));
                    if (reason === "createOption" || reason === "blur") {
                      setPickedDuringInput(false);
                      setModelInput("");
                    }
                  }}
                  renderOption={(props, option, { selected }) => (
                    <li {...props} key={option}>
                      <Checkbox
                        size="small"
                        checked={selected}
                        sx={{ mr: 1 }}
                      />
                      <span>{option}</span>
                      {responsesOnly.has(option) && (
                        <EndpointTag label={RESPONSES_ONLY_TAG} />
                      )}
                      {decisionsOnly.has(option) && (
                        <EndpointTag label={DECISIONS_ONLY_TAG} />
                      )}
                    </li>
                  )}
                  renderTags={(value, getTagProps) => {
                    const hiddenCount = showAllModelChips
                      ? 0
                      : Math.max(value.length - VISIBLE_MODEL_CHIPS, 0);
                    const shown = value.slice(0, value.length - hiddenCount);
                    return [
                      ...shown.map((option, index) => (
                        <Chip
                          variant="outlined"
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
                      )),
                      hiddenCount > 0 && (
                        <Chip
                          key="show-all-models"
                          size="small"
                          variant="outlined"
                          label={`+${hiddenCount} more`}
                          onClick={() => setShowAllModelChips(true)}
                        />
                      ),
                      showAllModelChips &&
                        value.length > VISIBLE_MODEL_CHIPS && (
                          <Chip
                            key="show-fewer-models"
                            size="small"
                            variant="outlined"
                            label="Show less"
                            onClick={() => setShowAllModelChips(false)}
                          />
                        ),
                    ];
                  }}
                  renderInput={(params) => (
                    <TextField
                      {...params}
                      label="Model ID"
                      helperText={
                        PROVIDER_MODEL_DISCOVERY_ENABLED &&
                        requiresDeploymentIds
                          ? "Enter the deployment names from your Azure resource, not catalogue model IDs."
                          : undefined
                      }
                      placeholder={
                        modelsLoading
                          ? PROVIDER_MODEL_DISCOVERY_ENABLED
                            ? "Fetching models..."
                            : "Loading saved models..."
                          : PROVIDER_MODEL_DISCOVERY_ENABLED &&
                              requiresDeploymentIds
                            ? "Type or paste Azure deployment names"
                            : modelOptions.length > 0
                              ? "Select models..."
                              : knownModelIds.length > 0
                                ? "Select or type model IDs"
                                : !PROVIDER_MODEL_DISCOVERY_ENABLED ||
                                    isAwsAuth ||
                                    isVertexAuth ||
                                    isSystemOne
                                  ? "Type or paste comma-separated model IDs"
                                  : "Enter API key to load models, or type manually"
                      }
                      onPaste={(e) => {
                        const pasted = e.clipboardData.getData("text");
                        if (!/[,\n]/.test(pasted)) return;
                        e.preventDefault();
                        addManualModels(pasted);
                      }}
                    />
                  )}
                />
                {!PROVIDER_MODEL_DISCOVERY_ENABLED && (
                  <Box
                    sx={{ ...atFieldSx, mt: { xs: 0, sm: FIELD_LABEL_OFFSET } }}
                  >
                    <Button
                      variant="outlined"
                      sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
                      disabled={!modelInput.trim()}
                      onClick={() => addManualModels(modelInput)}
                    >
                      Add model
                    </Button>
                  </Box>
                )}
              </Stack>
              {!PROVIDER_MODEL_DISCOVERY_ENABLED && (
                <Typography
                  typography="s3"
                  color="text.secondary"
                  sx={{ mt: 1, display: "block" }}
                >
                  {preset.modelIdHelp ||
                    "Use exact model IDs from your provider or endpoint documentation."}
                  {" Paste multiple IDs separated by commas or new lines. "}
                  {preset.docsUrl && (
                    <Link
                      color="text.link"
                      href={preset.docsUrl}
                      target="_blank"
                      rel="noopener noreferrer"
                      underline="hover"
                    >
                      Model ID documentation
                    </Link>
                  )}
                </Typography>
              )}
              {omittedModelCount > 0 && (
                <Alert severity="warning" sx={{ mt: 1 }}>
                  {omittedModelCount} model IDs were omitted for safety.
                </Alert>
              )}
              {savedWriteOmittedCount > 0 && (
                <Alert severity="warning" sx={{ mt: 1 }}>
                  Saved with {savedWriteOmittedCount} model IDs omitted for
                  safety. Review the model list before saving again.
                </Alert>
              )}
              {showSavedBaseUrlNote && (
                <Alert severity="info" sx={{ mt: 1 }}>
                  {SAVED_BASE_URL_MODEL_NOTE}
                </Alert>
              )}
              {fetchError && (
                <Alert severity="warning" sx={{ mt: 1 }}>
                  {storedListFailed
                    ? `${asSentence(fetchError)} Save keeps this provider's current models.`
                    : fetchError}
                </Alert>
              )}
              {!isAwsAuth &&
                !isVertexAuth &&
                !requiresDeploymentIds &&
                (PROVIDER_MODEL_DISCOVERY_ENABLED || isSystemOne) && (
                  // Where the options come from — and, when any are tagged, which
                  // endpoint they are served on. AWS and Vertex are left out:
                  // neither is listed live.
                  <Typography
                    typography="s3"
                    color="text.secondary"
                    sx={{ mt: 0.5, display: "block" }}
                  >
                    {isSystemOne
                      ? SYSTEM_ONE_MODELS_HELP
                      : MODEL_LIST_SOURCE_HELP}
                    {responsesOnly.size > 0 ? ` ${RESPONSES_ONLY_HELP}` : ""}
                    {pickerOptions.some((m) => decisionsOnly.has(m))
                      ? ` ${DECISIONS_ONLY_HELP}`
                      : ""}
                  </Typography>
                )}
              {models.length === 0 && !keepsHeldBackModels && (
                // Save is held until a model is picked, so say so here.
                <Typography
                  typography="s3"
                  color="text.secondary"
                  sx={{ mt: 0.5, display: "block" }}
                >
                  Select at least one model to enable{" "}
                  {isEditMode ? "Save changes" : "Add provider"}
                  {modelOptions.length === 0
                    ? PROVIDER_MODEL_DISCOVERY_ENABLED
                      ? " — type a model ID and press Enter to add one manually."
                      : " — enter a model ID, then click Add model or press Enter."
                    : "."}
                </Typography>
              )}
            </Box>

            <Box
              sx={{
                border: 1,
                borderColor: "divider",
                borderRadius: 1.5,
                p: 2,
              }}
            >
              <Button
                id={`${advancedId}-toggle`}
                aria-expanded={advancedExpanded}
                aria-controls={advancedId}
                aria-describedby={`${advancedId}-summary`}
                onClick={() => setAdvancedExpanded((expanded) => !expanded)}
                endIcon={
                  <Iconify
                    icon="solar:alt-arrow-down-linear"
                    width={16}
                    aria-hidden="true"
                    sx={{
                      transform: advancedExpanded ? "rotate(180deg)" : "none",
                      transition: "transform 150ms ease",
                    }}
                  />
                }
                color="inherit"
                sx={{
                  px: 1.25,
                  mx: -1.25,
                  justifyContent: "space-between",
                  width: (theme) => `calc(100% + ${theme.spacing(2.5)})`,
                  textAlign: "left",
                }}
              >
                Advanced connection settings
              </Button>
              <Typography
                id={`${advancedId}-summary`}
                typography="s2"
                color="text.secondary"
                sx={{ overflowWrap: "anywhere" }}
              >
                {connectionSummary}
              </Typography>
              {/* Keep controlled fields mounted: disclosure changes presentation,
                never drafts, validation, discovery or the save payload. */}
              <Box
                id={advancedId}
                role="region"
                aria-labelledby={`${advancedId}-toggle`}
                hidden={!advancedExpanded}
              >
                <Stack spacing={2} sx={{ pt: 2 }}>
                  {optionalBaseUrl && baseUrlField}
                  {(() => {
                    const currentPreset = PROVIDER_PRESETS[name];
                    const visibleFormats = currentPreset?.supportedFormats
                      ?.length
                      ? API_FORMATS.filter((f) =>
                          currentPreset.supportedFormats.includes(f),
                        )
                      : API_FORMATS;
                    const isFiltered =
                      visibleFormats.length < API_FORMATS.length;
                    const isSingleOption = visibleFormats.length === 1;
                    return (
                      <TextField
                        label="API format"
                        select
                        fullWidth
                        value={apiFormat}
                        onChange={(e) => handleApiFormatChange(e.target.value)}
                        disabled={isSingleOption}
                        helperText={
                          isFiltered
                            ? "Restricted to compatible formats for this provider"
                            : undefined
                        }
                      >
                        {visibleFormats.map((f) => (
                          <MenuItem key={f} value={f}>
                            {apiFormatDisplayName(f)}
                          </MenuItem>
                        ))}
                      </TextField>
                    );
                  })()}
                  {apiFormat === "openai" && (
                    <TextField
                      label="API path prefix"
                      fullWidth
                      value={apiPathPrefix}
                      onChange={(e) => setApiPathPrefix(e.target.value)}
                      helperText="Leave blank when the provider endpoint is not versioned, such as Perplexity Sonar."
                    />
                  )}
                  <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
                    <TextField
                      label="Timeout"
                      inputRef={(input) => {
                        advancedInputRefs.current.timeout = input;
                      }}
                      value={timeoutVal}
                      onChange={(e) => {
                        setTimeoutVal(e.target.value);
                        setErrors((prev) => ({ ...prev, timeout: undefined }));
                      }}
                      placeholder={`${PROVIDER_FIELD_DEFAULTS.timeoutSeconds}s`}
                      error={Boolean(errors.timeout) || timeoutExceedsMax}
                      helperText={
                        errors.timeout ||
                        (timeoutExceedsMax &&
                          `Exceeds this gateway's maximum request timeout (${maxTimeoutSeconds}s)`) ||
                        `Seconds; accepts 90 or 90s. An answer that takes longer is stopped. The shortest limit wins: an answer that is not streamed also stops at its model's timeout in Gateway settings > Org config > Routing, 60 s when none is set there, and at this gateway's maximum${maxTimeoutSeconds === null ? "" : ` (${maxTimeoutSeconds} s)`}.`
                      }
                      sx={{ flex: 1 }}
                    />
                    <TextField
                      label="Max concurrent"
                      type="number"
                      inputRef={(input) => {
                        advancedInputRefs.current.maxConcurrent = input;
                      }}
                      inputProps={{ min: 1 }}
                      value={maxConcurrent}
                      onChange={(e) => {
                        setMaxConcurrent(e.target.value);
                        setErrors((prev) => ({
                          ...prev,
                          maxConcurrent: undefined,
                        }));
                      }}
                      placeholder={String(
                        PROVIDER_FIELD_DEFAULTS.maxConcurrent,
                      )}
                      error={!!errors.maxConcurrent}
                      helperText={errors.maxConcurrent}
                      sx={{ flex: 1 }}
                    />
                  </Stack>
                  {canPassUnknownOptions && (
                    <Box>
                      <SwitchComponent
                        label="Send all picture and sound options"
                        labelPlacement="end"
                        checked={passUnknownOptions}
                        onChange={(e) =>
                          setPassUnknownOptions(e.target.checked)
                        }
                        inputProps={{
                          "aria-describedby": `${advancedId}-options`,
                        }}
                      />
                      <Typography
                        id={`${advancedId}-options`}
                        typography="s3"
                        color="text.secondary"
                        sx={{ display: "block" }}
                      >
                        {PASS_UNKNOWN_OPTIONS_HELP}
                      </Typography>
                    </Box>
                  )}
                </Stack>
              </Box>
            </Box>

            {updateProvider.isError && (
              <Alert severity="error">
                {updateProvider.error?.message ||
                  (isEditMode
                    ? "Failed to update provider"
                    : "Failed to add provider")}
              </Alert>
            )}
          </Stack>
          <Box {...modelList.spacerProps} />
        </DialogContent>
        <DialogActions
          sx={{
            px: 3,
            py: 1.75,
            borderTop: "1px solid",
            borderColor: "divider",
          }}
        >
          <Button
            variant="text"
            color="inherit"
            onClick={handleClose}
            disabled={updateProvider.isPending}
          >
            Cancel
          </Button>
          {/* Held for the states a click could never get past. Each is explained
            on its own field, and each has a way out — pick or type a model, or
            enter a key that lists them. */}
          <Button
            variant="contained"
            color="primary"
            onClick={() => handleSave()}
            disabled={
              !name.trim() ||
              disabledExistingProvider ||
              missingConnectedConfig ||
              (isAwsAuth && !awsRegion) ||
              updateProvider.isPending ||
              saveWaitsForKey ||
              saveBlockedByModelLookup ||
              savedModelsFailed ||
              typedKeyUnverified ||
              (models.length === 0 &&
                (!PROVIDER_MODEL_DISCOVERY_ENABLED ||
                  pendingUnlistedModels.length === 0) &&
                !keepsHeldBackModels)
            }
          >
            {saveBlockedByModelLookup
              ? "Loading models..."
              : saveWaitsForKey
                ? "Checking the key..."
                : updateProvider.isPending
                  ? isEditMode
                    ? "Saving..."
                    : "Adding..."
                  : isEditMode
                    ? "Save changes"
                    : "Add provider"}
          </Button>
        </DialogActions>
      </ClosableDialog>
      <ConfirmDialog
        open={deleteKeyConfirmOpen}
        onClose={() => setDeleteKeyConfirmOpen(false)}
        onConfirm={() => {
          setDeleteKeyConfirmOpen(false);
          setIsKeyDeleted(true);
          setIsUpdatingKey(false);
          setApiKey("");
          setErrors((prev) => ({ ...prev, apiKey: undefined }));
          setKeyFetchError("");
        }}
        title="Delete saved API key?"
        message="This removes the saved API key when you save changes. You can enter a new key before saving."
        confirmLabel="Delete key"
        confirmColor="error"
      />
      <ConfirmDialog
        open={refusedKeyConfirmOpen}
        onClose={() => setRefusedKeyConfirmOpen(false)}
        onConfirm={() => {
          // Its button can still be pressed while the question closes.
          if (!refusedKeyConfirmOpen) return;
          setRefusedKeyConfirmOpen(false);
          handleSave({ saveRefusedKey: true });
        }}
        title={
          hasSavedApiKey
            ? "Replace the saved key with a refused one?"
            : "Save a key the provider refused?"
        }
        message={
          hasSavedApiKey
            ? "The provider refused the new key when its models were looked up. If the key is wrong, every request to this provider fails once you save, and the key saved now cannot be brought back."
            : "The provider refused this key when its models were looked up. If the key is wrong, every request to this provider fails."
        }
        confirmLabel="Save this key anyway"
        cancelLabel="Go back"
        confirmColor="error"
      >
        <DialogContentText sx={{ mt: 1.5 }}>
          Save it only if you know that it works, for example a key that is
          limited to certain calls and may not list models.
        </DialogContentText>
      </ConfirmDialog>
    </>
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
  initialPreset: PropTypes.string,
  maxRequestTimeoutMs: PropTypes.number,
  existingNames: PropTypes.arrayOf(PropTypes.string),
  existingProviders: PropTypes.objectOf(PropTypes.object),
};

export default AddProviderDialog;
