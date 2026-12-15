/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import FewShotExamplesEditor, {
  mergeFewShotPayload,
  partitionFewShotItems,
  serializeFewShotExamples,
  validateFewShotExample,
} from "../components/FewShotExamplesEditor";
import PromptOutputControls, {
  buildPromptOutputPayload,
  validatePromptOutputConfig,
} from "../components/PromptOutputControls";
import CompositeWeightsEditor, {
  buildPreservedChildWeights,
  computeNormalizedPercentages,
  normalizeWeightsToOne,
} from "../components/CompositeWeightsEditor";
import AddGroupDrawer from "../Groups/AddGroupDrawer";

const axiosPostMock = vi.hoisted(() => vi.fn());
const navigateMock = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  default: {
    post: axiosPostMock,
  },
  endpoints: {
    develop: {
      eval: {
        listEvalTemplates: "/model-hub/eval-templates/list/",
        groupEvals: "/model-hub/eval-groups/",
      },
    },
  },
}));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => navigateMock,
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid="icon">{icon}</span>,
}));

describe("E731-6 Eval Editor Authoring Controls", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    cleanup();
  });

  describe("1. FewShotExamplesEditor", () => {
    it("adds, edits, toggles positive/negative chips, removes, and serializes structured few-shot examples", () => {
      const onChange = vi.fn();

      const Wrapper = () => {
        const [examples, setExamples] = React.useState([]);
        return (
          <FewShotExamplesEditor
            examples={examples}
            outputType="pass_fail"
            onChange={(next) => {
              setExamples(next);
              onChange(next);
            }}
          />
        );
      };

      render(<Wrapper />);

      expect(screen.getByText(/No inline few-shot examples yet/i)).toBeInTheDocument();

      // Add first example (defaults to Positive / pass)
      fireEvent.click(screen.getByRole("button", { name: /Add example/i }));
      fireEvent.change(screen.getByLabelText(/Example 1 input/i), {
        target: { value: "What is 2+2?" },
      });
      fireEvent.change(screen.getByLabelText(/Example 1 output/i), {
        target: { value: "4" },
      });
      fireEvent.change(screen.getByLabelText(/Example 1 expected output/i), {
        target: { value: "4" },
      });
      fireEvent.change(screen.getByLabelText(/Example 1 rationale/i), {
        target: { value: "Exact arithmetic match" },
      });

      // Add second example and switch chip to Negative (fail)
      fireEvent.click(screen.getByRole("button", { name: /Add example/i }));
      fireEvent.click(screen.getByRole("button", { name: /Mark example 2 negative/i }));
      fireEvent.change(screen.getByLabelText(/Example 2 input/i), {
        target: { value: "Capital of France?" },
      });
      fireEvent.change(screen.getByLabelText(/Example 2 output/i), {
        target: { value: "Berlin" },
      });
      fireEvent.change(screen.getByLabelText(/Example 2 rationale/i), {
        target: { value: "Factually incorrect city" },
      });

      expect(screen.getByText(/1 Positive/i)).toBeInTheDocument();
      expect(screen.getByText(/1 Negative/i)).toBeInTheDocument();

      const latest = onChange.mock.calls[onChange.mock.calls.length - 1][0];
      const serialized = serializeFewShotExamples(latest);
      expect(serialized).toEqual([
        {
          input: "What is 2+2?",
          output: "4",
          expected_output: "4",
          verdict: "pass",
          score: 1,
          label: "positive",
          rationale: "Exact arithmetic match",
        },
        {
          input: "Capital of France?",
          output: "Berlin",
          verdict: "fail",
          score: 0,
          label: "negative",
          rationale: "Factually incorrect city",
        },
      ]);

      // Remove second example
      fireEvent.click(screen.getByRole("button", { name: /Remove example 2/i }));
      expect(screen.queryByLabelText(/Example 2 input/i)).not.toBeInTheDocument();
      expect(screen.getByText(/1 Positive/i)).toBeInTheDocument();
    });

    it("validates examples and partitions legacy dataset refs from inline examples", () => {
      expect(validateFewShotExample({ input: "", output: "hi", score: 1.5 })).toEqual({
        input: "Input is required",
        score: "Score must be between 0 and 1",
      });

      const mixed = [
        "dataset-uuid-1",
        { id: "dataset-uuid-2", name: "Golden Dataset" },
        { input: "Q", output: "A", verdict: "pass", rationale: "Good" },
      ];
      const { datasets, inlineExamples } = partitionFewShotItems(mixed);
      expect(datasets).toHaveLength(2);
      expect(inlineExamples).toHaveLength(1);
      expect(inlineExamples[0].input).toBe("Q");

      const merged = mergeFewShotPayload(datasets, inlineExamples);
      expect(merged).toHaveLength(3);
      expect(merged[2]).toMatchObject({ input: "Q", output: "A", verdict: "pass" });
    });
  });

  describe("2. PromptOutputControls", () => {
    it("edits judge prompt, switches output types (pass_fail/score/categorical/json), adjusts threshold/temperature/max_tokens, and builds payload", () => {
      const onChange = vi.fn();

      const Wrapper = () => {
        const [cfg, setCfg] = React.useState({
          systemPrompt: "Judge helpfulness of {{output}}",
          outputType: "pass_fail",
          passThreshold: 0.7,
          temperature: 0.2,
          maxTokens: 512,
          jsonSchema: "",
        });
        const update = (patch) => {
          const next = { ...cfg, ...patch };
          setCfg(next);
          onChange(next);
        };
        return (
          <PromptOutputControls
            systemPrompt={cfg.systemPrompt}
            onSystemPromptChange={(v) => update({ systemPrompt: v })}
            outputType={cfg.outputType}
            onOutputTypeChange={(v) => update({ outputType: v })}
            passThreshold={cfg.passThreshold}
            onPassThresholdChange={(v) => update({ passThreshold: v })}
            temperature={cfg.temperature}
            onTemperatureChange={(v) => update({ temperature: v })}
            maxTokens={cfg.maxTokens}
            onMaxTokensChange={(v) => update({ maxTokens: v })}
            jsonSchema={cfg.jsonSchema}
            onJsonSchemaChange={(v) => update({ jsonSchema: v })}
          />
        );
      };

      render(<Wrapper />);

      fireEvent.change(screen.getByLabelText(/Judge system instructions/i), {
        target: { value: "Check factual accuracy strictly." },
      });
      fireEvent.change(screen.getByLabelText(/Output format/i), {
        target: { value: "json" },
      });
      fireEvent.change(screen.getByLabelText(/JSON output schema/i), {
        target: { value: '{"type":"object","required":["verdict"]}' },
      });
      fireEvent.change(
        screen.getByRole("spinbutton", { name: /^Pass threshold$/i }),
        {
          target: { value: "0.85" },
        },
      );
      fireEvent.change(screen.getByLabelText(/Temperature/i), {
        target: { value: "0.4" },
      });
      fireEvent.change(screen.getByLabelText(/Max tokens/i), {
        target: { value: "1024" },
      });

      const latest = onChange.mock.calls[onChange.mock.calls.length - 1][0];
      expect(buildPromptOutputPayload(latest)).toEqual({
        instructions: "Check factual accuracy strictly.",
        output_type: "json",
        pass_threshold: 0.85,
        temperature: 0.4,
        max_tokens: 1024,
        json_schema: { type: "object", required: ["verdict"] },
      });

      // Validation catches out-of-range temperature, maxTokens, and invalid JSON schema
      expect(
        validatePromptOutputConfig({
          systemPrompt: "ok",
          outputType: "json",
          passThreshold: 1.5,
          temperature: 2.5,
          maxTokens: 0,
          jsonSchema: "{bad json",
        }),
      ).toEqual({
        passThreshold: "Pass threshold must be between 0 and 1",
        temperature: "Temperature must be between 0 and 2",
        maxTokens: "Max tokens must be between 1 and 32768",
        jsonSchema: "JSON schema must be valid JSON",
      });
    });
  });

  describe("3. CompositeWeightsEditor (E735-4 compatible)", () => {
    const children = [
      { child_id: "c1", child_name: "Faithfulness", weight: 2 },
      { child_id: "c2", child_name: "Relevance", weight: 3 },
      { child_id: "c3", child_name: "Safety" },
    ];

    it("displays live normalized percentages, normalizes to 100%, and preserves omitted child weights when editing one child", () => {
      const onChange = vi.fn();

      const Wrapper = () => {
        // c3 is intentionally omitted in childWeights (E735-4 preservation test!)
        const [weights, setWeights] = React.useState({ c1: 2, c2: 3 });
        return (
          <CompositeWeightsEditor
            childrenList={children}
            childWeights={weights}
            onChildWeightsChange={(next) => {
              setWeights(next);
              onChange(next);
            }}
          />
        );
      };

      render(<Wrapper />);

      // Effective weights: c1=2, c2=3, c3=1 (default) => total 6 => 33.3%, 50.0%, 16.7%
      expect(screen.getByText(/33\.3%/i)).toBeInTheDocument();
      expect(screen.getByText(/50\.0%/i)).toBeInTheDocument();
      expect(screen.getByText(/16\.7%/i)).toBeInTheDocument();

      // Edit ONLY c1 -> c3 MUST remain omitted in childWeights (E735-4)!
      const c1Input = screen.getByLabelText(/Weight for Faithfulness/i);
      fireEvent.change(c1Input, { target: { value: "4" } });
      expect(onChange).toHaveBeenLastCalledWith({ c1: 4, c2: 3 });
      expect("c3" in onChange.mock.calls[onChange.mock.calls.length - 1][0]).toBe(
        false,
      );

      // Click "Normalize to 100%" -> scales c1=4, c2=3, c3=1 (sum=8) to 0.5, 0.375, 0.125
      fireEvent.click(screen.getByRole("button", { name: /Normalize to 100%/i }));
      const normalized = onChange.mock.calls[onChange.mock.calls.length - 1][0];
      expect(normalized).toEqual({ c1: 0.5, c2: 0.375, c3: 0.125 });
      expect(
        normalized.c1 + normalized.c2 + normalized.c3,
      ).toBeCloseTo(1.0, 5);
    });

    it("exports pure weight helpers with E735-4 omitted-key preservation", () => {
      expect(
        buildPreservedChildWeights(children, { c1: 2 }),
      ).toEqual({ c1: 2 });

      const pcts = computeNormalizedPercentages(
        [
          { child_id: "a", weight: 1 },
          { child_id: "b", weight: 3 },
        ],
        { a: 1, b: 3 },
      );
      expect(pcts).toEqual({ a: 25, b: 75 });

      const normZero = normalizeWeightsToOne(
        [
          { child_id: "a", weight: 0 },
          { child_id: "b", weight: 0 },
        ],
        { a: 0, b: 0 },
      );
      expect(normZero).toEqual({ a: 0.5, b: 0.5 });
    });
  });

  describe("4. AddGroupDrawer (Add-a-Group flow)", () => {
    it("creates a named evaluator group with description and selected members", async () => {
      axiosPostMock.mockImplementation((url) => {
        if (url === "/model-hub/eval-templates/list/") {
          return Promise.resolve({
            data: {
              result: {
                items: [
                  { id: "ev-1", name: "Hallucination", description: "Checks facts" },
                  { id: "ev-2", name: "Toxicity", description: "Checks safety" },
                ],
              },
            },
          });
        }
        return Promise.resolve({
          data: {
            result: {
              id: "grp-99",
              name: "Production Safety",
              description: "Core release checks",
            },
          },
        });
      });

      const onClose = vi.fn();
      const onCreated = vi.fn();

      render(
        <QueryClientProvider client={new QueryClient()}>
          <MemoryRouter>
            <AddGroupDrawer open onClose={onClose} onCreated={onCreated} />
          </MemoryRouter>
        </QueryClientProvider>,
      );

      const submitBtn = screen.getByRole("button", { name: /Create group/i });
      expect(submitBtn).toBeDisabled();

      fireEvent.change(screen.getByLabelText(/Group name/i), {
        target: { value: "Production Safety" },
      });
      fireEvent.change(screen.getByLabelText(/Group description/i), {
        target: { value: "Core release checks" },
      });

      const member1 = await screen.findByLabelText("Hallucination");
      const member2 = await screen.findByLabelText("Toxicity");
      fireEvent.click(member1);
      fireEvent.click(member2);

      expect(submitBtn).toBeEnabled();
      fireEvent.click(submitBtn);

      await waitFor(() => {
        expect(axiosPostMock).toHaveBeenCalledWith("/model-hub/eval-groups/", {
          name: "Production Safety",
          description: "Core release checks",
          eval_template_ids: ["ev-1", "ev-2"],
        });
      });

      expect(onCreated).toHaveBeenCalledWith(
        expect.objectContaining({ id: "grp-99", name: "Production Safety" }),
      );
      expect(onClose).toHaveBeenCalled();
    });
  });
});
