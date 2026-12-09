/// <reference types="vite/client" />

/** Deployment values injected by the runtime configuration bootstrap. */
interface Window {
  __FUTURE_AGI_CONFIG__?: Record<string, string | undefined> & {
    /** Public AG Grid licence; a nonblank runtime value overrides the build. */
    VITE_AG_GRID_LICENSE_KEY?: string;
    /** Absolute http(s) URL for the optional direct CLI deploy command. */
    VITE_OMEGA_DEPLOY_CONTROL_PLANE?: string;
    /**
     * Release-candidate futureagi wheel that opens the SDK / CLI doors before
     * 0.8.0 is on PyPI: an https URL ending in `.whl#sha256=<64 lowercase hex>`.
     * Anything else counts as unset.
     */
    VITE_SDK_PRERELEASE_INSTALL?: string;
  };
}
