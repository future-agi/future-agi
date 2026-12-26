import { useCallback, useRef } from "react";

/**
 * Roving tabIndex and arrow-key navigation for exclusive ToggleButtonGroup
 * segmented controls (ArrowRight/ArrowDown, ArrowLeft/ArrowUp, Home, End).
 */
export function useToggleGroupKeyboardNav({
  values,
  value,
  onSelect,
  disabledValues,
}) {
  const itemRefs = useRef([]);

  const isDisabled = useCallback(
    (candidate) => Boolean(disabledValues?.has(candidate)),
    [disabledValues],
  );

  const enabledIndices = values
    .map((candidate, idx) => (!isDisabled(candidate) ? idx : -1))
    .filter((idx) => idx >= 0);

  const activeIndex = values.indexOf(value);
  const focusIndex =
    activeIndex >= 0 && !isDisabled(values[activeIndex])
      ? activeIndex
      : (enabledIndices[0] ?? 0);

  const handleKeyDown = useCallback(
    (event, index) => {
      if (!enabledIndices.length) return;
      const currentPos = enabledIndices.indexOf(index);
      let nextIndex = null;
      if (event.key === "ArrowRight" || event.key === "ArrowDown") {
        const nextPos =
          currentPos >= 0 ? (currentPos + 1) % enabledIndices.length : 0;
        nextIndex = enabledIndices[nextPos];
      } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
        const prevPos =
          currentPos >= 0
            ? (currentPos - 1 + enabledIndices.length) % enabledIndices.length
            : enabledIndices.length - 1;
        nextIndex = enabledIndices[prevPos];
      } else if (event.key === "Home") {
        nextIndex = enabledIndices[0];
      } else if (event.key === "End") {
        nextIndex = enabledIndices[enabledIndices.length - 1];
      }
      if (nextIndex === null) return;
      event.preventDefault();
      const nextValue = values[nextIndex];
      if (nextValue !== undefined && nextValue !== value) {
        onSelect(nextValue);
      }
      itemRefs.current[nextIndex]?.focus();
    },
    [enabledIndices, onSelect, value, values],
  );

  const getItemProps = (itemValue, index) => ({
    ref: (el) => {
      itemRefs.current[index] = el;
    },
    tabIndex: !isDisabled(itemValue) && index === focusIndex ? 0 : -1,
    onKeyDown: (event) => handleKeyDown(event, index),
  });

  return { getItemProps };
}
