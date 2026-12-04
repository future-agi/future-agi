/*
  Reads a pasted OpenReward or GitHub link into the fields a Discovered
  environment card needs. Mocked: the name comes from the link; the splits,
  size and licence are stand-ins for what the source would say.
*/
const pretty = (slug) =>
  slug
    .replace(/[-_]+/g, " ")
    .replace(/\b\w/g, (c) => c.toUpperCase())
    .trim();

const SPLITS = { train: 120, test: 30 };

/** { ok: true, entry } or { ok: false, reason } for a pasted link. */
export function readOpenLink(raw, nextId) {
  const text = String(raw || "").trim();
  let url;
  try {
    url = new URL(/^https?:\/\//i.test(text) ? text : `https://${text}`);
  } catch {
    return { ok: false, reason: "That doesn't look like a link." };
  }
  const host = url.hostname.replace(/^www\./, "").toLowerCase();
  const parts = url.pathname.split("/").filter(Boolean);
  let source;
  let slug;
  if (host === "openreward.ai" || host.endsWith(".openreward.ai")) {
    slug = parts[parts.length - 1];
    if (!slug || slug === "environments")
      return {
        ok: false,
        reason: "Paste one environment's link, not the list.",
      };
    source = "OpenReward";
  } else if (host === "github.com") {
    if (parts.length < 2)
      return { ok: false, reason: "Paste a repository link." };
    slug = parts[1].replace(/\.git$/, "");
    source = `GitHub · ${parts[0]}/${slug}`;
  } else {
    return {
      ok: false,
      reason: "Only OpenReward and GitHub links · this is " + host,
    };
  }
  if (/private|missing|404/i.test(slug))
    return {
      ok: false,
      reason: "Page is private or missing · check the link",
    };
  const size = Object.values(SPLITS).reduce((n, v) => n + v, 0);
  return {
    ok: true,
    entry: {
      id: nextId,
      name: pretty(slug),
      domain: pretty(slug),
      task: "Added from a link",
      templateId: "env-3p-unread",
      host: { name: source, support: "listed", url: url.href },
      licence: "MIT",
      release: {
        version: "0.1.0",
        status: "unsupported",
        proved: 0,
        splits: SPLITS,
        updated: new Date().toISOString().slice(0, 10),
        note: `${size} tasks · no tested adapter yet`,
      },
      requests: [],
      actors: [],
      recipe: { model: "gpt-4.1", limitations: [] },
    },
  };
}
