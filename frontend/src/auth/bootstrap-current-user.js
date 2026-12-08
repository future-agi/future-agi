import axios, { endpoints } from "src/utils/axios";
import { SS_KEY_ORG_ID } from "src/utils/sessionKeys";
import { SESSION_KEYS_TO_CLEAR } from "./saml-bootstrap";

// The backend answers a selection it can no longer honour (an organization the
// user left, a workspace that was retired) with this code rather than quietly
// answering for another organization or workspace.
const SELECTION_UNAVAILABLE = "tenant_selection_unavailable";

// Reads the signed-in user when the app starts. The tab's pinned organization
// is sent so the backend answers for this tab, not for whichever organization
// was last switched to in any tab.
//
// If the tab's saved selection is no longer available, the tab forgets it and
// asks once more with the same bearer and no selection, so the backend answers
// with the user's default. Only this read is retried: other requests are never
// replayed under a different selection.
export async function bootstrapCurrentUser(accessToken, clearQueries) {
  const authorization = `Bearer ${accessToken}`;
  const storedOrgId = sessionStorage.getItem(SS_KEY_ORG_ID);
  try {
    return await axios.get(endpoints.auth.me, {
      headers: {
        Authorization: authorization,
        ...(storedOrgId ? { "X-Organization-Id": storedOrgId } : {}),
      },
    });
  } catch (error) {
    // Any other refusal is final here, and so is one that arrives after
    // another sign-in replaced this session: that tab state is not ours.
    if (
      error?.statusCode !== 403 ||
      error?.code !== SELECTION_UNAVAILABLE ||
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
    // null keeps a selection header off this read even if a default is set
    // again before it is sent.
    headers: {
      Authorization: authorization,
      "X-Organization-Id": null,
      "X-Workspace-Id": null,
    },
  });
  if (localStorage.getItem("accessToken") !== accessToken) {
    throw new Error("Session changed while resolving the organization");
  }
  return response;
}
