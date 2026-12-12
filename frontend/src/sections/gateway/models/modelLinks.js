import { paths } from "src/routes/paths";

/**
 * Build the Gateway Models detail path for a canonical "<provider>/<model>" page id.
 */
export function modelPath(pageId) {
  if (!pageId || typeof pageId !== "string") return null;
  const base = paths.dashboard?.gateway?.models || "/dashboard/gateway/models";
  const encoded = pageId
    .split("/")
    .filter(Boolean)
    .map((segment) => encodeURIComponent(segment))
    .join("/");
  return encoded ? `${base}/${encoded}` : null;
}
