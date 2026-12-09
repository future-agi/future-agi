// Shortens a name so that names sharing a long prefix stay distinguishable.
// The label keeps the segment where the name first differs from its most
// similar peer, and cuts from the middle when it is still too long.
// Pure: lengths are counted in code points, never measured in the DOM.

const ELLIPSIS = "…";
const DELIMITERS = new Set(["-", "_", ".", "/", ":", " "]);

const commonPrefixLength = (a, b) => {
  const limit = Math.min(a.length, b.length);
  let i = 0;
  while (i < limit && a[i] === b[i]) i += 1;
  return i;
};

const middleCut = (chars, start, maxChars) => {
  const lead = start > 0 ? ELLIPSIS : "";
  const budget = maxChars - lead.length - 1;
  const head = Math.ceil(budget / 2);
  const tail = budget - head;
  return {
    head,
    label:
      lead +
      chars.slice(start, start + head).join("") +
      ELLIPSIS +
      (tail > 0 ? chars.slice(-tail).join("") : ""),
  };
};

export function labelKeepingDifference(name, peers, maxChars) {
  if (!Number.isInteger(maxChars) || maxChars < 5) {
    throw new RangeError(
      "labelKeepingDifference: maxChars must be an integer ≥ 5",
    );
  }
  const text = typeof name === "string" ? name : String(name ?? "");
  const chars = Array.from(text);
  if (chars.length <= maxChars) return text;

  const others = [
    ...new Set(
      (Array.isArray(peers) ? peers : []).filter(
        (peer) => typeof peer === "string" && peer !== "" && peer !== text,
      ),
    ),
  ];
  if (others.length === 0) return middleCut(chars, 0, maxChars).label;

  let k = 0;
  others.forEach((peer) => {
    k = Math.max(k, commonPrefixLength(chars, Array.from(peer)));
  });
  const d = Math.min(k, chars.length - 1);

  let s = d;
  while (s > 0 && !DELIMITERS.has(chars[s - 1])) s -= 1;

  for (;;) {
    const candidate = (s > 0 ? ELLIPSIS : "") + chars.slice(s).join("");
    if (Array.from(candidate).length <= maxChars) return candidate;
    const { head, label } = middleCut(chars, s, maxChars);
    if (d - s >= head) {
      s = d;
    } else {
      return label;
    }
  }
}

export default labelKeepingDifference;
