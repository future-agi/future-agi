const isObject = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

// Match the backend resolver: legacy snapshots use only the first list entry;
// malformed snapshots/configurations do not supply version settings.
export function promptVersionConfiguration(snapshot) {
  const first = Array.isArray(snapshot) ? snapshot[0] : snapshot;
  const configuration = isObject(first) ? first.configuration : null;
  return isObject(configuration) ? configuration : {};
}

// Extract the saved model entry from a prompt version's snapshot configuration.
export function promptVersionModel(snapshot) {
  const configuration = promptVersionConfiguration(snapshot);
  const rawModel = configuration.model;
  const value =
    typeof rawModel === "string"
      ? rawModel.trim()
      : isObject(rawModel) && typeof rawModel.value === "string"
        ? rawModel.value.trim()
        : isObject(rawModel) && typeof rawModel.model_name === "string"
          ? rawModel.model_name.trim()
          : "";
  if (!value) return null;
  const detail = isObject(configuration.model_detail)
    ? configuration.model_detail
    : isObject(configuration.modelDetail)
      ? configuration.modelDetail
      : null;
  const rawProviders =
    typeof detail?.providers === "string"
      ? detail.providers
      : typeof configuration.providers === "string"
        ? configuration.providers
        : "";
  const providers =
    rawProviders && rawProviders !== "unknown" ? rawProviders : "";
  const logoUrl =
    typeof detail?.logo_url === "string"
      ? detail.logo_url
      : typeof detail?.logoUrl === "string"
        ? detail.logoUrl
        : "";
  return {
    value,
    providers,
    logoUrl,
    ...(detail ? { modelDetail: detail } : {}),
  };
}
