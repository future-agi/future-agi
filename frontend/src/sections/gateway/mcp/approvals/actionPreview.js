import { readGraphql } from "./graphqlPreview";

export const literalStyle = {
  direction: "ltr",
  unicodeBidi: "isolate",
  whiteSpace: "break-spaces",
  overflowWrap: "anywhere",
};

// The server already escapes invisible characters in its literals. Decoding a
// string for readability must not restore bidi controls or deceptive spaces.
const HIDDEN_CHAR =
  /^(?:[\p{Mn}\p{Me}\p{Cc}\p{Cf}\p{Cs}\p{Co}\p{Cn}\p{Zl}\p{Zp}\p{Zs}\p{Default_Ignorable_Code_Point}⠀])$/u;
const escapeUnits = (char) =>
  Array.from(
    { length: char.length },
    (_, index) => `\\u${char.charCodeAt(index).toString(16).padStart(4, "0")}`,
  ).join("");
export function escapeHidden(text, multiline = false) {
  let shown = "";
  for (const char of text) {
    shown +=
      char !== " " && !(multiline && char === "\n") && HIDDEN_CHAR.test(char)
        ? escapeUnits(char)
        : char;
  }
  return shown;
}

function stringLiteral(literal) {
  if (!literal.startsWith('"')) return undefined;
  try {
    const value = JSON.parse(literal);
    return typeof value === "string" ? value : undefined;
  } catch {
    return undefined;
  }
}

export function hasPrivateArgument(fields) {
  return fields.some(({ name }) => {
    // Paths contain dotted identifiers and JSON-quoted bracket keys. Inspect
    // both, including escaped characters in a quoted key (e.g. headers).
    const parts = name.matchAll(/\[("(?:[^"\\]|\\.)*")\]|([^.[\]]+)/g);
    return Array.from(parts, ([, literal, identifier]) => {
      const part = literal ? stringLiteral(literal) || "" : identifier;
      const words = part
        .replace(/([A-Z])([A-Z][a-z])/g, "$1 $2")
        .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
        .toLowerCase();
      return /(?:^|[^a-z0-9])(?:secrets?|tokens?|credentials?|passwords?|apikeys?|api[_ -]keys?|authorization|authentication|authenticate|auth|cookies?)(?:$|[^a-z0-9])/.test(
        words,
      );
    }).some(Boolean);
  });
}

const SHOPIFY_MUTATION = /^(?:[^/]+\/)?shopify_graphql_mutation$/;
export function graphqlArgument(tool, field) {
  return SHOPIFY_MUTATION.test(tool) && field.name === "body.query"
    ? stringLiteral(field.value)
    : undefined;
}

const recipientLabel = (count) => `${count} recipient${count === 1 ? "" : "s"}`;
const emailKinds = ["to", "cc", "bcc"];
const emailLabels = ["To", "Cc", "Bcc"];
const mailbox = /^[^\s<>,@"]+@[^\s<>,@"]+$/;
const plainDisplayName = /^[^<>,@"\\]+$/;
const quotedDisplayName = /^"(?:[^"\\<>@]|\\[^<>@])*"$/;

function validMailbox(part) {
  if (mailbox.test(part)) return true;
  const match = part.match(/^(.*?)<([^<>]+)>$/);
  if (!match || !mailbox.test(match[2])) return false;
  const display = match[1].trim();
  if (!display) return true;
  return plainDisplayName.test(display) || quotedDisplayName.test(display);
}

// A form value can hold a comma-separated list, with commas also legal in a
// quoted display name. If an address isn't recognisable, don't guess a count.
function mailboxes(text) {
  const parts = [];
  let start = 0;
  let quoted = false;
  for (let i = 0; i < text.length; i += 1) {
    if (quoted && text[i] === "\\") i += 1;
    else if (text[i] === '"') quoted = !quoted;
    else if (text[i] === "," && !quoted) {
      parts.push(text.slice(start, i).trim());
      start = i + 1;
    }
  }
  if (quoted) return undefined;
  parts.push(text.slice(start).trim());
  return parts.every(validMailbox) ? parts : undefined;
}

const attachmentField =
  /^attachments?(?:\[(\d+)\](?:\.(filename|name|contenttype|content_type|base64content|content|type))?)?$/;
const entryAt = (map, index) => {
  if (!map.has(index)) map.set(index, {});
  return map.get(index);
};
const excerpt = (text) => {
  const firstLines = text.split(/\r?\n/, 4);
  const beginning = escapeHidden(firstLines.slice(0, 3).join("\n"), true);
  return beginning.length > 240 || firstLines.length > 3
    ? `${beginning.slice(0, 240).trimEnd()}…`
    : beginning;
};
const line = (label, ...values) => ({ label, values });
const EMAIL_DETAILS = {
  subject: "Subject",
  text: "Message",
  textpart: "Message",
  html: "HTML message",
  htmlpart: "HTML message",
};
const byIndex = (entries) =>
  Array.from(entries)
    .sort(([a], [b]) => Number(a) - Number(b))
    .map(([, item]) => item);

function emailPreview(tool, fields) {
  if (!/(?:^|\/)(?:send_email|send_message|email_send|send_mail)$/i.test(tool))
    return undefined;
  const recipients = { to: [], cc: [], bcc: [] };
  const addressParts = {
    from: new Map(),
    to: new Map(),
    cc: new Map(),
    bcc: new Map(),
  };
  const attachments = new Map();
  const details = new Map();
  let attachmentPath;
  let shape;
  let emailEvidence = false;
  const extras = [];

  for (const { name, value } of fields) {
    const text = stringLiteral(value);
    if (name === "domain_name" && text !== undefined) {
      details.set("Sending domain", text);
      continue;
    }
    const match = name.match(/^body\.(Messages\[0\]\.)?(.+)$/);
    const path = match ? match[2].toLowerCase() : "";
    const address = path.match(
      /^(from|to|cc|bcc)(?:\[(\d+)\])?(?:\.(email|name))?$/,
    );
    const attachment = path.match(attachmentField);
    // A second message is a second send: never summarise only the first.
    if (/^messages\[/.test(path)) return undefined;
    const label = EMAIL_DETAILS[path];
    // Any other field stays in the preview as its own labelled line, so the
    // recipient counts are kept and nothing in the request is left out.
    if (
      !match ||
      (!address &&
        !attachment &&
        (typeof label !== "string" || text === undefined || details.has(label)))
    ) {
      extras.push({
        code: true,
        label: escapeHidden(name),
        values: [escapeHidden(value)],
      });
      continue;
    }
    const nextShape = match[1] ? "messages" : "flat";
    if (shape && shape !== nextShape) return undefined;
    shape = nextShape;
    if (address) {
      const [, kind, index, part] = address;
      if (kind === "from" && (index !== undefined || text === undefined))
        return undefined;
      if (part) {
        if (text === undefined || (kind !== "from" && index === undefined))
          return undefined;
        const entry = entryAt(addressParts[kind], index ?? "0");
        if (entry[part] !== undefined) return undefined;
        entry[part] = text;
      } else if (kind === "from") {
        if (details.has("From")) return undefined;
        details.set("From", text);
      } else if (value !== "[]" || index !== undefined) {
        const addresses = text === undefined ? undefined : mailboxes(text);
        if (!addresses || shape === "messages") return undefined;
        recipients[kind].push(...addresses);
      }
      emailEvidence = true;
    } else if (attachment) {
      const [, index, part] = attachment;
      const sourcePath = match[2].split("[", 1)[0];
      // Distinct fields can contain the same index. Keep both labelled paths
      // rather than assuming the provider treats one as an alias of the other.
      if (attachmentPath && attachmentPath !== sourcePath) return undefined;
      attachmentPath = sourcePath;
      if (index === undefined && value === "[]") continue;
      if (text === undefined) return undefined;
      const entry = entryAt(attachments, index ?? "0");
      if (part === "filename" || part === "name") {
        if (entry.name !== undefined) return undefined;
        entry.name = text;
      }
    } else {
      details.set(label, text);
    }
  }
  if (!emailEvidence) return undefined;
  for (const [kind, parts] of Object.entries(addressParts)) {
    for (const entry of byIndex(parts)) {
      if (!entry.email || !mailbox.test(entry.email)) return undefined;
      const address =
        entry.name === undefined
          ? entry.email
          : `${entry.name} <${entry.email}>`;
      if (kind === "from") {
        if (details.has("From")) return undefined;
        details.set("From", address);
      } else recipients[kind].push(address);
    }
  }
  const total = emailKinds.reduce(
    (sum, kind) => sum + recipients[kind].length,
    0,
  );
  if (!total) return undefined;
  const lines = [];
  if (details.has("From"))
    lines.push(line("From", escapeHidden(details.get("From"))));
  emailKinds.forEach((kind, index) => {
    const addresses = recipients[kind];
    lines.push(
      line(
        `${emailLabels[index]} (${recipientLabel(addresses.length)})`,
        ...addresses.map((address) => escapeHidden(address)),
      ),
    );
  });
  if (details.has("Subject"))
    lines.push(line("Subject", escapeHidden(details.get("Subject"))));
  if (details.has("Message"))
    lines.push(line("Message", excerpt(details.get("Message"))));
  if (details.has("HTML message"))
    lines.push(
      line(
        details.has("Message") ? "HTML message" : "Message (HTML)",
        excerpt(details.get("HTML message")),
      ),
    );
  if (attachmentPath) {
    const names = byIndex(attachments).map((entry) => entry.name);
    lines.push(
      line(
        "Attachments",
        ...(names.length && names.every(Boolean)
          ? names.map((name) => escapeHidden(name))
          : [`${names.length} attachment${names.length === 1 ? "" : "s"}`]),
      ),
    );
  }
  if (details.has("Sending domain"))
    lines.push(
      line("Sending domain", escapeHidden(details.get("Sending domain"))),
    );
  lines.push(...extras);
  return { headline: `Send an email to ${recipientLabel(total)}`, lines };
}

const graphVariable = /^body\.variables\.([_A-Za-z][_0-9A-Za-z]*)(?:$|[.[])/;
function productTitle(args, variableLeaves) {
  const resolve = (value, suffix = "") =>
    value?.variable
      ? stringLiteral(
          variableLeaves.get(`body.variables.${value.variable}${suffix}`) || "",
        )
      : value;
  const titles = [];
  for (const [key, value] of args) {
    for (const label of ["title", "name"]) {
      if (key === label) titles.push(resolve(value));
      else if (value instanceof Map && value.has(label))
        titles.push(resolve(value.get(label)));
      else if (value?.variable) {
        const resolved = resolve(value, `.${label}`);
        if (resolved !== undefined) titles.push(resolved);
      }
    }
  }
  return titles.length === 1 && typeof titles[0] === "string" ? titles[0] : "";
}

function genericLines(fields, query, document, readable = false) {
  return fields.map((field) => {
    const isDocument = field === query && document !== undefined;
    return {
      code: true,
      label:
        isDocument && readable ? "GraphQL document" : escapeHidden(field.name),
      values: [
        isDocument ? escapeHidden(document, true) : escapeHidden(field.value),
      ],
    };
  });
}

export function buildActionPreview(tool, fields) {
  const generic = () => ({
    headline: escapeHidden(tool),
    lines: genericLines(fields),
  });
  if (!fields.length) return generic();
  if (!SHOPIFY_MUTATION.test(tool))
    return emailPreview(tool, fields) || generic();
  const query = fields.find((field) => field.name === "body.query");
  if (!query) return generic();
  const document = graphqlArgument(tool, query);
  const variables = new Set();
  const variableLeaves = new Map();
  let extraFields = false;
  for (const field of fields) {
    if (field === query) continue;
    const variable = field.name.match(graphVariable)?.[1];
    if (variable) {
      variables.add(variable);
      variableLeaves.set(field.name, field.value);
    } else if (field.name !== "body.variables" || field.value !== "{}")
      extraFields = true;
  }
  const parsed =
    document === undefined ? { count: 0 } : readGraphql(document, variables);
  const action = parsed.root?.field.match(
    /^([_A-Za-z][_0-9A-Za-z]*?)(Create|Update|Delete)$/,
  );
  if (!action || extraFields) {
    const { count } = parsed;
    return {
      headline: escapeHidden(tool),
      notice:
        count == null
          ? "This document is too large to count its operations"
          : `This request has ${count} operation${count === 1 ? "" : "s"}`,
      lines: genericLines(fields, query, parsed.document),
    };
  }
  const [, noun, verb] = action;
  const resource = noun
    .replace(/([a-z0-9])([A-Z])/g, "$1 $2")
    .replaceAll("_", " ")
    .toLowerCase();
  const title = escapeHidden(
    productTitle(parsed.root.arguments, variableLeaves),
  ).replaceAll("'", "\\'");
  // The approval record has no shop host. The current connector can point
  // elsewhere after credential replacement, even with the same server IDs.
  return {
    headline: `${verb} ${resource}${title ? ` '${title}'` : ""}`,
    lines: genericLines(fields, query, parsed.document, true),
  };
}
