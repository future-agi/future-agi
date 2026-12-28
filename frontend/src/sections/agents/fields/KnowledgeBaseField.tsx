import type { SxProps, Theme } from "@mui/material";
import { useMemo } from "react";
import type { Control } from "react-hook-form";
import { useKnowledgeBaseList } from "src/api/knowledge-base/files";
import { FormSearchSelectFieldControl } from "src/components/FromSearchSelectField";
import type { AgentFormValues } from "../agentDefinitionSchema";

interface KnowledgeBaseFieldProps {
  control: Control<AgentFormValues>;
  sx?: SxProps<Theme>;
}

export default function KnowledgeBaseField({
  control,
  sx,
}: KnowledgeBaseFieldProps) {
  const { data: knowledgeBases } = useKnowledgeBaseList("", null) as {
    data?: { id: string; name: string }[];
  };
  const options = useMemo(
    () =>
      (knowledgeBases || []).map(({ id, name }) => ({
        label: name,
        value: id,
      })),
    [knowledgeBases],
  );
  return (
    <FormSearchSelectFieldControl
      control={control}
      fieldName="knowledgeBase"
      label="Select Knowledge Base"
      placeholder="Select"
      size="small"
      fullWidth
      disabled={false}
      sx={sx}
      options={options}
      emptyMessage="No knowledge base has been added"
    />
  );
}
