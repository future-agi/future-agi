// The letters of an experiment's pairwise review.
//
// What is stored keeps naming the runs: "A" is the review's first run and "B"
// its second, on every row, for old answers too. A blind review shows the two
// answers of a row in a mixed order, kept with the item. Letters that stayed
// with their run would tell the reviewer after a few rows which run is which,
// so the page letters the answers by their place: A first, B second. These two
// functions stand between the page and what is stored.

const OTHER = { A: "B", B: "A" };

/** True when the second run's answer is the first one shown for this item. */
export const sidesSwapped = (item) =>
  item?.review_content?.mode === "pairwise" &&
  item.review_content.candidates?.[0]?.side === "B";

const swapped = (entry) => {
  const selected = entry?.value?.selected;
  if (!Array.isArray(selected)) return entry;
  return {
    ...entry,
    value: {
      ...entry.value,
      selected: selected.map((side) => OTHER[side] ?? side),
    },
  };
};

// Another label of the queue can have an A and a B of its own, which name no
// side. A served answer carries its label's settings; one being submitted is
// looked up in the item's labels.
const namesSide = (annotation, labels) => {
  const settings =
    annotation?.label_settings ??
    labels.find((l) => String(l.label_id) === String(annotation?.label_id))
      ?.settings;
  return !settings || settings.kind === "pairwise";
};

/**
 * The same answers with A and B of the preference label exchanged, stored to
 * shown or back, with their earlier values (a list, or an object keyed by
 * index).
 */
export const swapSides = (annotations, labels = []) =>
  annotations.map((annotation) => {
    if (!namesSide(annotation, labels)) return annotation;
    const history = annotation?.value_history;
    return history && typeof history === "object"
      ? {
          ...swapped(annotation),
          value_history: Array.isArray(history)
            ? history.map(swapped)
            : Object.fromEntries(
                Object.entries(history).map(([key, entry]) => [
                  key,
                  swapped(entry),
                ]),
              ),
        }
      : swapped(annotation);
  });
