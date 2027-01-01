import { formatFreshness } from "../utils/eventTime";

const modelsText = (n) => `${n} ${n === 1 ? "model" : "models"}`;

/** Whether the first model list of a new account is still on its way. */
export const isFindingModels = (account) => account?.models_sync === "pending";

/**
 * "16 models · checked 4 min ago" for an account, with the last error as its
 * `detail`; null when its models are not known.
 */
export function accountModelsLine(account) {
  if (isFindingModels(account)) return { text: "Finding models…", detail: "" };
  if (!Array.isArray(account?.models)) return null;
  const checked = formatFreshness(account.last_models_sync_at).replace(
    /^Updated /,
    "checked ",
  );
  const text = modelsText(account.models.length);
  return {
    text: checked ? `${text} · ${checked}` : text,
    detail: account.last_models_sync_error
      ? `The last check failed: ${account.last_models_sync_error}`
      : "",
  };
}

const because = (part) => (part?.error ? `: ${part.error}` : "");
const FAILED = new Set(["failed", "error"]);

/**
 * The toast for a refreshed account. Each part has its own result, and a part
 * that failed is named: a refresh never reads as whole when it was not.
 */
export function refreshAccountToast(res) {
  const { credentials, models, usage } = res || {};
  if (credentials === "reauth_required") {
    return {
      message: "This account's sign-in has ended. Reconnect it.",
      variant: "error",
    };
  }
  if (models?.status === "skipped" && usage?.status === "skipped") {
    return {
      message: "This account is paused, so nothing was checked.",
      variant: "info",
    };
  }
  const problems = [];
  if (FAILED.has(credentials)) {
    problems.push("the sign-in could not be renewed");
  }
  const done = [];
  if (models?.status === "ok") {
    done.push(
      Number.isInteger(models.count) ? modelsText(models.count) : "models",
    );
  } else if (models?.status === "pending") {
    done.push("still finding models");
  } else if (models?.status === "static") {
    done.push("default model list, as this provider has none to check");
  } else if (models?.status === "unconfirmed") {
    problems.push(
      "the provider listed far fewer models, so the earlier list stays until the next check",
    );
  } else if (FAILED.has(models?.status)) {
    problems.push(`models could not be checked${because(models)}`);
  }
  if (usage?.status === "ok") done.push("limits up to date");
  else if (FAILED.has(usage?.status)) {
    problems.push(`limits could not be checked${because(usage)}`);
  }

  const good = done.length ? `Refreshed: ${done.join(", ")}` : "";
  const bad = problems.join("; ");
  if (!bad) return { message: good || "Refreshed", variant: "success" };
  if (good) return { message: `${good}. But ${bad}`, variant: "warning" };
  return {
    message: bad.charAt(0).toUpperCase() + bad.slice(1),
    variant: "error",
  };
}
