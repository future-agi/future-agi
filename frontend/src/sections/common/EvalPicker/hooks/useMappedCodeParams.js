import { useCallback, useMemo, useState } from "react";
import omit from "lodash/omit";

const NO_PARAMS = [];

// In the customer's own code, a parameter with a default (`reference=""`) is
// either one fixed value for every row or mapped like any other input. A saved
// mapping starts as mapped; only the person's own choice turns it off.
export default function useMappedCodeParams({
  configParams = NO_PARAMS,
  savedMapping,
  mapping,
}) {
  const [choices, setChoices] = useState({});
  const setParamMapped = useCallback((key, mapped) => {
    setChoices((prev) => ({ ...prev, [key]: mapped }));
  }, []);

  // Worked out while rendering, not in an effect: the mapping panel removes
  // saved keys that its first list of variables leaves out.
  const mappedParams = useMemo(
    () =>
      configParams.filter(
        (key) => choices[key] ?? Boolean(savedMapping?.[key]),
      ),
    [configParams, choices, savedMapping],
  );

  // Not every panel forgets a row that went away, and a mapped value wins over
  // a fixed one, so a parameter set to a fixed value must leave the mapping.
  const sentMapping = useMemo(() => {
    const fixed = configParams.filter((key) => !mappedParams.includes(key));
    return fixed.some((key) => Object.hasOwn(mapping || {}, key))
      ? omit(mapping, fixed)
      : mapping;
  }, [configParams, mappedParams, mapping]);

  return { mappedParams, setParamMapped, sentMapping };
}
