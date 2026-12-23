import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { APP_CONSTANTS } from "src/utils/constants";
import { getCallLogsColumnDefs } from "../helper";
import { useShallowToggleAnnotationsStore } from "../store";
import {
  columnChoices,
  layOutColumns,
  reorderChoices,
  type CallLogsColumnChoice,
  type CallLogsColumnDef,
} from "./callLogsColumnLayout";

interface ColumnMovedEvent {
  finished?: boolean;
  source?: string;
  api?: { getColumnState: () => { colId: string }[] | undefined };
}

// The builder's `null` defaults type these parameters as null alone.
type BuildColumnDefs = (
  rows: object[],
  isLoading: boolean,
  agentType: null,
  module: string | null,
  config: unknown,
  expandedMetrics: string[],
) => CallLogsColumnDef[];

interface CallLogsColumnsOptions {
  module: string;
  id?: string;
  enabled: boolean;
  rows: object[];
  isLoading: boolean;
  // The eval and annotation columns the list's response describes.
  config: unknown;
  columnVisibility?: CallLogsColumnChoice[];
  onConfigLoaded: (choices: CallLogsColumnChoice[]) => void;
  onColumnsChange?: (choices: CallLogsColumnChoice[]) => void;
}

export function useCallLogsColumns({
  module,
  id,
  enabled,
  rows,
  isLoading,
  config,
  columnVisibility,
  onConfigLoaded,
  onColumnsChange,
}: CallLogsColumnsOptions) {
  const { showMetricsIds, reset: resetToggleAnnotationsStore } =
    useShallowToggleAnnotationsStore(
      (state: { showMetricsIds: string[]; reset: () => void }) => ({
        showMetricsIds: state.showMetricsIds,
        reset: state.reset,
      }),
    );
  const [columnDefs, setColumnDefs] = useState<CallLogsColumnDef[] | null>(
    null,
  );
  const builtFrom = useRef<{
    configIdentity?: string;
    showMetricsIds?: string[];
    isLoading?: boolean;
  }>({});

  // Pass full column list to parent (base + eval/annotation) for DisplayPanel.
  // Hidden grids mount before the project source is known. Do not consume
  // their initial config, and do not use column count as a content identity.
  const lastReportedConfigRef = useRef<string | null>(null);
  useEffect(() => {
    if (!enabled) {
      lastReportedConfigRef.current = null;
      return;
    }
    if (!columnDefs?.length) return;
    const choices = columnChoices(columnDefs);
    const identity = JSON.stringify([module, id, choices]);
    if (identity === lastReportedConfigRef.current) return;
    lastReportedConfigRef.current = identity;
    onConfigLoaded(choices);
  }, [columnDefs, enabled, id, module, onConfigLoaded]);

  const configIdentity = JSON.stringify([module, id, config]);
  if (
    builtFrom.current.configIdentity !== configIdentity ||
    builtFrom.current.showMetricsIds !== showMetricsIds ||
    builtFrom.current.isLoading !== isLoading
  ) {
    builtFrom.current = { configIdentity, showMetricsIds, isLoading };
    setColumnDefs(
      (getCallLogsColumnDefs as BuildColumnDefs)(
        rows,
        isLoading,
        null,
        module,
        config,
        showMetricsIds,
      ),
    );
  }

  const laidOutDefs = useMemo(
    () =>
      columnDefs &&
      layOutColumns(columnDefs, columnVisibility || [], isLoading),
    [columnDefs, columnVisibility, isLoading],
  );

  useEffect(() => {
    return () => {
      resetToggleAnnotationsStore();
    };
  }, [resetToggleAnnotationsStore]);

  // Propagate reorder to parent so the View columns dropdown stays in sync.
  const onColumnMoved = useCallback(
    (params?: ColumnMovedEvent) => {
      if (
        !params?.finished ||
        !params?.api ||
        typeof onColumnsChange !== "function"
      )
        return;
      // User drags only: a programmatic move would rebuild the shared trace
      // `columns` from this grid's voice-only state and corrupt it.
      if (params.source !== "uiColumnMoved") return;
      const gridOrder = (params.api.getColumnState() ?? [])
        .map((column) => column.colId)
        .filter((colId) => colId !== APP_CONSTANTS.AG_GRID_SELECTION_COLUMN);
      const reordered = reorderChoices(columnVisibility || [], gridOrder);
      if (reordered) onColumnsChange(reordered);
    },
    [columnVisibility, onColumnsChange],
  );

  return { columnDefs: laidOutDefs, onColumnMoved };
}
