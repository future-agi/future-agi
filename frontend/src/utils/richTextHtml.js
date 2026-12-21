import DOMPurify from "dompurify";

const ALLOWED_EMBED_HOSTS = new Map([
  ["www.youtube.com", "/embed/"],
  ["youtube.com", "/embed/"],
  ["www.youtube-nocookie.com", "/embed/"],
  ["player.vimeo.com", "/video/"],
]);

const isAllowedEmbedUrl = (rawSrc) => {
  if (typeof rawSrc !== "string" || !rawSrc.trim()) return false;
  try {
    const parsed = new URL(rawSrc);
    if (parsed.protocol !== "https:" || parsed.username || parsed.password) {
      return false;
    }
    const requiredPrefix = ALLOWED_EMBED_HOSTS.get(parsed.hostname.toLowerCase());
    return Boolean(requiredPrefix && parsed.pathname.startsWith(requiredPrefix));
  } catch {
    return false;
  }
};

// Normalize rich-text HTML before converting it into prompt blocks: keep
// standard formatting, links, images, and allowlisted HTTPS video embeds while
// removing scripts, event attributes, disallowed iframes, and form controls.
export const sanitizeRichTextHtml = (value) => {
  if (typeof value !== "string") return value;
  const body = DOMPurify.sanitize(value, {
    USE_PROFILES: { html: true },
    ADD_TAGS: ["iframe"],
    ADD_ATTR: ["allowfullscreen", "frameborder", "target"],
    FORBID_TAGS: ["form", "input", "button", "textarea", "select"],
    RETURN_DOM: true,
  });
  body.querySelectorAll("iframe").forEach((el) => {
    if (!isAllowedEmbedUrl(el.getAttribute("src"))) {
      el.remove();
    }
  });
  body.querySelectorAll("a[target]").forEach((el) => {
    el.setAttribute("rel", "noopener noreferrer");
  });
  return body.innerHTML;
};
