import { z } from "zod";

export const CreateMetricFormValidation = z.object({
  name: z
    .string({ error: "Metric Name is required." })
    .min(1, "Metric Name is required."),
  prompt: z
    .string({ error: "Please define a metric." })
    .min(1, "Please define a metric."),
  datasets: z
    .array(
      z.object({
        environment: z.string(),
        modelVersion: z.string(),
      }),
      {
        error: "Please select a environment and version.",
      },
    )
    .min(1, "Please select a environment and version."),
  metricType: z.union([z.literal(1), z.literal(2)], {
    error: "Please select model type.",
  }),
  evaluationType: z
    .string({
      error: "Please select a option",
    })
    .min(1, "Please select a option"),
});
