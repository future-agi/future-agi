import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import OtlpForwardingSettings from "./OtlpForwardingSettings";

const REFUSAL =
  "Re-enter the headers, or clear the saved headers, to change the endpoint URL.";

const state = vi.hoisted(() => ({
  save: vi.fn(),
  // One object, so the component's [config] effect does not re-run each render.
  config: {
    endpoint_url: "https://vendor-a.example.com/v1/traces",
    enabled: true,
    sampling_ratio: 1,
    has_headers: true,
  },
  testError: null,
}));

vi.mock("src/sections/settings/integrations/access", () => ({
  useCanManageIntegrations: () => true,
}));
vi.mock("src/api/project/otlp-forwarding", () => ({
  useGetOtlpForwarding: () => ({ data: state.config }),
  useSaveOtlpForwarding: () => ({ mutate: state.save, isPending: false }),
  useTestOtlpForwarding: () => ({
    mutate: vi.fn(),
    isPending: false,
    error: state.testError,
  }),
}));

const changeUrl = (value) =>
  fireEvent.change(screen.getByLabelText("Endpoint URL"), {
    target: { value },
  });

describe("OtlpForwardingSettings", () => {
  beforeEach(() => {
    state.save.mockReset();
    state.testError = null;
  });

  it("shows the API's refusal when the test span is refused", () => {
    const noDestination = "No OTLP destination is configured.";
    // The shape the axios interceptor rejects with: the body spread, no response.
    state.testError = {
      status: false,
      error: noDestination,
      detail: noDestination,
      message: noDestination,
      result: noDestination,
      statusCode: 400,
    };
    render(<OtlpForwardingSettings projectId="p1" />);

    expect(screen.getByText(noDestination)).toBeInTheDocument();
    expect(
      screen.queryByText("Test failed: could not reach the server"),
    ).not.toBeInTheDocument();
  });

  it("shows the API's refusal when only the URL changed", async () => {
    // The shape the axios interceptor rejects with: the body spread, no response.
    state.save.mockImplementation((_payload, { onError }) =>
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
    const save = screen.getByRole("button", { name: "Save" });
    expect(save).toBeEnabled();
    fireEvent.click(save);

    expect(state.save.mock.calls[0][0]).not.toHaveProperty("headers");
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

    expect(state.save.mock.calls[0][0]).toMatchObject({
      endpoint_url: "https://vendor-b.example.com/v1/traces",
      headers: {},
    });
  });
});
