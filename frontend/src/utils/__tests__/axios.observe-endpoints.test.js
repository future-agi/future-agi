import { describe, expect, it, vi } from "vitest";

vi.mock("../recaptchaService", () => ({ getRecaptchaToken: vi.fn() }));

import { endpoints } from "../axios";

const PROJECT_ID = "11111111-1111-4111-8111-111111111111";
const ITEM_ID = "22222222-2222-4222-8222-222222222222";

// Observe UI clients call these keys; each path is a mounted tracer route.
describe("Observe endpoint keys", () => {
  it.each([
    [
      "runSummary",
      () => endpoints.project.runSummary(PROJECT_ID),
      `/tracer/project/${PROJECT_ID}/run-summary/`,
    ],
    [
      "runSummaries",
      () => endpoints.project.runSummaries(),
      "/tracer/project/run-summary/",
    ],
    [
      "otlpForwarding",
      () => endpoints.project.otlpForwarding(PROJECT_ID),
      `/tracer/project/${PROJECT_ID}/otlp-forwarding/`,
    ],
    [
      "otlpForwardingTest",
      () => endpoints.project.otlpForwardingTest(PROJECT_ID),
      `/tracer/project/${PROJECT_ID}/otlp-forwarding/test/`,
    ],
    [
      "observeComments.list",
      () => endpoints.project.observeComments.list(),
      "/tracer/observe-comments/",
    ],
    [
      "observeComments.counts",
      () => endpoints.project.observeComments.counts(),
      "/tracer/observe-comments/counts/",
    ],
    [
      "observeComments.detail",
      () => endpoints.project.observeComments.detail(ITEM_ID),
      `/tracer/observe-comments/${ITEM_ID}/`,
    ],
    [
      "embeddingProjection",
      () => endpoints.project.embeddingProjection(),
      "/tracer/embedding-projection/",
    ],
    [
      "createBulkExport",
      () => endpoints.project.createBulkExport,
      "/tracer/bulk-exports/",
    ],
    [
      "bulkExportStatus",
      () => endpoints.project.bulkExportStatus(ITEM_ID),
      `/tracer/bulk-exports/${ITEM_ID}/`,
    ],
    [
      "createExportSchedule",
      () => endpoints.project.createExportSchedule,
      "/tracer/export-schedules/",
    ],
    [
      "testExportScheduleConnection",
      () => endpoints.project.testExportScheduleConnection,
      "/tracer/export-schedules/test-connection/",
    ],
  ])("%s resolves to its tracer route", (_name, build, expected) => {
    expect(build()).toBe(expected);
  });

  it("refuses to build a comment or job path without its id", () => {
    expect(() => endpoints.project.observeComments.detail("")).toThrow(
      /comment_id/,
    );
    expect(() => endpoints.project.bulkExportStatus(undefined)).toThrow(
      /job_id/,
    );
  });
});
