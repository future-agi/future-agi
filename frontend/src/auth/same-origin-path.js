// A stored return address is followed only when it stays on this origin.
// Browsers read "/\host" and "/<tab>/host" as another host, so checking the
// first characters is not enough; resolve it the way the navigation will.
export function isSameOriginPath(value) {
  if (typeof value !== "string" || !value.startsWith("/")) return false;
  try {
    return (
      new URL(value, window.location.href).origin === window.location.origin
    );
  } catch {
    return false;
  }
}
