import { Fragment } from "react";
import { Box } from "@mui/material";

const INLINE_CODE_RE = /(`[^`\n]+`)/;

interface EngineTextProps {
  text: string;
}

/** Render plain engine prose with inline backtick spans styled as code. */
export default function EngineText({ text }: EngineTextProps) {
  if (!text) return null;
  const segments: Array<{ key: number; value: string; code: boolean }> = [];
  let offset = 0;
  for (const part of text.split(INLINE_CODE_RE)) {
    if (!part) continue;
    const isCode =
      part.length >= 3 && part.startsWith("`") && part.endsWith("`");
    segments.push({
      key: offset,
      value: isCode ? part.slice(1, -1) : part,
      code: isCode,
    });
    offset += part.length;
  }
  return (
    <>
      {segments.map((seg) =>
        seg.code ? (
          <Box
            key={seg.key}
            component="code"
            sx={{
              typography: "code_sm",
              bgcolor: "background.subtle",
              borderRadius: "4px",
              px: 0.5,
            }}
          >
            {seg.value}
          </Box>
        ) : (
          <Fragment key={seg.key}>{seg.value}</Fragment>
        ),
      )}
    </>
  );
}
