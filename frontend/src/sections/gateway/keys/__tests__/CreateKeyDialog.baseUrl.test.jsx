import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";

import CreateKeyDialog from "../CreateKeyDialog";

vi.mock("../hooks/useApiKeys", () => ({
  useCreateApiKey: () => ({
    isPending: false,
    isError: false,
    mutate: (_payload, opts) => {
      opts?.onSuccess?.({ key: "sk-test-local-key" });
    },
  }),
}));

vi.mock("../../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gateway: { baseUrl: "http://localhost:8090" },
    hosted: false,
  }),
}));

describe("OME-1535: CreateKeyDialog Base URL on local self-hosted install", () => {
  beforeEach(() => {
    window.history.pushState({}, "", "http://localhost:3000/dashboard/gateway/keys");
  });

  it("displays http://localhost:8090/v1 in the Base URL field after creating a key", () => {
    render(<CreateKeyDialog open onClose={vi.fn()} gatewayId="default" />);

    fireEvent.change(screen.getByLabelText(/^Name/i), {
      target: { value: "local-dev-key" },
    });
    fireEvent.click(screen.getByRole("button", { name: /^Create$/i }));

    const baseUrlInput = screen.getByLabelText(/Base URL \(OpenAI-compatible\)/i);
    expect(baseUrlInput.value).toBe("http://localhost:8090/v1");
  });
});
