import lazyWithRetry from "src/utils/lazyWithRetry";

// The "use template" loading screen (mascot artwork). LoadingScreen renders it
// on demand; the template drawer warms it so it shows without a blank gap.
export const LazyLoadingTemplate = lazyWithRetry(
  () => import("./LoadingTemplate"),
);
