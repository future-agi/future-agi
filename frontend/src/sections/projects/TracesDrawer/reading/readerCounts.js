import {
  charactersIn,
  count,
  grouped,
  ITEM,
  letters,
  wordsIn,
} from "../reader/readerText";

// What the page can count of a claim itself: how long the reply is where the
// user set a length, how many items a list has, whether there is a block of
// code, and which of the words the user listed are missing. It only counts
// what the claim is about, and only gives the numbers: whether they make the
// reply wrong is the reader's to say. No model, no query.

const NUMBER = String.raw`\d{1,3}(?:[,.\u00a0\u202f ]\d{3})+(?!\d)|\d+`;
const LEAST =
  "at least|no less than|not less than|not be less than|minimum(?: of)?|min\\.?|more than|over|above|不少于|至少|超过|не менее|не меньше|al menos|mínimo(?: de)?|au moins|mindestens";
const MOST =
  "at most|no more than|not more than|not be more than|not exceed(?:ing)?|maximum(?: of)?|max\\.?|less than|under|below|up to|within|不超过|不多于|最多|не более|не больше|máximo(?: de)?|au plus|höchstens";
const ABOUT =
  "about|around|approximately|approx\\.?|roughly|exactly|约|大约|около|примерно|unas|environ|etwa";
const WORDS =
  "(?:words?|слов\\p{L}{0,2}|palabras|palavras|mots|Wörtern?|parole)(?!\\p{L})|词";
const CHARACTERS =
  "(?:characters?|chars?|символ\\p{L}{0,2}|знак\\p{L}{0,2}|caracteres|caractères|Zeichen|caratteri)(?!\\p{L})|字符|字";

// "no less than 1500 words", "250 to 300 words", "800字".
const LENGTH = new RegExp(
  `(?:(?<least>${LEAST})\\s*|(?<most>${MOST})\\s*|(?:${ABOUT})\\s*)?` +
    `(?<![\\d.,])(?<from>${NUMBER})(?:\\s*(?:-|–|—|to|and|до|a|à|bis|至|到)\\s*(?<to>${NUMBER}))?` +
    `[\\s-]*(?:(?<words>${WORDS})|(?<characters>${CHARACTERS}))`,
  "giu",
);
// A length of each part is no length of the whole.
const EACH = /^[^.\n]{0,24}\b(each|every|per|apiece)\b/i;
const EACH_BEFORE = /\b(each|every|per)\b[^.\n]{0,24}$/i;

const valueOf = (digits) => Number(digits.replace(/\D/g, ""));

/** The lengths a text asks for: `[{unit, min, max, numbers, q}]`, `q` as the
 * user wrote it. */
export function lengthsIn(text) {
  return [...text.matchAll(LENGTH)]
    .filter(
      (m) =>
        !EACH.test(text.slice(m.index + m[0].length)) &&
        !EACH_BEFORE.test(text.slice(0, m.index)),
    )
    .map((m) => {
      const { least, most, from, to, words } = m.groups;
      const a = valueOf(from);
      const b = to ? valueOf(to) : a;
      let min = to ? a : 0.9 * a;
      let max = to ? b : 1.1 * a;
      if (least) [min, max] = [a, Infinity];
      if (most) [min, max] = [0, a];
      return {
        unit: words ? "word" : "character",
        min,
        max,
        numbers: to ? [a, b] : [a],
        q: m[0].trim(),
      };
    })
    .filter((one) => one.numbers[0] >= 10);
}

const ABOUT_LENGTH =
  /\b(length|word (?:count|limit)|character limit|(?:too|far|much|well|times) (?:short|long)(?:er)?|(?:short|long)er than|fell short|short of|(?:well |far )?(?:under|past|over|beyond|exceed\w*) the|\d+[- ](?:words?|characters?))\b/i;
const TOO_LONG = /\b(long(?:er)?|past|over|beyond|exceed\w*)\b/i;

function lengthOf(claim, text, asks) {
  if (!ABOUT_LENGTH.test(claim)) return null;
  const named = [...claim.matchAll(new RegExp(NUMBER, "g"))].map((m) =>
    valueOf(m[0]),
  );
  const all = asks.flatMap((ask) =>
    lengthsIn(ask.text).map((one) => ({ ...one, ask })),
  );
  // The length the claim speaks of, where it names one.
  const wanted =
    all.find((one) => one.numbers.some((n) => named.includes(n))) ??
    (named.length ? null : all[0]);
  if (!wanted) return null;
  // The reply's own length, in the unit the user counts in.
  const n = wanted.unit === "word" ? wordsIn(text) : charactersIn(text);
  const over = TOO_LONG.test(claim);
  return {
    text: count(n, wanted.unit),
    ask: wanted.ask,
    q: wanted.q,
    bears: over ? n > wanted.max : n < wanted.min,
    subject: "length",
  };
}

const FENCE = /^\s*(```|~~~)/gm;
function codeOf(claim, text, asks) {
  const asked = /\bcode ?(?:blocks?|boxes?|snippets?)\b/i;
  if (!asked.test(claim)) return null;
  const ask = asks.find((one) => asked.test(one.text));
  if (!ask || (text.match(FENCE) || []).length) return null;
  return {
    text: "there is none of the code blocks",
    rest: " in this reply.",
    ask,
    q: asked.exec(ask.text)[0],
    bears: true,
    subject: "code",
  };
}

// "Use all these words: occur official performance": a list after a colon.
const LISTED =
  /\b(?:use|using|include|including|contain|containing|with)\b[^\n:：]{0,60}\bwords?\b[^\n:：]{0,90}[:：]\s*([^\n]+(?:\n(?!\s*\n)[^\n]+)*)/i;
const LEFT_OUT =
  /\b(left out|omit\w*|missing|without|dropped|skipped|not use)\b/i;
const MOST_NAMED = 8;
function listedOf(claim, text, asks) {
  if (!LEFT_OUT.test(claim) || !/\bwords?\b/i.test(claim)) return null;
  for (const ask of asks) {
    const found = LISTED.exec(ask.text);
    if (found) {
      const parted = /[,;，、\n]/.test(found[1]) ? /[,;，、\n]+/ : /\s+/;
      const listed = found[1]
        .split(parted)
        .map((word) => word.trim().replace(/[.!?]$/, ""))
        .filter((word) => letters(word).s.length > 1);
      const fits = listed.length > 2 && listed.every((one) => one.length < 40);
      if (fits) {
        const has = ` ${text.toLowerCase().replace(/[^\p{L}\p{N}]+/gu, " ")} `;
        const gone = [...new Set(listed)].filter(
          (one) =>
            !has.includes(
              ` ${one
                .toLowerCase()
                .replace(/[^\p{L}\p{N}]+/gu, " ")
                .trim()} `,
            ),
        );
        if (!gone.length) return null;
        const more = gone.length - MOST_NAMED;
        const named = gone.slice(0, more > 1 ? MOST_NAMED : gone.length);
        return {
          text: `${grouped(gone.length)} of the ${count(listed.length, "word")}`,
          rest: ` are not in it as written: ${named.join(", ")}${more > 1 ? ` and ${more} more` : ""}.`,
          ask,
          q: found[0].slice(0, found[0].search(/[:：]/)),
          bears: true,
          subject: "words",
        };
      }
    }
  }
  return null;
}

// "Gave 59 when asked for 100": how many the reply's list has.
const FEWER =
  /\b(?:asked for|requested|wanted|out of|instead of|short of)\s+(?:the |all |at least )?(\d{1,4})(?![\d.,%-])/gi;
// How many items a reply lists: `{n, lists}`, or null where that can't be told
// from its lines, as with points below points, marks of two kinds, or numbers
// that leave some out. A list whose numbers start again goes on.
function listOf(text) {
  const items = text
    .split("\n")
    .map((line) => ITEM.exec(line))
    .filter(Boolean)
    .map(([, indent, mark]) => ({ indent, no: parseInt(mark, 10) }));
  const numbered = items.filter(({ no }) => !Number.isNaN(no));
  const runs = [];
  numbered.forEach(({ no }) => {
    const run = runs.at(-1);
    if (run && no > run.last) {
      run.last = no;
      run.lines += 1;
    } else runs.push({ first: no, last: no, lines: 1 });
  });
  const even = items.every(({ indent }) => indent === items[0].indent);
  if (!numbered.length) return even ? { n: items.length, lists: 1 } : null;
  if (numbered.length < items.length) return null;
  if (runs.some((run) => run.last - run.first + 1 !== run.lines)) return null;
  // Numbers set flush right have an indent of their own each.
  if (!even && runs.length > 1) return null;
  return {
    n: items.length,
    lists: runs.filter((run) => run.lines > 1).length,
  };
}

function itemsOf(claim, text, asks) {
  const { n = 0, lists = 0 } = listOf(text) ?? {};
  if (n < 3) return null;
  for (const [, digits] of claim.matchAll(FEWER)) {
    const asked = new RegExp(`(?<![\\d.,])${digits}(?![\\d.,%])`);
    const ask = asks.find((one) => asked.test(one.text));
    if (ask && Number(digits) > n) {
      return {
        text: `${count(n, "item")} in its list${lists > 1 ? "s" : ""}`,
        ask,
        q: digits,
        bears: true,
        subject: "items",
      };
    }
  }
  return null;
}

// The note that stands where words were left out of a message.
const LEFT_OUT_HERE = /\[\d+ characters left out by this analysis\]/;
const isPart = (one) => Boolean(one.part) || LEFT_OUT_HERE.test(one.text);

/**
 * What the page counted of the claim in the reply that broke: `{text, rest,
 * ask, q, bears, subject}` or null. `text` is what it counted and `rest` how
 * the sentence ends that says so, where it is not simply set beside what was
 * asked for; `q` is that, in the user's own words, in the message `ask`.
 * `bears` says whether the numbers go the way the claim does.
 */
export function countedOf(model) {
  const { broken, msgs } = model;
  // Of a reply that is here only in part nothing can be counted.
  if (!broken?.text.trim() || isPart(broken)) return null;
  const claim = `${model.title}. ${model.why}`;
  const asks = msgs
    .filter((one) => one.role === "user" && one.index < broken.index)
    .reverse();
  return (
    lengthOf(claim, broken.text, asks) ??
    // Nor how many words were listed in a message that is.
    listedOf(
      claim,
      broken.text,
      asks.filter((one) => !isPart(one)),
    ) ??
    codeOf(claim, broken.text, asks) ??
    itemsOf(claim, broken.text, asks)
  );
}
