// Voice agent run (docs/dsx/voice-source.md): pick a Simulate voice agent
// and the scenario its simulated callers follow. Each row starts one real
// simulated call (minutes long) and the call's transcript is the row's
// output. Saved as an HTTP source with protocol "voice" (voiceSource.js).
import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Autocomplete, Stack, TextField, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import { useDebounce } from "src/hooks/use-debounce";
import { useAgentDefinitions } from "src/api/develop/r4";
import { useGetScenarioList } from "src/api/scenarios/scenarios";
import RunCardShell from "./RunCardShell";
import { useCardValue } from "./cardWatch-g2";
import { DEFAULT_VOICE, voiceIssues, voiceRunName } from "./voiceSource";

const sel = { bgcolor: "background.paper", minWidth: 0, flex: 1 };

// One picker: options from the server's list, searched as the person types;
// the picked value stays shown even when the current page does not hold it.
function ServerPicker({
  label,
  options,
  loading,
  value,
  onSearch,
  onPick,
  error,
  testId,
  noOptionsText,
}) {
  const picked = value?.id ? value : null;
  const list =
    picked && !options.some((o) => o.id === picked.id)
      ? [picked, ...options]
      : options;
  return (
    <Autocomplete
      size="small"
      options={list}
      loading={loading}
      value={picked}
      onChange={(_e, option) => onPick(option)}
      onInputChange={(_e, text, reason) => {
        if (reason === "input") onSearch(text);
      }}
      isOptionEqualToValue={(o, v) => o.id === v.id}
      getOptionLabel={(o) => o?.name ?? ""}
      filterOptions={(x) => x}
      noOptionsText={loading ? "Loading..." : noOptionsText}
      sx={sel}
      renderInput={(params) => (
        <TextField
          {...params}
          label={label}
          error={error}
          inputProps={{ ...params.inputProps, "data-testid": testId }}
        />
      )}
    />
  );
}

ServerPicker.propTypes = {
  label: PropTypes.string.isRequired,
  options: PropTypes.array.isRequired,
  loading: PropTypes.bool,
  value: PropTypes.object,
  onSearch: PropTypes.func.isRequired,
  onPick: PropTypes.func.isRequired,
  error: PropTypes.bool,
  testId: PropTypes.string,
  noOptionsText: PropTypes.string,
};

export default function VoiceRunForm({
  control,
  setValue,
  fieldPrefix,
  letters = [],
  onRemove,
  showErrors = false,
}) {
  const voice = useCardValue(control, fieldPrefix, "voice") ?? DEFAULT_VOICE;
  const runName = useCardValue(control, fieldPrefix, "runName");
  const [agentSearch, setAgentSearch] = useState("");
  const [scenarioSearch, setScenarioSearch] = useState("");
  const agentQuery = useDebounce(agentSearch.trim(), 300);
  const scenarioQuery = useDebounce(scenarioSearch.trim(), 300);

  const agents = useAgentDefinitions({
    agent_type: "voice",
    limit: 50,
    ...(agentQuery ? { search: agentQuery } : {}),
  });
  const scenarios = useGetScenarioList(scenarioQuery, {
    simulationType: "voice",
  });
  const agentOptions = useMemo(
    () =>
      (agents.data?.results ?? []).map((a) => ({
        id: a.id,
        name: a.agent_name ?? a.name ?? "",
      })),
    [agents.data],
  );
  const scenarioOptions = useMemo(
    () =>
      (scenarios.data?.pages ?? [])
        .flatMap((p) => p?.data?.results ?? [])
        .map((s) => ({ id: s.id, name: s.name ?? "" })),
    [scenarios.data],
  );

  const set = (patch) =>
    setValue(
      `${fieldPrefix}.voice`,
      { ...voice, ...patch },
      {
        shouldDirty: true,
      },
    );
  const issues = voiceIssues({ voice });
  const title = voiceRunName({ runName, voice });

  return (
    <RunCardShell
      icon={
        <Iconify
          icon="solar:phone-calling-linear"
          width={16}
          sx={{ color: "text.secondary" }}
        />
      }
      letters={letters}
      title={title}
      typeLabel="One simulated call per row"
      onRemove={onRemove}
      error={showErrors && issues.length ? issues.join(". ") : null}
    >
      <Stack spacing={1} data-testid="voice-form">
        <Stack direction="row" gap={1}>
          <ServerPicker
            label="Voice agent"
            options={agentOptions}
            loading={agents.isLoading}
            value={
              voice.agent_definition_id
                ? { id: voice.agent_definition_id, name: voice.agent_name }
                : null
            }
            onSearch={setAgentSearch}
            onPick={(o) => {
              set({
                agent_definition_id: o?.id ?? null,
                agent_name: o?.name ?? "",
              });
              setValue(`${fieldPrefix}.name`, o?.name || "Voice agent", {
                shouldDirty: true,
              });
            }}
            error={showErrors && !voice.agent_definition_id}
            testId="voice-agent"
            noOptionsText="No voice agents. Add one under Simulate › Agents."
          />
          <ServerPicker
            label="Scenario"
            options={scenarioOptions}
            loading={scenarios.isLoading}
            value={
              voice.scenario_id
                ? { id: voice.scenario_id, name: voice.scenario_name }
                : null
            }
            onSearch={setScenarioSearch}
            onPick={(o) =>
              set({ scenario_id: o?.id ?? null, scenario_name: o?.name ?? "" })
            }
            error={showErrors && !voice.scenario_id}
            testId="voice-scenario"
            noOptionsText="No voice scenarios. Add one under Simulate › Scenarios."
          />
        </Stack>
        <Typography typography="s3" color="text.secondary">
          {
            "Each row places one real simulated call, which can take minutes. The run uses your workspace's call allowance and won't start if it is too small."
          }
        </Typography>
      </Stack>
    </RunCardShell>
  );
}

VoiceRunForm.propTypes = {
  control: PropTypes.object.isRequired,
  setValue: PropTypes.func.isRequired,
  fieldPrefix: PropTypes.string.isRequired,
  letters: PropTypes.arrayOf(PropTypes.string),
  onRemove: PropTypes.func,
  showErrors: PropTypes.bool,
};
