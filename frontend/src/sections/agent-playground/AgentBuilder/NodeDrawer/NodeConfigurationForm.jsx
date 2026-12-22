import React from "react";
import PropTypes from "prop-types";
import { DRAWER_OVERRIDES } from "../../nodeKit/overrides/drawers";
import GenericNodeForm from "../../nodeKit/GenericNodeForm";

// Override drawers (llm_prompt, agent); every other node type gets the
// schema-driven form built from its template.
const FORM_COMPONENTS = DRAWER_OVERRIDES;

export default function NodeConfigurationForm({ nodeType, nodeId }) {
  const FormComponent = FORM_COMPONENTS[nodeType];

  if (!FormComponent) {
    return nodeType ? (
      <GenericNodeForm nodeId={nodeId} nodeType={nodeType} />
    ) : null;
  }

  return <FormComponent nodeId={nodeId} />;
}

NodeConfigurationForm.propTypes = {
  nodeType: PropTypes.string.isRequired,
  nodeId: PropTypes.string.isRequired,
};
