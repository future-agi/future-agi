import { enqueueSnackbar } from "notistack";

// Removal from the organization by an org Admin or Owner permanently disables
// the person's organization API keys and revokes their AI Gateway keys for
// good. Removal from one workspace leaves org-wide and gateway keys working.
export const MEMBER_GATEWAY_KEYS_WARNING =
  "Any organization API keys this person created are permanently disabled and their AI Gateway keys in this organization stop working immediately, so replace them first.";

// The server's message says what was removed: a workspace admin's request
// removes the person only from the workspaces that admin manages.
export const notifyMemberRemoved = (response) => {
  const result = response?.data?.result;
  const message = result?.message || "Member removed from organization.";
  const keyNames = (result?.created_gateway_keys || []).map(({ name }) => name);

  if (keyNames.length === 0) {
    enqueueSnackbar(message, { variant: "success" });
    return;
  }
  // Stays until dismissed: the names are needed to replace the keys.
  enqueueSnackbar(
    `${message} AI Gateway keys that no longer work: ${keyNames.join(", ")}`,
    { variant: "success", persist: true },
  );
};
