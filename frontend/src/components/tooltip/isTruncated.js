// Whether an element's text is cut off (drawn with an ellipsis).
export function isTruncated(el) {
  if (el.scrollWidth > el.clientWidth) return true;
  // scrollWidth rounds to whole pixels; a sub-pixel overflow still draws the
  // ellipsis, so compare the text's own width too.
  const range = document.createRange();
  range.selectNodeContents(el);
  const textWidth = range.getBoundingClientRect?.().width ?? 0;
  return textWidth > el.getBoundingClientRect().width;
}
