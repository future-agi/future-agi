import React from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import { useAgentPlaygroundStoreShallow } from "../../../store";

/**
 * What a step set up through the API does, to read. The builder has no form for
 * it, so there is nothing to save here.
 */
export default function ApiStepDetails({ nodeId }) {
  const node = useAgentPlaygroundStoreShallow((state) =>
    state.getNodeById(nodeId),
  );
  const outputs = (node?.data?.ports || [])
    .filter((port) => port.direction === "output")
    .map((port) => port.display_name);

  return (
    <Stack spacing={2}>
      <Typography typography="s2" color="text.secondary">
        This step was set up through the API and is changed there. Editing other
        steps here keeps its settings as they are.
      </Typography>
      <Box>
        <Typography typography="s1_2" fontWeight="fontWeightMedium">
          Step name
        </Typography>
        <Typography typography="s2_1">{node?.data?.label}</Typography>
      </Box>
      {outputs.length > 0 && (
        <Box>
          <Typography typography="s1_2" fontWeight="fontWeightMedium">
            Outputs for the next step
          </Typography>
          {outputs.map((output) => (
            <Typography key={output} typography="s2_1">
              {`{{${node.data.label}.${output}}}`}
            </Typography>
          ))}
        </Box>
      )}
      <Box>
        <Typography typography="s1_2" fontWeight="fontWeightMedium">
          Settings
        </Typography>
        <Box
          component="pre"
          sx={{
            m: 0,
            mt: 0.5,
            p: 1,
            borderRadius: 0.5,
            border: "1px solid",
            borderColor: "divider",
            bgcolor: "background.neutral",
            typography: "s2",
            fontFamily: "monospace",
            whiteSpace: "pre-wrap",
            overflowWrap: "anywhere",
          }}
        >
          {JSON.stringify(node?.data?.config || {}, null, 2)}
        </Box>
      </Box>
    </Stack>
  );
}

ApiStepDetails.propTypes = {
  nodeId: PropTypes.string.isRequired,
};
