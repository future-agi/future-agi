import z from "zod";

export const DatasetCreateValidation = z.object({
  environment: z
    .string({
      error: "Environment is required.",
    })
    .min(1, "Environment is required."),
  version: z
    .string({
      error: "Version is required.",
    })
    .min(1, "Version is required."),
});
