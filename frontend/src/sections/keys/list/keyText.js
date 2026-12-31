import { fDate } from "src/utils/format-time";
import { keyAccessLabel, keyKindLabel } from "../view/keyScopes";

/** What a key may do: its kind when it is not a personal key, else its scope. */
export const accessText = (key) =>
  keyKindLabel(key.type) ?? keyAccessLabel(key.scope);

/** A key that belongs to no workspace works in all of them. */
export const workspaceText = (key) => key.workspace?.name ?? "Organization";

export const expiryText = (key) => fDate(key.expires_at) || "Never";
