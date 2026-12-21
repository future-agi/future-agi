import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen } from "src/utils/test-utils";
import AddCheckDialog from "../AddCheckDialog";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn().mockResolvedValue({ data: { result: [] } }) },
  endpoints: {
    gateway: {
      protectTemplates: "/agentcc/protect-templates/",
    },
  },
}));

function renderDialog(props = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <AddCheckDialog
        open
        onClose={vi.fn()}
        onPick={vi.fn()}
        onSave={vi.fn()}
        configured={new Set()}
        {...props}
      />
    </QueryClientProvider>,
  );
}

describe("AddCheckDialog Future AGI Eval self-hosted Base URL warning", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("wires checkName to CheckField so self-hosted users see selfhost-cloud-base-url-warning when picking Future AGI Eval", () => {
    vi.stubGlobal("location", {
      ...window.location,
      hostname: "gateway.internal.test",
    });

    renderDialog();
    fireEvent.click(screen.getByText("Future AGI Eval"));

    const input = screen.getByLabelText(/^Base URL/i);
    expect(
      screen.queryByTestId("selfhost-cloud-base-url-warning"),
    ).not.toBeInTheDocument();

    fireEvent.change(input, { target: { value: "https://api.futureagi.com" } });
    expect(
      screen.getByTestId("selfhost-cloud-base-url-warning"),
    ).toBeInTheDocument();

    fireEvent.change(input, { target: { value: "http://localhost:8000" } });
    expect(
      screen.queryByTestId("selfhost-cloud-base-url-warning"),
    ).not.toBeInTheDocument();
  });
});
