// Pure helpers for the T29 Environment Catalogue URL state, filter chips,
// one-line card metadata, and OpenReward/GitHub link validation.

export const CATALOGUE_VIEW_VALUE = "worlds";

export const CATALOGUE_PAGE_SIZE = 60;

export const DEFAULT_SORT = "most_used";

export const CATALOGUE_SORT_OPTIONS = [
  { value: "most_used", label: "Most used" },
  { value: "name", label: "Name" },
  { value: "tasks", label: "Most tasks" },
  { value: "recent", label: "Recently added" },
];

export const CATALOGUE_FILTER_SPECS = [
  { key: "agent_type", label: "Agent type", allLabel: "All agent types" },
  { key: "task_type", label: "Task type", allLabel: "All task types" },
  { key: "category", label: "Category", allLabel: "All categories" },
  { key: "support", label: "Support", allLabel: "All support" },
  { key: "split", label: "Split", allLabel: "All splits" },
  { key: "source", label: "Source", allLabel: "All sources" },
  { key: "ecosystem", label: "Ecosystem", allLabel: "All ecosystems" },
  { key: "release", label: "Release", allLabel: "All releases" },
];

export const CATALOGUE_FILTER_KEYS = [
  "q",
  "agent_type",
  "task_type",
  "category",
  "support",
  "split",
  "source",
  "ecosystem",
  "release",
  "sort",
  "page",
];

export const CATALOGUE_OVERLAY_KEYS = ["entry", "import", "import_id"];

const FILTER_KEY_SET = new Set(CATALOGUE_FILTER_KEYS);
const OVERLAY_KEY_SET = new Set(CATALOGUE_OVERLAY_KEYS);
const SORT_VALUES = new Set(CATALOGUE_SORT_OPTIONS.map((o) => o.value));

export const ACTIVE_ACQUISITION_STATES = new Set([
  "materializing",
  "certifying",
  "checking_parity",
  "locking",
]);

export const PAUSED_BENCHMARK_IMPORT_STATES = new Set([
  "configured",
  "parity_passed",
  "parity_failed",
]);

export function isAcquisitionRunning(acquisition) {
  return Boolean(
    acquisition &&
      ACTIVE_ACQUISITION_STATES.has(acquisition.state) &&
      !acquisition.stale,
  );
}

export function isAcquisitionFailedOrStale(acquisition) {
  return Boolean(
    acquisition && (acquisition.state === "failed" || acquisition.stale),
  );
}

export function isAcquisitionPausedImport(acquisition) {
  return Boolean(
    acquisition &&
      acquisition.kind === "benchmark_import" &&
      PAUSED_BENCHMARK_IMPORT_STATES.has(acquisition.state) &&
      !acquisition.stale,
  );
}

export function resolvePrimaryAction(entry) {
  if (!entry) return "request";
  if (entry.primary_action) return entry.primary_action;
  if (entry.can_run) return "use";
  if (entry.can_prepare && !entry.byo_only) return "prepare";
  if (entry.byo_only) return "byo_cli";
  return "request";
}

export function benchmarkIdForEntry(entry) {
  if (!entry) return null;
  if (typeof entry.benchmark_id === "string" && entry.benchmark_id.trim()) {
    return entry.benchmark_id.trim();
  }
  const fromRelease = entry.release?.benchmark_release?.benchmark_id;
  if (typeof fromRelease === "string" && fromRelease.trim()) {
    return fromRelease.trim();
  }
  if (
    typeof entry.entry_key === "string" &&
    entry.entry_key.startsWith("public_benchmark:")
  ) {
    return entry.entry_key.slice("public_benchmark:".length) || null;
  }
  return null;
}

const DEFAULT_POLL_SECONDS = 4;
const MIN_POLL_SECONDS = 2;
const MAX_POLL_SECONDS = 30;

export function resolvePollDelayMs(result, fallbackMs) {
  const rawSeconds = result?.poll_after_seconds;
  if (typeof rawSeconds === "number" && Number.isFinite(rawSeconds)) {
    const clampedSeconds = Math.min(
      MAX_POLL_SECONDS,
      Math.max(MIN_POLL_SECONDS, rawSeconds),
    );
    return clampedSeconds * 1000;
  }
  return typeof fallbackMs === "number" &&
    Number.isFinite(fallbackMs) &&
    fallbackMs > 0
    ? fallbackMs
    : DEFAULT_POLL_SECONDS * 1000;
}

export function resolveCataloguePollInterval(query) {
  const entries = query?.state?.data?.results;
  if (!Array.isArray(entries)) return false;
  const running = entries.filter((entry) =>
    isAcquisitionRunning(entry?.acquisition),
  );
  if (running.length === 0) return false;
  const seconds = running
    .map((entry) => entry.acquisition?.poll_after_seconds)
    .filter((value) => typeof value === "number" && Number.isFinite(value));
  const minSeconds =
    seconds.length > 0 ? Math.min(...seconds) : DEFAULT_POLL_SECONDS;
  return (
    Math.min(MAX_POLL_SECONDS, Math.max(MIN_POLL_SECONDS, minSeconds)) * 1000
  );
}

export function canAddHubEntryToWorkspace(
  entry,
  privateRegistryEnabled = false,
) {
  if (!entry?.hub_handle || !entry?.hub_name) return false;
  if (entry.primary_action === "add") return true;
  if (!entry.can_fork) return false;
  const isUpstreamOrCommunity =
    entry.hub_handle === "upstream" ||
    entry.source_kind === CATALOGUE_SOURCE_KIND.COMMUNITY ||
    entry.source_kind === CATALOGUE_SOURCE_KIND.OPEN_ENVIRONMENTS;
  return privateRegistryEnabled === true || isUpstreamOrCommunity;
}

export const SPLIT_LABELS = {
  train: "Train",
  validation: "Validation",
  test: "Test",
};

export const CATALOGUE_SOURCE_KIND = Object.freeze({
  FUTUREAGI: "futureagi",
  PUBLIC_BENCHMARK: "public_benchmark",
  OPEN_ENVIRONMENTS: "open_environments",
  ORGANIZATION: "organization",
  COMMUNITY: "community",
});

export const FALLBACK_LABELS = {
  agent_type: {
    voice: "Voice",
    chat: "Chat",
    coding: "Coding",
    browser: "Browser",
    mcp: "MCP",
  },
  support: {
    ready_to_run: "Ready to run",
    checks_pending: "Checks pending",
    discovered_unsupported: "Discovered · Unsupported",
  },
  split: SPLIT_LABELS,
  source: {
    [CATALOGUE_SOURCE_KIND.FUTUREAGI]: "Future AGI",
    [CATALOGUE_SOURCE_KIND.PUBLIC_BENCHMARK]: "Public benchmark",
    [CATALOGUE_SOURCE_KIND.OPEN_ENVIRONMENTS]: "Open environments",
    [CATALOGUE_SOURCE_KIND.ORGANIZATION]: "Organization",
    [CATALOGUE_SOURCE_KIND.COMMUNITY]: "Community",
  },
  ecosystem: {
    harbor: "Harbor",
    mimo: "MiMo",
    nemo_gym: "NeMo Gym",
    verifiers: "Verifiers",
    skyrl_verl: "SkyRL / verl",
  },
  release: {
    locked: "Locked release",
    preview: "Preview",
    unreleased: "Unreleased",
  },
};

const SORT_LABEL_BY_VALUE = Object.fromEntries(
  CATALOGUE_SORT_OPTIONS.map((option) => [option.value, option.label]),
);

const humanizeValue = (value) =>
  String(value || "")
    .replace(/[_-]+/g, " ")
    .replace(/^\w/, (c) => c.toUpperCase());

export function formatSplitLabel(split) {
  return SPLIT_LABELS[split] || humanizeValue(split);
}

export function labelForFilterValue(key, value, facets = {}) {
  if (!value || value === "all") return "";
  if (key === "sort") {
    return SORT_LABEL_BY_VALUE[value] || humanizeValue(value);
  }
  const options = facets?.[key];
  if (Array.isArray(options)) {
    const match = options.find((opt) => opt.value === value);
    if (match?.label) return match.label;
  }
  return FALLBACK_LABELS[key]?.[value] || humanizeValue(value);
}

/** Reads catalogue filters, sort, search query, and page from URLSearchParams. */
export function readCatalogueParams(searchParams) {
  const params =
    searchParams instanceof URLSearchParams
      ? searchParams
      : new URLSearchParams(searchParams || "");
  const rawSort = params.get("sort") || DEFAULT_SORT;
  const rawPage = Number.parseInt(params.get("page") || "1", 10);
  const page = Number.isFinite(rawPage) && rawPage >= 1 ? rawPage : 1;
  return {
    q: params.get("q") || "",
    agent_type: params.get("agent_type") || "all",
    task_type: params.get("task_type") || "all",
    category: params.get("category") || "all",
    support: params.get("support") || "all",
    split: params.get("split") || "all",
    source: params.get("source") || "all",
    ecosystem: params.get("ecosystem") || "all",
    release: params.get("release") || "all",
    sort: SORT_VALUES.has(rawSort) ? rawSort : DEFAULT_SORT,
    page,
  };
}

/** Reads catalogue overlay params (`entry`, `import`, `import_id`) from URLSearchParams. */
export function readCatalogueOverlayParams(searchParams) {
  const params =
    searchParams instanceof URLSearchParams
      ? searchParams
      : new URLSearchParams(searchParams || "");
  return {
    entry: params.get("entry") || "",
    import: params.get("import") || "",
    import_id: params.get("import_id") || "",
  };
}

/**
 * Updates only catalogue keys in URLSearchParams while losslessly preserving
 * all unknown query parameters. Omits `"all"`, empty values, default sort, and page 1.
 * Resets `page` back to 1 whenever any filter, search, or sort changes without an explicit page.
 */
export function writeCatalogueParams(currentParams, patch = {}) {
  const next = new URLSearchParams(currentParams || "");
  let filterOrSearchChanged = false;
  const hasExplicitPage = Object.prototype.hasOwnProperty.call(patch, "page");

  Object.entries(patch).forEach(([key, value]) => {
    if (OVERLAY_KEY_SET.has(key)) {
      const trimmed = typeof value === "string" ? value.trim() : value;
      if (!trimmed) next.delete(key);
      else next.set(key, String(trimmed));
      return;
    }
    if (!FILTER_KEY_SET.has(key)) return;
    if (key === "page") {
      const parsed = Number.parseInt(String(value ?? ""), 10);
      if (!Number.isFinite(parsed) || parsed <= 1) next.delete("page");
      else next.set("page", String(parsed));
      return;
    }
    filterOrSearchChanged = true;
    if (key === "q") {
      if (!value || !String(value).trim()) next.delete("q");
      else next.set("q", String(value));
      return;
    }
    if (key === "sort") {
      if (!value || value === DEFAULT_SORT || !SORT_VALUES.has(value)) {
        next.delete("sort");
      } else {
        next.set("sort", value);
      }
      return;
    }
    if (!value || value === "all") next.delete(key);
    else next.set(key, String(value));
  });

  if (filterOrSearchChanged && !hasExplicitPage) {
    next.delete("page");
  }
  return next;
}

/** Removes all catalogue filter/search/sort params while preserving view and unknown params. */
export function clearCatalogueFilters(currentParams) {
  const next = new URLSearchParams(currentParams || "");
  CATALOGUE_FILTER_KEYS.forEach((key) => next.delete(key));
  return next;
}

/** Leaves the catalogue view while preserving unknown query params. */
export function exitCatalogueParams(currentParams) {
  const next = clearCatalogueFilters(currentParams);
  CATALOGUE_OVERLAY_KEYS.forEach((key) => next.delete(key));
  next.delete("view");
  next.delete("from");
  return next;
}

/** Builds removable chip descriptors for every active non-default filter and search query. */
export function buildActiveFilterChips(filters, facets = {}) {
  const chips = [];
  const trimmedQuery = String(filters?.q || "").trim();
  if (trimmedQuery) {
    chips.push({ key: "q", label: "Search", valueLabel: trimmedQuery });
  }
  CATALOGUE_FILTER_SPECS.forEach((spec) => {
    const value = filters?.[spec.key];
    if (value && value !== "all") {
      chips.push({
        key: spec.key,
        label: spec.label,
        valueLabel: labelForFilterValue(spec.key, value, facets),
      });
    }
  });
  return chips;
}

const HUB_REF_META_SOURCES = new Set([
  CATALOGUE_SOURCE_KIND.ORGANIZATION,
  CATALOGUE_SOURCE_KIND.COMMUNITY,
]);

/**
 * Formats the card's single-line metadata: Hub ref (for Organization/Community
 * entries), tasks, splits, and RL access. Never claims task counts or splits
 * that were not read.
 */
export function formatCardMetaLine(entry) {
  if (!entry) return "";
  const parts = [];
  const hubRef =
    typeof entry.hub_ref === "string" ? entry.hub_ref.trim() : "";
  if (hubRef && HUB_REF_META_SOURCES.has(entry.source_kind)) {
    parts.push(hubRef);
  }
  if (
    typeof entry.backed_task_count === "number" &&
    typeof entry.upstream_total_tasks === "number" &&
    entry.upstream_total_tasks > 0 &&
    entry.backed_task_count < entry.upstream_total_tasks
  ) {
    parts.push(
      `${entry.backed_task_count.toLocaleString("en-US")} of ${entry.upstream_total_tasks.toLocaleString("en-US")} upstream`,
    );
  } else if (typeof entry.backed_task_count === "number") {
    parts.push(
      `${entry.backed_task_count.toLocaleString("en-US")} ${entry.backed_task_count === 1 ? "task" : "tasks"}`,
    );
  } else if (typeof entry.tasks_count === "number") {
    parts.push(
      `${entry.tasks_count} ${entry.tasks_count === 1 ? "task" : "tasks"}`,
    );
  }
  if (Array.isArray(entry.splits) && entry.splits.length > 0) {
    parts.push(entry.splits.map(formatSplitLabel).join(" / "));
  }
  if (entry.rl_access_label) {
    parts.push(entry.rl_access_label);
  }
  return parts.join(" · ");
}

const OPENREWARD_HOSTS = new Set(["openreward.ai", "www.openreward.ai"]);
const GITHUB_HOSTS = new Set(["github.com", "www.github.com"]);
const HUGGINGFACE_HOSTS = new Set(["huggingface.co", "www.huggingface.co"]);
const HUGGINGFACE_KINDS = new Set(["datasets", "spaces"]);
const GITHUB_RESERVED_OWNERS = new Set([
  "about",
  "contact",
  "enterprise",
  "explore",
  "features",
  "issues",
  "join",
  "login",
  "marketplace",
  "notifications",
  "orgs",
  "pricing",
  "pulls",
  "search",
  "security",
  "settings",
  "signup",
  "site",
  "sponsors",
  "topics",
  "trending",
]);
const OPENREWARD_RESERVED_PATHS = new Set([
  "about",
  "docs",
  "login",
  "pricing",
  "settings",
  "signup",
]);
const GITHUB_SEGMENT_RE = /^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,99})$/;
const OPENREWARD_SEGMENT_RE = /^[A-Za-z0-9](?:[A-Za-z0-9._-]{0,127})$/;
const SCHEME_RE = /^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//;
const SCHEMELESS_ALLOWED_HOST_RE =
  /^(?:www\.)?(?:github\.com|openreward\.ai|huggingface\.co)(?:\/|$)/i;

const hasControlOrWhitespace = (value) => {
  for (let index = 0; index < value.length; index += 1) {
    const code = value.charCodeAt(index);
    if (code <= 0x20 || code === 0x7f) return true;
  }
  return false;
};

const extractRawPath = (candidate) => {
  const afterScheme = candidate.replace(SCHEME_RE, "");
  const slashIndex = afterScheme.indexOf("/");
  if (slashIndex === -1) return "";
  const pathAndRest = afterScheme.slice(slashIndex);
  const stopIndex = pathAndRest.search(/[?#]/);
  return stopIndex === -1 ? pathAndRest : pathAndRest.slice(0, stopIndex);
};

/**
 * Strict client-side validation mirroring the backend's OpenReward & GitHub URL check.
 * Rejects backslashes, control chars, and raw `.` / `..` segments BEFORE `new URL(...)`,
 * and returns the un-normalized `submitUrl` so WHATWG URL parsing never strips traversal tokens.
 */
export function validateOpenEnvironmentLink(raw) {
  const trimmed = String(raw || "").trim();
  if (!trimmed) {
    return {
      ok: false,
      reason: "Enter an OpenReward or GitHub https:// link.",
    };
  }

  const candidate =
    !SCHEME_RE.test(trimmed) && SCHEMELESS_ALLOWED_HOST_RE.test(trimmed)
      ? `https://${trimmed}`
      : trimmed;

  if (candidate.length > 1024) {
    return {
      ok: false,
      reason: "Link must be 1024 characters or fewer.",
    };
  }

  if (candidate.includes("\\") || hasControlOrWhitespace(candidate)) {
    return {
      ok: false,
      reason:
        "Link must be a valid https:// URL without spaces or control characters.",
    };
  }

  if (SCHEME_RE.test(candidate)) {
    const rawPathParts = extractRawPath(candidate).split("/");
    if (rawPathParts.some((part) => part === "." || part === "..")) {
      return {
        ok: false,
        reason: "Link path must not contain relative traversal segments.",
      };
    }
  }

  let parsed;
  try {
    parsed = new URL(candidate);
  } catch {
    return {
      ok: false,
      reason: "Only https:// links to OpenReward or GitHub are supported.",
    };
  }

  if (parsed.protocol !== "https:") {
    return {
      ok: false,
      reason: "Only https:// links to OpenReward or GitHub are supported.",
    };
  }

  if (parsed.username || parsed.password) {
    return {
      ok: false,
      reason: "Link must not contain embedded credentials.",
    };
  }

  if (parsed.port && parsed.port !== "443") {
    return {
      ok: false,
      reason: "Link must use the standard HTTPS port.",
    };
  }

  const host = parsed.hostname.toLowerCase().replace(/\.+$/, "");
  const segments = parsed.pathname.split("/").filter(Boolean);

  if (OPENREWARD_HOSTS.has(host)) {
    if (
      segments.length < 1 ||
      OPENREWARD_RESERVED_PATHS.has(segments[0].toLowerCase()) ||
      segments.some(
        (seg) => !OPENREWARD_SEGMENT_RE.test(seg) || seg === "." || seg === "..",
      )
    ) {
      return {
        ok: false,
        reason:
          "Link must point to a specific GitHub repository (github.com/owner/repo) or OpenReward environment.",
      };
    }
    return { ok: true, submitUrl: candidate };
  }

  if (GITHUB_HOSTS.has(host)) {
    if (segments.length < 2) {
      return {
        ok: false,
        reason:
          "Link must point to a specific GitHub repository (github.com/owner/repo) or OpenReward environment.",
      };
    }
    const owner = segments[0];
    const repo = segments[1].replace(/\.git$/i, "");
    if (
      !GITHUB_SEGMENT_RE.test(owner) ||
      !GITHUB_SEGMENT_RE.test(repo) ||
      owner === "." ||
      owner === ".." ||
      repo === "." ||
      repo === ".." ||
      GITHUB_RESERVED_OWNERS.has(owner.toLowerCase())
    ) {
      return {
        ok: false,
        reason:
          "Link must point to a specific GitHub repository (github.com/owner/repo) or OpenReward environment.",
      };
    }
    return { ok: true, submitUrl: candidate };
  }

  if (HUGGINGFACE_HOSTS.has(host)) {
    if (segments.length < 3 || !HUGGINGFACE_KINDS.has(segments[0].toLowerCase())) {
      return {
        ok: false,
        reason:
          "Link must point to a specific Hugging Face dataset (huggingface.co/datasets/owner/repo) or Space (huggingface.co/spaces/owner/repo).",
      };
    }
    const owner = segments[1];
    const repo = segments[2].replace(/\.git$/i, "");
    if (
      !GITHUB_SEGMENT_RE.test(owner) ||
      !GITHUB_SEGMENT_RE.test(repo) ||
      owner === "." ||
      owner === ".." ||
      repo === "." ||
      repo === ".."
    ) {
      return {
        ok: false,
        reason:
          "Link must point to a specific Hugging Face dataset (huggingface.co/datasets/owner/repo) or Space (huggingface.co/spaces/owner/repo).",
      };
    }
    return { ok: true, submitUrl: candidate };
  }

  return {
    ok: false,
    reason:
      "Only OpenReward (openreward.ai) and GitHub (github.com) environment links are supported.",
  };
}
