// The version lists come in pages of 10. An experiment that runs an older
// version must open with that version (Edit, Duplicate, Start from), and every
// version can be chosen. The real version queries run; only the network is
// stubbed.
import React from "react";
import PropTypes from "prop-types";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { endpoints } from "src/utils/axios";
import AgentPromptRenderer from "../StepperComponentExperiment/AgentPromptRenderer";
import { cardsFromExperiment } from "../StartFromExperiment";
import { editChangeSummary } from "../experimentFormValues";
import { flattenRuns } from "../runPlan";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  pending: vi.fn(),
  context: { mappingColumns: [] },
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: (...args) => h.get(...args), post: vi.fn() },
}));
vi.mock("../ExperimentFormContext", () => ({
  useExperimentForm: () => h.context,
}));
vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({ default: () => null }),
);
vi.mock("../ToolModesBlock", () => ({ default: () => null }));
vi.mock("../TryOnOneRow", () => ({ default: () => null }));
vi.mock("src/sections/common/RunSettings/RowLimits", () => ({
  default: () => null,
}));
vi.mock("../StepperComponentExperiment/NewModelRenderWithParamsTool", () => ({
  default: () => null,
}));
vi.mock("src/components/image", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

// 11 versions: v11 is the default and v1 is alone on the second page.
const promptVersion = (n) => ({
  id: `version-${n}`,
  template_version: `v${n}`,
  is_default: n === 11,
  is_draft: false,
  variable_names: {},
  prompt_config_snapshot: { messages: [], configuration: {} },
});
const graphVersion = (n) => ({
  id: `graph-version-${n}`,
  version_number: n,
  status: "inactive",
  commit_message: "",
});
const numbers = [11, 10, 9, 8, 7, 6, 5, 4, 3, 2, 1];
const pageOf = (page, make) =>
  (page === 1 ? numbers.slice(0, 10) : numbers.slice(10)).map(make);
let pages;
let failSecondPage;

const promptCardOf = (over = {}) => ({
  experimentType: "llm",
  targetType: "prompt",
  promptId: "prompt-a",
  promptVersion: null,
  name: "Support reply",
  model: [{ id: "m1", value: "gpt-4o-mini" }],
  modelParams: {},
  variables: [],
  variableMapping: {},
  ...over,
});

let form;
function Card({ card }) {
  form = useForm({ defaultValues: { promptConfig: [card] } });
  return (
    <AgentPromptRenderer
      prompt={card}
      index={0}
      control={form.control}
      setValue={form.setValue}
      getValues={form.getValues}
      watch={form.watch}
      unregister={form.unregister}
      fieldPrefix="promptConfig.0"
      type={card.targetType}
    />
  );
}
Card.propTypes = { card: PropTypes.object.isRequired };

let client;
const open = (card) =>
  render(
    <QueryClientProvider client={client}>
      <Card card={card} />
    </QueryClientProvider>,
  );
const cardNow = () => form.getValues("promptConfig.0");
const picker = () => screen.getByRole("button", { name: "Version" });
const waiting = () => h.pending.mock.lastCall?.[1];

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  pages = [];
  failSecondPage = false;
  h.pending.mockReset();
  h.context = { mappingColumns: [], setVersionPrefillPending: h.pending };
  h.get.mockReset().mockImplementation(async (url, { params } = {}) => {
    const graph = url === endpoints.agentPlayground.graphVersions("graph-a");
    if (!graph && url !== endpoints.develop.runPrompt.getPromptVersions())
      throw new Error(`Unexpected request: ${url}`);
    const page = graph ? params.page_number : params.page;
    pages.push(page);
    if (page === 2 && failSecondPage) throw new Error("page 2 failed");
    return {
      data: graph
        ? {
            result: {
              versions: pageOf(page, graphVersion),
              metadata: { next_page: page === 1 ? 2 : null },
            },
          }
        : {
            results: pageOf(page, promptVersion),
            current_page: page,
            total_pages: 2,
          },
    };
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  form = null;
});

describe("a version beyond the first page", () => {
  it("stays in an experiment that is opened with Edit, and nothing re-runs", async () => {
    const detail = {
      name: "Saved experiment",
      runs: [
        {
          run_id: "run-a",
          label: "#1A",
          target_type: "prompt",
          config: {},
          target: {
            prompt_id: "prompt-a",
            prompt_version_id: "version-1",
            prompt_version_name: "v1",
            prompt_name: "Support reply",
            model: "gpt-4o-mini",
            model_params: {},
          },
        },
      ],
    };
    const initial = cardsFromExperiment(detail, {}, { mode: "edit" });
    open(initial.promptConfig[0]);
    // The stored version's name shows before its page is read.
    expect(picker()).toHaveTextContent("v1");
    await waitFor(() => expect(pages).toEqual([1, 2]));
    await waitFor(() => expect(waiting()).toBe(false));
    expect(cardNow().promptVersion).toBe("version-1");
    expect(picker()).toHaveTextContent("v1");
    expect(
      editChangeSummary(initial, form.getValues(), {
        runs: detail.runs,
        flatten: flattenRuns,
        columns: [],
      }),
    ).toMatchObject({ kept: ["#1A"], rerun: [] });
  });

  it("stays when its page can't be read: one try, and Continue is free", async () => {
    failSecondPage = true;
    open(promptCardOf({ promptVersion: "version-1", versionLabel: "v1" }));
    await waitFor(() => expect(pages).toEqual([1, 2]));
    await waitFor(() => expect(waiting()).toBe(false));
    await new Promise((resolve) => {
      setTimeout(resolve, 50);
    });
    expect(pages).toEqual([1, 2]);
    expect(cardNow().promptVersion).toBe("version-1");
    expect(picker()).toHaveTextContent("v1");
  });

  it("stays when the prompt no longer has it, and Continue is free", async () => {
    open(promptCardOf({ promptVersion: "version-gone", versionLabel: "v0" }));
    await waitFor(() => expect(pages).toEqual([1, 2]));
    await waitFor(() => expect(waiting()).toBe(false));
    expect(cardNow().promptVersion).toBe("version-gone");
  });

  it("is the one a link names", async () => {
    open(promptCardOf({ wantedVersion: "1" }));
    await waitFor(() => expect(cardNow().promptVersion).toBe("version-1"));
    expect(screen.queryByTestId("wanted-version-missing")).toBeNull();
  });

  it("can be chosen on a new card, which starts on the default version", async () => {
    open(promptCardOf());
    await waitFor(() => expect(cardNow().promptVersion).toBe("version-11"));
    expect(pages).toEqual([1]);
    fireEvent.click(picker());
    expect(screen.queryByRole("menuitem", { name: "v1" })).toBeNull();
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Load more versions" }),
    );
    fireEvent.click(await screen.findByRole("menuitem", { name: "v1" }));
    expect(cardNow().promptVersion).toBe("version-1");
  });

  it("stays on a copied agent run", async () => {
    open({
      experimentType: "llm",
      targetType: "agent",
      agentId: "graph-a",
      agentVersion: "graph-version-1",
      versionLabel: "1",
      name: "Support agent",
      variables: [],
      variableMapping: {},
    });
    expect(picker()).toHaveTextContent("v1");
    await waitFor(() => expect(pages).toEqual([1, 2]));
    fireEvent.click(picker());
    expect(
      await screen.findByRole("menuitem", { name: "v1" }),
    ).toBeInTheDocument();
    expect(cardNow().agentVersion).toBe("graph-version-1");
  });
});

describe("a version a link names that the prompt does not have", () => {
  it("is said once every page is read, and the default version is used", async () => {
    open(promptCardOf({ wantedVersion: "99" }));
    await waitFor(() => expect(cardNow().promptVersion).toBe("version-11"));
    expect(pages).toEqual([1, 2]);
    expect(screen.getByTestId("wanted-version-missing")).toHaveTextContent(
      "The link asked for version 99, which Support reply does not have. Showing v11",
    );
  });
});
