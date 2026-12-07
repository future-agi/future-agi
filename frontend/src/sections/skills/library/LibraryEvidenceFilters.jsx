import { useState } from 'react';
import PropTypes from 'prop-types';
import { Autocomplete, Button, Checkbox, FormControlLabel, Stack, TextField } from '@mui/material';
import { useLibraryAgents } from 'src/api/skills';

const uuid = /^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}$/i;
// Enable only after the deployment drops this route's query from ingress and APM logs.
const contentEnabled = () => import.meta.env.VITE_SKILL_CONTENT_SEARCH === 'on';
const validText = (text) => {
  const size = [...text.trim()].length;
  return size >= 3 && size <= 128 && !/\p{Cc}/u.test(text);
};
const validDays = (days) => /^\d{1,2}$/.test(days) && Number(days) >= 1 && Number(days) <= 30;

export function evidenceParams(params, traces, content) {
  const days = params.get('no_runtime_load_days');
  const agent = params.get('used_by_agent_id');
  return {
    ...(contentEnabled() && validText(content) ? { contentSearch: content.trim() } : {}),
    ...(params.get('latest_test_failed') === 'true' ? { latestTestFailed: true } : {}),
    ...(traces && validDays(days) ? { noRuntimeLoadDays: Number(days) } : {}),
    ...(traces && params.get('regressed_after_last_label_move') === 'true' ? { regressedAfterLastLabelMove: true } : {}),
    ...(uuid.test(agent) ? { usedByAgentId: agent } : {}),
  };
}

function AgentPicker({ id, onChange }) {
  const [search, setSearch] = useState('');
  const [open, setOpen] = useState(false);
  const [selection, setSelection] = useState(null);
  const query = useLibraryAgents(search, open);
  const options = query.data || [];
  const value = options.find((agent) => agent.id === id) ||
    (selection?.id === id ? selection : null) || (id ? { id, name: id } : null);
  return <Autocomplete size="small" sx={{ minWidth: 200 }} options={options} value={value}
    onOpen={() => setOpen(true)} onClose={() => setOpen(false)} loading={open && query.isFetching}
    getOptionLabel={(agent) => agent.name} isOptionEqualToValue={(a, b) => a.id === b.id}
    filterOptions={(items) => items} noOptionsText={query.isError ? 'Could not load agents' : 'No matching agents'}
    onInputChange={(_, text, reason) => { if (reason === 'input' || reason === 'clear') setSearch(text); }}
    onChange={(_, agent) => { setSelection(agent); onChange(agent?.id || null); setSearch(''); }}
    renderInput={(props) => <TextField {...props} label="Used by agent" />} />;
}
AgentPicker.propTypes = { id: PropTypes.string, onChange: PropTypes.func.isRequired };

export default function LibraryEvidenceFilters({ params, traces, change, content, apply }) {
  const [draft, setDraft] = useState(content);
  const days = params.get('no_runtime_load_days') || '';
  const toggle = (key, label) => <FormControlLabel label={label} control={<Checkbox
    checked={params.get(key) === 'true'} onChange={(_, checked) => change({ [key]: checked || null })} />} />;
  return <Stack direction={{ xs: 'column', sm: 'row' }} useFlexGap flexWrap="wrap" spacing={1} alignItems={{ sm: 'center' }}>
    {contentEnabled() && <Stack component="form" className="ph-no-capture" direction="row" spacing={1}
      onSubmit={(event) => { event.preventDefault(); if (!draft || validText(draft)) apply(draft.trim()); }}>
      <TextField label="Search file text" size="small" value={draft} autoComplete="off"
        onChange={(event) => setDraft(event.target.value)} error={Boolean(draft && !validText(draft))}
        helperText={draft && !validText(draft) ? 'Enter 3–128 characters without control characters.' : undefined} />
      <Button type="submit" disabled={draft === content || Boolean(draft && !validText(draft))}>Apply</Button>
    </Stack>}
    {toggle('latest_test_failed', 'Latest test run failed')}
    {traces && <>
      <TextField size="small" label="No recorded loads in (days)" type="number" value={days}
        inputProps={{ min: 1, max: 30 }} onChange={(event) => change({ no_runtime_load_days: event.target.value })}
        error={Boolean(days && !validDays(days))} helperText={days && !validDays(days) ? 'Choose 1–30 days.' : 'Recording-capable skills only; not a measure of agent use.'} />
      {toggle('regressed_after_last_label_move', 'Regressed after last label move')}
    </>}
    <AgentPicker id={params.get('used_by_agent_id')} onChange={(id) => change({ used_by_agent_id: id })} />
  </Stack>;
}
LibraryEvidenceFilters.propTypes = {
  params: PropTypes.object.isRequired, traces: PropTypes.bool.isRequired, change: PropTypes.func.isRequired,
  content: PropTypes.string.isRequired, apply: PropTypes.func.isRequired,
};
