import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";

const { enqueueSnackbarMock, axiosPostMock } = vi.hoisted(() => ({
  enqueueSnackbarMock: vi.fn(),
  axiosPostMock: vi.fn(),
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: enqueueSnackbarMock,
  };
});

vi.mock("src/utils/axios", () => ({
  default: {
    post: axiosPostMock,
  },
  endpoints: {
    develop: {
      apiKey: {
        create: "/model-hub/api-keys/",
        update: "/model-hub/api-keys/update/",
      },
    },
  },
}));

vi.mock("src/sections/evals/hooks/useDecisionModels", () => ({
  decisionModelsQueryKey: ["decision-models"],
}));

import { palette } from "src/theme/palette";
import KeyCard from "../KeyCard";

const renderKeyCard = (props) => {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  const theme = createTheme({
    palette: palette("light"),
  });
  return render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={queryClient}>
        <KeyCard {...props} />
      </QueryClientProvider>
    </ThemeProvider>,
  );
};

describe("KeyCard validation error surfacing", () => {
  beforeEach(() => {
    enqueueSnackbarMock.mockReset();
    axiosPostMock.mockReset();
  });

  it("shows provider rejection message and does not call onKeySaved when save returns 400", async () => {
    const serverMessage =
      "The provider rejected this API key. Check that the key is valid and active, then try again.";
    axiosPostMock.mockRejectedValueOnce({
      response: {
        status: 400,
        data: { result: serverMessage },
      },
    });
    const onKeySaved = vi.fn();

    renderKeyCard({
      data: {
        provider: "openai",
        display_name: "OpenAI",
        hasKey: false,
        maskedKey: "",
        type: "string",
      },
      onDeleteClick: vi.fn(),
      onKeySaved,
    });

    const input = screen.getByRole("textbox");
    fireEvent.change(input, { target: { value: "not-a-valid-provider-key" } });

    const saveBtn = screen.getByRole("button", { name: /save/i });
    fireEvent.click(saveBtn);

    await waitFor(() => {
      expect(enqueueSnackbarMock).toHaveBeenCalledWith(serverMessage, {
        variant: "error",
      });
    });
    expect(onKeySaved).not.toHaveBeenCalled();
  });

  it("renders 'Not verified' without a green checkmark when verification_status is not_verified (OME-1798)", () => {
    renderKeyCard({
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
});
