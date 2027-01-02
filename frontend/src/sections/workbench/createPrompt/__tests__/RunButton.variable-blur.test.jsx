import { Route, Routes } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  userEvent,
  waitFor,
} from "src/utils/test-utils";
import CompareInputSection from "../Compare/CompareInputSection";
import VariableValuesInline from "../Playground/VariableValuesInline";
import PromptActions from "../promptActions/PromptActions";
import {
  PromptWorkbenchContext,
  usePromptWorkbenchContext,
} from "../WorkbenchContext";
import WorkbenchProvider from "../WorkbenchProvider";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner", user: {} }),
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("../hooks/use-prompt-versions", () => ({
  usePromptVersions: () => ({ versions: [], refetch: vi.fn() }),
}));
vi.mock("../Playground/PromptSection", () => ({ default: () => null }));

const config = (text) => ({
  messages: [{ role: "user", content: [{ type: "text", text }] }],
  configuration: { model: "gpt-4o" },
});

async function mount(compare, column, index = compare ? 1 : 0) {
  const saveAndRun = vi.fn();
  let state;
  function Editor() {
    state = usePromptWorkbenchContext();
    const { selectedVersions, variableData, setVariableData } = state;
    const version = selectedVersions[index];
    if (!version) return null;
    return (
      <PromptWorkbenchContext.Provider value={{ ...state, saveAndRun }}>
        {column ? (
          <CompareInputSection
            key={version.id}
            index={index}
            promptVersion={version}
          />
        ) : (
          <PromptActions />
        )}
        <VariableValuesInline
          names={["city"]}
          variableData={variableData}
          setVariableData={setVariableData}
        />
      </PromptWorkbenchContext.Provider>
    );
  }

  axios.get.mockResolvedValue({
    data: {
      name: "Travel",
      version: "v1",
      is_draft: true,
      prompt_config: [config(compare ? "Hello" : "Visit {{city}}")],
    },
  });
  // Keep the saved column's new draft in flight through mouse up.
  const draft = Promise.withResolvers();
  axios.post.mockReset().mockResolvedValue({});
  if (compare) axios.post.mockReturnValueOnce(draft.promise);
  renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/workbench/create/:id"
        element={
          <WorkbenchProvider>
            <Editor />
          </WorkbenchProvider>
        }
      />
    </Routes>,
    { route: "/dashboard/workbench/create/prompt-1" },
  );
  await waitFor(() => expect(state.selectedVersions).toHaveLength(1));
  if (compare) {
    act(() =>
      state.applyCompare([
        {
          template_version: "v2",
          is_draft: false,
          prompt_config_snapshot: config("Visit {{city}}"),
          output: ["Previous result"],
        },
      ]),
    );
  }
  const finishDraft = async () => {
    await act(async () => {
      draft.resolve({
        data: { result: [{ template_version: "v3", is_draft: true }] },
      });
    });
    await waitFor(() => expect(state.isAddingDraft).toBe(false));
  };
  return { saveAndRun, current: () => state, finishDraft };
}

describe("Run while committing the first variable value", () => {
  it.each([
    { view: "Playground", compare: false, column: false },
    { view: "Compare column", compare: true, column: true },
    { view: "Compare header", compare: true, column: false },
  ])("keeps the pressed button in $view", async ({ compare, column }) => {
    const user = userEvent.setup();
    const { saveAndRun, current, finishDraft } = await mount(compare, column);
    const input = screen.getByLabelText("Value of city");
    const name = column ? "Run" : "Run Prompt";
    const before = screen.getByText(name).closest("button");
    const hint = "Please define all variables";
    await user.click(input);
    await user.hover(before);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(hint);

    // Press without releasing. Mouse down moves focus and commits on blur.
    fireEvent.change(input, { target: { value: "Paris" } });
    expect(current().variableData).toEqual({});
    await user.pointer({ target: before, keys: "[MouseLeft>]" });
    expect(input).not.toHaveFocus();
    expect(current().variableData.city).toEqual(["Paris"]);
    if (compare) {
      await waitFor(() => expect(current().isAddingDraft).toBe(true));
      expect(axios.post.mock.calls[0][1]).toEqual({
        new_prompts: [
          expect.objectContaining({ variable_names: { city: ["Paris"] } }),
        ],
      });
    }

    const after = screen.getByRole("button", { name });
    expect(after).toBe(before);
    expect(after).not.toHaveAttribute("aria-label");
    expect(screen.queryByLabelText(hint)).toBeNull();
    expect(saveAndRun).not.toHaveBeenCalled();

    // Let the pointer release generate the click on the original target.
    await user.pointer({ target: after, keys: "[/MouseLeft]" });
    expect(saveAndRun.mock.calls).toEqual([column ? [1] : []]);
    if (compare) await finishDraft();
    await waitFor(() => expect(screen.queryByRole("tooltip")).toBeNull());
  });

  it("runs a draft beside a version whose variable edit is saving", async () => {
    const user = userEvent.setup();
    const { saveAndRun, current, finishDraft } = await mount(true, true, 0);
    const input = screen.getByLabelText("Value of city");
    await user.click(input);
    fireEvent.change(input, { target: { value: "Paris" } });
    const run = screen.getByRole("button", { name: "Run" });
    await user.pointer({ target: run, keys: "[MouseLeft>]" });
    await waitFor(() => expect(current().isAddingDraft).toBe(true));
    await user.pointer({ target: run, keys: "[/MouseLeft]" });
    expect(saveAndRun.mock.calls).toEqual([[0]]);
    await finishDraft();
  });

  it.each([
    { view: "Compare column", column: true },
    { view: "Compare header", column: false },
  ])(
    "keeps the draft guard for a model change in $view",
    async ({ column }) => {
      const { current, saveAndRun, finishDraft } = await mount(true, column);
      act(() =>
        current().setModelConfigByIndex(1, (config) => ({
          ...config,
          model: "other",
        })),
      );
      const run = await screen.findByLabelText("Creating new version...");
      fireEvent.click(run.querySelector("button") ?? run);
      expect(saveAndRun).not.toHaveBeenCalled();
      await finishDraft();
    },
  );
});
