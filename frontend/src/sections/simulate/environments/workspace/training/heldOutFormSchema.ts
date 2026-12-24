import { z } from "zod";

const required = (label: string) =>
  z.string().trim().min(1, `${label} is required.`);

export const heldOutFormSchema = z
  .object({
    checkpoint: required("Checkpoint ID"),
    trains: z.enum(["model", "agent"]),
    trials: z.number().int("Enter a whole number."),
    baseUrl: required("Policy endpoint base URL"),
    model: z.string().trim(),
    apiKey: required("Policy API key"),
  })
  .refine(({ trains, model }) => trains !== "model" || model !== "", {
    path: ["model"],
    message: "Model name is required.",
  });

export type HeldOutFormValues = z.infer<typeof heldOutFormSchema>;
