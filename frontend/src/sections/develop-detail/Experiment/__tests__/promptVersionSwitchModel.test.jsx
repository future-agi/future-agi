/* eslint-disable react/prop-types */
import React from "react";
import PropTypes from "prop-types";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { useForm } from "react-hook-form";
import AgentPromptRenderer from "../StepperComponentExperiment/AgentPromptRenderer";
import { escapeModelKey, promptConfigTransform } from "../utils";
import { promptVersionModel } from "../promptVersionConfiguration";

const query = vi.hoisted(() => ({ data: undefined, isSuccess: false }));
const versions = vi.hoisted(() => ({
  data: {
    pages: [
      {
        results: [
          {
            id: "ver-v2",
            template_version: "v2",
            is_default: true,
            is_draft: false,
            variable_names: {},
            prompt_config_snapshot: {
              messages: [{ role: "user", content: "v2 prompt {{question}}" }],
              configuration: {
                model: "gpt-4o",
                model_detail: {
                  model_name: "gpt-4o",
                  providers: "openai",
                  logo_url: "https://cdn.example/openai.png",
                },
                temperature: 0.9,
              },
            },
          },
          {
            id: "ver-v1",
            template_version: "v1",
            is_default: false,
            is_draft: false,
            variable_names: {},
            prompt_config_snapshot: {
              messages: [{ role: "user", content: "v1 prompt {{question}}" }],
              configuration: {
                model: "gpt-4o-mini",
                model_detail: {
                  model_name: "gpt-4o-mini",
                  providers: "openai",
                  logo_url: "https://cdn.example/openai-mini.png",
                },
                temperature: 0.2,
              },
            },
          },
        ],
      },
    ],
  },
}));

vi.mock("src/api/develop/prompt", () => ({
  usePromptVersions: () => versions,
}));
vi.mock("src/api/experiment/use-get-agents.js", () => ({
  useGetAgentVersions: () => ({}),
}));
vi.mock("../ExperimentFormContext", () => ({
  useExperimentForm: () => ({ mappingColumns: [] }),
}));
vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({
    default: ({ onChange }) => (
      <button
        type="button"
        onClick={() =>
          onChange({
            target: {
              value: [
                {
                  id: "manual-1",
                  value: "claude-3-5-sonnet",
                  providers: "anthropic",
                  logoUrl: "",
                },
              ],
            },
          })
        }
      >
        Override model manually
      </button>
    ),
  }),
);
vi.mock("../ToolModesBlock", () => ({ default: () => null }));
vi.mock("../TryOnOneRow", () => ({ default: () => null }));
vi.mock("src/sections/common/RunSettings/RowLimits", () => ({
  default: () => null,
}));
vi.mock("@tanstack/react-query", () => ({ useQuery: () => query }));
vi.mock("src/api/develop/develop-detail", () => ({
  useVoiceOptions: () => ({ data: null, isLoading: false }),
}));
vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(() => {
      throw new Error("no network in this test");
    }),
  },
  endpoints: { develop: { modelParams: "/unused" } },
}));
vi.mock("src/components/image", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/custom-model-dropdown/CustomModelDropdown", () => ({
  default: () => null,
}));
vi.mock("../../CustomAudioDialog", () => ({ default: () => null }));
vi.mock("../VoiceSelectorPopover", () => ({ default: () => null }));
vi.mock("../ModelParamsPopover", () => ({ default: () => null }));

function Harness({
  initialVersion = null,
  wantedVersion = null,
  initialModels = [
    {
      id: "init-1",
      value: "gpt-4o",
      providers: "openai",
      logoUrl: "https://cdn.example/openai.png",
    },
  ],
  initialParams = {},
  isEditing = false,
  onSubmit,
  onInspect,
}) {
  const { control, setValue, getValues, watch, unregister } = useForm({
    defaultValues: {
      promptConfig: [
        {
          promptId: "prompt-1",
          promptVersion: initialVersion,
          model: initialModels,
          modelParams: initialParams,
        },
      ],
    },
  });
  return (
    <>
      <AgentPromptRenderer
        prompt={{
          promptId: "prompt-1",
          name: "w10q2-prompt",
          wantedVersion,
        }}
        index={0}
        control={control}
        setValue={setValue}
        getValues={getValues}
        watch={watch}
        unregister={unregister}
        fieldPrefix="promptConfig.0"
        type="prompt"
      />
      <button
        type="button"
        onClick={() => setValue("promptConfig.0.promptVersion", "ver-v1")}
      >
        Switch to v1
      </button>
      <button
        type="button"
        onClick={() => setValue("promptConfig.0.promptVersion", "ver-v2")}
      >
        Switch to v2
      </button>
      <button
        type="button"
        onClick={() => {
          const cards = structuredClone(getValues("promptConfig"));
          onInspect?.(cards);
          onSubmit(promptConfigTransform(cards, "llm", "string", isEditing));
        }}
      >
        Submit
      </button>
    </>
  );
}

Harness.propTypes = {
  initialVersion: PropTypes.string,
  wantedVersion: PropTypes.string,
  initialModels: PropTypes.array,
  initialParams: PropTypes.object,
  isEditing: PropTypes.bool,
  onSubmit: PropTypes.func.isRequired,
  onInspect: PropTypes.func,
};

beforeEach(() => {
  query.data = undefined;
  query.isSuccess = false;
});
afterEach(cleanup);

describe("promptVersionModel helper", () => {
  it("reads model and model_detail from dict or legacy list snapshots", () => {
    expect(
      promptVersionModel({
        configuration: {
          model: "gpt-4o-mini",
          model_detail: {
            providers: "openai",
            logo_url: "https://cdn.example/openai.png",
          },
        },
      }),
    ).toMatchObject({
      value: "gpt-4o-mini",
      providers: "openai",
      logoUrl: "https://cdn.example/openai.png",
    });

    expect(
      promptVersionModel([
        {
          configuration: {
            model: "claude-3-5-sonnet",
            modelDetail: {
              providers: "anthropic",
              logoUrl: "https://cdn.example/anthropic.png",
            },
          },
        },
      ]),
    ).toMatchObject({
      value: "claude-3-5-sonnet",
      providers: "anthropic",
      logoUrl: "https://cdn.example/anthropic.png",
    });
  });

  it("drops unknown fallback providers and returns null when no model is present", () => {
    expect(
      promptVersionModel({
        configuration: {
          model: "custom-llm",
          model_detail: { providers: "unknown", logo_url: null },
        },
      }),
    ).toMatchObject({
      value: "custom-llm",
      providers: "",
      logoUrl: "",
    });
    expect(promptVersionModel({ configuration: { temperature: 0.2 } })).toBeNull();
    expect(promptVersionModel(null)).toBeNull();
  });
});

describe("switching prompt version updates model and params (B1)", () => {
  it("switches model from v2 (gpt-4o, 0.9) to v1 (gpt-4o-mini, 0.2) and back", async () => {
    const submit = vi.fn();
    const inspect = vi.fn();
    render(<Harness onSubmit={submit} onInspect={inspect} />);

    await waitFor(() =>
      expect(screen.getByTestId("model-params-summary")).toHaveTextContent(
        "temp 0.9",
      ),
    );
    expect(screen.getByText("gpt-4o")).toBeInTheDocument();

    fireEvent.click(screen.getByText("Switch to v1"));

    await waitFor(() =>
      expect(screen.getByText("gpt-4o-mini")).toBeInTheDocument(),
    );
    await waitFor(() =>
      expect(screen.getByTestId("model-params-summary")).toHaveTextContent(
        "temp 0.2",
      ),
    );

    fireEvent.click(screen.getByText("Submit"));
    expect(submit.mock.lastCall[0][0]).toMatchObject({
      prompt_version: "ver-v1",
      model: "gpt-4o-mini",
      model_params: {
        providers: "openai",
        logoUrl: "https://cdn.example/openai-mini.png",
        temperature: 0.2,
      },
    });
    expect(inspect.mock.lastCall[0][0].modelParams).not.toHaveProperty(
      escapeModelKey("gpt-4o"),
    );

    fireEvent.click(screen.getByText("Switch to v2"));

    await waitFor(() =>
      expect(screen.getByText("gpt-4o")).toBeInTheDocument(),
    );
    await waitFor(() =>
      expect(screen.getByTestId("model-params-summary")).toHaveTextContent(
        "temp 0.9",
      ),
    );
  });

  it("allows manually overriding the model after switching versions", async () => {
    const submit = vi.fn();
    render(<Harness onSubmit={submit} />);

    await waitFor(() =>
      expect(screen.getByTestId("model-params-summary")).toHaveTextContent(
        "temp 0.9",
      ),
    );

    fireEvent.click(screen.getByText("Switch to v1"));
    await waitFor(() =>
      expect(screen.getByText("gpt-4o-mini")).toBeInTheDocument(),
    );

    fireEvent.click(screen.getByText("Override model manually"));
    await waitFor(() =>
      expect(screen.getByText("claude-3-5-sonnet")).toBeInTheDocument(),
    );

    fireEvent.click(screen.getByText("Submit"));
    expect(submit.mock.lastCall[0][0]).toMatchObject({
      prompt_version: "ver-v1",
      model: "claude-3-5-sonnet",
    });
  });

  it("syncs model on initial deep-linked wantedVersion resolution", async () => {
    const submit = vi.fn();
    render(<Harness wantedVersion="v1" onSubmit={submit} />);

    await waitFor(() =>
      expect(screen.getByText("gpt-4o-mini")).toBeInTheDocument(),
    );
    await waitFor(() =>
      expect(screen.getByTestId("model-params-summary")).toHaveTextContent(
        "temp 0.2",
      ),
    );

    fireEvent.click(screen.getByText("Submit"));
    expect(submit.mock.lastCall[0][0]).toMatchObject({
      prompt_version: "ver-v1",
      model: "gpt-4o-mini",
      model_params: { temperature: 0.2 },
    });
  });

  it("preserves an existing card's saved model on mount until version changes", async () => {
    const submit = vi.fn();
    render(
      <Harness
        initialVersion="ver-v1"
        initialModels={[
          { id: "saved-1", value: "gpt-4o", providers: "openai", logoUrl: "" },
        ]}
        initialParams={{ [escapeModelKey("gpt-4o")]: { temperature: 0.5 } }}
        onSubmit={submit}
      />,
    );

    await waitFor(() =>
      expect(screen.getByTestId("model-params-summary")).toHaveTextContent(
        "temp 0.5",
      ),
    );
    expect(screen.getByText("gpt-4o")).toBeInTheDocument();

    fireEvent.click(screen.getByText("Submit"));
    expect(submit.mock.lastCall[0][0]).toMatchObject({
      prompt_version: "ver-v1",
      model: "gpt-4o",
    });
  });

  it("does not wipe a multi-model card when switching versions", async () => {
    const submit = vi.fn();
    render(
      <Harness
        initialModels={[
          { id: "m-1", value: "gpt-4o", providers: "openai", logoUrl: "" },
          {
            id: "m-2",
            value: "claude-3-5-sonnet",
            providers: "anthropic",
            logoUrl: "",
          },
        ]}
        onSubmit={submit}
      />,
    );

    await waitFor(() =>
      expect(screen.getByText("claude-3-5-sonnet")).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByText("Switch to v1"));

    await waitFor(() => {
      fireEvent.click(screen.getByText("Submit"));
      expect(submit.mock.lastCall[0][0].prompt_version).toBe("ver-v1");
      expect(submit.mock.lastCall[0].map((r) => r.model)).toEqual([
        "gpt-4o",
        "claude-3-5-sonnet",
      ]);
    });
  });

  it("preserves Edit run identity (id, promptConfigId, runId, ranWith) when switching to a version with a different model", async () => {
    const savedConfigId = "11111111-1111-4111-8111-111111111111";
    const savedRunId = "22222222-2222-4222-8222-222222222222";
    const ranWith = { promptVersion: "ver-v2", model: "gpt-4o" };
    const submit = vi.fn();
    const inspect = vi.fn();

    render(
      <Harness
        isEditing
        initialVersion="ver-v2"
        initialModels={[
          {
            id: savedConfigId,
            promptConfigId: savedConfigId,
            runId: savedRunId,
            ranWith,
            value: "gpt-4o",
            providers: "openai",
            logoUrl: "https://cdn.example/openai.png",
            modelDetail: { model_name: "gpt-4o", providers: "openai" },
          },
        ]}
        initialParams={{ [escapeModelKey("gpt-4o")]: { temperature: 0.9 } }}
        onSubmit={submit}
        onInspect={inspect}
      />,
    );

    await waitFor(() =>
      expect(screen.getByText("gpt-4o")).toBeInTheDocument(),
    );

    fireEvent.click(screen.getByText("Switch to v1"));

    await waitFor(() =>
      expect(screen.getByText("gpt-4o-mini")).toBeInTheDocument(),
    );
    await waitFor(() =>
      expect(screen.getByTestId("model-params-summary")).toHaveTextContent(
        "temp 0.2",
      ),
    );

    fireEvent.click(screen.getByText("Submit"));
    expect(inspect.mock.lastCall[0][0].model[0]).toMatchObject({
      id: savedConfigId,
      promptConfigId: savedConfigId,
      runId: savedRunId,
      ranWith,
      value: "gpt-4o-mini",
      providers: "openai",
      logoUrl: "https://cdn.example/openai-mini.png",
      modelDetail: {
        model_name: "gpt-4o-mini",
        providers: "openai",
        logo_url: "https://cdn.example/openai-mini.png",
      },
    });
    expect(submit.mock.lastCall[0][0]).toMatchObject({
      id: savedConfigId,
      run_id: savedRunId,
      prompt_version: "ver-v1",
      model: "gpt-4o-mini",
      model_params: { temperature: 0.2 },
    });
  });

  it("syncs model on first picked version when the starting saved version could not be loaded", async () => {
    const savedConfigId = "33333333-3333-4333-8333-333333333333";
    const submit = vi.fn();

    render(
      <Harness
        isEditing
        initialVersion="ver-deleted"
        initialModels={[
          {
            id: savedConfigId,
            promptConfigId: savedConfigId,
            runId: "44444444-4444-4444-8444-444444444444",
            value: "gpt-4o",
            providers: "openai",
            logoUrl: "",
          },
        ]}
        initialParams={{ [escapeModelKey("gpt-4o")]: { temperature: 0.8 } }}
        onSubmit={submit}
      />,
    );

    expect(screen.getByText("gpt-4o")).toBeInTheDocument();

    fireEvent.click(screen.getByText("Switch to v1"));

    await waitFor(() =>
      expect(screen.getByText("gpt-4o-mini")).toBeInTheDocument(),
    );
    await waitFor(() =>
      expect(screen.getByTestId("model-params-summary")).toHaveTextContent(
        "temp 0.2",
      ),
    );

    fireEvent.click(screen.getByText("Submit"));
    expect(submit.mock.lastCall[0][0]).toMatchObject({
      id: savedConfigId,
      prompt_version: "ver-v1",
      model: "gpt-4o-mini",
      model_params: { temperature: 0.2 },
    });
  });

  it("drops orphaned modelParams after a manual override so the next version switch uses the new version's temperature", async () => {
    const submit = vi.fn();
    const inspect = vi.fn();
    render(<Harness onSubmit={submit} onInspect={inspect} />);

    // Start on v2 (gpt-4o, 0.9) and manually override model via the dropdown.
    await waitFor(() =>
      expect(screen.getByTestId("model-params-summary")).toHaveTextContent(
        "temp 0.9",
      ),
    );
    fireEvent.click(screen.getByText("Override model manually"));
    await waitFor(() =>
      expect(screen.getByText("claude-3-5-sonnet")).toBeInTheDocument(),
    );
    await waitFor(() =>
      expect(screen.getByTestId("model-params-summary")).toHaveTextContent(
        "temp 0.9",
      ),
    );

    // Switching to v1 must adopt both v1's model (gpt-4o-mini) and v1's temp (0.2).
    fireEvent.click(screen.getByText("Switch to v1"));
    await waitFor(() =>
      expect(screen.getByText("gpt-4o-mini")).toBeInTheDocument(),
    );
    await waitFor(() =>
      expect(screen.getByTestId("model-params-summary")).toHaveTextContent(
        "temp 0.2",
      ),
    );

    fireEvent.click(screen.getByText("Submit"));
    expect(submit.mock.lastCall[0][0]).toMatchObject({
      prompt_version: "ver-v1",
      model: "gpt-4o-mini",
      model_params: { temperature: 0.2 },
    });
    expect(Object.keys(inspect.mock.lastCall[0][0].modelParams)).toEqual([
      escapeModelKey("gpt-4o-mini"),
    ]);

    // Reverse direction: override on v1 (0.2), then switch to v2 (gpt-4o, 0.9).
    fireEvent.click(screen.getByText("Override model manually"));
    await waitFor(() =>
      expect(screen.getByText("claude-3-5-sonnet")).toBeInTheDocument(),
    );
    fireEvent.click(screen.getByText("Switch to v2"));
    await waitFor(() =>
      expect(screen.getByText("gpt-4o")).toBeInTheDocument(),
    );
    await waitFor(() =>
      expect(screen.getByTestId("model-params-summary")).toHaveTextContent(
        "temp 0.9",
      ),
    );

    fireEvent.click(screen.getByText("Submit"));
    expect(submit.mock.lastCall[0][0]).toMatchObject({
      prompt_version: "ver-v2",
      model: "gpt-4o",
      model_params: { temperature: 0.9 },
    });
    expect(Object.keys(inspect.mock.lastCall[0][0].modelParams)).toEqual([
      escapeModelKey("gpt-4o"),
    ]);
  });
});
