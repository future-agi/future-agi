import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import { render, screen, waitFor, fireEvent } from "src/utils/test-utils";
import PromptLabel from "../PromptLabel";

const mocks = vi.hoisted(() => ({ post: vi.fn(), delete: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post, delete: mocks.delete },
  endpoints: {
    develop: {
      runPrompt: {
        deletePromptLabel: (id) => `/model-hub/prompt-labels/${id}/`,
        assignLabels: (promptId, id) =>
          `/model-hub/prompt-labels/${promptId}/${id}/assign-label-by-id/`,
        removeLabel: () => "/model-hub/prompt-labels/remove-label/",
      },
    },
  },
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("react-router", async () => {
  const actual = await vi.importActual("react-router");
  return { ...actual, useParams: () => ({ id: "prompt-1" }) };
});

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-color" />,
}));

const renderLabel = (props = {}) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <PromptLabel
        name="production"
        id="label-1"
        version={{ id: "ver-2", template_version: "v2" }}
        viewOnly={false}
        showRemove={false}
        disabled={false}
        {...props}
      />
    </QueryClientProvider>,
  );
};

describe("PromptLabel", () => {
  beforeEach(() => {
    mocks.post.mockReset();
    mocks.delete.mockReset();
    enqueueSnackbar.mockReset();
  });

  it("announces when assigning a label moves it from another version", async () => {
    mocks.post.mockResolvedValue({
      data: {
        result: {
          label_name: "production",
          version: "v2",
          moved_from_versions: ["v1"],
        },
      },
    });

    renderLabel();
    fireEvent.click(screen.getByText("production"));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        'Moved "production" from v1 to v2',
        { variant: "info" },
      );
    });
  });

  it("announces assignment without move details when moved_from_versions is empty", async () => {
    mocks.post.mockResolvedValue({
      data: {
        result: {
          label_name: "production",
          version: "v2",
          moved_from_versions: [],
        },
      },
    });

    renderLabel();
    fireEvent.click(screen.getByText("production"));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        'Assigned "production" to v2',
        { variant: "success" },
      );
    });
  });
});
