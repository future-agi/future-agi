import { z } from "zod";

const ExecuteCodeValidation = (isConditionalNode = false, isEdit = false) => {
  return z.object({
    code: z.string().min(1, "Code is required"),
    new_column_name:
      isConditionalNode || isEdit
        ? z.string().optional()
        : z.string().min(1, "Column name is required"),
    concurrency: z.number().positive("Concurrency must be a positive integer"),
    timeout_s: z.coerce
      .number()
      .int("Time limit must be a whole number")
      .min(1, "Time limit must be at least 1 second")
      .max(30, "Time limit can be at most 30 seconds")
      .optional(),
  });
};

export default ExecuteCodeValidation;
