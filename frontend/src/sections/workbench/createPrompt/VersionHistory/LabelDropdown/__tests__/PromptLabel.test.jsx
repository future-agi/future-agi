import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, fireEvent } from "src/utils/test-utils";
import { enqueueSnackbar } from "notistack";
import PromptLabel from "../PromptLabel";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  delete: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    post: mocks.post,
    delete: mocks.delete,
  },
  endpoints: {
    develop: {
      runPrompt: {
        assignLabels: (promptId, labelId) =>
          `/model-hub/prompt-labels/${promptId}/${labelId}/assign/`,
        deletePromptLabel: (labelId) => `/model-hub/prompt-labels/${labelId}/`,
        removeLabel: () => "/model-hub/prompt-labels/remove/",
      },
    },
  },
}));

vi.mock("react-router", () => ({
  useParams: () => ({ id: "prompt-1" }),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

const renderPromptLabel = (props = {}) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <PromptLabel
        id="label-prod"
        name="production"
        version={{ id: "ver-2", template_version: "v2" }}
        viewOnly={false}
        showRemove={false}
        disabled={false}
        {...props}
      />
    </QueryClientProvider>,
  );
};

describe("PromptLabel — moved_from_versions feedback", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("announces moved_from_versions when assigning a label moves it from another version", async () => {
    mocks.post.mockResolvedValue({
      data: {
        status: true,
        result: {
          template_id: "prompt-1",
          version: "v2",
          label_id: "label-prod",
          label_name: "production",
          moved_from_versions: ["v1"],
        },
      },
    });

    renderPromptLabel();
    fireEvent.click(screen.getByText("production"));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        'Moved "production" from v1 to v2',
        { variant: "info" },
      );
    });
  });

  it("announces multiple previous versions when moved_from_versions has more than one entry", async () => {
    mocks.post.mockResolvedValue({
      data: {
        status: true,
        result: {
          template_id: "prompt-1",
          version: "v3",
          label_id: "label-prod",
          label_name: "production",
          moved_from_versions: ["v1", "v2"],
        },
      },
    });

    renderPromptLabel({ version: { id: "ver-3", template_version: "v3" } });
    fireEvent.click(screen.getByText("production"));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        'Moved "production" from v1, v2 to v3',
        { variant: "info" },
      );
    });
  });

  it("announces plain assignment when moved_from_versions is empty", async () => {
    mocks.post.mockResolvedValue({
      data: {
        status: true,
        result: {
          template_id: "prompt-1",
          version: "v2",
          label_id: "label-prod",
          label_name: "production",
          moved_from_versions: [],
        },
      },
    });

    renderPromptLabel();
    fireEvent.click(screen.getByText("production"));

    await waitFor(() => {
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        'Assigned "production" to v2',
        { variant: "success" },
      );
    });
  });
});
