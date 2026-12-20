import DOMPurify from "dompurify";

// Normalize rich-text HTML before converting it into prompt blocks: keep
// standard formatting, links, images, and HTTPS video embeds while removing
// scripts, event attributes, and form controls.
export const sanitizeRichTextHtml = (value) => {
  if (typeof value !== "string") return value;
  return DOMPurify.sanitize(value, {
    USE_PROFILES: { html: true },
    ADD_TAGS: ["iframe"],
    ADD_ATTR: ["allowfullscreen", "frameborder", "target"],
    FORBID_TAGS: ["form", "input", "button", "textarea", "select"],
  });
};
