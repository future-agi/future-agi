// API Calls > Response path: add-api-column/ and rerun-operation/ currently
// store the API column's config without a response path and keep the full
// response in the cell. Omit response_path unless explicitly enabled.

/** True when the backend applies a response path. */
export const responsePathOffered = (enabled = false) => Boolean(enabled);

/** The API column config to send: without response_path when not offered. */
export function apiCallConfigOf(config, enabled = false) {
  if (!config || typeof config !== "object" || responsePathOffered(enabled))
    return config;
  // eslint-disable-next-line no-unused-vars
  const { response_path, ...rest } = config;
  return rest;
}

/** The form values to send (config without response_path when not offered). */
export const apiCallFormOf = (values, enabled = false) =>
  values && typeof values === "object"
    ? { ...values, config: apiCallConfigOf(values.config, enabled) }
    : values;
