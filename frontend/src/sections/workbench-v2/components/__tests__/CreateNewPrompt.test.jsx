import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import CreateNewPrompt from "../CreateNewPrompt";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  navigate: vi.fn(),
  folder: "folder-1",
  setSelectTemplateDrawerOpen: vi.fn(),
}));

vi.mock("react-router", async () => {
  const actual = await vi.importActual("react-router");
  return {
    ...actual,
    useNavigate: () => mocks.navigate,
    useParams: () => ({ folder: mocks.folder }),
  };
});

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post },
  endpoints: {
    develop: {
      runPrompt: {
        createPromptDraft: "/model-hub/prompt-templates/create-draft/",
      },
    },
  },
}));

vi.mock("src/utils/Mixpanel", () => ({
  Events: {
    promptCreateClicked: "promptCreateClicked",
    promptNewPromptModeSelected: "promptNewPromptModeSelected",
  },
  PropertyName: { click: "click", type: "type" },
  trackEvent: vi.fn(),
}));

vi.mock("../../store/usePromptStore", () => ({
  usePromptStore: () => ({
    selectTemplateDrawerOpen: false,
    setSelectTemplateDrawerOpen: mocks.setSelectTemplateDrawerOpen,
  }),
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

vi.mock("src/components/svg-color", () => ({
  default: () => null,
}));

const theme = createTheme();

function renderModal(props = {}) {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <CreateNewPrompt open onClose={vi.fn()} isLoading={false} {...props} />
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("CreateNewPrompt — lazy draft creation (OME-1652 AC3)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.folder = "folder-1";
  });

  it("does NOT POST createPromptDraft when opening and leaving without editing", () => {
    const onClose = vi.fn();
    const { unmount } = renderModal({ onClose });

    fireEvent.click(screen.getByText("Start from scratch"));
    expect(mocks.post).not.toHaveBeenCalled();

    unmount();
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("navigates to /dashboard/workbench/create/new with folder & mode state on Start from scratch", () => {
    const onClose = vi.fn();
    renderModal({ onClose });

    fireEvent.click(screen.getByText("Start from scratch"));

    expect(mocks.post).not.toHaveBeenCalled();
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/workbench/create/new",
      {
        state: {
          fromOption: "start_from_scratch",
          promptFolder: "folder-1",
        },
      },
    );
    expect(onClose).toHaveBeenCalledTimes(1);
    expect(mocks.setSelectTemplateDrawerOpen).toHaveBeenCalledWith(false);
  });

  it("does NOT POST createPromptDraft on Generate with AI and passes gen_ai state", () => {
    renderModal();

    fireEvent.click(screen.getByText("Generate with AI"));

    expect(mocks.post).not.toHaveBeenCalled();
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/workbench/create/new",
      {
        state: {
          fromOption: "gen_ai",
          promptFolder: "folder-1",
        },
      },
    );
  });

  it("omits promptFolder for virtual folders (all / my-templates)", () => {
    mocks.folder = "all";
    renderModal();

    fireEvent.click(screen.getByText("Start from scratch"));

    expect(mocks.post).not.toHaveBeenCalled();
    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/workbench/create/new",
      {
        state: {
          fromOption: "start_from_scratch",
        },
      },
    );
  });

  it("never navigates to an undefined id (guards the camelCase regression)", () => {
    renderModal();
    fireEvent.click(screen.getByText("Start from scratch"));

    expect(mocks.navigate).toHaveBeenCalled();
    const targetUrl = mocks.navigate.mock.calls[0][0];
    expect(targetUrl).toBe("/dashboard/workbench/create/new");
    expect(targetUrl).not.toContain("undefined");
  });

  it("renders with ClosableDialog accessible Close button and opens template drawer without posting a draft (OME-1652)", () => {
    const onClose = vi.fn();
    renderModal({ onClose });

    const closeBtn = screen.getByRole("button", { name: "Close" });
    fireEvent.click(closeBtn);
    expect(onClose).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByText("Start with a template"));
    expect(mocks.post).not.toHaveBeenCalled();
    expect(mocks.setSelectTemplateDrawerOpen).toHaveBeenCalledWith(true);
  });
});
