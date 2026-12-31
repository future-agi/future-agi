import { describe, expect, it } from "vitest";
import {
  DEFAULT_SORT,
  buildActiveFilterChips,
  clearCatalogueFilters,
  exitCatalogueParams,
  formatCardMetaLine,
  readCatalogueOverlayParams,
  readCatalogueParams,
  validateOpenEnvironmentLink,
  writeCatalogueParams,
} from "../catalogueParams";

describe("catalogueParams URL state", () => {
  it("reads defaults cleanly when URL has no catalogue params", () => {
    const state = readCatalogueParams(new URLSearchParams("?foo=bar"));
    expect(state).toEqual({
      q: "",
      agent_type: "all",
      task_type: "all",
      category: "all",
      support: "all",
      split: "all",
      source: "all",
      ecosystem: "all",
      release: "all",
      sort: DEFAULT_SORT,
      page: 1,
    });
  });

  it("round-trips catalogue filters losslessly while preserving unknown params", () => {
    const initial = new URLSearchParams("?foo=bar&view=worlds&utm_source=docs");
    const updated = writeCatalogueParams(initial, {
      q: "flight",
      agent_type: "chat",
      task_type: "customer_support",
      source: "open_environments",
      sort: "tasks",
    });

    expect(updated.get("foo")).toBe("bar");
    expect(updated.get("utm_source")).toBe("docs");
    expect(updated.get("view")).toBe("worlds");
    expect(readCatalogueParams(updated)).toMatchObject({
      q: "flight",
      agent_type: "chat",
      task_type: "customer_support",
      source: "open_environments",
      sort: "tasks",
    });

    const resetSortAndType = writeCatalogueParams(updated, {
      agent_type: "all",
      sort: "most_used",
    });
    expect(resetSortAndType.has("agent_type")).toBe(false);
    expect(resetSortAndType.has("sort")).toBe(false);
    expect(resetSortAndType.get("foo")).toBe("bar");
    expect(resetSortAndType.get("utm_source")).toBe("docs");
  });

  it("clears only catalogue filters while preserving view and unknown params", () => {
    const params = new URLSearchParams(
      "?foo=bar&view=worlds&source=public_benchmark&split=test&q=tau",
    );
    const cleared = clearCatalogueFilters(params);
    expect(cleared.get("foo")).toBe("bar");
    expect(cleared.get("view")).toBe("worlds");
    expect(cleared.has("source")).toBe(false);
    expect(cleared.has("split")).toBe(false);
    expect(cleared.has("q")).toBe(false);
  });

  it("supports ecosystem filter, page round-trip, and resets page to 1 when filters change", () => {
    const initial = new URLSearchParams("?view=worlds&utm=1&page=3");
    expect(readCatalogueParams(initial).page).toBe(3);

    const onPage4 = writeCatalogueParams(initial, { page: 4 });
    expect(onPage4.get("page")).toBe("4");
    expect(onPage4.get("utm")).toBe("1");

    const filtered = writeCatalogueParams(onPage4, { ecosystem: "harbor" });
    expect(filtered.get("ecosystem")).toBe("harbor");
    expect(filtered.has("page")).toBe(false);
    expect(readCatalogueParams(filtered)).toMatchObject({
      ecosystem: "harbor",
      page: 1,
    });

    const cleared = clearCatalogueFilters(
      new URLSearchParams("?view=worlds&ecosystem=harbor&page=2&keep=yes"),
    );
    expect(cleared.has("ecosystem")).toBe(false);
    expect(cleared.has("page")).toBe(false);
    expect(cleared.get("keep")).toBe("yes");
  });

  it("exits catalogue removing view, from, overlay params, and filters while keeping unknown params", () => {
    const params = new URLSearchParams(
      "?foo=bar&tab=my-environments&view=worlds&from=import&support=ready_to_run&entry=hub:upstream/foo&import=tau-bench&import_id=imp-9",
    );
    const exited = exitCatalogueParams(params);
    expect(exited.get("foo")).toBe("bar");
    expect(exited.get("tab")).toBe("my-environments");
    expect(exited.has("view")).toBe(false);
    expect(exited.has("from")).toBe(false);
    expect(exited.has("support")).toBe(false);
    expect(exited.has("entry")).toBe(false);
    expect(exited.has("import")).toBe(false);
    expect(exited.has("import_id")).toBe(false);
  });

  it("round-trips entry, import, and import_id overlay params without resetting page", () => {
    const initial = new URLSearchParams("?view=worlds&page=3&utm=keep");
    const withEntry = writeCatalogueParams(initial, {
      entry: "hub:upstream/data-agent",
    });
    expect(withEntry.get("page")).toBe("3");
    expect(withEntry.get("utm")).toBe("keep");
    expect(readCatalogueOverlayParams(withEntry)).toEqual({
      entry: "hub:upstream/data-agent",
      import: "",
      import_id: "",
    });

    const withImport = writeCatalogueParams(withEntry, {
      entry: "",
      import: "tau-bench-retail",
      import_id: "imp-123",
    });
    expect(withImport.get("page")).toBe("3");
    expect(readCatalogueOverlayParams(withImport)).toEqual({
      entry: "",
      import: "tau-bench-retail",
      import_id: "imp-123",
    });
  });
});

describe("buildActiveFilterChips", () => {
  it("returns removable chips using backend facet labels and humanized fallback", () => {
    const chips = buildActiveFilterChips(
      {
        q: "airline",
        agent_type: "chat",
        task_type: "customer_support",
        category: "travel",
        support: "ready_to_run",
        split: "all",
        source: "open_environments",
        release: "all",
        sort: "tasks",
      },
      {
        task_type: [
          { value: "customer_support", label: "Customer support", count: 3 },
        ],
      },
    );

    expect(chips).toEqual([
      { key: "q", label: "Search", valueLabel: "airline" },
      { key: "agent_type", label: "Agent type", valueLabel: "Chat" },
      { key: "task_type", label: "Task type", valueLabel: "Customer support" },
      { key: "category", label: "Category", valueLabel: "Travel" },
      { key: "support", label: "Support", valueLabel: "Ready to run" },
      { key: "source", label: "Source", valueLabel: "Open environments" },
    ]);
  });
});

describe("formatCardMetaLine", () => {
  it("formats tasks, capitalized splits, and RL access on one line", () => {
    expect(
      formatCardMetaLine({
        tasks_count: 220,
        splits: ["train", "validation", "test"],
        rl_access_label: "RL ready",
      }),
    ).toBe("220 tasks · Train / Validation / Test · RL ready");

    expect(
      formatCardMetaLine({
        tasks_count: 50,
        splits: ["test"],
        rl_access_label: "Eval only",
      }),
    ).toBe("50 tasks · Test · Eval only");
  });

  it("claims nothing unread for external discovered entries", () => {
    expect(
      formatCardMetaLine({
        tasks_count: null,
        splits: [],
        rl_access: "not_runnable",
        rl_access_label: "Not runnable",
      }),
    ).toBe("Not runnable");
  });
});

describe("validateOpenEnvironmentLink", () => {
  it("accepts valid OpenReward and GitHub URLs and returns raw submitUrl", () => {
    expect(
      validateOpenEnvironmentLink(
        "https://openreward.ai/environments/flight-change-desk",
      ),
    ).toEqual({
      ok: true,
      submitUrl: "https://openreward.ai/environments/flight-change-desk",
    });

    expect(
      validateOpenEnvironmentLink("https://github.com/example-org/sample-env"),
    ).toEqual({
      ok: true,
      submitUrl: "https://github.com/example-org/sample-env",
    });

    expect(
      validateOpenEnvironmentLink("github.com/example-org/sample-env"),
    ).toEqual({
      ok: true,
      submitUrl: "https://github.com/example-org/sample-env",
    });

    expect(
      validateOpenEnvironmentLink(
        "openreward.ai/environments/flight-change-desk",
      ),
    ).toEqual({
      ok: true,
      submitUrl: "https://openreward.ai/environments/flight-change-desk",
    });

    expect(
      validateOpenEnvironmentLink(
        "https://huggingface.co/datasets/harbor-org/coding-tasks",
      ),
    ).toEqual({
      ok: true,
      submitUrl: "https://huggingface.co/datasets/harbor-org/coding-tasks",
    });

    expect(
      validateOpenEnvironmentLink(
        "https://huggingface.co/spaces/example-org/web-arena",
      ),
    ).toEqual({
      ok: true,
      submitUrl: "https://huggingface.co/spaces/example-org/web-arena",
    });

    expect(
      validateOpenEnvironmentLink(
        "huggingface.co/datasets/harbor-org/coding-tasks",
      ),
    ).toEqual({
      ok: true,
      submitUrl: "https://huggingface.co/datasets/harbor-org/coding-tasks",
    });
  });

  it.each([
    [
      "https://huggingface.co/",
      "Link must point to a specific Hugging Face dataset (huggingface.co/datasets/owner/repo) or Space (huggingface.co/spaces/owner/repo).",
    ],
    [
      "https://huggingface.co/models/org/some-model",
      "Link must point to a specific Hugging Face dataset (huggingface.co/datasets/owner/repo) or Space (huggingface.co/spaces/owner/repo).",
    ],
    [
      "https://huggingface.co/datasets/only-owner",
      "Link must point to a specific Hugging Face dataset (huggingface.co/datasets/owner/repo) or Space (huggingface.co/spaces/owner/repo).",
    ],
  ])("rejects invalid Hugging Face URL %s", (input, expected) => {
    const result = validateOpenEnvironmentLink(input);
    expect(result.ok).toBe(false);
    expect(result.reason).toBe(expected);
  });

  it.each([
    ["", "Enter an OpenReward or GitHub https:// link."],
    [
      "not-a-url",
      "Only https:// links to OpenReward or GitHub are supported.",
    ],
    [
      "http://github.com/example-org/sample-env",
      "Only https:// links to OpenReward or GitHub are supported.",
    ],
    [
      "https://example.com/envs/retail",
      "Only OpenReward (openreward.ai) and GitHub (github.com) environment links are supported.",
    ],
    [
      "https://openreward.ai.evil.com/environments/foo",
      "Only OpenReward (openreward.ai) and GitHub (github.com) environment links are supported.",
    ],
    [
      "https://notgithub.com/example-org/sample-env",
      "Only OpenReward (openreward.ai) and GitHub (github.com) environment links are supported.",
    ],
    [
      "https://github.com/example-org/../sample-env",
      "Link path must not contain relative traversal segments.",
    ],
    [
      "https://github.com/example-org\\sample-env",
      "Link must be a valid https:// URL without spaces or control characters.",
    ],
    [
      "https://openreward.ai/",
      "Link must point to a specific GitHub repository (github.com/owner/repo) or OpenReward environment.",
    ],
    [
      "https://openreward.ai/login",
      "Link must point to a specific GitHub repository (github.com/owner/repo) or OpenReward environment.",
    ],
    [
      "https://openreward.ai/docs/getting-started",
      "Link must point to a specific GitHub repository (github.com/owner/repo) or OpenReward environment.",
    ],
    [
      "https://github.com/example-org",
      "Link must point to a specific GitHub repository (github.com/owner/repo) or OpenReward environment.",
    ],
    [
      "https://github.com/settings/profile",
      "Link must point to a specific GitHub repository (github.com/owner/repo) or OpenReward environment.",
    ],
    [
      "https://user:pass@github.com/example-org/sample-env",
      "Link must not contain embedded credentials.",
    ],
    [
      "https://github.com:8443/example-org/sample-env",
      "Link must use the standard HTTPS port.",
    ],
  ])("rejects %s with exact backend-matching reason", (input, expected) => {
    const result = validateOpenEnvironmentLink(input);
    expect(result.ok).toBe(false);
    expect(result.reason).toBe(expected);
  });
});
