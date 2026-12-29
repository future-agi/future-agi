// The reading size of SafeMarkdown's body: a whole message of a conversation
// set to be read, at 14/22. Code has a head with its language and Copy, and
// numbers from five lines up that are neither copied nor searched; code and
// tables scroll in themselves and fade where they go on; headings keep under
// those of the page they stand in; every block runs the way its first letter
// does. The rules of the body stay: no HTML but the simplest, no remote image.
import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import Markdown from "react-markdown";
import { Box, ButtonBase } from "@mui/material";
import { enqueueSnackbar } from "notistack";
import { copyToClipboard } from "src/utils/utils";
import {
  classesOf,
  rehypeCodeLines,
  remarkReadingLines,
  textOf,
} from "./markdownModel";
import useGoesOn from "./useGoesOn";

const NUMBERED_FROM = 5;
const RTL = /[\u0590-\u08ff\ufb1d-\ufdff\ufe70-\ufefc]/;

const directionOf = (node) => {
  const letter = /\p{L}/u.exec(textOf(node))?.[0];
  if (!letter) return undefined;
  return RTL.test(letter) ? "rtl" : "ltr";
};

// The lines alone, without the buttons that stand between folded ones.
const sourceOf = (node) =>
  classesOf(node).includes("ln")
    ? textOf(node)
    : (node?.children ?? []).map(sourceOf).join("");

// A screen that folds part of a message names the blocks it folds in the tree
// (`dataHide`): the name goes on the block's outermost element.
const HIDE = "data-hide";

/** A piece of code with its head. */
function ReadingCode({ node, children, [HIDE]: hide }) {
  const [wraps, setWraps] = useState(false);
  const [ref, look] = useGoesOn(wraps);
  const { dataLang, dataLines, dataNote } = node?.properties ?? {};
  const name = dataLang && dataLang !== "Code" ? dataLang : "";
  return (
    <div className="md-code" dir="ltr" data-hide={hide}>
      <div className="md-codehead">
        <span>
          {name || "Code"}
          {dataNote}
        </span>
        {/* Only beside code that is wider than its box. */}
        <ButtonBase
          className="md-wrap"
          aria-pressed={wraps}
          onClick={() => setWraps((was) => !was)}
        >
          Wrap lines
        </ButtonBase>
        <ButtonBase
          className="md-copy"
          aria-label={name ? `Copy the ${name} code` : "Copy the code"}
          onClick={() => {
            copyToClipboard(sourceOf(node));
            enqueueSnackbar("Code copied", { variant: "success" });
          }}
        >
          Copy
        </ButtonBase>
      </div>
      <pre
        ref={ref}
        onScroll={look}
        // Its own scroll is reached with the keyboard.
        tabIndex={0}
        aria-label={name ? `${name} code` : "Code"}
        data-numbered={dataLines >= NUMBERED_FROM ? "" : undefined}
        data-wraps={wraps ? "" : undefined}
        style={{ "--n": `${String(dataLines || 1).length}ch` }}
      >
        {children}
      </pre>
    </div>
  );
}
ReadingCode.propTypes = {
  node: PropTypes.object,
  children: PropTypes.node,
  [HIDE]: PropTypes.string,
};

/** A table that scrolls in itself. */
function ReadingTable({ node, children, [HIDE]: hide }) {
  const [ref, look] = useGoesOn();
  const body = node?.children?.find((child) => child.tagName === "tbody");
  return (
    <div className="md-table" data-hide={hide}>
      <div
        ref={ref}
        onScroll={look}
        className="md-scroll"
        role="group"
        aria-label="Table"
        // Its own scroll is reached with the keyboard.
        tabIndex={0}
      >
        <table dir={directionOf(body)}>{children}</table>
      </div>
    </div>
  );
}
ReadingTable.propTypes = ReadingCode.propTypes;

const list = (Tag) => {
  const ReadingList = ({ node, children, ...props }) => (
    <Tag dir={directionOf(node)} {...props}>
      {children}
    </Tag>
  );
  ReadingList.propTypes = { node: PropTypes.object, children: PropTypes.node };
  return ReadingList;
};

const block = (Tag, className) => {
  const ReadingBlock = ({ node: _n, children, ...props }) => (
    <Tag dir="auto" className={className} {...props}>
      {children}
    </Tag>
  );
  ReadingBlock.propTypes = { node: PropTypes.object, children: PropTypes.node };
  return ReadingBlock;
};
const large = block("h5", "md-h");
const small = block("h6", "md-h");

const READING = {
  pre: ReadingCode,
  table: ReadingTable,
  ol: list("ol"),
  ul: list("ul"),
  p: block("p"),
  td: block("td"),
  h1: large,
  h2: large,
  h3: small,
  h4: small,
  h5: small,
  h6: small,
};

const mono = "var(--ds-font-mono)";
const fade = "linear-gradient(to right, black calc(100% - 32px), transparent)";
const fades = { WebkitMaskImage: fade, maskImage: fade };

const READING_SX = {
  typography: "reading",
  overflowWrap: "anywhere",
  "& > * + *, & li > * + *, & blockquote > * + *": { mt: "10px" },
  "& p, & ul, & ol, & pre, & h5, & h6, & blockquote": { m: 0 },
  "& p, & li, & h5, & h6": { textAlign: "start" },
  "& > * + p, & > * + ul, & > * + ol, & > * + blockquote, & li > * + p, & li > * + ul, & li > * + ol, & blockquote > * + p":
    { mt: "10px" },
  "& ol, & ul": { p: 0, pl: 0, paddingInlineStart: "24px" },
  "& ol": { listStyle: "decimal" },
  "& ul": { listStyle: "disc" },
  "& li + li": { mt: "6px" },
  "& li::marker": {
    color: "text.tertiary",
    fontVariantNumeric: "tabular-nums",
  },
  "& .md-h": { font: "inherit", fontWeight: 600 },
  "& > * + .md-h": { mt: "18px" },
  "& strong, & b": { fontWeight: 600 },
  // Emphasis by weight, between the text and what is strong: the letters have
  // no italics of their own, and Chinese and Arabic have none at all.
  "& em, & i": { fontStyle: "normal", fontWeight: 500 },
  "& hr": {
    border: 0,
    borderTop: "1px solid",
    borderColor: "border.subtle",
    my: "16px",
    mx: 0,
  },
  "& blockquote": {
    paddingInlineStart: "14px",
    color: "text.secondary",
    borderInlineStart: (theme) => `1px solid ${theme.palette.border.strong}`,
  },
  "& a": { color: "text.link", textUnderlineOffset: "3px" },
  "& code, & pre": { fontFamily: mono },
  "& :not(pre) > code": {
    fontSize: 12,
    p: "1px 4px",
    borderRadius: "4px",
    bgcolor: "background.muted",
  },
  "& .md-code, & .md-table": {
    border: "1px solid",
    borderColor: "border.default",
    borderRadius: "6px",
    overflow: "hidden",
  },
  "& .md-code": { containerType: "inline-size", containerName: "code" },
  "& .md-codehead": {
    display: "flex",
    alignItems: "center",
    height: 30,
    pl: "12px",
    pr: "4px",
    typography: "label_md",
    color: "text.tertiary",
    borderBottom: "1px solid",
    borderBottomColor: "border.subtle",
    "& > span": {
      flex: 1,
      minWidth: 0,
      overflow: "hidden",
      whiteSpace: "nowrap",
      textOverflow: "ellipsis",
    },
  },
  "& .md-code:not(:has(pre[data-wide], pre[data-wraps])) .md-wrap": {
    display: "none",
  },
  "& .md-wrap[aria-pressed='true']": {
    bgcolor: "action.selected",
    color: "text.primary",
  },
  "& .md-copy, & .md-wrap": {
    flex: "none",
    height: 24,
    px: "6px",
    borderRadius: "4px",
    typography: "label_md",
    // A button does not take over the letters around it.
    fontFamily: "inherit",
    color: "text.secondary",
    "&:hover": { color: "text.primary", bgcolor: "action.hover" },
  },
  "& .md-code pre": {
    typography: "reading_side",
    fontFamily: mono,
    p: "10px 12px",
    overflow: "auto",
    overflowWrap: "normal",
    whiteSpace: "pre",
    tabSize: 4,
    bgcolor: "background.subtle",
    "&[data-more]": fades,
  },
  "& .md-code pre code": {
    display: "block",
    width: "max-content",
    minWidth: "100%",
  },
  "& .ln": { display: "block" },
  // Lines that wrap go on under their first letter, not under their number.
  "& .md-code pre[data-wraps]": {
    whiteSpace: "pre-wrap",
    overflowWrap: "anywhere",
    "& code": { width: "auto" },
    "&[data-numbered] .ln": {
      pl: "calc(var(--n) + 24px)",
      textIndent: "calc(-1 * (var(--n) + 24px))",
    },
  },
  "& pre[data-numbered] .ln::before": {
    content: "attr(data-n)",
    display: "inline-block",
    width: "calc(var(--n) + 24px)",
    pr: "12px",
    textAlign: "right",
    textIndent: 0,
    color: "text.tertiary",
    fontVariantNumeric: "tabular-nums",
    // The numbers stay while the code scrolls sideways under them, with the
    // room to their left.
    position: "sticky",
    left: 0,
    bgcolor: "background.subtle",
    boxShadow: (theme) => `-12px 0 ${theme.palette.background.subtle}`,
  },
  "& .md-scroll": {
    overflow: "auto",
    overflowWrap: "normal",
    "&[data-more]": fades,
  },
  "& .md-code pre:focus-visible, & .md-scroll:focus-visible, & .md-copy:focus-visible":
    {
      outline: "2px solid",
      outlineColor: (theme) => theme.palette.border.focus,
      outlineOffset: "-2px",
    },
  "& table": {
    borderCollapse: "collapse",
    minWidth: "100%",
    typography: "reading_side",
  },
  // The letters of a cell run the way its first one does, but the cell stands
  // where its table puts it, under its head.
  "& th, & td": {
    p: "6px 10px",
    textAlign: "left",
    verticalAlign: "top",
    minWidth: 72,
  },
  "& table[dir='rtl'] th, & table[dir='rtl'] td": { textAlign: "right" },
  "& th": {
    fontWeight: 500,
    color: "text.secondary",
    whiteSpace: "nowrap",
  },
  "& tbody td": { borderTop: "1px solid", borderColor: "border.subtle" },
};

/**
 * A message at the reading size. `remark`, `rehype` and `components` are the
 * body's own, which this adds to; `plugins` are rehype plugins that run on
 * the sanitized tree, and `extra` components for the elements they add.
 */
export default function ReadingBody({
  text,
  lang,
  remark,
  rehype,
  components,
  plugins,
  extra,
}) {
  const remarks = useMemo(() => [...remark, remarkReadingLines], [remark]);
  const rehypes = useMemo(
    () => [...rehype, rehypeCodeLines, ...plugins],
    [rehype, plugins],
  );
  const shown = useMemo(
    () => ({ ...components, ...READING, ...extra }),
    [components, extra],
  );
  return (
    <Box
      data-testid="safe-markdown"
      className="md"
      lang={lang || undefined}
      sx={READING_SX}
    >
      <Markdown
        remarkPlugins={remarks}
        rehypePlugins={rehypes}
        components={shown}
      >
        {text}
      </Markdown>
    </Box>
  );
}
ReadingBody.propTypes = {
  text: PropTypes.string.isRequired,
  lang: PropTypes.string,
  remark: PropTypes.array.isRequired,
  rehype: PropTypes.array.isRequired,
  components: PropTypes.object.isRequired,
  plugins: PropTypes.array.isRequired,
  extra: PropTypes.object,
};
