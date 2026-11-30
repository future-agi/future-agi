import { useMemo } from "react";
import { Autocomplete, TextField } from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { fetchAllObserveProjects } from "src/api/project/observe-project-list";

export interface ObserveProjectOption {
  id: string;
  name: string;
}

interface ObserveProjectPickerProps {
  value: ObserveProjectOption | null;
  onChange: (value: ObserveProjectOption | null) => void;
  disabled?: boolean;
  // The list is read only while the picker can be used.
  enabled?: boolean;
  id?: string;
}

// The Observe project a code agent's production traces land in: the
// workspace's projects, read once while the picker shows.
export default function ObserveProjectPicker({
  value,
  onChange,
  disabled = false,
  enabled = true,
  id,
}: ObserveProjectPickerProps) {
  const projects = useQuery({
    queryKey: ["project-list-observe"],
    queryFn: ({ signal }) => fetchAllObserveProjects({ signal }),
    retry: false,
    enabled,
  });
  const options = useMemo<ObserveProjectOption[]>(
    () =>
      ((projects.data ?? []) as ObserveProjectOption[]).map((p) => ({
        id: p.id,
        name: p.name,
      })),
    [projects.data],
  );
  return (
    <Autocomplete
      id={id}
      size="small"
      options={options}
      value={value}
      loading={projects.isLoading}
      disabled={disabled}
      onChange={(_, next) => onChange(next)}
      getOptionLabel={(o) => o.name}
      isOptionEqualToValue={(a, b) => a.id === b?.id}
      noOptionsText={
        projects.isError ? "Couldn't load projects" : "No Observe projects"
      }
      sx={{ flex: 1 }}
      renderInput={(params) => (
        <TextField {...params} placeholder="Choose a project" />
      )}
    />
  );
}
