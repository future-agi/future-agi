// Known uppercase bracketed redaction placeholders mapped to readable chip text.
const TOKEN_LABELS = {
  EMAIL_ADDRESS: "email removed",
  EMAIL: "email removed",
  PHONE_NUMBER: "phone removed",
  PHONE: "phone removed",
  PERSON: "name removed",
  NAME: "name removed",
  CREDIT_CARD: "card removed",
  US_SSN: "SSN removed",
  SSN: "SSN removed",
  IP_ADDRESS: "IP address removed",
  URL: "URL removed",
  LOCATION: "location removed",
  DATE_TIME: "date removed",
  IBAN_CODE: "account removed",
  US_BANK_NUMBER: "account removed",
  API_KEY: "key removed",
};

const SINGLE_TOKEN_RE = /^<([A-Z][A-Z0-9_]+)>$/;
const INLINE_TOKEN_RE = /<([A-Z][A-Z0-9_]+)>/g;

export function isRedactionToken(value) {
  return SINGLE_TOKEN_RE.test(String(value ?? "").trim());
}

export function redactionChipLabel(tokenOrName) {
  const raw = String(tokenOrName ?? "").trim();
  const match = SINGLE_TOKEN_RE.exec(raw);
  const name = match ? match[1] : raw;
  if (TOKEN_LABELS[name]) return TOKEN_LABELS[name];
  return `${name.toLowerCase().replace(/_/g, " ")} removed`;
}

// Split a string into plain text and redaction token segments with stable
// character offsets so callers can render inline badges without index keys.
export function splitRedactedText(text) {
  const input = String(text ?? "");
  if (!input) return [];

  const parts = [];
  let cursor = 0;
  let match = INLINE_TOKEN_RE.exec(input);
  while (match !== null) {
    const start = match.index;
    if (start > cursor) {
      parts.push({
        type: "text",
        offset: cursor,
        value: input.slice(cursor, start),
      });
    }
    parts.push({
      type: "token",
      offset: start,
      token: match[0],
      label: redactionChipLabel(match[1]),
    });
    cursor = start + match[0].length;
    match = INLINE_TOKEN_RE.exec(input);
  }
  INLINE_TOKEN_RE.lastIndex = 0;

  if (cursor < input.length) {
    parts.push({
      type: "text",
      offset: cursor,
      value: input.slice(cursor),
    });
  }
  return parts;
}

export function formatRedactedPlainText(text) {
  return String(text ?? "").replace(INLINE_TOKEN_RE, (_full, name) =>
    redactionChipLabel(name),
  );
}
