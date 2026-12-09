// The runner panel fills run_and_upload.py with the trace collector address
// this install already publishes: the one the Observe setup snippet sets as
// FI_TRACES_URL (FI_BASE_URL there is the API address) (GET /tracer/project/project_sdk_code/, from
// FI_COLLECTOR_PUBLIC_URL). When the install has not published one, the
// script keeps reading FI_TRACES_URL alone and prints its skip line. The
// address never comes from the API address the frontend calls.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, render, screen, waitFor } from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import YourCodeRunnerPanel from "../YourCodeRunnerPanel";
import { FI_BASE_URL } from "../snippets/lines";

vi.mock("src/utils/axios", async (importOriginal) => {
  const original = await importOriginal();
  return { ...original, default: { ...original.default, get: vi.fn() } };
});

const SDK_CODE = "/tracer/project/project_sdk_code/";
const COLLECTOR = "https://otel.acme.example:4318";
const CTX = {
  dataset: { id: "0b6f3f1e-1111-4222-8333-444455556666", name: "Tickets" },
  experimentId: "7d1c2b3a-aaaa-4bbb-8ccc-ddddeeeeffff",
  runLabel: "#1A",
};
const SKIP_START =
  '"Skipping span export: to export spans, set FI_TRACES_URL to your"';
const READS_ALONE =
  'TRACES_URL = os.environ.get("FI_TRACES_URL", "").strip()  # trace collector';
const withDefault = (url) =>
  `TRACES_URL = os.environ.get("FI_TRACES_URL", "").strip() or "${url}"`;

// The project_sdk_code answer, as the Observe and Prototype setup pages read it.
// New server: FI_BASE_URL is the API address, FI_TRACES_URL the collector.
// legacy: an older cached server, whose only address line is FI_BASE_URL.
const API_URL = "https://api.acme.example";
const sdkCode = ({ url, missing = false, legacy = false } = {}) => ({
  data: {
    status: true,
    result: {
      installation_guide: {},
      project_add_code: {},
      instruments: {},
      collector_url_missing: missing,
      keys: {
        Python:
          'os.environ["FI_API_KEY"] = "YOUR_FI_API_KEY"\n' +
          'os.environ["FI_SECRET_KEY"] = "YOUR_FI_SECRET_KEY"\n' +
          (url && legacy
            ? `os.environ["FI_BASE_URL"] = "${url}"\n`
            : url
              ? `os.environ["FI_BASE_URL"] = "${API_URL}"\n` +
                `os.environ["FI_TRACES_URL"] = "${url}"\n`
              : ""),
        TypeScript:
          'process.env.FI_API_KEY = "YOUR_FI_API_KEY";\n' +
          'process.env.FI_SECRET_KEY = "YOUR_FI_SECRET_KEY";\n' +
          (url && legacy
            ? `process.env.FI_BASE_URL = "${url}";\n`
            : url
              ? `process.env.FI_BASE_URL = "${API_URL}";\n` +
                `process.env.FI_TRACES_URL = "${url}";\n`
              : ""),
      },
    },
  },
});

function mount(context = CTX) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={client}>
      <YourCodeRunnerPanel context={context} />
    </QueryClientProvider>,
  );
}
const scriptText = () =>
  screen.getByTestId("your-code-runner-file").textContent;
const sdkCodeRead = () =>
  axios.get.mock.calls.some(([url]) => String(url).endsWith(SDK_CODE));

beforeEach(() => {
  axios.get.mockReset();
});
afterEach(cleanup);

describe("run_and_upload.py from the runner panel · the install's trace collector", () => {
  it("bakes in the collector address the install publishes as the FI_TRACES_URL default", async () => {
    axios.get.mockResolvedValue(sdkCode({ url: COLLECTOR }));
    mount();
    await waitFor(() => expect(scriptText()).toContain(withDefault(COLLECTOR)));
    expect(sdkCodeRead()).toBe(true);
    expect(scriptText()).not.toContain(READS_ALONE);
    expect(screen.getByTestId("your-code-runner-traces").textContent).toContain(
      COLLECTOR,
    );
  });

  it("keeps the skip path when the install has not published a collector address", async () => {
    axios.get.mockResolvedValue(
      sdkCode({ url: "YOUR_FI_TRACES_URL", missing: true }),
    );
    mount();
    await waitFor(() => expect(sdkCodeRead()).toBe(true));
    await waitFor(() =>
      expect(
        screen.getByTestId("your-code-runner-traces").textContent,
      ).toContain("set FI_TRACES_URL"),
    );
    const file = scriptText();
    expect(file).toContain(READS_ALONE);
    expect(file).toContain(SKIP_START);
    expect(file).not.toContain("YOUR_FI_TRACES_URL");
    expect(file).not.toContain("YOUR_FI_COLLECTOR_URL");
  });

  it("never bakes in the API address the setup snippet sets as FI_BASE_URL", async () => {
    axios.get.mockResolvedValue(sdkCode({ url: COLLECTOR }));
    mount();
    await waitFor(() => expect(scriptText()).toContain(withDefault(COLLECTOR)));
    expect(scriptText()).not.toContain(withDefault(API_URL));
  });

  it("still reads the collector from the FI_BASE_URL line of an older cached server", async () => {
    axios.get.mockResolvedValue(sdkCode({ url: COLLECTOR, legacy: true }));
    mount();
    await waitFor(() => expect(scriptText()).toContain(withDefault(COLLECTOR)));
    expect(scriptText()).not.toContain(READS_ALONE);
  });

  it("keeps the skip path when the setup snippet sets no collector address", async () => {
    axios.get.mockResolvedValue(sdkCode());
    mount();
    await waitFor(() => expect(sdkCodeRead()).toBe(true));
    const file = scriptText();
    expect(file).toContain(READS_ALONE);
    expect(file).toContain(SKIP_START);
  });

  it("keeps the skip path, and never the API address, when the read fails", async () => {
    axios.get.mockRejectedValue(new Error("offline"));
    mount();
    await waitFor(() => expect(sdkCodeRead()).toBe(true));
    const file = scriptText();
    expect(file).toContain(READS_ALONE);
    expect(file).toContain(SKIP_START);
    if (FI_BASE_URL) expect(file).not.toContain(withDefault(FI_BASE_URL));
  });

  it("renders without a QueryClientProvider and keeps the skip path, reading nothing", async () => {
    axios.get.mockResolvedValue(sdkCode({ url: COLLECTOR }));
    render(<YourCodeRunnerPanel context={CTX} />);
    const file = scriptText();
    expect(file).toContain(READS_ALONE);
    expect(file).toContain(SKIP_START);
    expect(sdkCodeRead()).toBe(false);
  });

  it("a collector address the wizard already holds wins over the read", async () => {
    axios.get.mockResolvedValue(sdkCode({ url: COLLECTOR }));
    mount({ ...CTX, collectorUrl: "http://localhost:4318" });
    await waitFor(() => expect(sdkCodeRead()).toBe(true));
    expect(scriptText()).toContain(withDefault("http://localhost:4318"));
    expect(scriptText()).not.toContain(COLLECTOR);
  });
});
