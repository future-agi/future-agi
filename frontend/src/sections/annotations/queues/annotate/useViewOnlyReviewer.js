import { useAuthContext } from "src/auth/hooks";

/** True for a workspace viewer: they inspect review items, members score. */
export function useViewOnlyReviewer() {
  const { role } = useAuthContext();
  return role === "workspace_viewer";
}
