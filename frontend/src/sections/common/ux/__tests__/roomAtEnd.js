// How much room, in pixels, the pages around `element` leave below their last
// line from the sm breakpoint up. jsdom applies no media query, so the rules
// are read as they are written.
export function roomAtEnd(element) {
  const rules = [...document.styleSheets]
    .flatMap((sheet) => [...sheet.cssRules])
    .filter((rule) => /min-width/.test(rule.media?.mediaText ?? ""))
    .flatMap((rule) => [...rule.cssRules]);
  let room = 0;
  for (let node = element; node; node = node.parentElement) {
    const at = node;
    rules
      .filter((rule) => rule.selectorText && at.matches(rule.selectorText))
      .forEach((rule) => {
        const here = rule.style.getPropertyValue("padding-bottom");
        room = Math.max(room, parseFloat(here) || 0);
      });
  }
  return room;
}
