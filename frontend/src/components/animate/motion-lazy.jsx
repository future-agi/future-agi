import React from "react";
import PropTypes from "prop-types";
import { m, LazyMotion } from "framer-motion";
import { CHUNK_IMPORT_MAX_RETRIES } from "src/config/runtime_limits";
import { retryImport } from "src/utils/lazyWithRetry";

// Keep the full feature bundle off the static app entry graph. The import
// shares the route chunks' retry and once-per-page reload guard, so a missing
// chunk after a deployment ends in a recognised chunk error, not a loop.
const importFeatures = () => import("./motion-features");

const loadFeatures = async () => {
  const module = await retryImport(importFeatures, CHUNK_IMPORT_MAX_RETRIES);
  return module.default;
};

// ----------------------------------------------------------------------

export function MotionLazy({ children }) {
  return (
    <LazyMotion strict features={loadFeatures}>
      <m.div style={{ height: "100%" }}> {children} </m.div>
    </LazyMotion>
  );
}

MotionLazy.propTypes = {
  children: PropTypes.node,
};
