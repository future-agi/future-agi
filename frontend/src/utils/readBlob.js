// Blob.text() is missing in some browsers (and jsdom); FileReader is not.
export function readBlobText(blob) {
  if (typeof blob.text === "function") return blob.text();
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result ?? ""));
    reader.onerror = () => reject(reader.error);
    reader.readAsText(blob);
  });
}

// The JSON object in a Blob body, or null when it is not a Blob, not JSON, or unreadable.
export async function readBlobJson(data) {
  if (typeof Blob === "undefined" || !(data instanceof Blob)) return null;
  try {
    const parsed = JSON.parse(await readBlobText(data));
    return parsed && typeof parsed === "object" && !Array.isArray(parsed)
      ? parsed
      : null;
  } catch {
    return null;
  }
}
