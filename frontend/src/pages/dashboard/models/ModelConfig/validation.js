import { z } from "zod";

export const ConfigureDefaultDatasetValidation = z.object({
  environment: z
    .string({
      error: "Environment is required.",
    })
    .min(1, "Environment is required."),
  modelVersion: z
    .string({
      error: "Model Version is required.",
    })
    .min(1, "Model Version is required."),
});
