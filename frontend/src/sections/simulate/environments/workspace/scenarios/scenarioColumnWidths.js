import { useCallback, useMemo, useRef, useState } from "react";
import { getStorage, setStorage } from "src/hooks/use-local-storage";

const WIDTHS_KEY = "simulate:scenario-table:column-widths:v4";

export const DEFAULT_WIDTHS = {
  Scenario: 260,
  Actor: 130,
  Suites: 78,
  "Sub-goals": 86,
  Brief: 170,
  "Passes when": 155,
};

export const FIXED_WIDTHS = {
  select: 48,
  "#": 44,
  "Must pass": 76,
  "Recent runs": 92,
  "": 48,
};

// Takes the width the other columns leave.
export const FILLER = "filler";

function readWidths() {
  const saved = getStorage(WIDTHS_KEY) || {};
  return Object.fromEntries(
    Object.entries(DEFAULT_WIDTHS).map(([key, width]) => [
      key,
      Number(saved[key]) > 0 ? Number(saved[key]) : width,
    ]),
  );
}

export function useScenarioColumnWidths() {
  const [widths, setWidths] = useState(readWidths);
  const widthsRef = useRef(widths);
  widthsRef.current = widths;

  const resizeHandlers = useMemo(
    () =>
      Object.fromEntries(
        Object.keys(DEFAULT_WIDTHS).map((key) => [
          key,
          {
            onResize: (next) => setWidths((prev) => ({ ...prev, [key]: next })),
            getCurrentWidth: () => widthsRef.current[key],
          },
        ]),
      ),
    [],
  );

  const saveWidths = useCallback(
    () => setStorage(WIDTHS_KEY, widthsRef.current),
    [],
  );

  return { widths, resizeHandlers, saveWidths };
}
