import React, { useState } from "react";
import PropTypes from "prop-types";
import CompareMenu from "./CompareMenu";
import MeasureMenu from "./MeasureMenu";

function ShownScopeMenus({ explanation, projectId, onAddMarker, children }) {
  // Measure and Compare each start a new explanation and open it: while one
  // is answering, both are off, so two starts never race to open.
  const [busy, setBusy] = useState(false);
  // The project-wide menus cannot preserve a topic scope.
  if (explanation.request?.metric?.type === "topic_measure")
    return <>{children}</>;
  return (
    <>
      <MeasureMenu
        explanation={explanation}
        projectId={projectId}
        busy={busy}
        setBusy={setBusy}
      />
      {children}
      <CompareMenu
        explanation={explanation}
        projectId={projectId}
        onAddMarker={onAddMarker}
        busy={busy}
        setBusy={setBusy}
      />
    </>
  );
}

ShownScopeMenus.propTypes = {
  /** The saved explanation both menus ask about. */
  explanation: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  /** Opens the "Add a release marker" drawer. */
  onAddMarker: PropTypes.func,
  /** Shown between the two menus. */
  children: PropTypes.node,
};

// One pair of menus per project and explanation on screen. Moving to
// another one mounts a fresh pair, so a start still answering for the one
// left neither opens nor reports anything, even if the user comes back to
// it, and never holds the new pair off.
export default function ScopeMenus({ explanation, projectId, ...rest }) {
  return (
    <ShownScopeMenus
      key={`${projectId ?? ""}:${explanation?.id ?? ""}`}
      explanation={explanation}
      projectId={projectId}
      {...rest}
    />
  );
}

ScopeMenus.propTypes = ShownScopeMenus.propTypes;
