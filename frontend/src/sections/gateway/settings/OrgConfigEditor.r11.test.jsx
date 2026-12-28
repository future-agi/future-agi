import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import OrgConfigEditor from "./OrgConfigEditor";
import AdmissionCapEditor from "../budgets/admission/AdmissionCapEditor";
import { createFakeBackend } from "../budgets/admission/testing/serverFake";

const { get, stub, role } = vi.hoisted(() => ({
  get: vi.fn(),
  role: { canEdit: true },
  stub: () => ({ default: () => null }),
}));
vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: {
    gateway: {
      updateConfig: (id) => `/agentcc/gateways/${id}/update-config/`,
      orgConfig: { active: "/agentcc/org-configs/active/" },
      apiKeys: "/agentcc/api-keys/",
    },
  },
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a" }),
}));
vi.mock("../hooks/useGatewayAdmin", () => ({
  useGatewayAdmin: () => ({ canEdit: role.canEdit }),
}));
vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({ gatewayId: "gw-1" }),
}));
vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: { org_sections_enforced: ["budgets"] } }),
}));
vi.mock("./ProviderConfigTab", stub);
vi.mock("./GuardrailConfigTab", stub);
vi.mock("./RoutingConfigTab", stub);
vi.mock("./CacheConfigTab", stub);
vi.mock("./RateLimitingConfigTab", stub);
vi.mock("./BudgetsConfigTab", stub);
vi.mock("./SecurityConfigTab", () => ({
  default: ({ logStorageRef }) => (
    <div ref={logStorageRef} data-testid="gateway-log-storage-section" />
  ),
}));
vi.mock("./AlertingConfigTab", stub);
vi.mock("./ModelDatabaseConfigTab", stub);
vi.mock("./ModelMapConfigTab", stub);

const CONFIG = { organization: "org-a", admission_cap_ledger: "ready" };
const scrollIntoView = vi.fn();
const originalMatchMedia = window.matchMedia;
const originalScroll = Object.getOwnPropertyDescriptor(
  HTMLElement.prototype,
  "scrollIntoView",
);

const makeClient = () =>
  new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });

function renderEditor(props = {}) {
  const client = makeClient();
  return render(
    <QueryClientProvider client={client}>
      <OrgConfigEditor
        open
        onClose={vi.fn()}
        initialConfig={CONFIG}
        defaultTab="budgets"
        {...props}
      />
    </QueryClientProvider>,
  );
}

beforeEach(() => {
  vi.clearAllMocks();
  role.canEdit = true;
  get.mockResolvedValue({ data: { status: true, result: CONFIG } });
  Object.defineProperty(HTMLElement.prototype, "scrollIntoView", {
    configurable: true,
    value: scrollIntoView,
  });
});

afterEach(() => {
  window.matchMedia = originalMatchMedia;
  if (originalScroll) {
    Object.defineProperty(
      HTMLElement.prototype,
      "scrollIntoView",
      originalScroll,
    );
  } else {
    delete HTMLElement.prototype.scrollIntoView;
  }
});

describe("Admission shortcut", () => {
  it("scrolls to the admission panel and focuses its heading on entry", async () => {
    renderEditor({ focusAdmission: true });
    const heading = screen.getByRole("heading", {
      name: "Admission cap activation",
    });
    const panel = screen.getByTestId("admission-cap-policy");
    await waitFor(() => expect(heading).toHaveFocus());
    expect(heading).toHaveAttribute("tabindex", "-1");
    expect(scrollIntoView).toHaveBeenCalledTimes(1);
    expect(scrollIntoView.mock.contexts[0]).toBe(panel);
  });

  it("scrolls Security to log storage from its link", async () => {
    renderEditor({ defaultTab: "security", focusLogStorage: true });
    await waitFor(() => expect(scrollIntoView).toHaveBeenCalledTimes(1));
    expect(scrollIntoView.mock.contexts[0]).toBe(
      screen.getByTestId("gateway-log-storage-section"),
    );
  });

  it("does not scroll or move focus on ordinary editor entry", async () => {
    renderEditor();
    await screen.findByText("No admission caps configured");
    expect(
      screen.getByRole("heading", { name: "Admission cap activation" }),
    ).not.toHaveFocus();
    expect(scrollIntoView).not.toHaveBeenCalled();
  });
});

function setViewport(width) {
  window.matchMedia = vi.fn((query) => ({
    matches: width === 390 && query === "(max-width:639.95px)",
    media: query,
    addEventListener: () => {},
    removeEventListener: () => {},
    addListener: () => {},
    removeListener: () => {},
  }));
}

const draftHelp =
  "Activate this draft or discard it before switching tabs or closing the editor.";

async function openFirstDraft(props) {
  get.mockImplementation(createFakeBackend().get);
  renderEditor({ ...props, initialConfig: null });
  await startDraft();
}

async function startDraft() {
  fireEvent.click(
    await screen.findByRole("button", { name: "Create activation draft" }),
  );
  await waitFor(() =>
    expect(screen.getByTestId("admission-keys-status")).toHaveAttribute(
      "data-state",
      "ready",
    ),
  );
}

describe("Admission draft navigation", () => {
  it("focuses the explanation at the start of a new draft and offers a way out there", async () => {
    await openFirstDraft();
    const draft = screen.getByTestId("admission-draft");
    const help = within(draft).getByText(draftHelp);
    const discard = within(draft).getByRole("button", {
      name: "Discard draft",
      exact: true,
    });
    const firstFieldAction = within(draft).getByRole("button", {
      name: "Add agent cap",
    });
    expect(help).toHaveFocus();
    expect(
      discard.compareDocumentPosition(firstFieldAction) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    fireEvent.click(discard);
    expect(draft).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Create activation draft" }),
    ).toHaveFocus();
  });

  it("lets you discard the draft even if another edit blocks activation", async () => {
    get.mockImplementation(createFakeBackend().get);
    const client = makeClient();
    const panel = (blocked) => (
      <QueryClientProvider client={client}>
        <AdmissionCapEditor gatewayId="gw-1" blocked={blocked} />
      </QueryClientProvider>
    );
    const { rerender } = render(panel(false));
    await startDraft();
    rerender(panel(true));
    expect(
      screen.getByRole("button", { name: "Activate draft" }),
    ).toBeDisabled();
    const discard = screen.getByRole("button", {
      name: "Discard draft",
      exact: true,
    });
    expect(discard).toBeEnabled();
    fireEvent.click(discard);
    expect(screen.queryByTestId("admission-draft")).not.toBeInTheDocument();
  });

  it.each([1440, 390])(
    "explains blocked close, cancel, tab, and Escape attempts at %ipx without dropping the draft",
    async (width) => {
      setViewport(width);
      const onClose = vi.fn();
      await openFirstDraft({ onClose });
      const dialog = screen.getByRole("dialog");
      const help = within(dialog).getByText(draftHelp);
      const controls = [
        within(dialog).getByRole("button", { name: "Close" }),
        within(dialog).getByRole("button", { name: "Cancel" }),
        within(dialog).getByRole("tab", { name: "Routing" }),
      ];
      for (const control of [
        ...controls,
        ...within(dialog).getAllByRole("tab"),
      ]) {
        expect(control).toHaveAttribute("aria-disabled", "true");
        expect(control).toHaveAccessibleDescription(draftHelp);
      }
      for (const control of controls) {
        act(() => control.focus());
        fireEvent.click(control);
        expect(help).toHaveFocus();
      }
      const addCap = screen.getByRole("button", { name: "Add agent cap" });
      act(() => addCap.focus());
      fireEvent.keyDown(addCap, { key: "Escape" });
      expect(help).toHaveFocus();
      expect(onClose).not.toHaveBeenCalled();
      expect(screen.getByRole("tab", { name: "Budgets" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      fireEvent.click(
        screen.getByRole("button", { name: "Discard draft", exact: true }),
      );
      fireEvent.click(screen.getByRole("tab", { name: "Routing" }));
      expect(screen.getByRole("tab", { name: "Routing" })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      fireEvent.keyDown(dialog, { key: "Escape" });
      expect(onClose).toHaveBeenCalledTimes(1);
    },
  );
});

const UNBOUND_CONFIG = {
  organization: "org-a",
  version: 1,
  budgets: {
    enabled: true,
    admission_caps_enabled: true,
    agents: { worker: { limit: 25, period: "daily" } },
  },
  routing: {},
};
const EMPTY_CONFIG = { organization: "org-a", version: 1 };

describe.each([1440, 390])("Viewing organization config at %ipx", (width) => {
  beforeEach(() => {
    setViewport(width);
    role.canEdit = false;
  });

  it.each([
    ["caps are configured", UNBOUND_CONFIG],
    ["the panel is empty", EMPTY_CONFIG],
  ])("offers Close, not editing controls, when %s", async (_, config) => {
    get.mockImplementation(createFakeBackend({ config }).get);
    const onClose = vi.fn();
    renderEditor({ initialConfig: config, onClose });
    await screen.findByTestId("admission-policy-current");
    const dialog = screen.getByRole("dialog", {
      name: "View organization config",
    });
    const view = within(dialog);
    expect(
      view.queryByRole("button", { name: "Cancel" }),
    ).not.toBeInTheDocument();
    expect(
      view.queryByRole("button", { name: "Save and activate" }),
    ).not.toBeInTheDocument();
    expect(view.queryByTestId("admission-edit")).not.toBeInTheDocument();
    expect(view.queryByTestId("admission-deactivate")).not.toBeInTheDocument();
    fireEvent.click(view.getByText("Close", { selector: "button" }));
    expect(onClose).toHaveBeenCalledTimes(1);
  });

  it("keeps the missing-binding warning and directs the viewer to an Owner or Admin", async () => {
    get.mockImplementation(createFakeBackend({ config: UNBOUND_CONFIG }).get);
    renderEditor({ initialConfig: UNBOUND_CONFIG });
    const warning = await screen.findByTestId("admission-bindings-missing");
    expect(warning).toHaveTextContent(
      /gateway refuses requests from every execution key/i,
    );
    expect(warning).toHaveTextContent(
      "Ask an Owner or Admin to link keys to agents and activate the policy again.",
    );
    expect(warning).not.toHaveTextContent(
      "Edit the caps, link keys to agents and activate again.",
    );
  });
});
