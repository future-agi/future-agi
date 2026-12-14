export const NO_RECORDING_CLASS = "mp-no-track ph-no-capture rr-block";
export const NOT_AVAILABLE_IN_DEPLOYMENT = "Not available in this deployment";

const GATEWAY_ROOT = "/dashboard/gateway";

export function isGatewayPath(pathname = "") {
  if (typeof pathname !== "string") return false;
  return pathname === GATEWAY_ROOT || pathname.startsWith(`${GATEWAY_ROOT}/`);
}
