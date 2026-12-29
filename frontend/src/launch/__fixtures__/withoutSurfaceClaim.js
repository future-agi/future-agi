import { madeRealSurfaceIds } from "../madeReal";

// Exercise a launch profile without changing unrelated live capabilities.
export function withoutSurfaceClaim(id) {
  const claims = madeRealSurfaceIds();
  claims.delete(id);
  return claims;
}
