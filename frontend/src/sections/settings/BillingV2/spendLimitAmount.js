const GROUPED_AMOUNT = /^\d{1,3}(,\d{3})+(\.\d*)?$/;
const PLAIN_AMOUNT = /^\d{1,10}(\.\d{0,2})?$/;

export const AMOUNT_IN_WORDS =
  "Enter a positive amount in US dollars, such as 250 or 99.50.";

// The amount in dollars that was typed, or null. Number() alone would also read
// 1e3 as 1,000 and 0x64 as 100.
export function typedDollars(text) {
  const typed = text.trim();
  const plain = GROUPED_AMOUNT.test(typed) ? typed.replaceAll(",", "") : typed;
  const amount = PLAIN_AMOUNT.test(plain) ? Number(plain) : 0;
  return amount > 0 ? amount : null;
}
