import { describe, expect, it } from "vitest";
import { CreateModelFormValidation } from "../validation";
import { AlertConfigValidationSchema } from "src/sections/projects/Alerts/components/validation";

const messagesFor = (schema, value, field) =>
  schema
    .safeParse(value)
    .error.issues.filter((issue) => issue.path[0] === field)
    .map((issue) => issue.message);

describe("custom Zod messages survive the v4 upgrade", () => {
  it("uses the custom required message for a missing field", () => {
    expect(messagesFor(CreateModelFormValidation, {}, "modelName")).toEqual([
      "Model Name is required.",
    ]);
    expect(messagesFor(CreateModelFormValidation, {}, "modelTypeId")).toEqual([
      "Model Type is required",
    ]);
  });

  it("uses the custom invalid-type message for a wrong type", () => {
    expect(
      messagesFor(
        CreateModelFormValidation,
        { modelName: "m", modelTypeId: "x" },
        "modelTypeId",
      ),
    ).toEqual(["Model Type is required."]);
  });

  it("keeps separate required and invalid-type messages", () => {
    const invalid = messagesFor(
      AlertConfigValidationSchema,
      { warning_threshold_value: "abc" },
      "warning_threshold_value",
    );
    expect(invalid).toEqual(["Warning value must be a number"]);
  });
});
