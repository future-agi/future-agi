export * from "/src/hooks/useDeploymentMode.js";

export const useDeploymentMode = () => {
  const mode =
    new URLSearchParams(window.location.search).get("edition") ?? "oss";
  return {
    mode,
    isSuccess: true,
    isConfirmed: true,
    isOSS: mode === "oss",
    isEE: mode === "ee",
    isCloud: mode === "cloud",
  };
};
