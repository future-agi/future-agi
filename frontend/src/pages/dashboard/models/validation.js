import { z } from "zod";

export const CreateModelFormValidation = z.object({
  modelName: z
    .string({ error: "Model Name is required." })
    .min(1, "Model Name is required."),
  modelTypeId: z.number({
    error: (iss) =>
      iss.input === undefined
        ? "Model Type is required"
        : "Model Type is required.",
  }),
});
