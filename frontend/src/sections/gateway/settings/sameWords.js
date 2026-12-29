// The second tier of the gateway's response cache (cache.semantic). It compares no
// meanings: a question matches a stored one when it has the same words in the same order
// (agentcc-gateway README, "Response cache"). Its stored name is older than that.
export const SAME_WORDS_LABEL = "Match the same words written another way";

export const SAME_WORDS_HELP =
  "Off by default. When on, a question with the same words in the same order counts as a repeat, whatever its capitals and spaces, and with or without a comma or full stop after a word. Other words with the same meaning do not match.";

// No report of the gateway says whether it runs this tier.
export const SAME_WORDS_NEEDS =
  "It works only when the gateway's config file turns on cache.semantic too.";

// The gateway reads no threshold any more. The server still refuses one outside 0.5 to 1
// that an older release stored, so a save must not send it back.
export function withoutBadThreshold(semantic) {
  const { threshold } = semantic;
  if (threshold == null) return semantic;
  const value = typeof threshold === "boolean" ? NaN : Number(threshold);
  if (threshold !== "" && value >= 0.5 && value <= 1) return semantic;
  return { ...semantic, threshold: 0.95 };
}
