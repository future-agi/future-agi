import { useState } from 'react';
import { useSkillRuntime } from 'src/api/skills/runtime';
import { useRuntimePagination } from './RuntimePagination';
import { DEFAULT_WINDOW } from './runtimeCopy';

const DEFAULT_FILTERS = { windowValue: DEFAULT_WINDOW, projectIds: [] };

export default function useRuntimeTabData(skillId, { enabled, selectingDefault = false }) {
  const [filters, setFilters] = useState(DEFAULT_FILTERS);
  // Back navigation can reach an undecided landing from a filtered Runtime link.
  // Decide from the first, unfiltered page, never from the last panel controls.
  if (selectingDefault && filters !== DEFAULT_FILTERS) setFilters(DEFAULT_FILTERS);
  const { windowValue, projectIds } = selectingDefault ? DEFAULT_FILTERS : filters;
  const paging = useRuntimePagination([skillId, windowValue, projectIds, enabled, selectingDefault]);
  const query = useSkillRuntime(skillId, { window: windowValue, projectIds, cursor: paging.cursor, enabled });
  return {
    windowValue, projectIds, paging, query,
    setWindowValue: (value) => setFilters((current) => ({ ...current, windowValue: value })),
    setProjectIds: (ids) => setFilters((current) => ({ ...current, projectIds: ids })),
  };
}
