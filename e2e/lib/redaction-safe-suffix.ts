// Per-run token for specs whose seeded text passes through Presidio PII redaction:
// base-36 letter runs trigger spaCy PERSON/LOCATION NER and decimal or all-digit hex
// timestamps trigger PhoneRecognizer, whereas underscore-separated digits contain neither.

export function redactionSafeSuffix(workerIndex: number, now: number = Date.now()): string {
  if (!Number.isInteger(workerIndex) || workerIndex < 0) {
    throw new RangeError(`workerIndex must be a non-negative integer, got ${workerIndex}`);
  }
  if (!Number.isInteger(now) || now < 0) {
    throw new RangeError(`now must be a non-negative integer, got ${now}`);
  }
  return `${[...String(workerIndex)].join('_')}-${[...String(now)].join('_')}`;
}
