// What one copies out of the conversation is the conversation: words that are
// folded away stand in the page and come along; labels, letters and buttons
// do not.

const ASIDE =
  ".sr, .fn, .th, .what, .cmp, .foot, .later, .md-codehead, .note";
const BLOCK =
  /^(ADDRESS|BLOCKQUOTE|DIV|H[1-6]|HR|LI|OL|P|PRE|TABLE|TR|UL|SUMMARY|DETAILS)$/;
// Where a line break is one that was written: code, what the user typed, and
// a reply that is folded whole, which stands there as its source.
const TYPED = "pre, .bub, .typed, div[hidden]";

/** The button that folds words says "[…]" for them, unless they are here. */
function unfold(button, box) {
  const key = button.dataset.fold;
  const isHere = key
    ? box.querySelector(`[data-hide="${CSS.escape(key)}"]`)
    : button.nextElementSibling?.hasAttribute("hidden");
  const sign = button.querySelector(".skips");
  button.replaceWith(!isHere && sign ? `${sign.textContent.trim()}\n` : "");
}

function read(node, isTyped) {
  let text = "";
  const breakLine = () => {
    if (text && !text.endsWith("\n")) text += "\n";
  };
  node.childNodes.forEach((child) => {
    if (child.nodeType === Node.TEXT_NODE) {
      const words = isTyped ? child.data : child.data.replace(/\s+/g, " ");
      // The space between two blocks is none.
      if (isTyped || words !== " " || !/(^|\n)$/.test(text)) text += words;
      return;
    }
    if (child.nodeType !== Node.ELEMENT_NODE) return;
    if (child.tagName === "BR") {
      text += "\n";
      return;
    }
    const isBlock =
      BLOCK.test(child.tagName) || child.classList.contains("ln");
    if (isBlock) breakLine();
    if (/^(TD|TH)$/.test(child.tagName) && child.previousElementSibling) {
      text += "\t";
    }
    text += read(child, isTyped || child.matches(TYPED));
    if (isBlock) breakLine();
    // A paragraph of prose stands apart from the next one.
    if (/^(P|H[1-6])$/.test(child.tagName)) text += "\n";
  });
  return text;
}

/**
 * The words of a selection in `box`, where some of them are folded away; null
 * where none is: then the browser copies them itself, with how they look.
 */
export default function selectedWords(selection, box) {
  if (!box || !selection?.rangeCount || selection.isCollapsed) return null;
  const range = selection.getRangeAt(0);
  if (!box.contains(range.commonAncestorContainer)) return null;
  const words = document.createElement("div");
  words.append(range.cloneContents());
  if (!words.querySelector("[hidden]")) return null;
  // One that begins and ends inside of code or a typed message.
  const { commonAncestorContainer: at } = range;
  const around = at.nodeType === Node.ELEMENT_NODE ? at : at.parentElement;
  words.querySelectorAll("button").forEach((button) => unfold(button, words));
  words.querySelectorAll(ASIDE).forEach((el) => el.remove());
  return read(words, Boolean(around?.closest(TYPED)))
    .replace(/[ \t]+\n/g, "\n")
    .replace(/\n{3,}/g, "\n\n")
    .trim();
}
