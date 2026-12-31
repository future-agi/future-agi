import { describe, expect, it } from "vitest";

import { accountModelsLine, refreshAccountToast } from "../accountRefresh";

const ok = { status: "ok" };

describe("refreshAccountToast", () => {
  it.each([
    [
      "everything",
      { credentials: "ok", models: { status: "ok", count: 16 }, usage: ok },
      "Refreshed: 16 models, limits up to date",
      "success",
    ],
    [
      "one model, and a provider without limits",
      { models: { status: "ok", count: 1 }, usage: { status: "unsupported" } },
      "Refreshed: 1 model",
      "success",
    ],
    [
      "limits failed",
      {
        models: { status: "ok", count: 16 },
        usage: { status: "failed", error: "HTTP 429" },
      },
      "Refreshed: 16 models. But limits could not be checked: HTTP 429",
      "warning",
    ],
    [
      "models failed",
      { models: { status: "failed" }, usage: ok },
      "Refreshed: limits up to date. But models could not be checked",
      "warning",
    ],
    [
      "both failed",
      { models: { status: "failed" }, usage: { status: "failed" } },
      "Models could not be checked; limits could not be checked",
      "error",
    ],
    [
      "a much shorter model list",
      { models: { status: "unconfirmed", count: 2 }, usage: ok },
      "Refreshed: limits up to date. But the provider listed far fewer models, so the earlier list stays until the next check",
      "warning",
    ],
    [
      "a provider without a model list",
      { credentials: "renewed", models: { status: "static" }, usage: ok },
      "Refreshed: default model list, as this provider has none to check, limits up to date",
      "success",
    ],
    [
      "paused",
      { models: { status: "skipped" }, usage: { status: "skipped" } },
      "This account is paused, so nothing was checked.",
      "info",
    ],
    [
      "sign-in ended",
      { credentials: "reauth_required", models: { status: "failed" } },
      "This account's sign-in has ended. Reconnect it.",
      "error",
    ],
  ])("%s", (_name, res, message, variant) => {
    expect(refreshAccountToast(res)).toEqual({ message, variant });
  });
});

describe("accountModelsLine", () => {
  const ago = (min) => new Date(Date.now() - min * 60_000).toISOString();

  it("counts the models and says when they were checked", () => {
    expect(
      accountModelsLine({
        models: ["a", "b"],
        last_models_sync_at: ago(4),
        last_models_sync_error: "HTTP 401",
      }),
    ).toEqual({
      text: "2 models · checked 4 min ago",
      detail: "The last check failed: HTTP 401",
    });
  });

  it("claims no check that is not known", () => {
    expect(accountModelsLine({ models: ["a"] }).text).toBe("1 model");
    expect(accountModelsLine({})).toBeNull();
  });

  it("does not show the fallback list while the models are being found", () => {
    expect(
      accountModelsLine({ models: ["a", "b"], models_sync: "pending" }).text,
    ).toBe("Finding models…");
  });
});
