import { describe, expect, it } from "vitest";
import { buildSyntheticColumnPayload } from "../syntheticDataRequest";

describe("buildSyntheticColumnPayload", () => {
  it("strips server metadata fields such as status while keeping API-accepted fields", () => {
    const serverColumn = {
      id: "col-1",
      name: "Question",
      data_type: "text",
      description: "Raw description",
      status: "completed",
      created_at: "2026-01-01T00:00:00Z",
      property: [{ type: "max_length", value: 200 }],
    };

    const result = buildSyntheticColumnPayload(serverColumn, {
      description: "Normalized description",
      property: { max_length: 200 },
    });

    expect(result).toEqual({
      name: "Question",
      data_type: "text",
      description: "Normalized description",
      property: { max_length: 200 },
    });
    expect(result).not.toHaveProperty("status");
    expect(result).not.toHaveProperty("id");
    expect(result).not.toHaveProperty("created_at");
  });

  it("supports dataType fallback and markAsNew flags for existing datasets", () => {
    const result = buildSyntheticColumnPayload(
      {
        name: "Answer",
        dataType: "text",
        description: "Generated answer",
        status: "ready",
      },
      {
        description: "Generated answer",
        property: {},
        markAsNew: true,
      },
    );

    expect(result).toEqual({
      name: "Answer",
      data_type: "text",
      description: "Generated answer",
      property: {},
      is_new: true,
      skip: true,
    });
    expect(result).not.toHaveProperty("status");
  });
});
