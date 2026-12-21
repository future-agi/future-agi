import { describe, expect, it } from "vitest";
import { sanitizeSyntheticColumn } from "../sanitizeSyntheticColumn";

describe("sanitizeSyntheticColumn", () => {
  it("strips server metadata such as status while preserving accepted API fields", () => {
    const serverColumn = {
      id: "col-1",
      name: "prompt",
      data_type: "text",
      description: "raw description",
      status: "READY",
      created_at: "2026-12-01T00:00:00Z",
      property: [{ type: "min_length", value: 10 }],
    };

    const result = sanitizeSyntheticColumn(
      serverColumn,
      "replaced description",
      { min_length: 10 },
      { is_new: true, skip: true },
    );

    expect(result).toEqual({
      name: "prompt",
      data_type: "text",
      description: "replaced description",
      property: { min_length: 10 },
      is_new: true,
      skip: true,
    });
    expect(result).not.toHaveProperty("status");
    expect(result).not.toHaveProperty("id");
    expect(result).not.toHaveProperty("created_at");
  });
});
