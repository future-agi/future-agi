import PropTypes from "prop-types";
import React from "react";
import rehypeSanitize, { defaultSchema } from "rehype-sanitize";
import rehypeRaw from "rehype-raw";
import { useTheme } from "@mui/material";
import remarkGfm from "remark-gfm";
import SafeMarkdown from "src/utils/safe-markdown";
import "./reactMarkdownWithHighlight.css";

// rehype-raw stays for the {{variable}} highlight spans built below; the
// sanitizer runs after it, and SafeMarkdown limits span styles, images and
// links in what is left.

// Add 'style' to allowed properties for <span>
const customSanitizeSchema = {
  ...defaultSchema,
  attributes: {
    ...defaultSchema.attributes,
    span: [...(defaultSchema.attributes?.span || []), "style"],
  },
};

const preprocessContent = (text, variables, theme) => {
  return text?.replace(/\{\{(.*?)\}\}/g, (match, p1) => {
    const isValid = variables.includes(p1.trim());
    const color = isValid
      ? theme?.palette?.green["600"]
      : theme?.palette?.red["600"];
    return `<span style="color: ${color}">${match}</span>`;
  });
};

const MarkdownWithVariableHighlight = ({ content, variables = [] }) => {
  const theme = useTheme();
  const processedContent = preprocessContent(content, variables, theme);

  return (
    <div
      style={{
        width: "100%",
        overflowX: "hidden",
        overflowY: "auto",
      }}
    >
      <div className="md-root">
        <SafeMarkdown
          remarkPlugins={[[remarkGfm, { singleTilde: false }]]}
          rehypePlugins={[rehypeRaw, [rehypeSanitize, customSanitizeSchema]]}
          components={{
            p: ({ node, ...props }) => <p {...props} style={{ margin: 0 }} />,
          }}
        >
          {processedContent}
        </SafeMarkdown>
      </div>
    </div>
  );
};

MarkdownWithVariableHighlight.propTypes = {
  content: PropTypes.string,
  variables: PropTypes.array,
};

export default MarkdownWithVariableHighlight;
