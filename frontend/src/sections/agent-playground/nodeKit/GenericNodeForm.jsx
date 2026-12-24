import React from "react";
import PropTypes from "prop-types";
import { Alert, Box, Stack, Typography } from "@mui/material";
import { useFormContext } from "react-hook-form";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import ContentSkeleton from "src/components/content-skeleton";
import SchemaConfigForm from "./SchemaConfigForm";
import useGenericNodeSave from "./useGenericNodeSave";
import { NODE_KINDS, resolveNodeType, useNodeTypes } from "./registry";
import useLoadNodeTemplates from "./useLoadNodeTemplates";
import useCanEditAgent from "../hooks/useCanEditAgent";
import NodeDrawerFooter from "../AgentBuilder/NodeDrawer/NodeDrawerFooter";

function GenericNodeEditor({ nodeId, entry }) {
  const { control } = useFormContext();
  const { isReadOnly } = useCanEditAgent();
  const { config_schema: schema, ui_schema: uiSchema } = entry.form;
  const { onSave, isPending, formErrors } = useGenericNodeSave({
    nodeId,
    configSchema: schema,
  });

  return (
    <Box sx={{ display: "flex", flexDirection: "column", flexGrow: 1 }}>
      <Stack spacing={2} sx={{ pb: 2 }}>
        {formErrors.length > 0 && (
          <Alert severity="error" variant="outlined">
            <Stack spacing={0.25}>
              {formErrors.map((message, i) => (
                // eslint-disable-next-line react/no-array-index-key
                <Typography key={i} typography="s1">
                  {message}
                </Typography>
              ))}
            </Stack>
          </Alert>
        )}
        <FormTextFieldV2
          control={control}
          fieldName="name"
          label="Name"
          size="small"
          fullWidth
          disabled={isReadOnly}
        />
        <SchemaConfigForm
          schema={schema}
          uiSchema={uiSchema}
          disabled={isReadOnly}
          nodeId={nodeId}
        />
      </Stack>
      {!isReadOnly && (
        <NodeDrawerFooter isPending={isPending} onSave={onSave} />
      )}
    </Box>
  );
}

GenericNodeEditor.propTypes = {
  nodeId: PropTypes.string.isRequired,
  entry: PropTypes.object.isRequired,
};

/** Drawer form of a template-driven node (no per-node frontend code). */
export default function GenericNodeForm({ nodeId, nodeType }) {
  useLoadNodeTemplates();
  const types = useNodeTypes();
  const entry = resolveNodeType(types, nodeType);

  if (entry.kind === NODE_KINDS.PENDING) {
    return <ContentSkeleton variant="panel" />;
  }
  if (entry.kind === NODE_KINDS.UNAVAILABLE) {
    return (
      <Stack spacing={1}>
        <Typography typography="m3" color="text.primary">
          {"This step can't be edited"}
        </Typography>
        <Typography typography="s1" color="text.secondary">
          {entry.reason}
        </Typography>
      </Stack>
    );
  }
  return <GenericNodeEditor nodeId={nodeId} entry={entry} />;
}

GenericNodeForm.propTypes = {
  nodeId: PropTypes.string.isRequired,
  nodeType: PropTypes.string.isRequired,
};
