import { z } from "zod";

export const CreateWorkspaceValidation = z.object({
  name: z
    .string()
    .trim()
    .min(1, "Workspace name is required")
    .max(255, "Use at most 255 characters"),
});
