import { z } from "zod";

export const improvePromptValidationSchema = z.object({
  // explanation: z
  //   .string({
  //     error: "Right Value is required",
  //   })
  //   .min(1, {
  //     message: "Right Value is required",
  //   }),
  promptType: z.string({
    error: "Improved Value is required",
  }),
  improvement_requirements: z.string({
    error: "Improved Value is required",
  }),
  userPrompt: z.object({
    // id: z.string(),
    role: z.string(),
    content: z.string(),
  }),
});
