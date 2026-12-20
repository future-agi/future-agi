// collectorUrlFromSdkCode reads the trace collector out of the setup snippet
// project_sdk_code returns: the FI_TRACES_URL line, and on an older cached
// server (no such line) the FI_BASE_URL line.
import { describe, expect, it } from "vitest";
import { collectorUrlFromSdkCode } from "../snippets/installCollector";

const API = "https://api.acme.example";
const COLLECTOR = "https://otel.acme.example:4318";
const head =
  'os.environ["FI_API_KEY"] = "YOUR_FI_API_KEY"\n' +
  'os.environ["FI_SECRET_KEY"] = "YOUR_FI_SECRET_KEY"\n';
const base = (v) => `os.environ["FI_BASE_URL"] = "${v}"\n`;
const traces = (v) => `os.environ["FI_TRACES_URL"] = "${v}"\n`;
const result = (python, extra = {}) => ({ keys: { Python: python }, ...extra });

describe("collectorUrlFromSdkCode", () => {
  it("returns the FI_TRACES_URL value, never the API address, when both lines exist", () => {
    const py = head + base(API) + traces(COLLECTOR);
    expect(collectorUrlFromSdkCode(result(py))).toBe(COLLECTOR);
    const swapped = head + traces(COLLECTOR) + base(API);
    expect(collectorUrlFromSdkCode(result(swapped))).toBe(COLLECTOR);
  });

  it("falls back to the FI_BASE_URL line only when there is no FI_TRACES_URL line", () => {
    expect(collectorUrlFromSdkCode(result(head + base(COLLECTOR)))).toBe(
      COLLECTOR,
    );
  });

  it("returns a placeholder-free empty string for the new and old placeholders", () => {
    for (const missing of [false, true]) {
      for (const ph of ["YOUR_FI_TRACES_URL", "YOUR_FI_COLLECTOR_URL"]) {
        expect(
          collectorUrlFromSdkCode(
            result(head + base(API) + traces(ph), {
              collector_url_missing: missing,
            }),
          ),
        ).toBe("");
        expect(
          collectorUrlFromSdkCode(
            result(head + base(ph), { collector_url_missing: missing }),
          ),
        ).toBe("");
      }
    }
  });

  it("treats any YOUR_ value as a placeholder", () => {
    expect(
      collectorUrlFromSdkCode(result(head + base(API) + traces("YOUR_X"))),
    ).toBe("");
  });

  it("does not fall back to the API line when the traces line is a placeholder", () => {
    expect(
      collectorUrlFromSdkCode(
        result(head + base(API) + traces("YOUR_FI_TRACES_URL")),
      ),
    ).toBe("");
  });

  it("returns empty on Cloud, where the snippet has no address lines", () => {
    expect(collectorUrlFromSdkCode(result(head))).toBe("");
  });

  it("returns empty for a missing result, a non-string snippet or collector_url_missing", () => {
    expect(collectorUrlFromSdkCode(undefined)).toBe("");
    expect(collectorUrlFromSdkCode(null)).toBe("");
    expect(collectorUrlFromSdkCode({})).toBe("");
    expect(collectorUrlFromSdkCode({ keys: { Python: 5 } })).toBe("");
    expect(
      collectorUrlFromSdkCode(
        result(head + base(API) + traces(COLLECTOR), {
          collector_url_missing: true,
        }),
      ),
    ).toBe("");
  });
});
