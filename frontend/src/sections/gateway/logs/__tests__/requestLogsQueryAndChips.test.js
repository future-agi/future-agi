import { describe, expect, it, vi, beforeEach } from "vitest";
import { appliedFilterChips } from "../filterChips";
import { requestLogQueryParams } from "../hooks/useRequestLogs";
import { EXPORT_ROW_CAP, downloadLogExport } from "../exportLogs";
import axiosInstance from "src/utils/axios";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    gateway: {
      requestLogs: "/agentcc/request-logs/",
      requestLogSearch: "/agentcc/request-logs/search/",
      requestLogExport: "/agentcc/request-logs/export/",
    },
  },
}));

describe("gateway request logs query params, export cap, and errorClass chip", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("maps errorClass and sort into snake_case query params", () => {
    expect(
      requestLogQueryParams({
        errorClass: "rate_limited,timeout",
        sort: "latency_ms",
      }),
    ).toEqual({
      error_class: "rate_limited,timeout",
      ordering: "latency_ms",
    });
  });

  it("sends max_rows=10000 alongside error_class and ordering on export", async () => {
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:test");
    URL.revokeObjectURL = vi.fn();
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});

    try {
      axiosInstance.get.mockResolvedValue({
        status: 200,
        data: new Blob(["request_id\nreq-1\n"], { type: "text/csv" }),
      });

      await downloadLogExport(
        { errorClass: "timeout", sort: "status_code" },
        "csv",
      );

      expect(axiosInstance.get).toHaveBeenCalledWith(
        "/agentcc/request-logs/export/",
        expect.objectContaining({
          params: {
            error_class: "timeout",
            ordering: "status_code",
            export_format: "csv",
            max_rows: EXPORT_ROW_CAP,
          },
          responseType: "blob",
        }),
      );
    } finally {
      clickSpy.mockRestore();
      URL.createObjectURL = origCreate;
      URL.revokeObjectURL = origRevoke;
    }
  });

  it("formats errorClass filter chips with display labels and preserves unknown values", () => {
    expect(
      appliedFilterChips({ errorClass: "rate_limited,timeout,custom_code" }),
    ).toEqual([
      {
        key: "errorClass",
        label: "Error class: Rate limited, Timeout, custom_code",
      },
    ]);
  });
});
