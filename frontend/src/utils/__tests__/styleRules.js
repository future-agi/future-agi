// Reads the emotion rules that apply to an element's own `css-*` class, by
// media query, from the style tags in the document. jsdom has no layout and
// ignores @media, so this is how a test sees what a phone gets ("base") and
// what md and up get ("@media(min-width:900px)").
export function rulesOf(el) {
  const classes = [...(el?.classList ?? [])].filter((c) =>
    c.startsWith("css-"),
  );
  const css = [...document.querySelectorAll("style")]
    .map((s) => s.textContent)
    .join("\n");
  const out = {};
  classes.forEach((cls) => {
    const re = new RegExp(`(@media[^{]*\\{)?\\.${cls}\\{([^}]*)\\}`, "g");
    let m = re.exec(css);
    while (m) {
      let media = m[1] ? m[1].slice(0, -1).replace(/\s+/g, "") : "base";
      // `xs` values come out under min-width 0: they apply at every width.
      if (media === "@media(min-width:0px)") media = "base";
      out[media] = out[media] ?? {};
      m[2].split(";").forEach((decl) => {
        const i = decl.indexOf(":");
        if (i > 0)
          out[media][decl.slice(0, i).trim()] = decl.slice(i + 1).trim();
      });
      m = re.exec(css);
    }
  });
  return out;
}

export const MD_UP = "@media(min-width:900px)";

// A CSS length (px, vw, or min() / calc(a ± b) of those) in px at a
// viewport width.
export function cssPx(value, viewport) {
  const v = String(value).trim();
  const min = /^min\((.*)\)$/.exec(v);
  if (min) return Math.min(...min[1].split(",").map((p) => cssPx(p, viewport)));
  const calc = /^calc\((\S+)\s+([-+])\s+(\S+)\)$/.exec(v);
  if (calc) {
    const [a, b] = [cssPx(calc[1], viewport), cssPx(calc[3], viewport)];
    return calc[2] === "-" ? a - b : a + b;
  }
  if (v.endsWith("vw")) return (parseFloat(v) * viewport) / 100;
  if (v.endsWith("px")) return parseFloat(v);
  return NaN;
}
