// Where the hard reload after a workspace switch lands. The user stays in the
// product they are in: a switch from the AI Gateway reloads on the Gateway's
// home, one from the Omega Console on the Console's home, and anything else
// (Future AGI pages, unknown routes) keeps Future AGI's landing page.

import { paths } from "src/routes/paths";
import {
  PRODUCT,
  PRODUCTS,
  pathForProduct,
  productForPath,
} from "src/sections/omega/shell/products";

const FUTURE_AGI_HOME = paths.dashboard.develop;

export function workspaceSwitchTarget(pathname = "") {
  const product = productForPath(pathname || "");
  if (product === PRODUCT.FUTURE_AGI) return FUTURE_AGI_HOME;
  // Only products the shell's switcher lists have a home to land on.
  if (!PRODUCTS.some(({ id }) => id === product)) return FUTURE_AGI_HOME;
  return pathForProduct(product) || FUTURE_AGI_HOME;
}

// A landing a caller may hand to switchWorkspace: a path inside this app, never
// an empty string or a protocol-relative URL to another host.
export function isAppPath(landing) {
  return (
    typeof landing === "string" &&
    landing.startsWith("/") &&
    !landing.startsWith("//")
  );
}
