// Sides the API can list under `content_unavailable`: span/trace input and
// output, and the first/last message of a session row.
export const CONTENT_UNAVAILABLE_SIDE_LABELS = {
  input: "input",
  output: "output",
  first_message: "first message",
  last_message: "last message",
};

export const CONTENT_UNAVAILABLE_LABEL =
  "Full content unavailable — preview shown";

// The known sides of a `content_unavailable` value; anything else is ignored.
export const knownUnavailableSides = (sides) =>
  (Array.isArray(sides) ? sides : []).filter(
    (side) => CONTENT_UNAVAILABLE_SIDE_LABELS[side],
  );

// Whether `side` of an API object is only the stored preview.
export const isSideUnavailable = (obj, side) =>
  knownUnavailableSides(obj?.content_unavailable).includes(side);
