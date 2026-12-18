import React from "react";
import { useForm } from "react-hook-form";
import EditableText from "src/components/editable-text/EditableText";
import PropTypes from "prop-types";
import { useUpdateGraph } from "../../../api/agent-playground/agent-playground";
import useCanEditAgent from "../hooks/useCanEditAgent";

export default function AgentName({ currentAgent }) {
  const { canEditAgent } = useCanEditAgent();
  const { control, reset, handleSubmit } = useForm({
    defaultValues: {
      name: currentAgent?.name,
    },
  });
  const { mutate: updateGraph } = useUpdateGraph();

  const onSubmit = (data) => {
    const newName = data.name?.trim();

    // Nothing changed — no-op
    if (!newName || newName === currentAgent.name) {
      reset({ name: currentAgent.name });
      return;
    }

    const previousName = currentAgent.name;
    reset({ name: newName });
    // useUpdateGraph updates the store and cache optimistically and restores them on error.
    updateGraph(
      { id: currentAgent.id, name: newName },
      { onError: () => reset({ name: previousName }) },
    );
  };

  return (
    <EditableText
      control={control}
      fieldName="name"
      placeholder="Enter agent name"
      typographyProps={{
        typography: "m3",
        fontWeight: "fontWeightMedium",
        color: "text.primary",
        sx: {
          minWidth: "0",
          maxWidth: "150px",
          textOverflow: "ellipsis",
          overflow: "hidden",
          whiteSpace: "nowrap",
        },
      }}
      textFieldProps={{
        sx: {
          minWidth: "150px",
        },
        size: "small",
      }}
      onSubmit={handleSubmit(onSubmit)}
      reset={reset}
      readOnly={!canEditAgent}
    />
  );
}

AgentName.propTypes = {
  currentAgent: PropTypes.object.isRequired,
};
