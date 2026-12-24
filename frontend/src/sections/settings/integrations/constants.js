import { CAPABILITY } from "src/hooks/useCapabilities";
import { storageChoice } from "./utils";

export const DEFAULT_LANGFUSE_HOST = "https://cloud.langfuse.com";

export const SYNC_INTERVALS = [
  { value: 60, label: "Every minute" },
  { value: 120, label: "Every 2 minutes" },
  { value: 300, label: "Every 5 minutes" },
  { value: 600, label: "Every 10 minutes" },
  { value: 900, label: "Every 15 minutes" },
  { value: 1800, label: "Every 30 minutes" },
];

// Platforms that use custom credential forms (not public_key/secret_key)
export const CUSTOM_CREDENTIAL_PLATFORMS = [
  "datadog",
  "posthog",
  "pagerduty",
  "mixpanel",
  "cloud_storage",
  "message_queue",
  "linear",
];

// Platforms that skip the project mapping step
export const SKIP_PROJECT_MAPPING_PLATFORMS = [
  "datadog",
  "posthog",
  "mixpanel",
  "cloud_storage",
  "message_queue",
  "linear",
];

// Platforms that export AI Gateway request logs (integrations/temporal/activities.py
// EXPORT_PLATFORMS). Their first sync exports the last 24 hours, or from the
// date chosen, and each sync after it the request logs that arrived since.
export const EXPORT_PLATFORMS = [
  "datadog",
  "posthog",
  "mixpanel",
  "cloud_storage",
  "message_queue",
];

// Platforms that skip sync settings (no polling / backfill — action-only integrations)
export const SKIP_SYNC_SETTINGS_PLATFORMS = ["linear", "slack", "github"];

export const INSTALL_FLOWS = {
  slack: {
    label: "Slack",
    urlField: "authorization_url",
    connected: "Slack workspace connected successfully.",
    manageText:
      "Reconnect to renew Slack access, or disconnect to stop Error Feed notifications using this workspace.",
  },
  github: {
    label: "GitHub",
    urlField: "install_url",
    connected: "GitHub connected successfully.",
    manageText:
      "Shared across all workspaces in this organization. Reconnect to change which repositories the GitHub App can read, or disconnect to remove it from this organization.",
  },
};

export const GITHUB_INSTALL_OUTCOMES = {
  connected: { severity: "success", text: INSTALL_FLOWS.github.connected },
  requested: {
    severity: "info",
    text: "An owner of the GitHub organization has to approve the install. Once they approve it, GitHub connects here on its own.",
  },
  already_connected: {
    severity: "warning",
    text: "This organization is already connected to another GitHub account. Disconnect it first.",
  },
  error: {
    severity: "error",
    text: "Could not connect GitHub. Please try again.",
  },
};

export const DATADOG_SITES = [
  { value: "us1", label: "US1 (datadoghq.com)", domain: "datadoghq.com" },
  {
    value: "us3",
    label: "US3 (us3.datadoghq.com)",
    domain: "us3.datadoghq.com",
  },
  {
    value: "us5",
    label: "US5 (us5.datadoghq.com)",
    domain: "us5.datadoghq.com",
  },
  { value: "eu1", label: "EU1 (datadoghq.eu)", domain: "datadoghq.eu" },
  {
    value: "ap1",
    label: "AP1 (ap1.datadoghq.com)",
    domain: "ap1.datadoghq.com",
  },
  {
    value: "us1-fed",
    label: "US1-FED (ddog-gov.com)",
    domain: "ddog-gov.com",
  },
];

export const PLATFORMS = [
  {
    id: "langfuse",
    name: "Langfuse",
    description: "Open-source LLM observability platform",
    wizardDescription: "Import traces, spans, and scores from Langfuse",
    logo: "/assets/icons/integrations/langfuse.svg",
    available: true,
  },
  {
    id: "datadog",
    name: "Datadog",
    description: "AI Gateway request logs and metrics",
    wizardDescription: "Export AI Gateway request logs and metrics to Datadog",
    logo: "/assets/icons/integrations/datadog.svg",
    available: true,
  },
  {
    id: "posthog",
    name: "PostHog",
    description: "AI Gateway request logs as PostHog events",
    wizardDescription: "Export AI Gateway request logs to PostHog as events",
    logo: "/assets/icons/integrations/posthog.svg",
    available: true,
  },
  {
    id: "pagerduty",
    name: "PagerDuty",
    description: "Incident management and on-call alerting",
    wizardDescription: "Route AI Gateway alerts to PagerDuty incidents",
    logo: "/assets/icons/integrations/pagerduty.svg",
    available: true,
  },
  {
    id: "mixpanel",
    name: "Mixpanel",
    description: "AI Gateway request logs as Mixpanel events",
    wizardDescription: "Export AI Gateway request logs to Mixpanel as events",
    logo: "/assets/icons/integrations/mixpanel.svg",
    available: true,
  },
  {
    id: "cloud_storage",
    name: "Cloud Storage",
    description: "S3, Azure Blob, or GCS log archival",
    wizardDescription: "Archive AI Gateway request logs in cloud object storage",
    logo: "/assets/icons/integrations/cloud-storage.svg",
    available: true,
  },
  {
    id: "message_queue",
    name: "Message Queue",
    description: "SQS or Pub/Sub real-time log streaming",
    wizardDescription: "Publish request logs to a message queue",
    logo: "/assets/icons/integrations/message-queue.svg",
    available: true,
  },
  {
    id: "slack",
    name: "Slack",
    description: "Send Error Feed alerts to a Slack channel",
    wizardDescription: "Connect a Slack workspace for Error Feed alerts",
    logo: null,
    icon: "simple-icons:slack",
    // eslint-disable-next-line no-restricted-syntax -- ds: brand (Slack)
    iconColor: "#E01E5A",
    available: true,
  },
  {
    id: "github",
    name: "GitHub",
    description:
      "Build environments from private repositories (shared across workspaces)",
    wizardDescription: "Install the GitHub App on your repositories",
    logo: null,
    icon: "eva:github-fill",
    available: true,
  },
  {
    id: "linear",
    name: "Linear",
    description: "Issue tracking for Error Feed clusters",
    wizardDescription: "Create Linear issues from Error Feed clusters",
    logo: null,
    icon: "simple-icons:linear",
    // eslint-disable-next-line no-restricted-syntax -- ds: brand (Linear)
    iconColor: "#5E6AD2",
    available: true,
  },
];

// Destinations withheld from the Add Integration flow, because the server can't
// deliver to them yet. PagerDuty: no export or alert path sends to a PagerDuty
// connection (the request-log export skips the platform). Azure Blob: the server
// does not install azure-storage-blob, so connecting one always fails. Add an ID
// back to the flow once the backend supports it.
export const UNLISTED_DESTINATIONS = ["pagerduty", "cloud_storage/azure_blob"];

export const LANGFUSE_IMPORT_CAPABILITY = "langfuse_import";

export const LANGFUSE_UNSUPPORTED_NOTICE =
  "Langfuse trace import is not enabled on this deployment. Send traces directly with the OpenTelemetry / Future AGI SDK exporter instead.";

export const isLangfuseImportSupported = (runtimeCapability) => {
  if (typeof runtimeCapability === "boolean") {
    return runtimeCapability;
  }
  const feature =
    runtimeCapability?.features?.[LANGFUSE_IMPORT_CAPABILITY] ??
    runtimeCapability?.[LANGFUSE_IMPORT_CAPABILITY];
  if (typeof feature?.allowed === "boolean") {
    return feature.allowed;
  }
  if (typeof runtimeCapability?.allowed === "boolean") {
    return runtimeCapability.allowed;
  }
  if (typeof runtimeCapability?.supported === "boolean") {
    return runtimeCapability.supported;
  }
  return false;
};

export const isDestinationListed = (platform, subPlatform) =>
  !UNLISTED_DESTINATIONS.includes(platform) &&
  !(
    subPlatform && UNLISTED_DESTINATIONS.includes(`${platform}/${subPlatform}`)
  );

// The platforms the page grid and the wizard can offer.
export const LISTED_PLATFORMS = PLATFORMS.filter((platform) =>
  isDestinationListed(platform.id),
);

// A platform whose one use is a feature the deployment may not allow is
// offered only where the deployment's capabilities allow that feature:
// Linear issues are created from Error Feed clusters.
export const PLATFORM_CAPABILITY = { linear: CAPABILITY.ERROR_FEED };

// The listed platforms a deployment offers, given which capabilities it allows.
export const offeredPlatforms = (isAllowed) =>
  LISTED_PLATFORMS.filter((platform) => {
    const capability = PLATFORM_CAPABILITY[platform.id];
    return !capability || isAllowed(capability);
  });

// The name a new connection gets: its storage or queue choice, or its platform.
const SUB_PLATFORM_NAMES = {
  s3: "Amazon S3",
  azure_blob: "Azure Blob",
  gcs: "Google Cloud Storage",
  sqs: "Amazon SQS",
  pubsub: "Google Pub/Sub",
};
export const connectionName = (platform, credentials) =>
  SUB_PLATFORM_NAMES[credentials?.sub_platform] ||
  PLATFORMS.find((p) => p.id === platform)?.name ||
  platform;

// The credentials an export's Edit dialog replaces, by the key its
// credentials step stores them under (the backend's EDITABLE_CREDENTIALS in
// futureagi/integrations/views/integration_connection.py). They are checked
// with the platform before they are saved. Reconnecting a connection whose
// saved credentials cannot be read takes each of them again, except one with
// an `optional` note, which says what leaving it blank does, as the
// credentials step does.
export const EDITABLE_CREDENTIALS = {
  datadog: [{ key: "api_key", label: "API Key", secret: true }],
  posthog: [{ key: "api_key", label: "Project API Key", secret: true }],
  mixpanel: [
    { key: "project_token", label: "Project Token", secret: true },
    {
      key: "api_secret",
      label: "API Secret",
      secret: true,
      optional:
        "Optional. With the API secret, request logs go to Mixpanel's /import API, which also accepts logs older than 5 days; without it, to /track, which accepts the last 5 days.",
    },
  ],
  cloud_storage: [
    { key: "access_key_id", label: "Access Key ID", secret: false },
    { key: "secret_access_key", label: "Secret Access Key", secret: true },
  ],
};

// What a connection whose saved credentials cannot be read (the API's
// credentials_unreadable) says on its card and its page.
export const UNREADABLE_CREDENTIALS =
  "This connection's saved credentials can't be read. Reconnect it to use it again.";

// Whether Edit reconnects a connection whose saved credentials cannot be
// read: the credentials it takes are only keys, entered again, and the rest
// of what it stored is read back from where it delivers (a Datadog site's API
// host, an S3 bucket). The backend's RECONNECT_CREDENTIALS and
// settings_from_destination decide the same. Any other connection is removed
// and added again.
export const reconnectsInEdit = (connection) => {
  const hostUrl = connection?.host_url || connection?.hostUrl || "";
  switch (connection?.platform) {
    case "langfuse":
    case "posthog":
    case "mixpanel":
      return true;
    case "datadog":
      return DATADOG_SITES.some(
        ({ domain }) => hostUrl === `https://api.${domain}`,
      );
    case "cloud_storage":
      return storageChoice(connection) === "s3";
    default:
      return false;
  }
};

export const platformName = (platform) =>
  PLATFORMS.find((p) => p.id === platform)?.name || platform;
