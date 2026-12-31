import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ChoosePromptTemplateDrawer } from "../ChoosePromptTemplateDrawer";

const mocks = vi.hoisted(() => ({
  axiosGet: vi.fn(),
  deleteMutate: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("notistack", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.enqueueSnackbar }),
  enqueueSnackbar: mocks.enqueueSnackbar,
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => mocks.axiosGet(...args),
  },
  endpoints: {
    develop: {
      runPrompt: {
        promptTemplate: "/model-hub/prompt-base-templates/",
        categories: "/model-hub/prompt-base-templates/get-all-categories/",
      },
    },
  },
}));

vi.mock("src/api/develop/prompt", () => ({
  useDeletePromptTemplate: () => ({
    mutate: mocks.deleteMutate,
    isPending: false,
  }),
}));

vi.mock("src/sections/workbench-v2/store/usePromptStore", () => ({
  usePromptStore: () => ({ setNewPromptModal: vi.fn() }),
}));

vi.mock("src/utils/Mixpanel", () => ({
  Events: { promptMyTemplatesClicked: "prompt_my_templates_clicked" },
  PropertyName: { source: "source" },
  trackEvent: vi.fn(),
}));

vi.mock("../SelectedPromptTemplateDrawer", () => ({
  SelectedPromptTemplateDrawer: () => null,
}));

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-color" />,
}));

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid={`icon-${icon}`} />,
}));

vi.mock("src/components/FormSearchField/FormSearchField", () => ({
  default: ({ placeholder, searchQuery, onChange }) => (
    <input
      aria-label={placeholder}
      value={searchQuery}
      onChange={onChange}
    />
  ),
}));

vi.mock("src/components/EmptyLayout/EmptyLayout", () => ({
  default: ({ title }) => <div>{title}</div>,
}));

describe("ChoosePromptTemplateDrawer", () => {
  beforeEach(() => {
    mocks.axiosGet.mockReset();
    globalThis.IntersectionObserver = class {
      observe() {}
      unobserve() {}
      disconnect() {}
    };
  });

  it("hides the delete action on seeded sample templates while showing it on custom templates", async () => {
    mocks.axiosGet.mockImplementation((url) => {
      if (url.includes("get-all-categories")) {
        return Promise.resolve({ data: { result: ["Coding", "Custom"] } });
      }
      return Promise.resolve({
        data: {
          result: {
            total_count: 2,
            data: [
              {
                id: "sample-1",
                name: "Code Review Assistant",
                category: "Coding",
                is_sample: true,
                created_by: null,
                prompt_config_snapshot: {
                  messages: [
                    { role: "system", content: "Review code carefully." },
                  ],
                },
              },
              {
                id: "custom-1",
                name: "My Custom Prompt",
                category: "Custom",
                is_sample: false,
                created_by: "Alice",
                prompt_config_snapshot: {
                  messages: [{ role: "system", content: "Custom prompt." }],
                },
              },
            ],
          },
        },
      });
    });

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <ChoosePromptTemplateDrawer open onClose={vi.fn()} />
      </QueryClientProvider>,
    );

    expect(
      await screen.findByText("Code Review Assistant"),
    ).toBeInTheDocument();
    expect(screen.getByText("My Custom Prompt")).toBeInTheDocument();

    await waitFor(() => {
      const actionButtons = screen.getAllByRole("button", {
        name: "Template actions",
      });
      expect(actionButtons).toHaveLength(1);
    });
  });

  it("lists a category once, as it is written, and filters by it", async () => {
    mocks.axiosGet.mockImplementation((url) =>
      Promise.resolve({
        data: {
          result: url.includes("get-all-categories")
            ? ["analytics", "RAG & QA", "support", "Support", null]
            : {
                total_count: 1,
                data: [
                  {
                    id: "sample-1",
                    name: "Grounded answers",
                    is_sample: true,
                    prompt_config_snapshot: {
                      messages: [{ role: "system", content: "Cite sources." }],
                    },
                  },
                ],
              },
        },
      }),
    );
    render(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <ChoosePromptTemplateDrawer open onClose={vi.fn()} />
      </QueryClientProvider>,
    );

    expect(await screen.findByText("RAG & QA")).toBeInTheDocument();
    fireEvent.click(screen.getByText("Support"));
    await waitFor(() =>
      expect(mocks.axiosGet).toHaveBeenCalledWith(
        "/model-hub/prompt-base-templates/",
        { params: { page_size: 30, page_number: 0, category: "Support" } },
      ),
    );

    // An older lower-case category gets a capital; the filter keeps its name.
    expect(screen.queryByText("analytics")).toBeNull();
    fireEvent.click(screen.getByText("Analytics"));
    await waitFor(() =>
      expect(mocks.axiosGet).toHaveBeenCalledWith(
        "/model-hub/prompt-base-templates/",
        { params: { page_size: 30, page_number: 0, category: "analytics" } },
      ),
    );
  });
});
