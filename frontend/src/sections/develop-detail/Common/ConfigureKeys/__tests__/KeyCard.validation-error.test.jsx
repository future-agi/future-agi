import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post },
  endpoints: {
    develop: {
      apiKey: {
        create: "/model-hub/api-keys/",
        update: "/model-hub/api-keys/",
        delete: (id) => `/model-hub/api-keys/${id}/`,
      },
    },
  },
}));

vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: mocks.enqueueSnackbar,
}));

vi.mock("@iconify/react", () => ({
  // eslint-disable-next-line react/prop-types
  Icon: ({ icon }) => <span data-testid={`icon-${icon}`} />,
  addIcon: vi.fn(),
}));

vi.mock("src/components/image", () => ({
  // eslint-disable-next-line react/prop-types
  default: ({ alt }) => <img alt={alt || ""} />,
}));

vi.mock("src/api/evaluations/decision-models", () => ({
  decisionModelsQueryKey: ["decision-models"],
}));

import KeyCard from "../KeyCard";

const theme = createTheme({
  palette: {
    status: {
      success: { fg: "#16a34a" },
      error: { fg: "#dc2626", bg: "#fee2e2", border: "#fca5a5" },
      warning: { fg: "#d97706", bg: "#fef3c7", border: "#fcd34d" },
    },
  },
});

const renderCard = (props) => {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
  const rendered = render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={theme}>
        <KeyCard {...props} />
      </ThemeProvider>
    </QueryClientProvider>,
  );
  return { ...rendered, queryClient, invalidateSpy };
};

describe("KeyCard provider validation error surfacing", () => {
  beforeEach(() => {
    mocks.post.mockReset();
    mocks.enqueueSnackbar.mockReset();
  });

  it("surfaces backend key rejection message inline and via error snackbar without marking saved", async () => {
    const rejectionMessage =
      "The provider rejected this API key. Check that the key is valid and active, then try again.";
    mocks.post.mockRejectedValueOnce({
      response: {
        status: 400,
        data: {
          status: false,
          result: rejectionMessage,
        },
      },
    });
    const onKeySaved = vi.fn();

    renderCard({
      data: {
        provider: "openai",
        display_name: "OpenAI",
        type: "text",
        hasKey: false,
        maskedKey: "",
      },
      onDeleteClick: vi.fn(),
      onKeySaved,
    });

    const input = screen.getByLabelText("API Key");
    fireEvent.focus(input);
    fireEvent.change(input, {
      target: { value: "invalid-openai-key-sample" },
    });

    const addButton = screen.getByRole("button", { name: "save" });
    fireEvent.click(addButton);

    await waitFor(() => {
      expect(mocks.post).toHaveBeenCalledTimes(1);
      expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(rejectionMessage, {
        variant: "error",
      });
    });

    expect(await screen.findByText(rejectionMessage)).toBeTruthy();
    expect(onKeySaved).not.toHaveBeenCalled();
    expect(screen.queryByTestId("icon-gg-check-o")).toBeNull();
  });

  it("renders 'Not verified' without a green checkmark when verification_status is not_verified", () => {
    renderCard({
      data: {
        provider: "openai",
        display_name: "OpenAI",
        hasKey: true,
        maskedKey: "sk-****1234",
        verification_status: "not_verified",
        type: "string",
      },
      onDeleteClick: vi.fn(),
      onKeySaved: vi.fn(),
    });

    expect(screen.getByTestId("key-not-verified-badge")).toHaveTextContent(
      "Not verified",
    );
    expect(screen.queryByTestId("key-verified-check")).toBeNull();
  });

  it("invalidates get-started first-checks when creating a provider key", async () => {
    mocks.post.mockResolvedValueOnce({
      data: { status: true, result: { verification_status: "verified" } },
    });

    const { invalidateSpy } = renderCard({
      data: {
        provider: "openai",
        display_name: "OpenAI",
        type: "text",
        hasKey: false,
        maskedKey: "",
      },
      onDeleteClick: vi.fn(),
      onKeySaved: vi.fn(),
    });

    const input = screen.getByLabelText("API Key");
    fireEvent.focus(input);
    fireEvent.change(input, { target: { value: "valid-provider-key-sample" } });
    fireEvent.click(screen.getByRole("button", { name: "save" }));

    await waitFor(() => {
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: ["get-started", "first-checks"],
      });
    });
    expect(invalidateSpy).not.toHaveBeenCalledWith({
      queryKey: ["currentLabel"],
    });
  });

  it("invalidates get-started first-checks when updating an existing provider key", async () => {
    mocks.post.mockResolvedValueOnce({
      data: { status: true, result: { verification_status: "verified" } },
    });

    const { invalidateSpy } = renderCard({
      data: {
        provider: "openai",
        display_name: "OpenAI",
        type: "text",
        hasKey: true,
        maskedKey: "sk-****1234",
      },
      onDeleteClick: vi.fn(),
      onKeySaved: vi.fn(),
    });

    fireEvent.click(screen.getByRole("button", { name: "Edit key" }));
    const input = screen.getByLabelText("API Key");
    fireEvent.change(input, { target: { value: "updated-provider-key-sample" } });
    fireEvent.click(screen.getByRole("button", { name: "save" }));

    await waitFor(() => {
      expect(invalidateSpy).toHaveBeenCalledWith({
        queryKey: ["get-started", "first-checks"],
      });
    });
  });

  it("renders the API Key label above the input-and-action row so actions align with the input box", () => {
    renderCard({
      data: {
        provider: "anthropic",
        display_name: "Anthropic",
        type: "text",
        hasKey: false,
        maskedKey: "",
      },
      onDeleteClick: vi.fn(),
      onKeySaved: vi.fn(),
    });

    const label = screen.getByText("API Key");
    const input = screen.getByLabelText("API Key");
    const row = screen.getByTestId("key-card-input-row");
    expect(label.tagName).toBe("LABEL");
    expect(row).not.toContainElement(label);
    expect(row).toContainElement(input);
    expect(row).toHaveStyle({ alignItems: "flex-start" });
  });

  it("sizes configured Edit and Delete buttons to 28px to match the API Key input height", () => {
    renderCard({
      data: {
        provider: "openai",
        display_name: "OpenAI",
        type: "text",
        hasKey: true,
        maskedKey: "sk-****1234",
      },
      onDeleteClick: vi.fn(),
      onKeySaved: vi.fn(),
    });

    const editBtn = screen.getByRole("button", { name: "Edit key" });
    const deleteBtn = screen.getByRole("button", { name: "Delete key" });
    expect(editBtn).toHaveStyle({ height: "28px", width: "28px" });
    expect(deleteBtn).toHaveStyle({ height: "28px", width: "28px" });
  });
});
