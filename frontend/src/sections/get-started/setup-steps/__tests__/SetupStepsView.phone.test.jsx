/* eslint-disable react/prop-types */
// At 390x844, right after sign-in, Get started squeezed the "Add provider
// keys" step into a narrow right column, one word per line, with its "Next"
// button cut off at the right edge. Below the md breakpoint the step list and
// the open step stack, each the full width; from md up they sit side by side.
// jsdom does no layout and does not apply media rules: this reads the rules
// that apply at each width.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderWithRouter, screen } from "src/utils/test-utils";
import SetupStepsView from "../SetupStepsView";

const http = vi.hoisted(() => ({ get: vi.fn() }));

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: http,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { id: "person-a", organization_role: "Owner" },
  }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  handleOnDocsClicked: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("src/components/external-content/ExternalContentFrame", () => ({
  default: () => null,
}));

beforeEach(() => {
  http.get.mockReset();
  http.get.mockResolvedValue({ data: { status: true, result: {} } });
});

const renderSteps = async (currentLabel) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const view = renderWithRouter(
    <QueryClientProvider client={client}>
      <SetupStepsView
        data={{}}
        currentLabel={currentLabel}
        setCurrentLabel={vi.fn()}
        setShowDemoModal={vi.fn()}
      />
    </QueryClientProvider>,
    { route: `/dashboard/get-started?tab=${currentLabel}` },
  );
  await act(async () => {});
  return view;
};

// The style an element gets at a viewport width: its own rules plus the
// media rules (such as MUI's breakpoints) that match that width.
const styleAt = (element, width) => {
  const computed = window.getComputedStyle(element);
  const style = {};
  for (const name of Array.from(computed)) {
    style[name] = computed.getPropertyValue(name);
  }
  for (const sheet of Array.from(document.styleSheets)) {
    for (const rule of Array.from(sheet.cssRules)) {
      const media = rule.media?.mediaText;
      if (!media) continue;
      const min = /min-width:\s*([\d.]+)px/.exec(media);
      const max = /max-width:\s*([\d.]+)px/.exec(media);
      if (min && width < Number(min[1])) continue;
      if (max && width > Number(max[1])) continue;
      for (const inner of Array.from(rule.cssRules)) {
        if (inner.selectorText && element.matches(inner.selectorText)) {
          for (const name of Array.from(inner.style)) {
            style[name] = inner.style.getPropertyValue(name);
          }
        }
      }
    }
  }
  return style;
};

const PHONE = 390;
const DESKTOP = 1440;

describe("Get started at phone width: the open step gets the full width", () => {
  it("stacks the step list above the open step", async () => {
    const { container } = await renderSteps("addKeys");
    const stepBox = container.firstElementChild;

    expect(styleAt(stepBox, PHONE)["flex-direction"]).toBe("column");
    expect(styleAt(stepBox, DESKTOP)["flex-direction"]).toBe("row");
  });

  it("gives the open step the whole width, not what is left of the list", async () => {
    const { container } = await renderSteps("addKeys");
    const stepContent = container.firstElementChild.lastElementChild;

    expect(styleAt(stepContent, PHONE).width).toBe("100%");
    expect(styleAt(stepContent, DESKTOP).width).toBe("calc(100% - 290px)");
  });

  it("draws the divider across, not down, when stacked", async () => {
    const { container } = await renderSteps("addKeys");
    const dividers = Array.from(
      container.firstElementChild.querySelectorAll(":scope > hr"),
    );

    expect(dividers).toHaveLength(1);
    const phone = styleAt(dividers[0], PHONE);
    const desktop = styleAt(dividers[0], DESKTOP);
    expect(phone["border-bottom-width"]).toBe("thin");
    expect(phone["border-right-width"]).toMatch(/^0(px)?$/);
    expect(desktop["border-right-width"]).toBe("thin");
    expect(desktop["border-bottom-width"]).toMatch(/^0(px)?$/);
  });

  it("lists the provider cards in one column on a phone", async () => {
    const { container } = await renderSteps("addKeys");
    const stepContent = container.firstElementChild.lastElementChild;
    const grid = Array.from(stepContent.querySelectorAll("*")).find(
      (el) => window.getComputedStyle(el).display === "grid",
    );

    expect(grid).toBeTruthy();
    expect(styleAt(grid, PHONE)["grid-template-columns"]).toBe("1fr");
    expect(styleAt(grid, DESKTOP)["grid-template-columns"]).toBe("1fr 1fr");
    expect(screen.getByRole("button", { name: "Next" })).toBeInTheDocument();
  });
});
