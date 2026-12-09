import { describe, expect, it, vi } from "vitest";
import { endpoints } from "src/utils/axios";
import {
  getContractedApiMethods,
  isApiContractExceptionPath,
} from "src/api/contracts/api-surface";

vi.mock("src/config-global", () => ({
  HOST_API: "https://offline.invalid",
  CURRENT_ENVIRONMENT: "local",
}));
vi.mock("src/utils/Mixpanel", () => ({ resetUser: vi.fn() }));
vi.mock("src/utils/recaptchaService", () => ({
  getRecaptchaToken: vi.fn(),
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

// Model the atomic integration state without editing either generated files
// or the shared exception inventory. The caller and path helpers remain real.
vi.mock("src/api/contracts/api-surface.generated.js", async (importOriginal) => {
  const original = await importOriginal();
  return {
    ...original,
    API_SURFACE_PATHS: {
      ...original.API_SURFACE_PATHS,
      "/model-hub/develops/{dataset_id}/add_expression_column/": ["post"],
    },
  };
});
vi.mock("src/api/contracts/api-contract-exceptions.js", async (importOriginal) => {
  const original = await importOriginal();
  const exceptions = { ...original.API_CONTRACT_EXCEPTIONS };
  delete exceptions["/model-hub/develops/{dataset_id}/add_expression_column/"];
  return { ...original, API_CONTRACT_EXCEPTIONS: exceptions };
});

describe("the expression caller after generated-contract integration", () => {
  it("builds its URL with generated POST support and no prototype exception", () => {
    const template = "/model-hub/develops/{dataset_id}/add_expression_column/";
    expect(getContractedApiMethods(template)).toEqual(["post"]);
    expect(isApiContractExceptionPath(template)).toBe(false);
    expect(endpoints.develop.w5.addExpressionColumn("dataset/one")).toBe(
      "/model-hub/develops/dataset%2Fone/add_expression_column/",
    );
  });

  it("still requires a dataset identifier", () => {
    expect(() => endpoints.develop.w5.addExpressionColumn(undefined)).toThrow(
      'Missing API path param "dataset_id" for /model-hub/develops/{dataset_id}/add_expression_column/',
    );
  });
});
