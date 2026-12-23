'use strict';

// Strip CommonMark/GFM fenced code blocks from a PR body line by line.
// Rules (CommonMark 0.31.2 §4.5):
// - Opening fence: 0-3 leading spaces, 3+ '`' or 3+ '~', optional info string.
//   Backtick info strings cannot contain '`'; tilde info strings may contain '~'.
// - Closing fence: 0-3 leading spaces, same fence char, length >= opening fence,
//   followed only by optional spaces/tabs to end of line.
// - An unclosed fence extends to the end of the text.
function stripFencedCodeBlocks(text) {
  const lines = String(text ?? '').split(/\r?\n/);
  const kept = [];
  let fenceChar = null;
  let fenceLen = 0;

  for (const line of lines) {
    if (fenceChar === null) {
      const open = line.match(/^ {0,3}(`{3,}|~{3,})(.*)$/);
      if (open) {
        const marker = open[1];
        const info = open[2];
        if (marker[0] === '~' || !info.includes('`')) {
          fenceChar = marker[0];
          fenceLen = marker.length;
          continue;
        }
      }
      kept.push(line);
    } else {
      const close = line.match(/^ {0,3}(`{3,}|~{3,})[ \t]*$/);
      if (close && close[1][0] === fenceChar && close[1].length >= fenceLen) {
        fenceChar = null;
        fenceLen = 0;
      }
    }
  }

  return kept.join('\n');
}

function visibleAdmissionBody(body) {
  return stripFencedCodeBlocks(String(body ?? '').replace(/<!--[\s\S]*?-->/g, ''));
}

module.exports = {
  stripFencedCodeBlocks,
  visibleAdmissionBody,
};
