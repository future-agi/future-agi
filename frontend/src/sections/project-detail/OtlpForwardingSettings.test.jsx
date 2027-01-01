import React from "react";
import { fireEvent, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import OtlpForwardingSettings from "./OtlpForwardingSettings";

const mocks = vi.hoisted(() => ({
  useGetOtlpForwarding: vi.fn(),
  useSaveOtlpForwarding: vi.fn(),
  useTestOtlpForwarding: vi.fn(),
  useCanManageIntegrations: vi.fn(),
}));

vi.mock("src/api/project/otlp-forwarding", () => ({
  useGetOtlpForwarding: (...args) => mocks.useGetOtlpForwarding(...args),
  useSaveOtlpForwarding: (...args) => mocks.useSaveOtlpForwarding(...args),
  useTestOtlpForwarding: (...args) => mocks.useTestOtlpForwarding(...args),
}));

vi.mock("src/sections/settings/integrations/access", () => ({
  useCanManageIntegrations: () => mocks.useCanManageIntegrations(),
}));

vi.mock("src/components/iconify", () => ({
  default: () => null,
}));

const DEFAULT_CONFIG = {
  endpoint_url: "https://otel.example.com/v1/traces",
  enabled: true,
  sampling_ratio: 1,
  has_headers: false,
};

describe("OtlpForwardingSettings inline error messages", () => {
  beforeEach(() => {
    mocks.useCanManageIntegrations.mockReturnValue(true);
    mocks.useGetOtlpForwarding.mockReturnValue({ data: DEFAULT_CONFIG });
    mocks.useSaveOtlpForwarding.mockReturnValue({
      mutate: vi.fn(),
      isPending: false,
    });
    mocks.useTestOtlpForwarding.mockReturnValue({
      mutate: vi.fn(),
      isPending: false,
      data: undefined,
      error: null,
    });
  });

  it("shows the flattened 400 server validation reason on Save error", () => {
    const serverReason = "endpoint_url: endpoint_url host could not be resolved";
    mocks.useSaveOtlpForwarding.mockReturnValue({
      mutate: (_payload, options) => {
        options?.onError?.({
          status: false,
          code: "invalid",
          statusCode: 400,
          error: serverReason,
          detail: serverReason,
          message: serverReason,
          result: serverReason,
        });
      },
      isPending: false,
    });

    render(<OtlpForwardingSettings projectId="proj-1" />);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(screen.getByText(serverReason)).toBeInTheDocument();
    expect(
      screen.queryByText("Could not save trace forwarding settings"),
    ).not.toBeInTheDocument();
  });

  it("shows the flattened 429 rate-limit message on Send test span error", () => {
    const rateLimitMessage = "Too many test pings. Try again in a minute.";
    mocks.useTestOtlpForwarding.mockReturnValue({
      mutate: vi.fn(),
      isPending: false,
      data: undefined,
      error: {
        statusCode: 429,
        code: "rate_limited",
        message: rateLimitMessage,
        result: rateLimitMessage,
      },
    });

    render(<OtlpForwardingSettings projectId="proj-1" />);

    expect(screen.getByText(rateLimitMessage)).toBeInTheDocument();
    expect(
      screen.queryByText(/could not reach the server/i),
    ).not.toBeInTheDocument();
  });

  it("shows the flattened 400 server message on Send test span error", () => {
    const message = "No OTLP destination is configured.";
    mocks.useTestOtlpForwarding.mockReturnValue({
      mutate: vi.fn(),
      isPending: false,
      data: undefined,
      error: {
        statusCode: 400,
        code: "invalid",
        error: message,
        detail: message,
        message,
        result: message,
      },
    });

    render(<OtlpForwardingSettings projectId="proj-1" />);

    expect(screen.getByText(message)).toBeInTheDocument();
  });

  it("keeps the fallback message for network failures without a status code", () => {
    mocks.useTestOtlpForwarding.mockReturnValue({
      mutate: vi.fn(),
      isPending: false,
      data: undefined,
      error: {
        message: "Network Error",
        transportCode: "ERR_NETWORK",
      },
    });

    render(<OtlpForwardingSettings projectId="proj-1" />);

    expect(
      screen.getByText("Test failed: could not reach the server"),
    ).toBeInTheDocument();
  });

  it("falls back to the generic Save error on 500 responses with Traceback", () => {
    const unsafeBody = "Traceback (most recent call last): internal failure";
    mocks.useSaveOtlpForwarding.mockReturnValue({
      mutate: (_payload, options) => {
        options?.onError?.({
          status: false,
          statusCode: 500,
          error: unsafeBody,
          detail: unsafeBody,
          message: unsafeBody,
          result: unsafeBody,
        });
      },
      isPending: false,
    });

    render(<OtlpForwardingSettings projectId="proj-1" />);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(
      screen.getByText("Could not save trace forwarding settings"),
    ).toBeInTheDocument();
    expect(screen.queryByText(unsafeBody)).not.toBeInTheDocument();
  });

  it("shows the server permission_denied sentence when saving is refused", () => {
    const deniedMessage =
      "Only an organization Owner or Admin can manage trace forwarding.";
    mocks.useSaveOtlpForwarding.mockReturnValue({
      mutate: (_payload, options) => {
        options?.onError?.({
          status: false,
          statusCode: 403,
          code: "permission_denied",
          error: deniedMessage,
          detail: deniedMessage,
          message: deniedMessage,
          result: deniedMessage,
        });
      },
      isPending: false,
    });

    render(<OtlpForwardingSettings projectId="proj-1" />);
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(screen.getByText(deniedMessage)).toBeInTheDocument();
  });
});

describe("OtlpForwardingSettings endpoint change with saved headers", () => {
  const REFUSAL =
    "Re-enter the headers, or clear the saved headers, to change the endpoint URL.";
  // One object, so the component's [config] effect does not re-run each render.
  const SAVED_HEADERS_CONFIG = {
    endpoint_url: "https://vendor-a.example.com/v1/traces",
    enabled: true,
    sampling_ratio: 1,
    has_headers: true,
  };
  let save;

  const changeUrl = (value) =>
    fireEvent.change(screen.getByLabelText("Endpoint URL"), {
      target: { value },
    });

  beforeEach(() => {
    save = vi.fn();
    mocks.useCanManageIntegrations.mockReturnValue(true);
    mocks.useGetOtlpForwarding.mockReturnValue({ data: SAVED_HEADERS_CONFIG });
    mocks.useSaveOtlpForwarding.mockReturnValue({
      mutate: save,
      isPending: false,
    });
    mocks.useTestOtlpForwarding.mockReturnValue({
      mutate: vi.fn(),
      isPending: false,
      data: undefined,
      error: null,
    });
  });

  it("shows the API's refusal when only the URL changed", async () => {
    // The shape the axios interceptor rejects with: the body spread, no response.
    save.mockImplementation((_payload, { onError }) =>
      onError({
        status: false,
        error: REFUSAL,
        detail: REFUSAL,
        message: REFUSAL,
        result: REFUSAL,
        statusCode: 400,
      }),
    );
    render(<OtlpForwardingSettings projectId="p1" />);

    changeUrl("https://vendor-b.example.com/v1/traces");
    const saveButton = screen.getByRole("button", { name: "Save" });
    expect(saveButton).toBeEnabled();
    fireEvent.click(saveButton);

    expect(save.mock.calls[0][0]).not.toHaveProperty("headers");
    expect(await screen.findByText(REFUSAL)).toBeInTheDocument();
    expect(
      screen.queryByText("Could not save trace forwarding settings"),
    ).not.toBeInTheDocument();
  });

  it("sends empty headers after Clear saved headers", () => {
    render(<OtlpForwardingSettings projectId="p1" />);

    changeUrl("https://vendor-b.example.com/v1/traces");
    fireEvent.click(
      screen.getByRole("button", { name: "Clear saved headers" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(save.mock.calls[0][0]).toMatchObject({
      endpoint_url: "https://vendor-b.example.com/v1/traces",
      headers: {},
    });
  });
});
