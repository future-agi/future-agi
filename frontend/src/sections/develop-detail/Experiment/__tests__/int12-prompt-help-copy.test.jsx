// New experiment drawer, Write a prompt: the help text says in plain words
// what a column in double curly braces does, using one of this dataset's
// own columns as the example.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import FirstPromptComposer from "../FirstPromptComposer";
import { ExperimentFormContext } from "../ExperimentFormContext";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: vi.fn(() => Promise.reject(new Error("no reads here"))),
      post: vi.fn(),
    },
  };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/custom-model-dropdown/CustomModelDropdown", () => ({
  default: () => null,
}));

const contextOf = (columns) => ({
  datasetId: null,
  datasetName: "support-faq",
  isEditing: false,
  nextOrdinal: null,
  columns: [],
  mappingColumns: columns,
  inputColumn: columns[0]?.name ?? null,
  jsonSchemas: {},
  rows: [],
  sampleRow: null,
  sampleRowLabel: "",
  setSampleRowId: () => {},
  exampleCount: 3,
  versions: [],
  splits: [],
});

let client;
function renderComposer(columns) {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>
      <ExperimentFormContext.Provider value={contextOf(columns)}>
        <FirstPromptComposer onSaved={vi.fn()} onCancel={vi.fn()} />
      </ExperimentFormContext.Provider>
    </QueryClientProvider>,
  );
}

afterEach(() => {
  cleanup();
  client?.clear();
});

describe("write a prompt help text", () => {
  it("explains a column in curly braces with this dataset's first column", () => {
    renderComposer([
      { id: "c1", name: "customer tier" },
      { id: "c2", name: "question" },
    ]);
    expect(screen.getByTestId("first-prompt-help")).toHaveTextContent(
      "Write the message to send for each row. Where you put {{customer tier}}, each row puts in its own customer tier. Click a column below to add one. Saving adds the prompt to Prompts and to this experiment as a run.",
    );
  });

  it("uses a plain example when the dataset has no columns", () => {
    renderComposer([]);
    expect(screen.getByTestId("first-prompt-help")).toHaveTextContent(
      "Write the message to send for each row. Saving adds the prompt to Prompts and to this experiment as a run.",
    );
  });
});
