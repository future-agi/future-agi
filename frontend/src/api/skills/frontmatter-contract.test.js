import { describe, expect, it } from "vitest";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";

// Outside production builds the axios contract guard rejects undeclared query
// params before a request is sent, so the library's frontmatter filter needs
// these params in the generated contract.
describe("Skills library frontmatter filter contract", () => {
  it.each([
    [
      {
        page: 1,
        frontmatter_key: "metadata.owner",
        frontmatter_op: "contains",
        frontmatter_value: "ali",
      },
    ],
    [{ page: 1, frontmatter_key: "review", frontmatter_op: "is_set" }],
    [{ page: 1, search: "frontmatter.metadata.owner:support" }],
  ])("accepts %o on the library list", (params) => {
    expect(
      validateContractedRequestConfig({
        url: "/model-hub/skills/",
        method: "get",
        params,
      }).ok,
    ).toBe(true);
  });
});
