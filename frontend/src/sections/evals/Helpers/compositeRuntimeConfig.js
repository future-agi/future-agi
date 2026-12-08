export function buildCompositeRuntimeConfig({
  config = {},
  codeParams = {},
} = {}) {
  const runtimeConfig =
    config && typeof config === "object" ? { ...config } : {};
  const existingParams =
    runtimeConfig.params && typeof runtimeConfig.params === "object"
      ? runtimeConfig.params
      : {};
  const explicitParams =
    codeParams && typeof codeParams === "object" ? codeParams : {};

  const mergedParams = {
    ...existingParams,
    ...explicitParams,
  };

  if (Object.keys(mergedParams).length > 0) {
    runtimeConfig.params = mergedParams;
  } else {
    delete runtimeConfig.params;
  }

  return runtimeConfig;
}

const CHILD_RUN_CONFIG_KEYS = [
  "model",
  "pass_threshold",
  "error_localizer_enabled",
  "check_internet",
  "agent_mode",
  "summary",
  "tools",
  "knowledge_bases",
  "data_injection",
];

const camelizeKey = (key) =>
  key.replace(/_([a-z])/g, (_, char) => char.toUpperCase());

const readRunConfigKey = (source, nested, key) => {
  const camelKey = camelizeKey(key);
  return (
    source[key] ?? source[camelKey] ?? nested[key] ?? nested[camelKey] ?? null
  );
};

const isEmptyCollection = (value) => {
  if (Array.isArray(value)) return value.length === 0;
  return typeof value === "object" && Object.keys(value).length === 0;
};

export function buildCompositeChildRunConfig(evalMeta) {
  const source = evalMeta || {};
  const rawNested = source.config?.run_config ?? source.config?.runConfig;
  const nested =
    rawNested && typeof rawNested === "object" && !Array.isArray(rawNested)
      ? rawNested
      : {};

  const runConfig = {};
  for (const key of CHILD_RUN_CONFIG_KEYS) {
    const value = readRunConfigKey(source, nested, key);
    if (value === undefined || value === null) continue;
    if (typeof value === "object" && isEmptyCollection(value)) continue;
    if (key === "error_localizer_enabled" && value !== true) continue;
    runConfig[key] = value;
  }

  return runConfig;
}

export function buildCompositeChildConfigs(children = []) {
  return (children || []).reduce((acc, child) => {
    const childId = child?.child_id || child?.id;
    if (!childId) return acc;

    const existingConfig =
      child?.config && typeof child.config === "object" ? child.config : {};
    const params =
      child?.params && typeof child.params === "object"
        ? child.params
        : existingConfig?.params;
    const nextConfig = { ...existingConfig };

    if (
      params &&
      typeof params === "object" &&
      Object.keys(params).length > 0
    ) {
      nextConfig.params = params;
    }

    if (Object.keys(nextConfig).length > 0) {
      acc[childId] = nextConfig;
    }

    return acc;
  }, {});
}

/**
 * The whole composite edit the page sends, from Save or before a Test. It
 * carries every child's pin (null for none): the server reads a child list
 * sent without its pins as "no pins" and clears them.
 */
export function buildCompositeUpdatePayload({
  name,
  description,
  aggregationEnabled,
  aggregationFunction,
  childAxis,
  children = [],
  weights = {},
} = {}) {
  const list = children || [];
  // Only the weights of the children still in the list.
  const childWeights = {};
  list.forEach((child) => {
    const weight = weights?.[child.child_id];
    if (weight != null) childWeights[child.child_id] = weight;
  });
  return {
    name: name?.trim() || undefined,
    description,
    aggregation_enabled: aggregationEnabled,
    aggregation_function: aggregationFunction,
    composite_child_axis: childAxis || undefined,
    child_template_ids: list.map((child) => child.child_id),
    child_configs: buildCompositeChildConfigs(list),
    child_weights: Object.keys(childWeights).length > 0 ? childWeights : null,
    child_pinned_versions: Object.fromEntries(
      list.map((child) => [child.child_id, child.pinned_version_id ?? null]),
    ),
  };
}

/**
 * A composite version's children as the form holds them. Each keeps its pin
 * and its own config, so restoring a version and saving it keeps both.
 */
export function compositeChildrenOfSnapshot(children, liveChildren) {
  // A snapshot holds no type or version number: they come from the live
  // child, the number only while its pin is the same version.
  const live = new Map((liveChildren || []).map((c) => [c.child_id, c]));
  return (children || []).map((child) => {
    const now = live.get(child.child_id);
    const pinnedVersionId = child.pinned_version_id ?? null;
    return {
      child_id: child.child_id,
      child_name: child.child_name,
      order: child.order,
      weight: child.weight ?? 1.0,
      config:
        child.config && typeof child.config === "object" ? child.config : {},
      pinned_version_id: pinnedVersionId,
      eval_type: child.eval_type ?? now?.eval_type,
      pinned_version_number:
        child.pinned_version_number ??
        (pinnedVersionId && now?.pinned_version_id === pinnedVersionId
          ? now.pinned_version_number ?? null
          : null),
    };
  });
}
