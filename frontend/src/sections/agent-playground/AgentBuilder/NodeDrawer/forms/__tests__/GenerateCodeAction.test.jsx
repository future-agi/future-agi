import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { FormProvider, useForm } from "react-hook-form";

import { DEFAULT_CODE_SNIPPETS, NODE_TYPES } from "../../../../utils/constants";
import CodeExecutionNodeForm from "../CodeExecutionNodeForm";
import {
  buildCodeRequest,
  generateCodeErrorText,
  isStarterCode,
} from "../generateCode";

const generate = vi.fn();
const mockEnqueueSnackbar = vi.fn();
let pending = false;
let form;
let isDirty;

vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => mockEnqueueSnackbar(...args),
}));

vi.mock("src/api/agent-playground/nodes", () => ({
  useGenerateNodeCode: () => ({ mutateAsync: generate, isPending: pending }),
}));

vi.mock("src/api/agent-playground/agent-playground", () => ({
  useTestRunCodeNode: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock(
  "src/sections/simulate/environments/buildEnvironment/console/VoiceInput",
  () => ({
    default: ({ onTranscript }) => (
      <button type="button" onClick={() => onTranscript("dictated words")}>
        Speak
      </button>
    ),
  }),
);

vi.mock("../../../hooks/usePartialNodeUpdate", () => ({
  default: () => ({ partialUpdate: vi.fn(), isPending: false }),
}));

vi.mock("../../../saveDraftContext", () => ({
  useSaveDraftContext: () => ({ ensureDraft: vi.fn() }),
}));

const storeState = {
  nodes: [
    {
      id: "node-1",
      type: NODE_TYPES.CODE_EXECUTION,
      data: {
        label: "code_step",
        ports: [
          { id: "p-1", display_name: "Answer.response", direction: "input" },
          {
            id: "p-2",
            key: "result",
            display_name: "result",
            direction: "output",
          },
        ],
      },
    },
  ],
  currentAgent: { id: "graph-1", version_id: "ver-1" },
  updateNodeData: vi.fn(),
  clearSelectedNode: vi.fn(),
  clearValidationErrorNode: vi.fn(),
};

vi.mock("../../../../store", () => ({
  useAgentPlaygroundStore: { getState: () => storeState },
  useAgentPlaygroundStoreShallow: (selector) => selector(storeState),
}));

const GENERATED = "def main(**inputs):\n    return len(inputs)\n";
const MINE = "def main(**inputs):\n    return 1\n";

function renderForm(values = {}) {
  function Wrapper() {
    form = useForm({
      defaultValues: {
        name: "code_step",
        language: "python",
        code: DEFAULT_CODE_SNIPPETS.python,
        timeoutSeconds: 30,
        ...values,
      },
    });
    // Read during render so the form state subscribes to it.
    isDirty = form.formState.isDirty;
    return (
      <FormProvider {...form}>
        <CodeExecutionNodeForm nodeId="node-1" />
      </FormProvider>
    );
  }
  return render(<Wrapper />);
}

const ask = (text) => {
  fireEvent.change(screen.getByLabelText("Ask for changes"), {
    target: { value: text },
  });
  fireEvent.click(screen.getByRole("button", { name: "Send" }));
};

const openAndAsk = (text = "count the words") => {
  fireEvent.click(screen.getByRole("button", { name: "Generate with AI" }));
  ask(text);
};

describe("code node Generate with AI", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    pending = false;
  });

  it("puts generated code in the editor, without the starter as code to change", async () => {
    generate.mockResolvedValue(GENERATED);
    renderForm();
    openAndAsk("  count the words  ");

    await waitFor(() =>
      expect(screen.getByLabelText("Code")).toHaveValue(GENERATED),
    );
    expect(generate).toHaveBeenCalledWith({
      description: "count the words",
      language: "python",
      input_variables: { "Answer.response": null },
    });
    expect(form.getValues("code")).toBe(GENERATED);
    expect(isDirty).toBe(true);
    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Dismiss" })).toBeInTheDocument();
  });

  it("shows Generating... over the editor while waiting", () => {
    pending = true;
    renderForm();
    fireEvent.click(screen.getByRole("button", { name: "Generate with AI" }));
    expect(screen.getByRole("status")).toHaveTextContent("Generating...");
    expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
  });

  it("sends the selected language", async () => {
    generate.mockResolvedValue("function main(inputs) { return 1; }");
    renderForm({
      language: "javascript",
      code: DEFAULT_CODE_SNIPPETS.javascript,
    });
    openAndAsk();
    await waitFor(() =>
      expect(generate).toHaveBeenCalledWith({
        description: "count the words",
        language: "javascript",
        input_variables: { "Answer.response": null },
      }),
    );
  });

  it("sends the user's code to change, and Dismiss restores it", async () => {
    generate.mockResolvedValue(GENERATED);
    renderForm({ code: MINE });
    openAndAsk("also strip spaces");
    await waitFor(() => expect(form.getValues("code")).toBe(GENERATED));
    expect(generate).toHaveBeenCalledWith({
      description: "also strip spaces",
      language: "python",
      input_variables: { "Answer.response": null },
      current_code: MINE,
    });

    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(form.getValues("code")).toBe(MINE);
    expect(screen.queryByTestId("code-generate-panel")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Generate with AI" }),
    ).toBeInTheDocument();
  });

  it("Retry asks again with the same request; a follow-up changes the result", async () => {
    generate
      .mockResolvedValueOnce(GENERATED)
      .mockResolvedValueOnce("v2")
      .mockResolvedValueOnce("v3");
    renderForm({ code: MINE });
    openAndAsk("count");
    await waitFor(() => expect(form.getValues("code")).toBe(GENERATED));

    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(form.getValues("code")).toBe("v2"));
    expect(generate.mock.calls[1][0]).toEqual(generate.mock.calls[0][0]);

    ask("now lowercase it");
    await waitFor(() => expect(form.getValues("code")).toBe("v3"));
    expect(generate.mock.calls[2][0]).toMatchObject({
      description: "now lowercase it",
      current_code: "v2",
    });

    fireEvent.click(screen.getByRole("button", { name: "Dismiss" }));
    expect(form.getValues("code")).toBe(MINE);
  });

  it("takes a dictated description", () => {
    renderForm();
    fireEvent.click(screen.getByRole("button", { name: "Generate with AI" }));
    fireEvent.click(screen.getByRole("button", { name: "Speak" }));
    expect(screen.getByLabelText("Ask for changes")).toHaveValue(
      "dictated words",
    );
  });

  it("needs a description, and Close keeps the code", () => {
    renderForm();
    fireEvent.click(screen.getByRole("button", { name: "Generate with AI" }));
    expect(screen.getByRole("button", { name: "Send" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(screen.queryByTestId("code-generate-panel")).not.toBeInTheDocument();
    expect(form.getValues("code")).toBe(DEFAULT_CODE_SNIPPETS.python);
  });

  it.each([
    [
      {
        statusCode: 429,
        code: "throttled",
        message: "Too many requests. Try again in 30 seconds.",
      },
      "Too many requests. Try again in 30 seconds.",
    ],
    [
      { statusCode: 400, result: "Code execution nodes are not enabled." },
      "Code execution nodes are not enabled.",
    ],
    [{ statusCode: 500 }, "Couldn't generate code. Try again."],
  ])(
    "reports a refused generation (%o) and keeps the code",
    async (error, text) => {
      generate.mockRejectedValue(error);
      renderForm();
      openAndAsk();
      await waitFor(() =>
        expect(mockEnqueueSnackbar).toHaveBeenCalledWith(text, {
          variant: "error",
        }),
      );
      expect(form.getValues("code")).toBe(DEFAULT_CODE_SNIPPETS.python);
      expect(
        screen.queryByRole("button", { name: "Dismiss" }),
      ).not.toBeInTheDocument();
      expect(screen.getByLabelText("Ask for changes")).toHaveValue(
        "count the words",
      );
    },
  );

  it("drops a result that arrives after another node was opened", async () => {
    let resolve;
    generate.mockReturnValue(
      new Promise((r) => {
        resolve = r;
      }),
    );
    const view = renderForm({ code: MINE });
    openAndAsk();
    view.unmount();
    resolve(GENERATED);
    await Promise.resolve();
    await Promise.resolve();
    expect(form.getValues("code")).toBe(MINE);
    expect(mockEnqueueSnackbar).not.toHaveBeenCalled();
  });

  it("reports an empty answer and keeps the code", async () => {
    generate.mockResolvedValue("");
    renderForm();
    openAndAsk();
    await waitFor(() =>
      expect(mockEnqueueSnackbar).toHaveBeenCalledWith(
        "Couldn't generate code. Try again.",
        { variant: "error" },
      ),
    );
    expect(form.getValues("code")).toBe(DEFAULT_CODE_SNIPPETS.python);
  });
});

describe("generate-code helpers", () => {
  it("sends input names without samples and drops blanks", () => {
    const body = buildCodeRequest({
      description: "x",
      language: "python",
      inputs: ["", null, "a", "b.response"],
      code: "",
    });
    expect(body.input_variables).toEqual({ a: null, "b.response": null });
    expect(body).not.toHaveProperty("current_code");
  });

  it("tells starter or empty code from the user's code", () => {
    expect(isStarterCode("")).toBe(true);
    expect(isStarterCode("   ")).toBe(true);
    expect(isStarterCode(undefined)).toBe(true);
    expect(isStarterCode(`  ${DEFAULT_CODE_SNIPPETS.javascript}  `)).toBe(true);
    expect(isStarterCode("print(1)")).toBe(false);
  });

  it("falls back to a generic message", () => {
    expect(generateCodeErrorText(new Error("boom"))).toBe(
      "Couldn't generate code. Try again.",
    );
  });
});
