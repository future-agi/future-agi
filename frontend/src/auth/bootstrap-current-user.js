import axios, { endpoints } from "src/utils/axios";
import { SS_KEY_ORG_ID } from "src/utils/sessionKeys";
import { SESSION_KEYS_TO_CLEAR } from "./saml-bootstrap";

// Only the initial read may recover a stale tab selection. Never replay a
// resource request or change the identity used for the retry.
export async function bootstrapCurrentUser(accessToken, clearQueries) {
  const headers = { Authorization: `Bearer ${accessToken}` };
  const org = sessionStorage.getItem(SS_KEY_ORG_ID);
  try {
    return await axios.get(endpoints.auth.me, {
      headers: { ...headers, ...(org && { "X-Organization-Id": org }) },
    });
  } catch (error) {
    if (
      error?.statusCode !== 403 ||
      error?.code !== "tenant_selection_unavailable" ||
      localStorage.getItem("accessToken") !== accessToken
    ) {
      throw error;
    }
  }

  SESSION_KEYS_TO_CLEAR.forEach((key) => sessionStorage.removeItem(key));
  delete axios.defaults.headers.common["X-Organization-Id"];
  delete axios.defaults.headers.common["X-Workspace-Id"];
  clearQueries();
  const response = await axios.get(endpoints.auth.me, {
    headers: { ...headers, "X-Organization-Id": null, "X-Workspace-Id": null },
  });
  if (localStorage.getItem("accessToken") !== accessToken) {
    throw new Error("Session changed while resolving the organization");
  }
  return response;
}
