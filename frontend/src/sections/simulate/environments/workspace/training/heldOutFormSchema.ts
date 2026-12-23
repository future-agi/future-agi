import { z } from "zod";

const REQUIRED_FIELDS =
  "Checkpoint ID, policy base URL, and API key are required.";

export const heldOutFormSchema = z.object({
  checkpoint: z.string().trim().min(1, REQUIRED_FIELDS),
  trains: z.enum(["model", "agent"]),
  trials: z.number(),
  baseUrl: z.string().trim().min(1, REQUIRED_FIELDS),
  model: z.string().trim(),
  apiKey: z.string().trim().min(1, REQUIRED_FIELDS),
});

export type HeldOutFormValues = z.infer<typeof heldOutFormSchema>;
