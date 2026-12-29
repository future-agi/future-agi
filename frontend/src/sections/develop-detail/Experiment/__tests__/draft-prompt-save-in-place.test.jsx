import React from "react";
import PropTypes from "prop-types";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { useForm, useWatch } from "react-hook-form";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import AgentPromptRenderer from "../StepperComponentExperiment/AgentPromptRenderer";

// A draft prompt picked from the list can be saved as its next version right
// in the New experiment drawer, instead of only linking out to Prompts. The
// saved version is then the one the run card uses.
const h = vi.hoisted(() => ({
  versions: [],
  refetch: vi.fn(),
  post: vi.fn(),
  toast: vi.fn(),
}));

vi.mock("src/api/develop/prompt", () => ({
  usePromptVersions: () => ({
    data: { pages: [{ results: h.versions }] },
    isPending: false,
    refetch: h.refetch,
  }),
}));
vi.mock("src/api/experiment/use-get-agents.js", () => ({
  useGetAgentVersions: () => ({}),
}));
vi.mock("../ExperimentFormContext", () => ({
  useExperimentForm: () => ({ mappingColumns: [] }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: (...a) => h.post(...a) },
  endpoints: {
    develop: {
      modelParams: "/unused",
      runPrompt: {
        commitSavePrompt: (id) => `/prompt-templates/${id}/commit/`,
      },
    },
  },
}));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: (...a) => h.toast(...a),
}));
vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({ default: () => null }),
);
vi.mock("../ToolModesBlock", () => ({ default: () => null }));
vi.mock("src/sections/common/RunSettings/RowLimits", () => ({
  default: () => null,
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useVoiceOptions: () => ({ data: null, isLoading: false }),
}));
vi.mock("src/components/image", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../StepperComponentExperiment/NewModelRenderWithParamsTool", () => ({
  default: () => null,
}));
// The real card footer is heavy; this one shows what the card hands it.
vi.mock("../TryOnOneRow", () => ({
  // eslint-disable-next-line react/prop-types
  default: function BlockedStub({ blocked }) {
    if (!blocked) return null;
    return (
      <div data-testid="try-blocked">
        <span>{blocked.reason}</span>
        {blocked.action ? (
          <button
            type="button"
            disabled={blocked.busy}
            onClick={blocked.onAction}
          >
            {blocked.action}
          </button>
        ) : null}
        {blocked.secondaryHref ? (
          <a href={blocked.secondaryHref}>{blocked.secondaryLabel}</a>
        ) : null}
      </div>
    );
  },
}));

const draft = (over = {}) => ({
  id: "ver-draft",
  template_version: "v1",
  is_draft: true,
  variable_names: {},
  prompt_config_snapshot: { messages: [], configuration: {} },
  ...over,
});

function Probe({ control }) {
  const v = useWatch({ control, name: "promptConfig.0.promptVersion" });
  return <output aria-label="version">{String(v ?? "")}</output>;
}
Probe.propTypes = { control: PropTypes.object.isRequired };

function Card({ promptVersion = null }) {
  const { control, setValue, getValues, watch, unregister } = useForm({
    defaultValues: {
      promptConfig: [
        {
          promptId: "prompt-a",
          promptVersion,
          model: [{ value: "gpt-4o-mini" }],
          modelParams: {},
        },
      ],
    },
  });
  return (
    <>
      <AgentPromptRenderer
        prompt={{ promptId: "prompt-a", name: "Triage" }}
        index={0}
        control={control}
        setValue={setValue}
        getValues={getValues}
        watch={watch}
        unregister={unregister}
        fieldPrefix="promptConfig.0"
        type="prompt"
      />
      <Probe control={control} />
    </>
  );
}
Card.propTypes = { promptVersion: PropTypes.string };

beforeEach(() => {
  h.versions = [draft()];
  h.refetch.mockReset().mockImplementation(async () => {
    h.versions = [draft({ is_draft: false })];
  });
  h.post.mockReset().mockResolvedValue({ data: { status: true } });
  h.toast.mockReset();
});
afterEach(() => cleanup());

describe("draft prompt saved in place (item 2)", () => {
  it("DPS-1: a draft-only prompt offers Save as V1 and use it, with Open in Prompts kept as a link", () => {
    render(<Card />);
    expect(screen.getByTestId("try-blocked")).toHaveTextContent(
      /this prompt is a draft/i,
    );
    expect(
      screen.getByRole("button", { name: "Save as V1 and use it" }),
    ).toBeEnabled();
    const open = screen
      .getAllByRole("link", { name: "Open in Prompts" })
      .find((a) => a.closest('[data-testid="try-blocked"]'));
    expect(open.getAttribute("href")).toMatch(
      /\/dashboard\/workbench\/create\/prompt-a/,
    );
  });

  it("DPS-2: saving commits the draft as a saved version, reloads versions and selects it", async () => {
    render(<Card />);
    fireEvent.click(
      screen.getByRole("button", { name: "Save as V1 and use it" }),
    );

    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(1));
    expect(h.post).toHaveBeenCalledWith("/prompt-templates/prompt-a/commit/", {
      message: "",
      set_default: false,
      is_draft: false,
      version_name: "v1",
    });
    await waitFor(() => expect(h.refetch).toHaveBeenCalled());
    await waitFor(() =>
      expect(screen.getByLabelText("version")).toHaveTextContent("ver-draft"),
    );
    expect(h.toast).toHaveBeenCalledWith(
      expect.stringMatching(/V1/),
      expect.objectContaining({ variant: "success" }),
    );
  });

  it("DPS-3: a refused save keeps the draft, selects nothing and says why", async () => {
    h.post.mockRejectedValueOnce({ result: "Version name already exists" });
    render(<Card />);
    fireEvent.click(
      screen.getByRole("button", { name: "Save as V1 and use it" }),
    );
    await waitFor(() =>
      expect(h.toast).toHaveBeenCalledWith(
        expect.stringMatching(/already exists/i),
        expect.objectContaining({ variant: "error" }),
      ),
    );
    expect(screen.getByLabelText("version")).toHaveTextContent("");
    expect(
      screen.getByRole("button", { name: "Save as V1 and use it" }),
    ).toBeEnabled();
  });

  it("DPS-4: a draft newer than a saved version is saved as the next number", async () => {
    h.versions = [
      draft({ id: "ver-2", template_version: "v2" }),
      draft({ id: "ver-1", template_version: "v1", is_draft: false }),
    ];
    render(<Card promptVersion="ver-2" />);
    fireEvent.click(
      screen.getByRole("button", { name: "Save as V2 and use it" }),
    );
    await waitFor(() =>
      expect(h.post).toHaveBeenCalledWith(
        "/prompt-templates/prompt-a/commit/",
        expect.objectContaining({ version_name: "v2" }),
      ),
    );
  });
});
