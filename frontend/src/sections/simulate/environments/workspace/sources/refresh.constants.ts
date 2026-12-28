import { plural } from "./sources.constants";

interface Citation {
  page?: number;
  row?: number;
}

const cite = ({ page, row }: Citation) =>
  page != null ? `Page ${page}` : `Row ${row}`;

const versionNames = (env?: string | null, scenarios?: string | null) =>
  [env && `environment ${env}`, scenarios && `scenarios ${scenarios}`]
    .filter(Boolean)
    .join(" and ");

// Reviewing what a source file changed since the environment's copy of it.
export const REFRESH_COPY = {
  // On the file's row in the Sources table.
  changedUpstream: "Changed",
  open: "Review changes",
  openFor: (filename: string) => `Review changes to ${filename}`,
  draftFirst: "Save or discard the current draft first.",
  title: (filename?: string) => `Changes to ${filename || "this file"}`,
  subtitle: (from: number, to: number, ago: string) =>
    `Your copy is version ${from}. Version ${to} arrived ${ago}.`,
  changed: (n: number) => plural(n, "change"),
  stale: (n: number) => plural(n, "stale scenario"),
  cite,
  affects: (names: string[]) => `Affects ${names.join(", ")}`,
  staleReason: (ref: Citation) =>
    `${cite(ref)}, which it cites, is no longer in the file.`,
  accept: "Accept",
  reject: "Reject",
  decide: (name: string) => `${name}: accept or reject`,
  accepted: (n: number, total: number) => `${n} of ${total} accepted`,
  creates: (env: boolean, scenarios: boolean) =>
    `Saves a new ${[env && "environment", scenarios && "scenario"]
      .filter(Boolean)
      .join(" and ")} version`,
  cancel: "Cancel",
  save: "Save",
  saving: "Saving…",
  saved: (env?: string | null, scenarios?: string | null) =>
    `Saved as ${versionNames(env, scenarios)}`,
  viewHistory: "View history",
  empty: "No changes to review",
  emptyBody: "Your copy matches the current file.",
  loadError: "Couldn't load the changes",
  saveError: "Couldn't save the changes. Try again.",
};
