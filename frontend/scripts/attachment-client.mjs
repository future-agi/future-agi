// Three generated attachment operations need transport fixes Orval's fetch
// template cannot express: the upload body is an octet-stream Blob that must
// not go through JSON.stringify, the media GET must ask Axios for a Blob, and
// the session bootstrap must send a caller-chosen Idempotency-Key header.
// Each fix is applied only inside its own operation. If the template stops
// matching, generation fails here instead of silently corrupting the client.

// Rewrites the `export const <name> = ...` declaration in `source`, applying
// each [pattern, replacement] pair once and in order.
function rewriteOperation(source, name, changes) {
  const start = source.indexOf(`export const ${name} =`);
  if (start < 0) throw new Error(`Missing generated operation ${name}`);
  const following = source.indexOf("\nexport ", start + 1);
  const end = following < 0 ? source.length : following;
  let declaration = source.slice(start, end);
  for (const [pattern, replacement] of changes) {
    if (!pattern.test(declaration)) {
      throw new Error(`Unexpected ${name} template`);
    }
    declaration = declaration.replace(pattern, replacement);
  }
  return source.slice(0, start) + declaration + source.slice(end);
}

export function attachmentTransport(source) {
  let result = source;

  // Send the upload's Blob as is, so its bytes reach the server unchanged.
  result = rewriteOperation(result, "streamAttachmentContent", [
    [
      /JSON\.stringify\(\s*streamAttachmentContentBody\s*,?\s*\)/,
      "streamAttachmentContentBody",
    ],
  ]);

  // Media bytes must arrive as a Blob, not be decoded as text by Axios.
  result = rewriteOperation(result, "getAttachmentMedia", [
    [/method:\s*["']GET["']/, 'method: "GET",\n      responseType: "blob"'],
  ]);

  // The caller supplies the replay key, and any headers it passed are kept.
  result = rewriteOperation(result, "bootstrapAttachmentSession", [
    [
      /options\?: RequestInit/,
      "idempotencyKey: string,\n  options?: RequestInit",
    ],
    [
      /return apiMutator/,
      `if (typeof idempotencyKey !== "string" || !idempotencyKey.trim()) {
    throw new TypeError("Idempotency-Key is required");
  }
  const headers = new Headers(options?.headers);
  headers.set("Content-Type", "application/json");
  headers.set("Idempotency-Key", idempotencyKey);
  return apiMutator`,
    ],
    [
      /headers:\s*\{\s*["']Content-Type["']:\s*["']application\/json["'],\s*\.\.\.options\?\.headers,?\s*\}/,
      "headers",
    ],
  ]);

  return result;
}
