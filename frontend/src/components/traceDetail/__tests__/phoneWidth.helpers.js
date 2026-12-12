import { vi } from "vitest";

// jsdom has no layout and ignores @media when it computes styles, so these
// helpers read the emotion style rules that apply to an element at a given
// window width (base rules plus every min/max-width media block that
// matches), and make useMediaQuery answer as a window of that width would.

const mediaMatches = (text, width) => {
  const min = /min-width:\s*([\d.]+)px/.exec(text);
  const max = /max-width:\s*([\d.]+)px/.exec(text);
  return (!min || width >= Number(min[1])) && (!max || width <= Number(max[1]));
};

// Enough of CSS specificity for emotion's class selectors: ids, then
// classes / attributes / pseudo-classes, then type selectors.
const specificity = (selector) => {
  const ids = (selector.match(/#[\w-]+/g) || []).length;
  const classes = (selector.match(/\.[\w-]+|\[[^\]]+\]|:(?!:)[\w-]+/g) || [])
    .length;
  const types = (selector.match(/(^|[\s>+~])[a-z][\w-]*/gi) || []).length;
  return ids * 10000 + classes * 100 + types;
};

// The value the cascade gives `property` on `element` at a window `width`
// (later rules win ties; the most specific matching selector in a list
// counts).
export const cssAtWidth = (element, property, width) => {
  let value = "";
  let best = -1;
  const visit = (rules, active) => {
    for (const rule of Array.from(rules || [])) {
      if (rule.media && rule.cssRules) {
        visit(
          rule.cssRules,
          active && mediaMatches(rule.media.mediaText || "", width),
        );
      } else if (active && rule.selectorText && rule.style) {
        const v = rule.style.getPropertyValue(property);
        if (!v) continue;
        let weight = -1;
        for (const selector of rule.selectorText.split(",")) {
          try {
            if (element.matches(selector)) {
              weight = Math.max(weight, specificity(selector.trim()));
            }
          } catch {
            // a selector jsdom cannot match does not apply
          }
        }
        if (weight >= 0 && weight >= best) {
          best = weight;
          value = v;
        }
      }
    }
  };
  for (const sheet of Array.from(document.styleSheets)) {
    visit(sheet.cssRules, true);
  }
  return value;
};

export const setWindowWidth = (width) => {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: mediaMatches(query, width),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
};
