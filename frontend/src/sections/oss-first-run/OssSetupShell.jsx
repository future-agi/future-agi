import React from "react";
import PropTypes from "prop-types";
import AuthSignalLayout from "src/sections/auth/signal/AuthSignalLayout";
import { Dots } from "src/sections/auth/signal/parts";

// Shell shared by the self-hosted first-run steps: the Signal drawing with the
// 460 px card, self-hosted site links only, and the dots stepper on top.
// `illustration` is kept for callers; the drawing replaces the spaceship.
// eslint-disable-next-line no-unused-vars
export default function OssSetupShell({ step, totalSteps = 2, illustration, children }) {
  return (
    <AuthSignalLayout mode="signup" wide selfHosted stepKey={step}>
      {typeof step === "number" && <Dots n={totalSteps} at={step} />}
      {children}
    </AuthSignalLayout>
  );
}

OssSetupShell.propTypes = {
  step: PropTypes.number,
  totalSteps: PropTypes.number,
  illustration: PropTypes.node,
  children: PropTypes.node,
};
