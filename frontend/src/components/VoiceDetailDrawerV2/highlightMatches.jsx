import { Box } from "@mui/material";

// Highlight query matches in a string — returns React nodes.
export const highlightMatches = (text, query) => {
  if (!query) return text;
  const q = query.trim();
  if (!q) return text;
  const parts = [];
  let idx = 0;
  const lower = text.toLowerCase();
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
