import { describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import axios from "src/utils/axios";
import { carriedFrom, createLiveCohorts } from "../liveCohort";
import {
  readValuesSeen,
  readWholeValuePage,
  removedNote,
  supportedRows,
  useCarriedFilters,
} from "../useCarriedFilters";

// A project switch in the hub carries the Topics filters (in memory) to the
// next project, which keeps those it has and says it removed the rest.

const toast = vi.hoisted(() => vi.fn());
const catalog = vi.hoisted(() => ({
  current: { data: [], isLoading: false },
  searched: null,
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: toast,
}));
// The catalog's first page, and (catalog.searched) its search for a key.
vi.mock(
  "src/sections/projects/LLMTracing/TraceFilterPanel",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useTraceFilterProperties: (_projectId, { search } = {}) =>
      search && catalog.searched ? catalog.searched : catalog.current,
  }),
);

const MODEL = {
  field: "model",
  fieldCategory: "system",
  fieldType: "string",
  operator: "in",
  value: ["gpt-5.1-mini"],
};
const PLAN = {
  field: "metadata.plan_tier",
  fieldCategory: "attribute",
  fieldType: "string",
  operator: "in",
  value: ["business"],
};
const TONE = {
  field: "tone",
  fieldCategory: "eval",
  fieldType: "string",
  operator: "in",
  value: ["Passed"],
};

describe("carrying a selection to another project", () => {
  const store = createLiveCohorts("support", "ws", "u1");
  const cohort = store.save([MODEL, PLAN]);
  const before = {
    projectId: "support",
    workspaceId: "ws",
    userId: "u1",
    store,
    cohort,
  };

  it("carries the rows to a project in the same workspace", () => {
    const carried = carriedFrom(before, {
      projectId: "voice",
      workspaceId: "ws",
      userId: "u1",
    });
    expect(carried).toEqual({ rows: [MODEL, PLAN], from: "support" });
  });

  it("carries nothing across workspaces or viewers, or with no filters", () => {
    expect(
      carriedFrom(before, { projectId: "voice", workspaceId: "other" }),
    ).toBeNull();
    expect(
      carriedFrom(before, {
        projectId: "voice",
        workspaceId: "ws",
        userId: "u2",
      }),
    ).toBeNull();
    expect(
      carriedFrom(
        { ...before, cohort: null },
        { projectId: "voice", workspaceId: "ws", userId: "u1" },
      ),
    ).toBeNull();
  });

  it("hands the carried rows over once", () => {
    const next = createLiveCohorts("voice", "ws", "u1", {
      rows: [MODEL],
      from: "support",
    });
    expect(next.peekCarried()).toEqual({ rows: [MODEL], from: "support" });
    expect(next.takeCarried().rows).toEqual([MODEL]);
    expect(next.takeCarried()).toBeNull();
  });
});

describe("readWholeValuePage", () => {
  it("asks for no further page once its signal aborts", async () => {
    const controller = new AbortController();
    const read = vi.fn(async () => {
      controller.abort();
      return { values: [], has_more: true, next_cursor: "c2" };
    });
    const page = await readWholeValuePage(
      read,
      "gpt-5.1-mini",
      15000,
      controller.signal,
    );
    expect(read).toHaveBeenCalledTimes(1);
    expect(page).toEqual({ values: [], has_more: true });
  });
});

describe("readValuesSeen", () => {
  const values = Array.from({ length: 10 }, (_, n) => `model-${n}`);

  it("reads 4 values at once and can't tell once its budget runs out", async () => {
    vi.useFakeTimers();
    try {
      // Reads that never answer and ignore their signal.
      const readValue = vi.fn(() => new Promise(() => {}));
      const seen = readValuesSeen(values, readValue, 15000);
      await vi.advanceTimersByTimeAsync(0);
      expect(readValue).toHaveBeenCalledTimes(4);
      await vi.advanceTimersByTimeAsync(15000);
      await expect(seen).resolves.toBeNull();
      expect(readValue).toHaveBeenCalledTimes(4);
    } finally {
      vi.useRealTimers();
    }
  });

  it("reads nothing when its signal has already aborted", async () => {
    const controller = new AbortController();
    controller.abort();
    const readValue = vi.fn();
    await expect(
      readValuesSeen(values, readValue, 15000, controller.signal),
    ).resolves.toBeNull();
    expect(readValue).not.toHaveBeenCalled();
  });
});

describe("supportedRows", () => {
  const properties = [
    { id: "model", category: "system" },
    { id: "metadata.plan_tier", category: "attribute" },
  ];

  it("keeps what the project lists and drops what it can prove missing", () => {
    expect(supportedRows([MODEL, PLAN, TONE], properties, true)).toEqual({
      kept: [MODEL, PLAN],
      dropped: [TONE],
    });
  });

  it("keeps what it can't prove missing while the list is incomplete", () => {
    const status = { ...MODEL, field: "call_status" };
    expect(supportedRows([TONE, status], properties, false)).toEqual({
      kept: [TONE],
      dropped: [status],
    });
  });

  it("names the project in its notice", () => {
    expect(removedNote("Voice")).toBe(
      "Filters that Voice does not have were removed.",
    );
  });
});

describe("useCarriedFilters", () => {
  it("applies the filters the project has and says it removed the rest", () => {
    toast.mockReset();
    catalog.current = {
      data: [
        {
          id: "metadata.plan_tier",
          name: "metadata.plan_tier",
          category: "attribute",
          type: "string",
        },
      ],
      isLoading: false,
      hasNextPage: false,
    };
    const store = createLiveCohorts("voice", "ws", "u1", {
      rows: [MODEL, PLAN, TONE],
      from: "support",
    });
    const onApply = vi.fn();
    renderHook(() =>
      useCarriedFilters({
        store,
        projectId: "voice",
        unit: "sessions",
        projectName: "Voice",
        onApply,
      }),
    );
    expect(onApply).toHaveBeenCalledTimes(1);
    const [kept] = onApply.mock.calls[0];
    expect(kept.map((row) => row.field)).toEqual([
      "model",
      "metadata.plan_tier",
    ]);
    expect(toast).toHaveBeenCalledWith(
      "Filters that Voice does not have were removed.",
      { variant: "info" },
    );
    expect(store.peekCarried()).toBeNull();
  });

  it("removes an attribute the project lacks, though its catalog has more pages", () => {
    toast.mockReset();
    // A first page that lists another attribute, with more to come; the
    // search for the carried key finds nothing.
    catalog.current = {
      data: [{ id: "org_plan", name: "org_plan", category: "attribute" }],
      isLoading: false,
      hasNextPage: true,
    };
    catalog.searched = { data: [], isLoading: false, hasNextPage: false };
    const store = createLiveCohorts("coding", "ws", "u1", {
      rows: [MODEL, PLAN],
      from: "support",
    });
    const onApply = vi.fn();
    renderHook(() =>
      useCarriedFilters({
        store,
        projectId: "coding",
        unit: "traces",
        projectName: "coding-agent",
        onApply,
      }),
    );
    const [kept] = onApply.mock.calls[0];
    expect(kept.map((row) => row.field)).toEqual(["model"]);
    expect(toast).toHaveBeenCalledWith(
      "Filters that coding-agent does not have were removed.",
      { variant: "info" },
    );
    catalog.searched = null;
  });

  // A System field's values the project never sees go too: Model =
  // gpt-5.1-mini carried to coding-agent (its models are gpt-5.1-codex and
  // claude-sonnet) would match no run.
  const MODEL_ROW = { ...MODEL, registryId: "system_attribute:traces:model" };
  const codingModels = (values, hasMore = false) => ({
    data: {
      result: { values: values.map((value) => ({ value })), has_more: hasMore },
    },
  });

  it("removes a Model value the project never sees", async () => {
    toast.mockReset();
    catalog.current = {
      data: [{ id: "model", name: "Model", category: "system" }],
      isLoading: false,
      hasNextPage: false,
    };
    // The value list's read is a POST (readQuery), as the picker sends it.
    const read = vi
      .spyOn(axios, "post")
      .mockResolvedValue(codingModels(["gpt-5.1-codex"]));
    const store = createLiveCohorts("coding", "ws", "u1", {
      rows: [MODEL_ROW],
      from: "support",
    });
    const onApply = vi.fn();
    renderHook(() =>
      useCarriedFilters({
        store,
        projectId: "coding",
        unit: "traces",
        projectName: "coding-agent",
        onApply,
      }),
    );
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Filters that coding-agent does not have were removed.",
        { variant: "info" },
      ),
    );
    expect(onApply).not.toHaveBeenCalled();
    expect(read).toHaveBeenCalledWith(
      expect.stringContaining("filter_values"),
      expect.objectContaining({
        property_id: "system_attribute:traces:model",
        metric_name: "model",
        project_ids: "coding",
        source: "traces",
        search: "gpt-5.1-mini",
      }),
      expect.anything(),
    );
    read.mockRestore();
  });

  it("follows the list's empty pages to rule a Model value out", async () => {
    toast.mockReset();
    catalog.current = {
      data: [{ id: "model", name: "Model", category: "system" }],
      isLoading: false,
      hasNextPage: false,
    };
    // Two slices with nothing yet, then the whole list without the value.
    const read = vi
      .spyOn(axios, "post")
      .mockResolvedValueOnce({
        data: { result: { values: [], has_more: true, next_cursor: "c2" } },
      })
      .mockResolvedValueOnce({
        data: { result: { values: [], has_more: true, next_cursor: "c3" } },
      })
      .mockResolvedValueOnce(codingModels(["gpt-5.1-codex"]));
    const store = createLiveCohorts("coding", "ws", "u1", {
      rows: [MODEL_ROW],
      from: "support",
    });
    const onApply = vi.fn();
    renderHook(() =>
      useCarriedFilters({
        store,
        projectId: "coding",
        unit: "traces",
        projectName: "coding-agent",
        onApply,
      }),
    );
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Filters that coding-agent does not have were removed.",
        { variant: "info" },
      ),
    );
    expect(onApply).not.toHaveBeenCalled();
    expect(read).toHaveBeenCalledTimes(3);
    expect(read).toHaveBeenLastCalledWith(
      expect.stringContaining("filter_values"),
      expect.objectContaining({ cursor: "c3", search: "gpt-5.1-mini" }),
      expect.anything(),
    );
    read.mockRestore();
  });

  it("keeps a Model value the project sees, or can't rule out", async () => {
    for (const page of [
      codingModels(["gpt-5.1-mini"]),
      codingModels([], true),
    ]) {
      toast.mockReset();
      const read = vi.spyOn(axios, "post").mockResolvedValue(page);
      const store = createLiveCohorts("coding", "ws", "u1", {
        rows: [MODEL_ROW],
        from: "support",
      });
      const onApply = vi.fn();
      renderHook(() =>
        useCarriedFilters({
          store,
          projectId: "coding",
          unit: "traces",
          projectName: "coding-agent",
          onApply,
        }),
      );
      await waitFor(() => expect(onApply).toHaveBeenCalledWith([MODEL_ROW]));
      expect(toast).not.toHaveBeenCalled();
      read.mockRestore();
    }
  });

  it("stops the value check's pages once the project is left", async () => {
    toast.mockReset();
    catalog.current = {
      data: [{ id: "model", name: "Model", category: "system" }],
      isLoading: false,
      hasNextPage: false,
    };
    let answer;
    const read = vi.spyOn(axios, "post").mockImplementation(
      () =>
        new Promise((resolve) => {
          answer = resolve;
        }),
    );
    const store = createLiveCohorts("coding", "ws", "u1", {
      rows: [MODEL_ROW],
      from: "support",
    });
    const onApply = vi.fn();
    const { unmount } = renderHook(() =>
      useCarriedFilters({
        store,
        projectId: "coding",
        unit: "traces",
        projectName: "coding-agent",
        onApply,
      }),
    );
    await waitFor(() => expect(read).toHaveBeenCalledTimes(1));
    const { signal } = read.mock.calls[0][2];
    expect(signal.aborted).toBe(false);
    unmount();
    expect(signal.aborted).toBe(true);
    // The page in flight answers with more to read: no next page is asked.
    answer({
      data: { result: { values: [], has_more: true, next_cursor: "c2" } },
    });
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
    expect(read).toHaveBeenCalledTimes(1);
    expect(onApply).not.toHaveBeenCalled();
    expect(toast).not.toHaveBeenCalled();
    read.mockRestore();
  });

  it("reads 4 values at once and stops at the first one listed", async () => {
    toast.mockReset();
    catalog.current = {
      data: [{ id: "model", name: "Model", category: "system" }],
      isLoading: false,
      hasNextPage: false,
    };
    const row = {
      ...MODEL_ROW,
      value: Array.from({ length: 10 }, (_, n) => `model-${n}`),
    };
    // Reads that answer only when told to and ignore their signal.
    const answers = [];
    const read = vi.spyOn(axios, "post").mockImplementation(
      () =>
        new Promise((resolve) => {
          answers.push(resolve);
        }),
    );
    const store = createLiveCohorts("coding", "ws", "u1", {
      rows: [row],
      from: "support",
    });
    const onApply = vi.fn();
    renderHook(() =>
      useCarriedFilters({
        store,
        projectId: "coding",
        unit: "traces",
        projectName: "coding-agent",
        onApply,
      }),
    );
    await waitFor(() => expect(read).toHaveBeenCalledTimes(4));
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
    expect(read).toHaveBeenCalledTimes(4);
    // The second read finds its value; the other three never answer.
    answers[1](codingModels([read.mock.calls[1][1].search]));
    await waitFor(() => expect(onApply).toHaveBeenCalledWith([row]));
    for (const n of [0, 2, 3]) {
      expect(read.mock.calls[n][2].signal.aborted).toBe(true);
    }
    await new Promise((resolve) => {
      setTimeout(resolve, 20);
    });
    expect(read).toHaveBeenCalledTimes(4);
    expect(toast).not.toHaveBeenCalled();
    read.mockRestore();
  });

  it("removes a row when every value is read whole and unlisted", async () => {
    toast.mockReset();
    catalog.current = {
      data: [{ id: "model", name: "Model", category: "system" }],
      isLoading: false,
      hasNextPage: false,
    };
    const row = {
      ...MODEL_ROW,
      value: Array.from({ length: 5 }, (_, n) => `model-${n}`),
    };
    const read = vi
      .spyOn(axios, "post")
      .mockResolvedValue(codingModels(["gpt-5.1-codex"]));
    const store = createLiveCohorts("coding", "ws", "u1", {
      rows: [row],
      from: "support",
    });
    const onApply = vi.fn();
    renderHook(() =>
      useCarriedFilters({
        store,
        projectId: "coding",
        unit: "traces",
        projectName: "coding-agent",
        onApply,
      }),
    );
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith(
        "Filters that coding-agent does not have were removed.",
        { variant: "info" },
      ),
    );
    expect(onApply).not.toHaveBeenCalled();
    expect(read).toHaveBeenCalledTimes(5);
    read.mockRestore();
  });

  it("keeps a row whose unlisted values can't all be read in time", async () => {
    toast.mockReset();
    catalog.current = {
      data: [{ id: "model", name: "Model", category: "system" }],
      isLoading: false,
      hasNextPage: false,
    };
    const row = {
      ...MODEL_ROW,
      value: Array.from({ length: 10 }, (_, n) => `model-${n}`),
    };
    vi.useFakeTimers();
    try {
      // Each read comes back whole and unlisted after 6 s: the third set of
      // 4 starts at 12 s and can't finish within the 15 s budget.
      const read = vi.spyOn(axios, "post").mockImplementation(
        () =>
          new Promise((resolve) => {
            setTimeout(() => resolve(codingModels(["gpt-5.1-codex"])), 6000);
          }),
      );
      const store = createLiveCohorts("coding", "ws", "u1", {
        rows: [row],
        from: "support",
      });
      const onApply = vi.fn();
      renderHook(() =>
        useCarriedFilters({
          store,
          projectId: "coding",
          unit: "traces",
          projectName: "coding-agent",
          onApply,
        }),
      );
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15000);
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(read).toHaveBeenCalledTimes(10);
      expect(onApply).toHaveBeenCalledWith([row]);
      expect(toast).not.toHaveBeenCalled();
      read.mockRestore();
    } finally {
      vi.useRealTimers();
    }
  });

  it("does nothing without carried filters", () => {
    const onApply = vi.fn();
    renderHook(() =>
      useCarriedFilters({
        store: createLiveCohorts("voice", "ws", "u1"),
        projectId: "voice",
        unit: "sessions",
        onApply,
      }),
    );
    expect(onApply).not.toHaveBeenCalled();
  });
});
