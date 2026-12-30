// Runs in the page: the text a viewer can see right now, one line per block. Characters of a password field and
// text outside the picture are not on screen. Text that is split over several elements, as in highlighted code,
// is joined again, or a key would pass as harmless pieces.
export function visibleText(): string {
  const blocks = new Map<Element, string>();
  const inPicture = (r: DOMRect) => r.width > 0 && r.height > 0 && r.bottom > 0 && r.right > 0 && r.top < innerHeight && r.left < innerWidth;
  const walk = (root: Document | ShadowRoot) => {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (node instanceof Element) {
        if (node.shadowRoot) walk(node.shadowRoot);
        if ((node instanceof HTMLInputElement && node.type !== 'password' && node.type !== 'hidden') || node instanceof HTMLTextAreaElement) {
          const text = node.value || node.placeholder;
          if (text && node.checkVisibility() && inPicture(node.getBoundingClientRect())) blocks.set(node, text);
        }
        continue;
      }
      const parent = node.parentElement;
      if (!node.nodeValue?.trim() || !parent || ['SCRIPT', 'STYLE', 'NOSCRIPT', 'TEXTAREA'].includes(parent.tagName)) continue;
      if (!parent.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue;
      const range = document.createRange();
      range.selectNodeContents(node);
      if (![...range.getClientRects()].some(inPicture)) continue;
      let block: Element = parent;
      while (block.parentElement && getComputedStyle(block).display.startsWith('inline')) block = block.parentElement;
      blocks.set(block, (blocks.get(block) ?? '') + node.nodeValue);
    }
  };
  walk(document);
  return [...blocks.values()].join('\n');
}
