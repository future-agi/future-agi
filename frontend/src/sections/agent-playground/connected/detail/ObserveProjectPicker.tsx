import { useMemo } from "react";
import { Autocomplete, Box, Stack, TextField, Typography } from "@mui/material";
import { useQuery } from "@tanstack/react-query";
import { fetchAllObserveProjects } from "src/api/project/observe-project-list";
import {
  LinkedAgentSummary,
  MOVE_PROJECT_WARNING,
  ObserveProjectOption,
  RawObserveProject,
  mapObserveProjectOptions,
  observeProjectGroupLabel,
} from "./autoTracerCatalog";

export type { LinkedAgentSummary, ObserveProjectOption, RawObserveProject };

interface ObserveProjectPickerProps {
  value: ObserveProjectOption | null;
  onChange: (value: ObserveProjectOption | null) => void;
  disabled?: boolean;
  // The list is read only while the picker can be used.
  enabled?: boolean;
  id?: string;
  // Agent currently being linked, so its own project is separated from projects owned by other agents.
  currentAgentId?: string | null;
  placeholder?: string;
  showMoveWarning?: boolean;
}

// The tracing project an agent's production traces land in: unlinked projects
// appear first; projects owned by another agent are grouped apart with a move warning.
export default function ObserveProjectPicker({
  value,
  onChange,
  disabled = false,
  enabled = true,
  id,
  currentAgentId = null,
  placeholder = "Choose a tracing project",
  showMoveWarning = false,
}: ObserveProjectPickerProps) {
  const projects = useQuery({
    queryKey: ["project-list-observe"],
    queryFn: ({ signal }) => fetchAllObserveProjects({ signal }),
    retry: false,
    enabled,
  });

  const options = useMemo(
    () =>
      mapObserveProjectOptions(
        projects.data as RawObserveProject[] | undefined,
        currentAgentId,
      ),
    [projects.data, currentAgentId],
  );

  // Hydrate linkedAgent metadata on the currently selected value once the list loads.
  const resolvedValue = useMemo(() => {
    if (!value) return null;
    const match = options.find((o) => o.id === value.id);
    return match ?? value;
  }, [options, value]);

  const hasGroups = useMemo(
    () => options.some((o) => o.linkedAgent != null),
    [options],
  );

  const ownedByOther =
    resolvedValue?.linkedAgent &&
    resolvedValue.linkedAgent.id !== currentAgentId
      ? resolvedValue.linkedAgent
      : null;

  return (
    <Stack spacing={0.75} sx={{ flex: 1, minWidth: 0 }}>
      <Autocomplete
        id={id}
        size="small"
        options={options}
        value={resolvedValue}
        loading={projects.isLoading}
        disabled={disabled}
        onChange={(_, next) => onChange(next)}
        getOptionLabel={(o) => o.name}
        isOptionEqualToValue={(a, b) => a.id === b?.id}
        groupBy={
          hasGroups
            ? (option) => observeProjectGroupLabel(option, currentAgentId)
            : undefined
        }
        renderOption={(props, option) => {
          const isMine =
            option.linkedAgent &&
            currentAgentId &&
            option.linkedAgent.id === currentAgentId;
          const isOther = option.linkedAgent && !isMine;
          return (
            <Box component="li" {...props} key={option.id}>
              <Box sx={{ minWidth: 0, flex: 1 }}>
                <Typography noWrap sx={{ typography: "s2", fontWeight: 500 }}>
                  {option.name}
                </Typography>
                {hasGroups && (
                  <Typography
                    noWrap
                    sx={{ typography: "s3", color: "text.secondary" }}
                  >
                    {isMine
                      ? "Linked to this agent"
                      : isOther
                        ? `Traces ${option.linkedAgent?.name}`
                        : "No agent yet"}
                  </Typography>
                )}
              </Box>
            </Box>
          );
        }}
        noOptionsText={
          projects.isError ? "Couldn't load projects" : "No tracing projects"
        }
        sx={{ flex: 1 }}
        renderInput={(params) => (
          <TextField {...params} placeholder={placeholder} />
        )}
      />
      {showMoveWarning && ownedByOther && (
        <Typography
          data-testid="observe-project-move-warning"
          sx={{ typography: "s3", color: "status.warning.fg" }}
        >
          {`${ownedByOther.name} uses ${resolvedValue?.name}. ${MOVE_PROJECT_WARNING}`}
        </Typography>
      )}
    </Stack>
  );
}
