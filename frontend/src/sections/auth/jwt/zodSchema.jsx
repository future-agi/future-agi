import { z } from "zod";
import {
  BUILDING_MAX_CHARS,
  NEEDED_BY_OPTIONS,
  STAGE_OPTIONS,
} from "./constants";

const optionValues = (options) => options.map((o) => o.value);

export const userDataSchema = z
  .object({
    role: z.string().optional(),
    customRole: z.string().optional(),
    goals: z.array(z.boolean()).optional(),
  })
  .refine((data) => data.role?.trim() || data.customRole?.trim(), {
    message: "Please select a role or enter your role",
    path: ["role"],
  });

export const organizationSchema = z.object({
  orgName: z.string().min(1, "Organization name is required"),
  members: z
    .array(
      z.object({
        email: z
          .string()
          .email("Invalid email format")
          .min(1, "Email is required"),
        name: z.string().optional(),
        organization_role: z.string().min(1, "Role is required"),
        disabled: z.boolean().optional(),
      }),
    )
    .superRefine((members, ctx) => {
      const seen = new Map();

      members.forEach((member, index) => {
        const email = member.email.trim().toLowerCase();

        if (seen.has(email)) {
          ctx.addIssue({
            code: z.ZodIssueCode.custom,
            message: "Duplicate email not allowed",
            path: [index, "email"],
          });
        } else {
          seen.set(email, index);
        }
      });
    }),
});

// Counts code points, like the backend's len().
export const buildStepSchema = z.object({
  building: z
    .string()
    .trim()
    .min(1, "Tell us what you want to build or fix")
    .refine((s) => Array.from(s).length <= BUILDING_MAX_CHARS, {
      message: `Keep it to ${BUILDING_MAX_CHARS} characters or fewer`,
    }),
  stage: z.enum(optionValues(STAGE_OPTIONS), {
    errorMap: () => ({ message: "Choose where it is today" }),
  }),
  needed_by: z.enum(optionValues(NEEDED_BY_OPTIONS), {
    errorMap: () => ({ message: "Choose when you need it" }),
  }),
});
