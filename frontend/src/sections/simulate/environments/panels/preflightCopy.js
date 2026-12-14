import { humanizeId } from "src/sections/agent-playground/connect/frameworkLabels";

const PURPOSE_LABELS = {
  target_provider: "Key for the agent's provider",
  simulator_provider: "Key for the simulator",
  api_key: "API key",
};

const SHOWN_NAMES = 3;

export const DISABLED_FALLBACK = "Finish the checks above to continue";

const isId = (value) => /^[a-z0-9]+(?:_[a-z0-9]+)*$/.test(String(value ?? ""));

export const purposeLabel = (purpose) =>
  PURPOSE_LABELS[purpose] ||
  (isId(purpose) ? humanizeId(purpose) : purpose || "");

export const rejectedDetail = (label) =>
  `${label || "The provider"} rejected this key. Paste a new value.`;

export const requirementDetail = (item, rejectedBy) => {
  const name = item?.environment_name;
  if (name && rejectedBy?.[name] !== undefined) {
    return rejectedDetail(rejectedBy[name]);
  }
  if (item?.status === "missing" && item.message) return item.message;
  const purpose = purposeLabel(item?.purpose);
  return item?.required === false ? `${purpose} (optional)` : purpose;
};

export const missingRequiredNames = (result) => [
  ...new Set(
    (result?.credentials?.requirements || [])
      .filter(
        (item) =>
          item?.required && item.status === "missing" && item.environment_name,
      )
      .map((item) => String(item.environment_name)),
  ),
];

export const missingKeysHint = (names) => {
  if (!names?.length) return null;
  const shown = names.slice(0, SHOWN_NAMES).join(", ");
  const more =
    names.length > SHOWN_NAMES ? ` +${names.length - SHOWN_NAMES} more` : "";
  return `Add the required keys to connect and build: ${shown}${more}`;
};

export const unmetChoices = (result) =>
  (result?.credentials?.credential_choices || []).filter(
    (choice) => choice && !choice.satisfied && choice.options?.length,
  );

export const choiceKeysHint = (choice) =>
  `Add at least one of ${(choice?.options || [])
    .map((option) => option.join(" + "))
    .join(" or ")} to connect and build`;

export const rejectedKeysHint = (rejectedBy) => {
  const names = Object.keys(rejectedBy || {});
  if (!names.length) return null;
  const byLabel = new Map();
  names.forEach((name) => {
    const label = rejectedBy[name] || "The provider";
    byLabel.set(label, [...(byLabel.get(label) || []), name]);
  });
  const said = [...byLabel]
    .map(([label, rejected]) => `${label} rejected ${rejected.join(", ")}.`)
    .join(" ");
  return `${said} ${names.length === 1 ? "Paste a new value." : "Paste new values."}`;
};

export const failedKeysHint = (probes) => {
  if (!probes?.length) return null;
  const said = [
    ...new Set(
      probes.map((probe) => {
        const text = String(
          probe.message ||
            `${probe.label || "The provider"} couldn't check ${(probe.aliases || []).join(", ")}`,
        ).trim();
        return text.endsWith(".") ? text : `${text}.`;
      }),
    ),
  ].join(" ");
  return `${said} Fix the value and run preflight again.`;
};

export const keysNotCheckedText = (names) =>
  `Keys not checked${names?.length ? `: ${names.join(", ")}` : ""}. We couldn't verify them with the provider. You can still continue.`;

export const ENV_ACTION_LABELS = {
  paste: "Paste .env",
  upload: "Upload .env",
  credentialFile: "Upload credential file",
  add: "Add a value",
};

const envActions = (withCredentialFile) => {
  const labels = [
    ENV_ACTION_LABELS.paste,
    ENV_ACTION_LABELS.upload,
    ...(withCredentialFile ? [ENV_ACTION_LABELS.credentialFile] : []),
  ];
  return `${labels.join(", ")} or ${ENV_ACTION_LABELS.add}`;
};

export const envValuesNote = ({ found, withCredentialFile }) =>
  found
    ? `We found these keys in your agent's code. If your agent needs other keys to run, add them with ${envActions(withCredentialFile)}.`
    : `We didn't find any keys in your agent's code. If your agent needs keys to run, add them with ${envActions(withCredentialFile)}.`;

export const LIVEKIT_NAME = /^LIVEKIT_/;

export const livekitValuesNote =
  "Your agent's code connects to a LiveKit server, so it reads the LIVEKIT values below. They point at the LiveKit server your agent joins, not where the agent is hosted. For LiveKit Cloud, find them in your project's Settings. For a local dev server, use ws://localhost:7880, devkey and secret.";

export const NAME_FIRST_REASON =
  "Name the agent, then preflight checks it and its values.";
