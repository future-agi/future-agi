/* Stable ids and times, so a reload shows the same records with fresh dates. */

const hash = (text, seed) => {
  let h = seed;
  for (let i = 0; i < text.length; i += 1) {
    h = Math.imul(h ^ text.charCodeAt(i), 16777619) >>> 0;
  }
  return h;
};
const hex = (n) => n.toString(16).padStart(8, "0");

/** The same UUID for the same name, every time. */
export const uid = (name) => {
  const all = [2166136261, 16807, 48271, 69621]
    .map((seed) => hex(hash(name, seed)))
    .join("");
  return [
    all.slice(0, 8),
    all.slice(8, 12),
    `4${all.slice(13, 16)}`,
    `a${all.slice(17, 20)}`,
    all.slice(20, 32),
  ].join("-");
};

/** 64 hex characters, the look of a content digest. */
export const digest = (name) =>
  (uid(name) + uid(`${name}:b`)).replace(/-/g, "").slice(0, 64);

/** A steady pseudo-random number in [0, 1) for a name. */
export const chance = (name) => (hash(name, 2166136261) % 10007) / 10007;

export const NOW = Date.now();
export const SECOND = 1000;
export const MINUTE = 60 * SECOND;
export const HOUR = 60 * MINUTE;
export const DAY = 24 * HOUR;

/** An ISO time this long before now. */
export const ago = (ms) => new Date(NOW - ms).toISOString();
/** The current time, for something the person just did. */
export const nowIso = () => new Date().toISOString();

let made = 0;
/** A new id for something created while the demo runs. */
export const newId = (prefix = "new") => {
  made += 1;
  return uid(`${prefix}:${NOW}:${made}`);
};
