import isEqual from "lodash/isEqual";

// Two trials' sequence rows lined up by who asked whom (or which tool was called), in order; never by what was said.
const stepKey = (s) =>
  s.kind === "tool" ? `tool:${s.from}>${s.tool}` : `go:${s.from}>${s.to}`;
const rowKey = (r, s) =>
  r.type === "go" || r.type === "tool" ? stepKey(s) : `back:${s.to}>${s.from}`;

// How a row went: a step that failed or was refused, or an answer that failed, reads differently from one that didn't.
const outcome = (u) =>
  u.row.type === "go" || u.row.type === "tool"
    ? `${u.row.type}:${!!u.step.bad}:${!!u.step.refused}`
    : `${u.row.type}:${!!u.step.answer?.bad}`;

// Two rows went the same way: the same outcome and, for a tool call, the same structured input (key order aside). An
// input that was not kept can't be shown to match.
const sameWay = (a, b) => {
  if (outcome(a) !== outcome(b)) return false;
  if (a.row.type !== "tool") return true;
  if (a.step.inputOmitted || b.step.inputOmitted) return false;
  return isEqual(a.step.input ?? null, b.step.input ?? null);
};

const unitsOf = (seq) => {
  const byN = Object.fromEntries(seq.steps.map((s) => [s.n, s]));
  return seq.rows.map((r) => ({
    key: rowKey(r, byN[r.n]),
    row: r,
    step: byN[r.n],
  }));
};

/**
 * seqA, seqB (from `sequenceOf`) → [{ key, a, b, same, partner? }], the longest common run of rows paired, where a/b
 * are { row, step } or null. A row one trial has at another moment points at its `partner` in the other trial.
 */
export const alignTrials = (seqA, seqB) => {
  const A = unitsOf(seqA);
  const B = unitsOf(seqB);
  const L = Array.from({ length: A.length + 1 }, () =>
    new Array(B.length + 1).fill(0),
  );
  for (let i = A.length - 1; i >= 0; i -= 1)
    for (let j = B.length - 1; j >= 0; j -= 1)
      L[i][j] =
        A[i].key === B[j].key
          ? L[i + 1][j + 1] + 1
          : Math.max(L[i + 1][j], L[i][j + 1]);
  const out = [];
  let i = 0;
  let j = 0;
  while (i < A.length || j < B.length) {
    if (i < A.length && j < B.length && A[i].key === B[j].key) {
      out.push({
        key: A[i].key,
        a: A[i],
        b: B[j],
        same: sameWay(A[i], B[j]),
      });
      i += 1;
      j += 1;
    } else if (j >= B.length || (i < A.length && L[i + 1][j] >= L[i][j + 1])) {
      out.push({ key: A[i].key, a: A[i], b: null, same: false });
      i += 1;
    } else {
      out.push({ key: B[j].key, a: null, b: B[j], same: false });
      j += 1;
    }
  }
  out.forEach((r) => {
    if ((r.a && r.b) || r.partner) return;
    const partner = out.find(
      (x) =>
        x !== r &&
        x.key === r.key &&
        !x.partner &&
        (r.a ? x.b && !x.a : x.a && !x.b),
    );
    if (partner) {
      r.partner = partner.a || partner.b;
      partner.partner = r.a || r.b;
    }
  });
  return out;
};
