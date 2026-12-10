import React from "react";
import PropTypes from "prop-types";

import ActivityTab from "./ActivityTab";
import DetailActions from "./DetailActions";
import FilesTab from "./FilesTab";
import RunTab from "./RunTab";

/**
 * Legacy compatibility exports aligned strictly to real EE sandbox routes
 * (no /start, /stop, /restart, /logs, POST /files, or JSON /exec calls).
 */
export function SandboxTerminalPane({ sandbox }) {
  return <RunTab sandbox={sandbox} />;
}

SandboxTerminalPane.propTypes = {
  sandbox: PropTypes.object.isRequired,
};

export function SandboxFilesPane({ sandbox }) {
  return <FilesTab sandbox={sandbox} />;
}

SandboxFilesPane.propTypes = {
  sandbox: PropTypes.object.isRequired,
};

export function SandboxLogsPane({ sandbox }) {
  return <ActivityTab sandbox={sandbox} />;
}

SandboxLogsPane.propTypes = {
  sandbox: PropTypes.object.isRequired,
};

export function SandboxQuickActions({ sandbox, onLeaving }) {
  return <DetailActions sandbox={sandbox} onLeaving={onLeaving} />;
}

SandboxQuickActions.propTypes = {
  sandbox: PropTypes.object.isRequired,
  onLeaving: PropTypes.func,
};
