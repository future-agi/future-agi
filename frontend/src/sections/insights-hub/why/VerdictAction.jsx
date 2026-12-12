import React from "react";
import PropTypes from "prop-types";
import { Link as RouterLink } from "react-router-dom";
import { Button, Tooltip } from "@mui/material";
import { paths } from "src/routes/paths";
import { ACTION, templateIdOf, usePromptVersion } from "./whyApi";

// The page's one primary button, from primaryAction(): what fits the
// verdict, with where it lands and what to expect in its tooltip. An action
// the page cannot take yet renders nothing.

const buttonProps = (action) => ({
  size: "small",
  variant: "contained",
  color: "primary",
  "data-testid": "why-verdict-action",
  "data-action": action.id,
});

function withTip(action, button) {
  if (!action.tip) return button;
  // describeChild keeps the label as the text the button is named by.
  return (
    <Tooltip title={action.tip} describeChild arrow>
      {button}
    </Tooltip>
  );
}

// A link only: the prompt's versions are worked on in Prompts. It opens the
// version's template, so it is not a link until Prompts names it: while
// the read is on its way the button is disabled, and a read that fails or
// names no template shows no button.
function PromptLink({ action, onClicked }) {
  const version = usePromptVersion(action.versionId);
  const templateId = templateIdOf(version.data);
  if (!templateId) {
    if (!version.isPending) return null;
    return (
      <Button {...buttonProps(action)} disabled>
        {action.label}
      </Button>
    );
  }
  return withTip(
    action,
    <Button
      {...buttonProps(action)}
      component={RouterLink}
      to={`${paths.dashboard.workbench}/create/${encodeURIComponent(templateId)}`}
      onClick={() => onClicked?.(action.id)}
    >
      {action.label}
    </Button>,
  );
}

PromptLink.propTypes = {
  action: PropTypes.object.isRequired,
  onClicked: PropTypes.func,
};

export default function VerdictAction({ action, onAddMarker, onClicked }) {
  if (!action) return null;
  if (action.id === ACTION.OPEN_PROMPT) {
    return <PromptLink action={action} onClicked={onClicked} />;
  }
  if (action.id === ACTION.ADD_MARKER && onAddMarker) {
    return withTip(
      action,
      <Button
        {...buttonProps(action)}
        onClick={() => {
          onClicked?.(action.id);
          onAddMarker();
        }}
      >
        {action.label}
      </Button>,
    );
  }
  return null;
}

VerdictAction.propTypes = {
  /** primaryAction(result): `{ id, label, tip, versionId? }`, or null. */
  action: PropTypes.shape({
    id: PropTypes.string.isRequired,
    label: PropTypes.string.isRequired,
    tip: PropTypes.string,
    versionId: PropTypes.string,
  }),
  /** Opens the "Add a release marker" drawer. */
  onAddMarker: PropTypes.func,
  /** Called with the action's id when it is clicked. */
  onClicked: PropTypes.func,
};
