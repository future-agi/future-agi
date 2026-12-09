import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { cssAtWidth } from "src/components/traceDetail/__tests__/phoneWidth.helpers";
import ObserveHeader from "../ObserveHeader";

// At a 390 px phone the Observe header's action buttons (Reload, the export
// controls, Docs, Settings, Share) did not fit one line and, held whole at the
// right edge, ran off the left side of the window ("…ns" of "Export options").
// jsdom has no layout, so these tests read the rules that apply at each width.
const h = vi.hoisted(() => ({
  observeId: "project-1",
  pathname: "/dashboard/observe/project-1/llm-tracing",
  projectName:
    "support-agent-production-replica-project-with-a-name-longer-than-the-row",
}));

// Scheduled export controls follow the integrations role; act as an admin.
vi.mock("src/sections/settings/integrations/access", async (original) => ({
  ...(await original()),
  useCanManageIntegrations: () => true,
}));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => vi.fn(),
  useParams: () => ({ observeId: h.observeId }),
  useLocation: () => ({ pathname: h.pathname }),
}));
vi.mock("src/routes/hooks/use-url-state", async (importOriginal) => ({
  ...(await importOriginal()),
  useUrlState: (_key, initial) => [initial, vi.fn()],
}));
vi.mock("src/hooks/use-local-storage", async (importOriginal) => ({
  ...(await importOriginal()),
  getStorage: () => false,
  setStorage: vi.fn(),
}));
vi.mock("src/api/project/project-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetProjectDetails: () => ({ data: null }),
}));
vi.mock("../LLMTracing/common", async (importOriginal) => ({
  ...(await importOriginal()),
  useProjectList: () => ({
    data: [{ id: h.observeId, name: h.projectName }],
    isLoading: false,
  }),
}));
// Icons render as named stubs, so no glyph needs registering and no
// "Missing offline icon" label joins a button's name.
vi.mock("src/components/iconify", async (importOriginal) => ({
  ...(await importOriginal()),
  default: ({ icon }) => <span data-testid={icon} />,
}));
vi.mock("src/components/tooltip/CustomTooltip", async (importOriginal) => {
  const MockTooltip = ({ children }) => children;
  MockTooltip.propTypes = { children: PropTypes.node };
  return { ...(await importOriginal()), default: MockTooltip };
});
vi.mock("src/components/share-dialog", async (importOriginal) => ({
  ...(await importOriginal()),
  ShareDialog: () => null,
}));
vi.mock("src/sections/project/TagEditor", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => <span data-testid="tag-editor" />,
}));
vi.mock("../../project-detail/ConfigureProject", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => null,
}));

let client;

const renderHeader = (text = "LLM Tracing") =>
  render(
    <QueryClientProvider client={client}>
      <ObserveHeader text={text} refreshData={vi.fn()} />
    </QueryClientProvider>,
  );

// The tooltips are pass-through here, as the real one adds no element.
const headerParts = () => {
  const share = screen.getByTestId("solar:share-linear").closest("button");
  const icons = share.parentElement;
  return { icons };
};

beforeEach(() => {
  h.observeId = "project-1";
  h.pathname = "/dashboard/observe/project-1/llm-tracing";
  client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
});

afterEach(() => {
  client.clear();
});

describe("Observe project header at phone width", () => {
  it("wraps the action buttons inside the window instead of past its left edge", () => {
    renderHeader();
    const { icons } = headerParts();
    expect(icons).toContainElement(
      screen.getByRole("button", { name: "Export options" }),
    );

    expect(cssAtWidth(icons, "flex-wrap", 390)).toBe("wrap");
    expect(cssAtWidth(icons, "flex-shrink", 390)).toBe("1");
    expect(cssAtWidth(icons, "min-width", 390)).toMatch(/^0(px)?$/);
  });

  it("keeps the desktop action buttons whole on one line as today", () => {
    renderHeader();
    const { icons } = headerParts();

    expect(cssAtWidth(icons, "flex-wrap", 1440)).toBe("");
    expect(cssAtWidth(icons, "flex-shrink", 1440)).toBe("0");
  });
});
