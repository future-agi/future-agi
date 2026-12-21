import { recordWsUidCapability } from "src/components/websocket/open-authenticated-socket";
import axios, { endpoints } from "src/utils/axios";
import {
  SS_KEY_ORG_DISPLAY_NAME,
  SS_KEY_ORG_ID,
  SS_KEY_ORG_LEVEL,
  SS_KEY_ORG_NAME,
  SS_KEY_ORG_ROLE,
  SS_KEY_WORKSPACE_DISPLAY_NAME,
  SS_KEY_WORKSPACE_ID,
  SS_KEY_WORKSPACE_NAME,
  SS_KEY_WORKSPACE_ORG_ID,
  SS_KEY_WORKSPACE_ROLE,
  SS_KEY_WS_LEVEL,
} from "src/utils/sessionKeys";

// The start-up read of the signed-in user (GET /accounts/user-info/).
//
// It asks for the organization this tab has pinned. When the backend answers
// that the tab's saved organization or workspace is no longer available, the
// tab forgets that selection and asks once more without it: the user lands in
// their current organization and stays signed in.

// The backend's code for an organization or workspace, named by a request,
// that this user cannot use (futureagi/accounts/services/scope_selection.py).
export const SELECTION_UNAVAILABLE_CODE = "tenant_selection_unavailable";

const ACCESS_TOKEN_KEY = "accessToken";

// The tab's selection: its pinned organization and workspace. The signed-in
// user's id (SS_KEY_USER_ID) is not part of it and is kept.
const TAB_SELECTION_KEYS = [
  SS_KEY_ORG_ID,
  SS_KEY_ORG_NAME,
  SS_KEY_ORG_DISPLAY_NAME,
  SS_KEY_ORG_ROLE,
  SS_KEY_ORG_LEVEL,
  SS_KEY_WORKSPACE_ID,
  SS_KEY_WORKSPACE_NAME,
  SS_KEY_WORKSPACE_DISPLAY_NAME,
  SS_KEY_WORKSPACE_ROLE,
  SS_KEY_WS_LEVEL,
  SS_KEY_WORKSPACE_ORG_ID,
];

export class SessionReplacedError extends Error {
  constructor() {
    super("The stored session changed while the user was being read.");
    this.name = "SessionReplacedError";
  }
}

export const isSessionReplaced = (error) =>
  error instanceof SessionReplacedError;

// The answer refuses the tab's selection only, not the session. The shared
// axios instance rejects with the response body plus its HTTP status as
// `statusCode`.
export const refusesOnlyTheSelection = (error) =>
  error?.statusCode === 403 && error?.code === SELECTION_UNAVAILABLE_CODE;

const storedAccessToken = () => localStorage.getItem(ACCESS_TOKEN_KEY);

// The access token an answer was asked with. When the client renewed an
// expired token and asked again, the answer belongs to the renewed token.
function answeringToken(response, askedWith) {
  const headers = response?.config?.headers;
  const value =
    typeof headers?.get === "function"
      ? headers.get("Authorization")
      : headers?.Authorization;
  const match = /^Bearer (.+)$/.exec(String(value ?? ""));
  return match ? match[1] : askedWith;
}

// Forget the tab's pinned organization and workspace, and the request
// defaults that carry them.
function forgetTabSelection() {
  TAB_SELECTION_KEYS.forEach((key) => sessionStorage.removeItem(key));
  delete axios.defaults.headers.common["X-Organization-Id"];
  delete axios.defaults.headers.common["X-Workspace-Id"];
}

/**
 * Read the signed-in user for the session whose access token is given.
 *
 * Resolves with `{ user, accessToken }`, where `accessToken` is the token the
 * answer belongs to. A refusal other than an unavailable selection, or a
 * refusal of the second read, rejects with that refusal: the user is asked
 * for at most twice.
 *
 * When the stored session changes during the read (another sign-in, a
 * sign-out, or a renewed token), it rejects with SessionReplacedError: the
 * tab's selection is left as it is and that answer is not returned.
 */
export async function bootstrapCurrentUser(accessToken) {
  const ask = (headers) =>
    axios.get(endpoints.auth.me, {
      timeout: 15000,
      headers: { Authorization: `Bearer ${accessToken}`, ...headers },
    });

  const pinnedOrganizationId = sessionStorage.getItem(SS_KEY_ORG_ID);
  let response;
  try {
    // With no organization pinned, null keeps any default organization
    // header off this read, and the backend answers for the user's current
    // organization.
    response = await ask({
      "X-Organization-Id": pinnedOrganizationId || null,
    });
  } catch (error) {
    if (storedAccessToken() !== accessToken) throw new SessionReplacedError();
    if (!refusesOnlyTheSelection(error)) throw error;

    forgetTabSelection();
    try {
      // Asked once more, with the same bearer and no selection.
      response = await ask({});
    } catch (retryError) {
      if (storedAccessToken() !== accessToken) {
        throw new SessionReplacedError();
      }
      throw retryError;
    }
  }

  const answeredFor = answeringToken(response, accessToken);
  if (storedAccessToken() !== answeredFor) throw new SessionReplacedError();
  recordWsUidCapability(response?.headers);
  return { user: response?.data, accessToken: answeredFor };
}
