import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import OtlpForwardingSettings from "../OtlpForwardingSettings";

const h = vi.hoisted(() => ({ get: vi.fn(), put: vi.fn(), post: vi.fn() }));
const access = vi.hoisted(() => ({ canManage: true }));
vi.mock("src/sections/settings/integrations/access", async (original) => ({
  ...(await original()),
  useCanManageIntegrations: () => access.canManage,
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: h.get, put: h.put, post: h.post },
}));
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid={icon} />,
}));

afterEach(() => {
  cleanup();
  Object.values(h).forEach((f) => f.mockReset());
  access.canManage = true;
});

const config = (over = {}) => ({
  data: {
    result: {
      endpoint_url: "https://otel.example.com/v1/traces",
      enabled: true,
      sampling_ratio: 0.5,
      has_headers: true,
      ...over,
    },
  },
});

const renderForm = async (over) => {
  h.get.mockResolvedValue(config(over));
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <OtlpForwardingSettings projectId="p1" />
    </QueryClientProvider>,
  );
  await screen.findByDisplayValue("https://otel.example.com/v1/traces");
};

describe("OtlpForwardingSettings", () => {
  it("renders and loads existing config with headers hidden", async () => {
    await renderForm();
    expect(screen.getByText("Trace forwarding (OTLP)")).toBeTruthy();
    expect(screen.getByDisplayValue("0.5")).toBeTruthy();
    expect(screen.getByText(/N\/A - saved headers hidden/)).toBeTruthy();
    expect(screen.queryByLabelText("Header name 1")).toBeNull();
    expect(h.get.mock.calls[0][0]).toContain("/otlp-forwarding/");
  });

  it("requires https", async () => {
    await renderForm();
    fireEvent.change(screen.getByLabelText("Endpoint URL"), {
      target: { value: "http://insecure.example.com" },
    });
    expect(screen.getByText(/must start with https/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(h.put).not.toHaveBeenCalled();
  });

  it("rejects sampling ratio outside 0..1", async () => {
    await renderForm();
    fireEvent.change(screen.getByLabelText("Sampling ratio"), {
      target: { value: "1.5" },
    });
    expect(screen.getByText(/between 0 and 1/)).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(h.put).not.toHaveBeenCalled();
  });

  it("omits headers from the payload when untouched", async () => {
    await renderForm();
    h.put.mockResolvedValue(config());
    fireEvent.change(screen.getByLabelText("Sampling ratio"), {
      target: { value: "0.25" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(h.put).toHaveBeenCalled());
    const [url, body] = h.put.mock.calls[0];
    expect(url).toContain("/otlp-forwarding/");
    expect(body).toEqual({
      endpoint_url: "https://otel.example.com/v1/traces",
      enabled: true,
      sampling_ratio: 0.25,
    });
    expect("headers" in body).toBe(false);
  });

  it("sends headers when edited", async () => {
    await renderForm();
    h.put.mockResolvedValue(config());
    fireEvent.click(screen.getByRole("button", { name: "Add header" }));
    fireEvent.change(screen.getByLabelText("Header name 1"), {
      target: { value: "Authorization" },
    });
    fireEvent.change(screen.getByLabelText("Header value 1"), {
      target: { value: "Bearer x" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(h.put).toHaveBeenCalled());
    expect(h.put.mock.calls[0][1].headers).toEqual({
      Authorization: "Bearer x",
    });
  });

  it("shows test span success and failure", async () => {
    await renderForm();
    h.post.mockResolvedValueOnce({
      data: { result: { ok: true, status_code: 200 } },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send test span" }));
    expect(
      await screen.findByText(/Test span delivered \(HTTP 200\)/),
    ).toBeTruthy();
    expect(h.post.mock.calls[0][0]).toContain("/otlp-forwarding/test/");

    h.post.mockResolvedValueOnce({
      data: { result: { ok: false, error: "connection refused" } },
    });
    fireEvent.click(screen.getByRole("button", { name: "Send test span" }));
    expect(
      await screen.findByText(/Test failed: connection refused/),
    ).toBeTruthy();
  });

  it("shows the settings read-only to a role that cannot change them", async () => {
    access.canManage = false;
    await renderForm();

    expect(
      screen.getByText(
        /Only an organization Owner or Admin, or an Admin of this workspace/,
      ),
    ).toBeTruthy();
    expect(
      screen.getByDisplayValue("https://otel.example.com/v1/traces"),
    ).toHaveProperty("disabled", true);
    expect(screen.getByRole("button", { name: "Save" })).toHaveProperty(
      "disabled",
      true,
    );
    expect(
      screen.getByRole("button", { name: "Send test span" }),
    ).toHaveProperty("disabled", true);
    expect(screen.getByRole("button", { name: "Add header" })).toHaveProperty(
      "disabled",
      true,
    );
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    expect(h.put).not.toHaveBeenCalled();
  });

  it("shows the server's reason when a save is refused", async () => {
    await renderForm();
    h.put.mockRejectedValue({
      response: { status: 403, data: { detail: "Only an Admin can do this." } },
    });

    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    await waitFor(() =>
      expect(screen.getByText("Only an Admin can do this.")).toBeTruthy(),
    );
  });
});
