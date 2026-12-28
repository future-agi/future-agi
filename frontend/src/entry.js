// A mixed initial code URL must never fall through to the legacy consumers
// when the browser cannot replace it. A successful fallback navigation loads
// a clean document. Existing stored credentials are deliberately untouched.
// index.html's loader retries /config.js; config-global.js (imported by
// main.jsx) reads it once, so the app starts only after the loader settles,
// loaded or given up (then the app shows its Retry screen). A page without
// the loader starts at once.
if (!window.__authHandoffScrubFailed) {
  const startApp = async () => {
    // The clickable prototype answers every request in the browser. Vite drops
    // this branch, and src/demo with it, from a build without the flag.
    if (import.meta.env.VITE_DEMO_MODE === "true") {
      const { installDemoMode } = await import("./demo/demoMode");
      installDemoMode();
    }
    return import("./main.jsx");
  };
  const configReady = window.__FUTURE_AGI_CONFIG_READY__;
  if (configReady) configReady.then(startApp);
  else startApp();
}
