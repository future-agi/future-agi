// Enough to get past what a camera or an editor writes before the size.
const START = 256 * 1024;

/**
 * How many pixels a PNG or JPEG has, as its first bytes say. Null when they
 * don't say it, for example because it is a picture of another kind.
 */
export function pixelsOf(base64) {
  let bytes;
  try {
    // Four letters are three bytes.
    bytes = atob(base64.slice(0, Math.ceil(START / 3) * 4));
  } catch {
    return null;
  }
  const byte = (at) => bytes.charCodeAt(at);
  const pair = (at) => byte(at) * 256 + byte(at + 1);
  const known = (pixels) => (pixels > 0 ? pixels : null);

  if (bytes.startsWith("\x89PNG\r\n\x1a\n") && bytes.startsWith("IHDR", 12))
    return known(
      (pair(16) * 65_536 + pair(18)) * (pair(20) * 65_536 + pair(22)),
    );
  if (!bytes.startsWith("\xff\xd8")) return null;
  // A JPEG is a row of parts: a mark, its length, what it holds.
  let at = 2;
  while (at + 9 <= bytes.length && byte(at) === 0xff) {
    const mark = byte(at + 1);
    if (mark === 0xff) at += 1;
    else if (mark >= 0xc0 && mark <= 0xcf && ![0xc4, 0xc8, 0xcc].includes(mark))
      return known(pair(at + 5) * pair(at + 7));
    else at += 2 + pair(at + 2);
  }
  return null;
}
