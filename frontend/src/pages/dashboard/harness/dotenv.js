const DOUBLE_QUOTE_ESCAPES = {
  n: "\n",
  r: "\r",
  t: "\t",
  '"': '"',
  "\\": "\\",
};

function readQuotedValue(lines, startLine, firstValue) {
  const quote = firstValue[0];
  let value = "";
  for (let index = startLine; index < lines.length; index++) {
    const part = index === startLine ? firstValue.slice(1) : lines[index];
    if (index !== startLine) value += "\n";
    for (let pos = 0; pos < part.length; pos++) {
      const char = part[pos];
      if (char === quote) {
        const tail = part.slice(pos + 1).trimStart();
        const closes = !tail || tail.startsWith("#");
        // Single-quoted values stay literal, but `\'` followed by more text is
        // an apostrophe, not the closing quote; keep both bytes as before.
        if (!closes && quote === "'" && part[pos - 1] === "\\") {
          value += char;
          continue;
        }
        if (!closes)
          throw new Error(
            `Unexpected text after quoted value on line ${index + 1}`,
          );
        return { value, endLine: index };
      }
      if (quote === '"' && char === "\\") {
        const decoded = DOUBLE_QUOTE_ESCAPES[part[pos + 1]];
        if (decoded !== undefined) {
          value += decoded;
          pos++;
          continue;
        }
      }
      value += char;
    }
  }
  const kind = quote === '"' ? "double" : "single";
  throw new Error(`Unclosed ${kind} quote on line ${startLine + 1}`);
}

export function parseDotEnv(text) {
  const raw = String(text || "");
  if (raw.includes("\u0000")) {
    throw new Error("Choose a plain text .env file.");
  }
  const values = {};
  const lines = raw.replace(/^\uFEFF/, "").split(/\r?\n/);
  for (let index = 0; index < lines.length; index++) {
    let line = lines[index].trimStart();
    if (!line || line.startsWith("#")) continue;
    if (line.startsWith("export ")) line = line.slice(7).trimStart();
    const separator = line.indexOf("=");
    if (separator < 1)
      throw new Error(`Invalid .env assignment on line ${index + 1}`);
    const name = line.slice(0, separator).trim();
    if (!/^[A-Za-z_][A-Za-z0-9_]*$/.test(name))
      throw new Error(`Invalid environment name on line ${index + 1}: ${name}`);
    let value = line.slice(separator + 1).trimStart();
    if (value.startsWith('"') || value.startsWith("'")) {
      const parsed = readQuotedValue(lines, index, value);
      value = parsed.value;
      index = parsed.endLine;
    } else {
      value = value.replace(/\s+#.*$/, "").trim();
    }
    values[name] = value;
  }
  if (Object.keys(values).length > 256)
    throw new Error("A maximum of 256 environment variables is supported");
  return values;
}
