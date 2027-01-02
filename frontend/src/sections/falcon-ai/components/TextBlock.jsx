import React, { useState, useCallback } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import IconButton from "@mui/material/IconButton";
import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  InsideLinkContext,
  isAllowedLinkHref,
  safeMarkdownComponents,
  safeUrlTransform,
} from "src/utils/safe-markdown";
import Iconify from "src/components/iconify";
import { useRouter } from "src/routes/hooks";
import { plainFormulas } from "../helpers/plainFormulas";

const SafeLink = safeMarkdownComponents.a;

// How a markdown link is handled:
// - "internal": a /dashboard page on the app's origin; goes through the router.
// - "external": any other http(s) link, including non-dashboard paths on the
//   app's own origin; opens in a new tab.
// - "other": mailto: and in-page #anchors; left to SafeLink.
// - "blocked": anything else, shown as plain text. That includes
//   protocol-relative //host links, which the URL parser would otherwise
//   resolve to another site, and which markdown's own URL filter lets through
//   as "relative".
function classifyLink(href) {
  if (typeof href !== "string") return { kind: "blocked" };
  // The URL parser ignores control characters (a tab inside "/\t/host" turns
  // it into "//host"), so look at the link the way it will.
  // eslint-disable-next-line no-control-regex
  const raw = href.replace(/[\u0000-\u001f]/g, "").trim();
  if (!raw || /^[/\\]{2}/.test(raw)) return { kind: "blocked" };
  if (!isAllowedLinkHref(raw)) return { kind: "blocked" };
  if (raw.startsWith("#")) return { kind: "other" };
  let url;
  try {
    url = new URL(raw, window.location.href);
  } catch {
    return { kind: "blocked" };
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    return { kind: "other" };
  }
  // Only the dashboard's own pages are routes. Any other path on this origin
  // (a static file, an API path, /auth/...) would hit the 404 route or reload
  // the app, so it opens in a new tab like an external link.
  const isDashboardPath =
    url.pathname === "/dashboard" || url.pathname.startsWith("/dashboard/");
  if (url.origin === window.location.origin && isDashboardPath) {
    return { kind: "internal", to: `${url.pathname}${url.search}${url.hash}` };
  }
  return { kind: "external" };
}

// Replies and tool output are untrusted text. A plain <a> would reload the
// whole app on an in-app path (closing the sidebar, dropping unsaved page
// state) and would replace this tab with any external page.
function FalconLink({ node, href, children, ...rest }) {
  const router = useRouter();
  const link = classifyLink(href);

  if (link.kind === "blocked") return <span>{children}</span>;

  if (link.kind === "internal") {
    const handleClick = (event) => {
      // Leave new-tab and new-window gestures to the browser.
      if (
        event.defaultPrevented ||
        event.button !== 0 ||
        event.metaKey ||
        event.ctrlKey ||
        event.shiftKey ||
        event.altKey
      ) {
        return;
      }
      event.preventDefault();
      router.push(link.to);
    };
    return (
      <a {...rest} href={link.to} onClick={handleClick}>
        {/* As SafeLink does: an image inside must not add a second <a>. */}
        <InsideLinkContext.Provider value={true}>
          {children}
        </InsideLinkContext.Provider>
      </a>
    );
  }

  if (link.kind === "external") {
    return (
      <SafeLink href={href} {...rest}>
        {children}
        <Box
          component="span"
          aria-hidden="true"
          data-external-link-cue=""
          sx={{ display: "inline-flex", ml: 0.25, verticalAlign: "-0.1em" }}
        >
          <Iconify icon="solar:arrow-right-up-linear" width={11} />
        </Box>
      </SafeLink>
    );
  }

  return (
    <SafeLink href={href} {...rest}>
      {children}
    </SafeLink>
  );
}

FalconLink.propTypes = {
  node: PropTypes.object,
  href: PropTypes.string,
  children: PropTypes.node,
};

// Everything SafeMarkdown does, with Falcon's own link handling in place of
// its `a`. SafeMarkdown always puts its own components last, so the override
// has to be applied here rather than passed in.
// A table wider than the chat scrolls sideways in a box of its own.
function ScrollingTable({ node, children, ...rest }) {
  return (
    <Box data-table-scroll="" sx={{ overflowX: "auto", my: 1.5 }}>
      <table {...rest}>{children}</table>
    </Box>
  );
}

ScrollingTable.propTypes = {
  node: PropTypes.object,
  children: PropTypes.node,
};

const MARKDOWN_COMPONENTS = {
  ...safeMarkdownComponents,
  a: FalconLink,
  table: ScrollingTable,
};

function CodeBlockWrapper({ children, className }) {
  const [copied, setCopied] = useState(false);

  // Extract language from className (e.g., "language-js")
  const match = /language-(\w+)/.exec(className || "");
  const language = match ? match[1] : "";

  const handleCopy = useCallback(() => {
    const text = String(children).replace(/\n$/, "");
    navigator.clipboard.writeText(text);
    setCopied(true);
    setTimeout(() => setCopied(false), 2000);
  }, [children]);

  // Inline code (no className)
  if (!className) {
    return (
      <Box
        component="code"
        sx={{
          fontFamily: "'SF Mono', 'Fira Code', Menlo, Consolas, monospace",
          fontSize: "0.875em",
          bgcolor: "background.neutral",
          color: "primary.main",
          borderRadius: "4px",
          px: 0.75,
          py: 0.25,
        }}
      >
        {children}
      </Box>
    );
  }

  // Code block
  return (
    <Box
      sx={{
        position: "relative",
        my: 1.5,
        border: 1,
        borderColor: "border.default",
        borderRadius: "8px",
        overflow: "hidden",
      }}
    >
      {/* Header bar */}
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          px: 1.5,
          py: 0.75,
          bgcolor: "background.neutral",
          borderBottom: 1,
          borderColor: "divider",
        }}
      >
        <Box
          component="span"
          sx={{
            fontSize: 11,
            fontFamily: "'SF Mono', 'Fira Code', Menlo, Consolas, monospace",
            color: "text.disabled",
            textTransform: "none",
            letterSpacing: 0,
          }}
        >
          {language}
        </Box>
        <IconButton
          size="small"
          onClick={handleCopy}
          sx={{
            color: "text.disabled",
            "&:hover": { color: "text.secondary" },
          }}
          title={copied ? "Copied!" : "Copy code"}
        >
          <Iconify
            icon={copied ? "solar:check-linear" : "solar:copy-linear"}
            width={13}
          />
        </IconButton>
      </Box>
      <Box
        component="pre"
        sx={{
          m: 0,
          p: 1.5,
          overflow: "auto",
          fontSize: 11,
          lineHeight: 1.6,
          fontFamily: "'SF Mono', 'Fira Code', Menlo, Consolas, monospace",
          bgcolor: "background.paper",
          color: "text.primary",
        }}
      >
        <code>{children}</code>
      </Box>
    </Box>
  );
}

CodeBlockWrapper.propTypes = {
  children: PropTypes.node,
  className: PropTypes.string,
};

export default function TextBlock({ content }) {
  if (!content) return null;

  return (
    <Box
      sx={{
        fontSize: 11,
        lineHeight: 1.7,
        color: "text.primary",
        wordBreak: "break-word",
        overflowWrap: "break-word",
        "& p": {
          m: 0,
          mb: 1.25,
        },
        "& p:last-child": { mb: 0 },
        // Headings
        "& h1, & h2, & h3, & h4, & h5, & h6": {
          mt: 2,
          mb: 1,
          fontWeight: 600,
          lineHeight: 1.3,
          color: "text.primary",
        },
        "& h1": { fontSize: 18 },
        "& h2": { fontSize: 14 },
        "& h3": { fontSize: 11 },
        // Tables
        "& table": {
          borderCollapse: "collapse",
          width: "100%",
          fontSize: 11,
          borderRadius: "8px",
          overflow: "hidden",
          border: 1,
          borderColor: "border.default",
        },
        // Words and numbers stay whole; the box around the table scrolls.
        "& th, & td": { wordBreak: "normal", overflowWrap: "normal" },
        "& th": {
          bgcolor: "background.neutral",
          fontWeight: 600,
          px: 1.5,
          py: 1,
          textAlign: "left",
          fontSize: 11,
          color: "text.secondary",
          borderBottom: 1,
          borderColor: "border.default",
        },
        "& td": {
          px: 1.5,
          py: 0.75,
          borderBottom: 1,
          borderColor: "divider",
          fontSize: 11,
          color: "text.primary",
        },
        "& tr:last-child td": {
          borderBottom: 0,
        },
        // Lists
        "& ul, & ol": {
          pl: 2.5,
          my: 0.75,
        },
        "& li": {
          mb: 0.5,
          lineHeight: 1.7,
          "& p": { mb: 0.25 },
        },
        "& li::marker": {
          color: "text.disabled",
        },
        // Links
        "& a": {
          color: "primary.main",
          textDecoration: "none",
          fontWeight: 500,
          "&:hover": {
            textDecoration: "underline",
          },
        },
        // Blockquotes
        "& blockquote": {
          borderLeft: 3,
          borderColor: "border.default",
          pl: 2,
          ml: 0,
          my: 1.5,
          color: "text.secondary",
          fontStyle: "italic",
        },
        // Horizontal rules
        "& hr": {
          border: "none",
          borderTop: 1,
          borderColor: "border.default",
          my: 2,
        },
        // Strong / em
        "& strong": {
          fontWeight: 600,
          color: "text.primary",
        },
      }}
    >
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        urlTransform={safeUrlTransform}
        components={{
          ...MARKDOWN_COMPONENTS,
          code({ className, children, ..._ }) {
            // In react-markdown v9, code inside <pre> has a className
            // while inline code does not
            const isBlock = Boolean(className);
            return (
              <CodeBlockWrapper className={isBlock ? className : undefined}>
                {children}
              </CodeBlockWrapper>
            );
          },
          pre({ children }) {
            // Let CodeBlockWrapper handle the pre styling
            return <>{children}</>;
          },
        }}
      >
        {plainFormulas(content)}
      </ReactMarkdown>
    </Box>
  );
}

TextBlock.propTypes = {
  content: PropTypes.string,
};
