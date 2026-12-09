import { useLocation } from "react-router-dom";

// ----------------------------------------------------------------------

export function useActiveLink(path, _deep = true) {
  const { pathname } = useLocation();

  if (typeof path === "function") return Boolean(path(pathname));
  if (!path) return false;
  return pathname.startsWith(path);
}
