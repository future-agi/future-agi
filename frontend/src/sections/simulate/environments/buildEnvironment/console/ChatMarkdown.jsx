import PropTypes from "prop-types";
import { useMemo } from "react";
import { Box } from "@mui/material";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import rehypeRaw from "rehype-raw";
import rehypeSanitize from "rehype-sanitize";
import {
  safeMarkdownComponents,
  safeUrlTransform,
} from "src/utils/safe-markdown";
import { isBasicHtmlTag } from "./basicHtml";
import {
  normalizeBuilderBlocks,
  remarkNormalizeLatex,
} from "./formatChatMarkdown";

const MONO = "ui-monospace, Menlo, monospace";

// Raw HTML would be dropped by the sanitizer, losing words like "<front desk>".
const htmlAsText =
  ({ basicHtml } = {}) =>
  (tree) => {
    const walk = (node) => {
      if (node.type === "html" && !(basicHtml && isBasicHtmlTag(node.value)))
        node.type = "text";
      node.children?.forEach(walk);
    };
    walk(tree);
  };

/** Markdown prose in the builder chat: builder notes and question prompts.
 *  `basicHtml` also renders bare formatting tags like <b>; any other HTML stays text.
 *  `normalizeBuilderMarkdown` (opt-in, default false) cleans inline LaTeX tokens and
 *  recovers flattened single-line headings/bullets in builder-authored replies without
 *  rewriting run transcripts or user-written text. */
export default function ChatMarkdown({
  text,
  dim,
  small,
  sx,
  basicHtml,
  normalizeBuilderMarkdown = false,
}) {
  // Every keystroke in the composer redraws the chat; parse only when text changes.
  const body = useMemo(() => {
    const raw = text || "";
    const content = normalizeBuilderMarkdown
      ? normalizeBuilderBlocks(raw)
      : raw;
    const gfmPlugin = [remarkGfm, { singleTilde: false }];
    const remarkPlugins = normalizeBuilderMarkdown
      ? [gfmPlugin, remarkNormalizeLatex, [htmlAsText, { basicHtml }]]
      : [gfmPlugin, [htmlAsText, { basicHtml }]];
    return (
      <ReactMarkdown
        remarkPlugins={remarkPlugins}
        // The sanitizer runs last, so nothing rehypeRaw parses gets past it.
        rehypePlugins={
          basicHtml ? [rehypeRaw, rehypeSanitize] : [rehypeSanitize]
        }
        // An image loads as soon as the chat opens, so model-written text could
        // send data to any site through its URL.
        disallowedElements={["img"]}
        // Links: http, https and mailto only, opened with rel="nofollow".
        components={safeMarkdownComponents}
        urlTransform={safeUrlTransform}
      >
        {content}
      </ReactMarkdown>
    );
  }, [text, basicHtml, normalizeBuilderMarkdown]);

  return (
    <Box
      sx={{
        // Small for compact spots like the run plan and the chat's cards.
        typography: small ? "s3" : "m3",
        color: dim ? "text.secondary" : "text.primary",
        "& p": { m: 0, mb: 1 },
        "& p:last-of-type": { mb: 0 },
        "& h1, & h2, & h3, & h4, & h5, & h6": {
          font: "inherit",
          fontWeight: 600,
          m: 0,
          mt: 1.5,
          mb: 0.5,
        },
        "& ul, & ol": { m: 0, mb: 1, pl: 3 },
        "& code": { typography: small ? "s3" : "s1", fontFamily: MONO },
        "& :not(pre) > code": {
          px: 0.5,
          py: 0.125,
          borderRadius: "4px",
          bgcolor: "action.hover",
        },
        "& a": { color: "text.primary", textDecoration: "underline" },
        // Code keeps its lines and tables keep whole words, so both scroll
        // sideways inside their own box rather than widening the chat.
        "& pre": {
          m: 0,
          mb: 1,
          px: 1.5,
          py: 1,
          borderRadius: "6px",
          bgcolor: "background.neutral",
          overflowX: "auto",
          maxWidth: "100%",
        },
        "& table": {
          display: "block",
          maxWidth: "100%",
          overflowX: "auto",
          borderCollapse: "collapse",
          mb: 1,
        },
        "& th, & td": {
          px: 1,
          py: 0.5,
          border: "1px solid",
          borderColor: "divider",
          textAlign: "left",
          overflowWrap: "normal",
        },
        ...sx,
      }}
    >
      {body}
    </Box>
  );
}
ChatMarkdown.propTypes = {
  text: PropTypes.string,
  dim: PropTypes.bool,
  small: PropTypes.bool,
  sx: PropTypes.object,
  basicHtml: PropTypes.bool,
  normalizeBuilderMarkdown: PropTypes.bool,
};
