// The backend's AUTH_PASSWORD_VALIDATORS (futureagi/tfc/settings/settings.py)
// as they apply to a new account's password, for the unit tests of the code
// that provisions test actors. The common-password list is left out.
// UserAttributeSimilarityValidator compares the lower-cased password with the
// email and with each part of it split on non-word characters, and refuses a
// difflib quick_ratio of 0.7 or more. Of its default attributes the User model
// has only email. Django also skips a part far shorter than the password;
// comparing every part is stricter, never more lenient.
const MAX_SIMILARITY = 0.7;

// difflib.SequenceMatcher(a=a, b=b).quick_ratio(): the characters the two
// strings share, counted as multisets, over their combined length.
function quickRatio(a, b) {
  const unmatched = new Map();
  for (const ch of b) unmatched.set(ch, (unmatched.get(ch) ?? 0) + 1);
  let matches = 0;
  for (const ch of a) {
    const left = unmatched.get(ch) ?? 0;
    if (left > 0) {
      matches += 1;
      unmatched.set(ch, left - 1);
    }
  }
  const length = a.length + b.length;
  return length ? (2 * matches) / length : 1;
}

/** Why the backend refuses `password` for the account `email`, or null. */
export function passwordRefusal(password, email) {
  if (password.length < 8) return "too short";
  if (/^\d+$/.test(password)) return "entirely numeric";
  const candidate = password.toLowerCase();
  const value = email.toLowerCase();
  for (const part of [...value.split(/\W+/), value]) {
    if (quickRatio(candidate, part) >= MAX_SIMILARITY) {
      return "too similar to the email";
    }
  }
  return null;
}
