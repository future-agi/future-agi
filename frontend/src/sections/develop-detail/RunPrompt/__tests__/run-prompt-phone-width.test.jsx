import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MD_UP, cssPx, rulesOf } from "src/utils/__tests__/styleRules";

const SM_UP = "@media(min-width:600px)";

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

// The emotion declarations the drawer's root sets on its paper
// (`.<root class> .MuiDrawer-paper`), by media query ("base" covers xs).
function paperRulesFromRoot(root) {
  const css = [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n");
  const out = {};
  [...(root?.classList ?? [])]
    .filter((c) => c.startsWith("css-"))
    .forEach((cls) => {
      const re = new RegExp(
        `(@media[^{]*\\{)?\\.${cls} \\.MuiDrawer-paper\\{([^}]*)\\}`,
        "g",
      );
      for (const m of css.matchAll(re)) {
        let media = m[1] ? m[1].slice(0, -1).replace(/\s+/g, "") : "base";
        if (media === "@media(min-width:0px)") media = "base";
        out[media] = out[media] ?? {};
        m[2].split(";").forEach((decl) => {
          const i = decl.indexOf(":");
          if (i > 0)
            out[media][decl.slice(0, i).trim()] = decl.slice(i + 1).trim();
        });
      }
    });
  return out;
}

describe("Run prompt drawer width on a phone", () => {
  // The right-anchored paper sizes to its form plus the theme's 1px left
  // border (border-box). The min(650px, 100vw) form on a 390px phone made the
  // paper 391px wide, starting at x=-1.
  it("is no wider than a 390 px phone with its form, starts at its left edge and is unchanged from sm up", () => {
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
    const rules = paperRulesFromRoot(paper.closest(".MuiDrawer-root"));

    const viewport = 390;
    const content = cssPx(form.style.width, viewport);
    // The theme gives a right drawer's paper a 1px left border unless the
    // drawer drops it.
    const border = parseFloat(rules.base?.["border-left-width"] ?? "1");
    const max = cssPx(rules.base?.["max-width"] ?? `${Infinity}px`, viewport);
    const paperWidth = Math.min(content + border, max);
    expect(viewport - paperWidth).toBeGreaterThanOrEqual(0);
    expect(content + border).toBeLessThanOrEqual(paperWidth);
    // Nothing on the paper itself holds it wider on a phone (SideDrawer
    // sets a fixed size by default, so RunPrompt explicitly overrides to auto).
    expect(rulesOf(paper).base.width).toBe("auto");

    // From sm up: no max width and the 1px border, as before.
    expect(rules[SM_UP]?.["max-width"]).toBe("none");
    expect(rules[SM_UP]?.["border-left-width"]).toBe("1px");
    expect(rules[MD_UP]).toBeUndefined();
  });
});
