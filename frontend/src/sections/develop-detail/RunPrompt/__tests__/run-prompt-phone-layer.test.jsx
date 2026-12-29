import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, within } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MD_UP, rulesOf } from "src/utils/__tests__/styleRules";

// The real drawer export; transport, stores and heavyweight leaf controls are
// replaced so the drawer opens in create mode.
const { Null } = vi.hoisted(() => ({ Null: () => null }));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(async () => ({ data: { result: {} } })),
    post: vi.fn(),
  },
  endpoints: {
    develop: {
      modelParams: "/model-params",
      runPrompt: {
        getRunPrompt: () => "/run-prompt/config",
        editRunPrompt: () => "/run-prompt/edit",
        preview: "/run-prompt/preview",
        create: "/run-prompt/create",
        responseSchema: "/response-schema",
      },
    },
  },
}));
vi.mock("react-router", () => ({
  useParams: () => ({ dataset: "dataset-1" }),
}));
vi.mock("../../states", () => ({
  useRunPromptStore: () => ({
    openRunPrompt: true,
    setOpenRunPrompt: vi.fn(),
  }),
  useCustomAudioDialog: () => ({
    isCustomAudioModalOpen: false,
    setIsCustomAudioModalOpen: vi.fn(),
  }),
}));
vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDatasetColumnConfig: () => [],
  useGetJsonColumnSchema: () => ({ data: {} }),
  useDatasetDerivedVariables: () => ({ data: {} }),
  useVoiceOptions: () => ({ data: { voices: [] }, isLoading: false }),
}));
vi.mock("../executionEligibility", () => ({
  useExecutionEligibilityGate: () => async () => true,
}));
vi.mock("src/hooks/use-drawer-stack", () => ({
  useDrawerCovered: () => false,
  coveredDrawerSx: () => ({}),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: Null }));
vi.mock("src/components/svg-color", () => ({ default: Null }));
vi.mock("src/components/tooltip", () => ({ default: PassThrough }));
vi.mock("src/components/custom-dialog", () => ({ ConfirmDialog: Null }));
vi.mock("src/components/IncrementerButton/IncrementerButton", () => ({
  default: Null,
}));
vi.mock("src/components/GeneratePromptDrawer", () => ({ default: Null }));
vi.mock("src/components/ImprovePromptDrawer", () => ({ default: Null }));
vi.mock("src/components/FromSearchSelectField", () => ({
  FormSearchSelectFieldControl: Null,
}));
vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({
    default: Null,
  }),
);
vi.mock(
  "src/components/custom-audio/context-provider/AudioPlaybackContext",
  () => ({ AudioPlaybackProvider: PassThrough }),
);
vi.mock("src/components/FormTextField/FormTextFieldV2", () => ({
  default: Null,
}));
vi.mock("../Components/PromptTemplateSection", () => ({ default: Null }));
vi.mock("../Components/PromptTTSInput", () => ({ default: Null }));
vi.mock("../Components/PromptSTTInput", () => ({ default: Null }));
vi.mock("../Components/PromptImageInput", () => ({ default: Null }));
vi.mock("../Components/ChooseModelType", () => ({ default: Null }));
vi.mock("../ToolConfig/ToolsConfigSection", () => ({ default: Null }));
vi.mock("../TestRunPrompt", () => ({ default: Null }));
vi.mock("../Modals/SavePromptModal", () => ({ default: Null }));
vi.mock("../Modals/CustomToolModal", () => ({ default: Null }));
vi.mock("../Modals/ImportPrompt", () => ({ default: Null }));
vi.mock("../Modals/RunPreviewModal", () => ({ default: Null }));
vi.mock("../../CustomAudioDialog", () => ({ default: Null }));
vi.mock("../../AddColumn/RerunScopeField", () => ({ default: Null }));
vi.mock("../../Common/ModelOptionsState", () => ({ default: Null }));

function PassThrough({ children }) {
  return children;
}
PassThrough.propTypes = { children: PropTypes.node };

const { default: RunPrompt } = await import("../RunPrompt");

afterEach(cleanup);

// A CSS length (px, vw or min() of those) in px at a viewport width.
function cssPx(value, viewport) {
  const v = String(value).trim();
  const min = /^min\((.*)\)$/.exec(v);
  if (min) return Math.min(...min[1].split(",").map((p) => cssPx(p, viewport)));
  if (v.endsWith("vw")) return (parseFloat(v) * viewport) / 100;
  if (v.endsWith("px")) return parseFloat(v);
  return NaN;
}

describe("Run prompt drawer on a phone", () => {
  it("sits above the app top bar below md and keeps 1099 from md up", () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <RunPrompt />
      </QueryClientProvider>,
    );
    const root = document.querySelector(".MuiDrawer-root");
    expect(root).not.toBeNull();
    const rules = rulesOf(root);
    expect(Number(rules.base["z-index"])).toBeGreaterThan(1101);
    expect(Number(rules.base["z-index"])).toBeLessThan(1200);
    expect(rules[MD_UP]?.["z-index"]).toBe("1099");
  });

  it("fits a 390 px phone with its title in view and keeps 650 px from md up", () => {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={client}>
        <RunPrompt />
      </QueryClientProvider>,
    );
    const paper = document.querySelector(".MuiDrawer-paper");
    const form = paper.querySelector("form");
    // The right-anchored paper is as wide as the form; wider than the screen
    // pushes its left edge, with the "Run Prompt" title, off the screen.
    expect(within(paper).getByText("Run Prompt")).toBeInTheDocument();
    expect(cssPx(form.style.width, 390)).toBeLessThanOrEqual(390);
    expect(cssPx(form.style.width, 900)).toBe(650);
    expect(cssPx(form.style.width, 1440)).toBe(650);
    // Nothing else on the paper holds it wider on a phone (SideDrawer
    // sets a fixed size by default, so RunPrompt explicitly overrides to auto).
    const rules = rulesOf(paper);
    expect(rules.base["min-width"]).toBeUndefined();
    expect(rules.base.width).toBe("auto");
  });
});
