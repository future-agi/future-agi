// W5-8 (EV-21): the pure rules of SafeMarkdown.jsx.

/** Every link a reason or comment renders carries this rel. */
export const LINK_REL = "noopener noreferrer nofollow";

/** remark plugin: HTML in the source becomes text (never markup). */
export function remarkHtmlAsText() {
  const visit = (node) => {
    if (!node || typeof node !== "object") return;
    if (node.type === "html") {
      node.type = "text";
    }
    if (Array.isArray(node.children)) node.children.forEach(visit);
  };
  return (tree) => visit(tree);
}

// ---- The reading size: a whole message, not a remark ----

// The HTML a model writes into its Markdown: line breaks, bold and slanted
// words, lists and tables.
const SIMPLE_TAG =
  /<(\/?)(br|b|strong|i|em|s|sub|sup|p|ul|ol|li|table|thead|tbody|tr|th|td)(?=[\s/>])[^<>]*>/gi;
const ANY_TAG = /<[!?/a-z]/i;
const UNPAIRED = new Set(["br"]);

/** A text without that HTML. */
export const withoutSimpleHtml = (text) => text.replace(SIMPLE_TAG, " ");

/** Whether a text may hold such HTML. */
export const hasSimpleHtml = (text) => text.search(SIMPLE_TAG) >= 0;

/**
 * remark plugin: such HTML stays markup, for the sanitizer that runs after it.
 * All other HTML becomes text, and so does a tag nobody closed: "put it in a
 * <b> tag" is a sentence about HTML.
 */
export function remarkSimpleHtml() {
  return (tree) => {
    const nodes = [];
    const collect = (node) => {
      if (node.type === "html") nodes.push(node);
      node.children?.forEach(collect);
    };
    collect(tree);
    const tagsOf = (node) =>
      [...node.value.matchAll(SIMPLE_TAG)].map(([, closes, name]) => ({
        name: name.toLowerCase(),
        by: closes ? -1 : 1,
      }));
    const isSimple = (node) => !ANY_TAG.test(withoutSimpleHtml(node.value));
    const open = new Map();
    nodes
      .filter(isSimple)
      .flatMap(tagsOf)
      .forEach(({ name, by }) => open.set(name, (open.get(name) ?? 0) + by));
    const isPaired = ({ name }) => UNPAIRED.has(name) || open.get(name) === 0;
    nodes.forEach((node) => {
      if (!isSimple(node) || !tagsOf(node).every(isPaired)) node.type = "text";
    });
  };
}

const FLOW = new Set(["root", "blockquote", "listItem"]);

/**
 * remark plugin: a line break in the source is one on the page, as whoever
 * wrote the message saw it, and text that stands between two blocks (HTML
 * shown as its characters) is a paragraph of its own.
 */
export function remarkReadingLines() {
  const visit = (node) => {
    if (!Array.isArray(node?.children)) return;
    if (FLOW.has(node.type)) {
      node.children = node.children.map((child) =>
        child.type === "text"
          ? { type: "paragraph", children: [child] }
          : child,
      );
    }
    node.children = node.children.flatMap((child) => {
      if (child.type !== "text" || !child.value.includes("\n")) {
        visit(child);
        return [child];
      }
      return child.value.split(/\r?\n/).flatMap((value, k) => {
        const text = value ? [{ type: "text", value }] : [];
        return k ? [{ type: "break" }, ...text] : text;
      });
    });
  };
  return (tree) => visit(tree);
}

/** All the text below a node of a page's tree. */
export const textOf = (node) =>
  node?.type === "text"
    ? node.value
    : (node?.children ?? []).map(textOf).join("");

/** An element of a page's tree. */
export const element = (tagName, properties = {}, children = []) => ({
  type: "element",
  tagName,
  properties,
  children,
});

/** A node's classes. */
export const classesOf = (node) => {
  const value = node?.properties?.className;
  return Array.isArray(value) ? value : value ? [value] : [];
};

const LANGUAGES = {
  py: "Python",
  python: "Python",
  js: "JavaScript",
  jsx: "JavaScript",
  javascript: "JavaScript",
  ts: "TypeScript",
  tsx: "TypeScript",
  typescript: "TypeScript",
  java: "Java",
  kotlin: "Kotlin",
  json: "JSON",
  bash: "Shell",
  sh: "Shell",
  shell: "Shell",
  sql: "SQL",
  html: "HTML",
  css: "CSS",
  xml: "XML",
  yaml: "YAML",
  yml: "YAML",
};

/** What a piece of code is called: "Python", its own word, or "Code". */
export const languageName = (lang) =>
  LANGUAGES[String(lang || "").toLowerCase()] || lang || "Code";

/**
 * rehype plugin: a piece of code as its lines, each an element of its own
 * with its number, and the name of its language on the block.
 */
export function rehypeCodeLines() {
  const visit = (node) => {
    (node.children ?? []).forEach(visit);
    if (node.tagName !== "pre") return;
    const code = node.children.find((child) => child.tagName === "code");
    if (!code) return;
    const lang = classesOf(code)
      .find((name) => String(name).startsWith("language-"))
      ?.slice("language-".length);
    const lines = textOf(code).replace(/\n$/, "").split("\n");
    code.children = lines.map((line, k) =>
      element("span", { className: ["ln"], dataN: k + 1 }, [
        { type: "text", value: k < lines.length - 1 ? `${line}\n` : line },
      ]),
    );
    node.properties = {
      ...node.properties,
      dataLang: languageName(lang),
      dataLines: lines.length,
    };
  };
  return (tree) => visit(tree);
}
