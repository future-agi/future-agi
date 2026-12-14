import { useMemo } from "react";
import { HOST_API } from "src/config-global";
import { useAuthContext } from "src/auth/hooks";
import { SS_KEY_WORKSPACE_ID } from "src/utils/sessionKeys";

/**
 * The URL carries no credential: runPromptOverSocket sends the access token in
 * the subprotocol offer. Without a signed-in user the URL is an empty string;
 * WorkbenchProvider's runPromptTemplate then falls back to HTTP polling.
 *
 * @returns {string} - Full WebSocket URL
 */
export const usePromptStreamUrl = () => {
  const { user } = useAuthContext();
  const hostApi = HOST_API;
  const token = user?.accessToken || "";
  const workspaceId =
    typeof window !== "undefined"
      ? window.sessionStorage.getItem(SS_KEY_WORKSPACE_ID)
      : "";

  return useMemo(() => {
    if (!hostApi || !token) return "";

    const isSecure = HOST_API.includes("https");
    const wsHost = HOST_API.replace(/^https?:\/\//, "").replace(/\/+$/, "");
    const protocol = isSecure ? "wss" : "ws";
    const url = new URL(`${protocol}://${wsHost}/ws/prompt-stream/`);
    if (workspaceId) url.searchParams.set("workspace_id", workspaceId);
    return url.href;
  }, [hostApi, token, workspaceId]);
};
