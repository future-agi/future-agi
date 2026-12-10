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

export const requirementDetail = (item) =>
  item?.status === "missing" && item.message
    ? item.message
    : purposeLabel(item?.purpose);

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
