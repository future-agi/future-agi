import { z } from "zod";
import { validateEnvName } from "../renameEnvironment";

const EGRESS_HOST_LABEL = "[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?";
const EGRESS_HOSTNAME_PATTERN = new RegExp(
  `^${EGRESS_HOST_LABEL}(?:\\.${EGRESS_HOST_LABEL})+$`,
);

type DomainsCheck =
  | { ok: true; value: string[] }
  | { ok: false; error: string };

export function validateEgressDomainsInput(raw: unknown): DomainsCheck {
  if (typeof raw !== "string" || !raw.trim()) {
    return { ok: true, value: [] };
  }
  const domains = new Set<string>();
  for (const part of raw.split(/[,\n]/)) {
    const cleaned = part.trim().toLowerCase().replace(/\.$/, "");
    if (!cleaned) continue;
    if (cleaned.length > 253 || !EGRESS_HOSTNAME_PATTERN.test(cleaned)) {
      return {
        ok: false,
        error:
          "Enter public hostnames only (e.g. api.example.com), separated by commas.",
      };
    }
    domains.add(cleaned);
  }
  return { ok: true, value: Array.from(domains).sort() };
}

// Each form's parsed value is what its request sends. A field is null until it
// is edited, and shows the server's value: a refetch then moves an untouched
// field and leaves typed text alone.
export const environmentNameSchema = z.object({
  name: z.nullable(z.string()).transform((raw, ctx) => {
    const check = validateEnvName(raw);
    if (check.ok) return check.value;
    ctx.addIssue({ code: "custom", message: check.error ?? undefined });
    return z.NEVER;
  }),
});
export type EnvironmentNameInput = z.input<typeof environmentNameSchema>;
export type EnvironmentNameValues = z.output<typeof environmentNameSchema>;

export const egressDomainsSchema = z.object({
  domains: z.nullable(z.string()).transform((raw, ctx) => {
    const check = validateEgressDomainsInput(raw);
    if (check.ok) return check.value;
    ctx.addIssue({ code: "custom", message: check.error });
    return z.NEVER;
  }),
});
export type EgressDomainsInput = z.input<typeof egressDomainsSchema>;
export type EgressDomainsValues = z.output<typeof egressDomainsSchema>;

// An error comes from a save and goes with the next edit.
export const SAVED_BY_BUTTON = {
  reValidateMode: "onSubmit",
  shouldFocusError: false,
} as const;
