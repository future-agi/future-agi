/* eslint-disable react-refresh/only-export-components */
import PropTypes from "prop-types";
import { createContext, useContext } from "react";
import ReactMarkdown from "react-markdown";
import { replayBlockPropsForUrl, withoutUrlUserinfo } from "./replay-block";

// Shared react-markdown settings for text the app did not write itself:
// model replies, trace and dataset values, eval explanations.
//
// - An image loads only from this app's own origin or from an inline
//   png/jpeg/gif/webp data URL. Any other image shows as a link, so nothing
//   is fetched until the user clicks it. Inside a link it shows as text
//   instead, so the outer link still works.
// - Links keep http, https and mailto. Any other scheme shows as text.
// - Inline styles keep a short list of text properties.
// - Every link, image link and image is judged on the URL the browser
//   resolves (against the document base) and marked for Session Replay
//   blocking unless it is a same-origin app link without a credential
//   (needsReplayBlock in replay-block.js): every external link, mailto, a
//   URL with a user name or password, and a shared-link, invitation, reset
//   or signed storage URL. It still shows and opens as usual. The URL is
//   written without a user name or password, and never copied into title;
//   an external link keeps no title at all (the author's title is dropped).
//
// Use the default export in place of react-markdown, or pass
// `safeMarkdownComponents` and `safeUrlTransform` to an existing
// <ReactMarkdown>. Do not add rehype-raw without rehype-sanitize after it.

const LINK_PROTOCOLS = ["http:", "https:", "mailto:"];
const WEB_PROTOCOLS = ["http:", "https:"];
const DATA_IMAGE = /^data:image\/(?:png|jpeg|gif|webp)[;,]/i;

// Text properties a highlight span may set. None of them can load a resource.
const STYLE_KEYS = [
  "color",
  "backgroundColor",
  "fontWeight",
  "fontStyle",
  "textDecoration",
];
const BLOCKED_STYLE_VALUE = /url\s*\(|image|expression|\\/i;

function pageLocation() {
  return typeof window !== "undefined" && window.location
    ? window.location
    : null;
}

// Resolved against the document base, as the browser resolves the element's
// href or src (a <base href> changes it).
function parseUrl(value) {
  if (typeof value !== "string") return null;
  const trimmed = value.trim();
  // An empty value would resolve to the current page.
  if (!trimmed) return null;
  const location = pageLocation();
  if (!location) return null;
  const base =
    typeof document !== "undefined" && document.baseURI
      ? document.baseURI
      : location.href;
  try {
    return new URL(trimmed, base);
  } catch {
    return null;
  }
}

/** True for a URL an <img> may load without a click. */
export function isAllowedImageSrc(src) {
  if (typeof src !== "string") return false;
  const trimmed = src.trim();
  if (!trimmed) return false;
  if (DATA_IMAGE.test(trimmed)) return true;
  const url = parseUrl(trimmed);
  const location = pageLocation();
  return Boolean(
    url &&
      location &&
      WEB_PROTOCOLS.includes(url.protocol) &&
      url.origin === location.origin,
  );
}

/** True for an href a rendered link may point at. */
export function isAllowedLinkHref(href) {
  const url = parseUrl(href);
  return Boolean(url && LINK_PROTOCOLS.includes(url.protocol));
}

function isWebUrl(value) {
  const url = parseUrl(value);
  return Boolean(url && WEB_PROTOCOLS.includes(url.protocol));
}
/**
 * react-markdown `urlTransform`: keeps relative URLs and http, https and
 * mailto URLs, plus raster data URLs on <img src>. Anything else becomes "".
 */
export function safeUrlTransform(url, key, node) {
  if (typeof url !== "string") return "";
  if (key === "src" && node?.tagName === "img" && DATA_IMAGE.test(url.trim())) {
    return url;
  }
  const colon = url.indexOf(":");
  const questionMark = url.indexOf("?");
  const numberSign = url.indexOf("#");
  const slash = url.indexOf("/");
  // No scheme: a relative URL.
  if (
    colon === -1 ||
    (slash !== -1 && colon > slash) ||
    (questionMark !== -1 && colon > questionMark) ||
    (numberSign !== -1 && colon > numberSign)
  ) {
    return url;
  }
  return /^(?:https?|mailto)$/i.test(url.slice(0, colon)) ? url : "";
}

/** Keeps only STYLE_KEYS from an inline style (object or CSS string). */
export function safeInlineStyle(style) {
  if (!style) return undefined;
  let entries;
  if (typeof style === "string") {
    entries = style
      .split(";")
      .map((declaration) => {
        const index = declaration.indexOf(":");
        if (index === -1) return null;
        return [
          declaration.slice(0, index).trim().toLowerCase(),
          declaration.slice(index + 1),
        ];
      })
      .filter(Boolean);
  } else if (typeof style === "object") {
    entries = Object.entries(style);
  } else {
    return undefined;
  }
  const kept = {};
  entries.forEach(([rawKey, rawValue]) => {
    const key = String(rawKey)
      .trim()
      .replace(/-([a-z])/g, (_, letter) => letter.toUpperCase());
    const value = String(rawValue ?? "").trim();
    if (
      STYLE_KEYS.includes(key) &&
      value &&
      !BLOCKED_STYLE_VALUE.test(value)
    ) {
      kept[key] = value;
    }
  });
  return Object.keys(kept).length ? kept : undefined;
}

// True inside a rendered link, where a blocked image must not add a second
// <a>: nested links are invalid HTML and the inner one would take the click.
const InsideLinkContext = createContext(false);

// A title that names a URL (any scheme, protocol-relative, or either form
// percent-encoded): click breadcrumbs keep an element's title.
const URL_IN_TITLE = /\/\/|%2f%2f|\b[a-z][a-z0-9+.-]*:\S/i;

// True for a link that leaves the app: it resolves to another origin than
// the page (mailto: included), or does not resolve.
function isExternalLink(href) {
  const url = parseUrl(href);
  const location = pageLocation();
  return !url || !location || url.origin !== location.origin;
}

// The title a rendered link keeps. Click breadcrumbs keep an element's
// title, and an author can put anything in it (a URL in any encoding), so an
// external link never keeps one; a same-origin link keeps one that names no
// URL.
function safeLinkTitle(href, title) {
  if (typeof title !== "string" || isExternalLink(href)) return undefined;
  return URL_IN_TITLE.test(title) ? undefined : title;
}

function SafeLink({ node, href, target, rel, ping, title, children, ...rest }) {
  if (!isAllowedLinkHref(href)) return <span>{children}</span>;
  // In-page anchors (e.g. GFM footnotes) stay in the same tab.
  const inPage = href.trim().startsWith("#");
  return (
    <a
      {...rest}
      title={safeLinkTitle(href, title)}
      {...replayBlockPropsForUrl(href)}
      href={withoutUrlUserinfo(href)}
      target={inPage ? undefined : "_blank"}
      rel="noopener noreferrer nofollow"
    >
      <InsideLinkContext.Provider value={true}>
        {children}
      </InsideLinkContext.Provider>
    </a>
  );
}

SafeLink.propTypes = {
  node: PropTypes.object,
  href: PropTypes.string,
  target: PropTypes.string,
  rel: PropTypes.string,
  ping: PropTypes.string,
  title: PropTypes.string,
  children: PropTypes.node,
};

function SafeImage({ src, alt, title, width, height, className }) {
  const insideLink = useContext(InsideLinkContext);
  if (isAllowedImageSrc(src)) {
    return (
      <img
        {...replayBlockPropsForUrl(src)}
        src={withoutUrlUserinfo(src)}
        alt={alt ?? ""}
        title={title}
        width={width}
        height={height}
        className={className}
        loading="lazy"
      />
    );
  }
  // Inside a link, show text only so the outer link keeps the click.
  if (insideLink) {
    const text = alt || (isWebUrl(src) ? withoutUrlUserinfo(src.trim()) : "");
    return text ? <span>{text}</span> : null;
  }
  // Show the image as a link: the browser fetches nothing until a click. The
  // URL is not copied into title, which click breadcrumbs keep.
  if (isWebUrl(src)) {
    const href = withoutUrlUserinfo(src.trim());
    return (
      <a
        {...replayBlockPropsForUrl(src)}
        href={href}
        target="_blank"
        rel="noopener noreferrer nofollow"
        data-markdown-image-link=""
      >
        {alt || href}
      </a>
    );
  }
  return alt ? <span>{alt}</span> : null;
}

SafeImage.propTypes = {
  src: PropTypes.string,
  alt: PropTypes.string,
  title: PropTypes.string,
  width: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  height: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  className: PropTypes.string,
};

function SafeSpan({ node, style, children, ...rest }) {
  return (
    <span {...rest} style={safeInlineStyle(style)}>
      {children}
    </span>
  );
}

SafeSpan.propTypes = {
  node: PropTypes.object,
  style: PropTypes.oneOfType([PropTypes.object, PropTypes.string]),
  children: PropTypes.node,
};

// Media and document-level elements are never rendered from markdown.
function Omitted() {
  return null;
}

// A <picture> keeps only its <img>, which SafeImage checks.
function ChildrenOnly({ children }) {
  return <>{children}</>;
}

ChildrenOnly.propTypes = { children: PropTypes.node };

export const safeMarkdownComponents = {
  a: SafeLink,
  img: SafeImage,
  span: SafeSpan,
  picture: ChildrenOnly,
  source: Omitted,
  track: Omitted,
  video: Omitted,
  audio: Omitted,
  iframe: Omitted,
  frame: Omitted,
  embed: Omitted,
  object: Omitted,
  link: Omitted,
  meta: Omitted,
  base: Omitted,
  style: Omitted,
};

/**
 * Drop-in for react-markdown's default export. Caller `components` are kept
 * except where they would replace the overrides above; `urlTransform` is
 * always safeUrlTransform.
 */
export default function SafeMarkdown({ components, ...props }) {
  return (
    <ReactMarkdown
      {...props}
      components={{ ...components, ...safeMarkdownComponents }}
      urlTransform={safeUrlTransform}
    />
  );
}

SafeMarkdown.propTypes = {
  components: PropTypes.object,
  children: PropTypes.string,
};
