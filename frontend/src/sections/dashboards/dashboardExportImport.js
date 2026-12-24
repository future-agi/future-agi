export const DASHBOARD_EXPORT_SCHEMA_VERSION = 1;
export const DASHBOARD_IMPORT_MAX_WIDGETS = 100;

const isPlainObject = (value) =>
  Boolean(value) && typeof value === "object" && !Array.isArray(value);

export function buildDashboardExportFilename(name) {
  const slug = String(name || "")
    .trim()
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, "-")
    .replace(/^-+|-+$/g, "")
    .slice(0, 80);
  return `${slug || "dashboard"}.json`;
}

export function downloadDashboardJson(exportPayload, fallbackName = "") {
  const filename = buildDashboardExportFilename(
    exportPayload?.dashboard?.name || fallbackName,
  );
  const serialized = `${JSON.stringify(exportPayload, null, 2)}\n`;
  const blob = new Blob([serialized], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  document.body.appendChild(link);
  try {
    link.click();
  } finally {
    document.body.removeChild(link);
    URL.revokeObjectURL(url);
  }
  return filename;
}

export function parseAndValidateDashboardImportJson(rawText) {
  const trimmed = String(rawText || "").trim();
  if (!trimmed) {
    return {
      ok: false,
      error: "Paste or upload a dashboard JSON file to import.",
    };
  }

  let parsed;
  try {
    parsed = JSON.parse(trimmed);
  } catch {
    return {
      ok: false,
      error: "Invalid JSON. Check the file syntax and try again.",
    };
  }

  if (!isPlainObject(parsed)) {
    return {
      ok: false,
      error: "Dashboard JSON must be an object.",
    };
  }

  if (parsed.schema_version !== DASHBOARD_EXPORT_SCHEMA_VERSION) {
    return {
      ok: false,
      error: `Unsupported or missing schema_version. Expected ${DASHBOARD_EXPORT_SCHEMA_VERSION}.`,
    };
  }

  if (!isPlainObject(parsed.dashboard)) {
    return {
      ok: false,
      error: "Dashboard JSON must include a dashboard object.",
    };
  }

  const dashboardName =
    typeof parsed.dashboard.name === "string"
      ? parsed.dashboard.name.trim()
      : "";
  if (!dashboardName) {
    return {
      ok: false,
      error: "Dashboard JSON must include a non-empty dashboard.name.",
    };
  }

  const widgets = parsed.dashboard.widgets ?? [];
  if (!Array.isArray(widgets)) {
    return {
      ok: false,
      error: "dashboard.widgets must be an array.",
    };
  }

  if (widgets.length > DASHBOARD_IMPORT_MAX_WIDGETS) {
    return {
      ok: false,
      error: `A dashboard import may contain at most ${DASHBOARD_IMPORT_MAX_WIDGETS} widgets.`,
    };
  }

  for (let i = 0; i < widgets.length; i += 1) {
    const widget = widgets[i];
    if (
      !isPlainObject(widget) ||
      typeof widget.name !== "string" ||
      !widget.name.trim()
    ) {
      return {
        ok: false,
        error: `Widget at index ${i} must be an object with a non-empty name.`,
      };
    }
  }

  return {
    ok: true,
    payload: parsed,
    summary: {
      name: dashboardName,
      description:
        typeof parsed.dashboard.description === "string"
          ? parsed.dashboard.description.trim()
          : "",
      widgetCount: widgets.length,
      schemaVersion: parsed.schema_version,
    },
  };
}

function flattenValidationErrors(errors) {
  if (!errors) return "";
  if (typeof errors === "string") return errors;
  if (Array.isArray(errors)) {
    return errors
      .map((item) => flattenValidationErrors(item))
      .filter(Boolean)
      .join("; ");
  }
  if (isPlainObject(errors)) {
    return Object.entries(errors)
      .map(([key, val]) => {
        const msg = flattenValidationErrors(val);
        return msg ? `${key}: ${msg}` : "";
      })
      .filter(Boolean)
      .join("; ");
  }
  return "";
}

export function extractDashboardImportErrorMessage(err) {
  const data = err?.response?.data;
  const fieldErrors = flattenValidationErrors(
    data?.errors || data?.result?.errors || err?.errors,
  );
  if (fieldErrors) return fieldErrors;
  if (typeof data?.message === "string" && data.message.trim()) {
    return data.message.trim();
  }
  if (typeof data?.detail === "string" && data.detail.trim()) {
    return data.detail.trim();
  }
  if (typeof err?.message === "string" && err.message.trim()) {
    return err.message.trim();
  }
  return "Failed to import dashboard.";
}
