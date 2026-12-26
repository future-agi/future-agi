import { z } from "zod";
import { AGENT_VERSIONS_COPY } from "../workspace.constants";

const COPY = AGENT_VERSIONS_COPY.credentials;
const NAME_RE = /^[A-Za-z_][A-Za-z0-9_]*$/;

export interface CredentialRow {
  // Which row this is while its name changes.
  key: number;
  name: string;
  value: string;
}

let nextRowKey = 0;
export const newRow = (name = ""): CredentialRow => {
  nextRowKey += 1;
  return { key: nextRowKey, name, value: "" };
};

// Each sent row's problem with its name, if any; a row with no value is not
// sent, so its name is left alone.
export const nameProblems = (rows: CredentialRow[]): (string | null)[] => {
  const sentNames = rows
    .filter((row) => row.value)
    .map((row) => row.name.trim());
  return rows.map((row) => {
    if (!row.value) return null;
    const name = row.name.trim();
    if (!NAME_RE.test(name)) return COPY.invalidName;
    if (sentNames.filter((one) => one === name).length > 1)
      return COPY.duplicateName;
    return null;
  });
};

// The parsed form is the save's request. A field left empty is not sent, so it
// keeps the value the agent has.
export const credentialsFormSchema = z
  .object({
    rows: z.array(
      z.object({ key: z.number(), name: z.string(), value: z.string() }),
    ),
    // An uploaded file. Its reference goes back to the server as it came.
    file: z.object({ secretRef: z.unknown(), name: z.string() }).nullable(),
  })
  .superRefine(({ rows }, ctx) =>
    nameProblems(rows).forEach((message, index) => {
      if (message)
        ctx.addIssue({
          code: "custom",
          path: ["rows", index, "name"],
          message,
        });
    }),
  )
  .transform(({ rows, file }) => ({
    values: Object.fromEntries(
      rows
        .filter((row) => row.value)
        .map((row) => [row.name.trim(), row.value]),
    ),
    files: file ? [file.secretRef] : undefined,
  }));

export type CredentialsFormInput = z.input<typeof credentialsFormSchema>;
