import { Box } from "@mui/material";

// Lowercase that keeps every index in place: "İ" lowercases to two code units,
// which would shift every match after it.
export const lowerSameLength = (text) => {
  const lower = text.toLowerCase();
  if (lower.length === text.length) return lower;
  return text.replace(/[\s\S]/g, (c) => {
    const l = c.toLowerCase();
    return l.length === 1 ? l : c;
  });
};

// Highlight query matches in a string — returns React nodes.
export const highlightMatches = (text, query) => {
  if (!query) return text;
  const q = query.trim();
  if (!q) return text;
  const parts = [];
  let idx = 0;
  const lower = lowerSameLength(text);
  const needle = q.toLowerCase();
  while (idx < text.length) {
    const found = lower.indexOf(needle, idx);
    if (found === -1) {
      parts.push(text.slice(idx));
      break;
    }
    if (found > idx) parts.push(text.slice(idx, found));
    parts.push(
      <Box
        key={`m-${found}`}
        component="mark"
        sx={{
          bgcolor: "warning.lighter",
          color: "warning.darker",
          px: "2px",
          borderRadius: "4px",
        }}
      >
        {text.slice(found, found + needle.length)}
      </Box>,
    );
    idx = found + needle.length;
  }
  return <>{parts}</>;
};
