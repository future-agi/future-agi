import { afterEach, describe, expect, it } from "vitest";
import selectedWords from "../selectedWords";

const lay = (html) => {
  document.body.innerHTML = `<div id="talk">${html}</div><p id="else">Else</p>`;
  return document.getElementById("talk");
};
const selectAll = (el) => {
  const selection = window.getSelection();
  selection.removeAllRanges();
  const range = document.createRange();
  range.selectNodeContents(el);
  selection.addRange(range);
  return selection;
};
const fold = (name, more = "") =>
  `<button ${more}>${name}<span class="skips">[…]\n</span></button>`;

afterEach(() => {
  window.getSelection().removeAllRanges();
  document.body.innerHTML = "";
});

describe("selectedWords", () => {
  it("takes the folded middle of a typed message in, with its own line breaks", () => {
    const talk = lay(
      `<div class="th"><b>1</b> 12:00 <button>Open trace</button></div>
       <span class="sr">User</span>
       <div class="bub">one\n\ntwo\n${fold("2 more lines")}<span hidden>three\nfour\n</span>five</div>`,
    );
    expect(selectedWords(selectAll(talk), talk)).toBe(
      "one\n\ntwo\nthree\nfour\nfive",
    );
  });

  it("takes in what a reply folded, code line by line, and no letters or heads", () => {
    const talk = lay(
      `<p>It broke<button class="fn">A</button> <b>here</b>:</p>
       <div class="md-code"><div class="md-codehead"><span>Python</span><button>Copy</button></div>
       <pre><span class="ln">a = 1</span>${fold("Lines 2 to 3", 'data-fold="k1"')}<span data-hide="k1" hidden><span class="ln">  b = 2</span><span class="ln">c = 3</span></span></pre></div>
       <table><tbody><tr><td>x</td><td>1</td></tr><tr><td>y</td><td>2</td></tr></tbody></table>
       <ul><li>first</li><li>second</li></ul>`,
    );
    expect(selectedWords(selectAll(talk), talk)).toBe(
      "It broke here:\n\na = 1\n  b = 2\nc = 3\nx\t1\ny\t2\nfirst\nsecond",
    );
  });

  it("leaves a sign where the words are not in the page", () => {
    const talk = lay(
      `<div class="bub">one\n${fold("90 more lines")}<span hidden>two</span></div>${fold("12 later turns")}<p>end</p>`,
    );
    expect(selectedWords(selectAll(talk), talk)).toBe("one\ntwo\n[…]\nend");
  });

  it("reads a reply that is folded whole as its source", () => {
    const talk = lay(
      `<div>${fold("Folded: Hello")}<div hidden># Hello\n\n- a\n- b</div></div>`,
    );
    expect(selectedWords(selectAll(talk), talk)).toBe("# Hello\n\n- a\n- b");
  });

  it("leaves it to the browser where nothing is folded, or the words are not the conversation's", () => {
    const talk = lay("<p>Plain words</p>");
    expect(selectedWords(selectAll(talk), talk)).toBeNull();
    expect(
      selectedWords(selectAll(document.getElementById("else")), talk),
    ).toBeNull();
    window.getSelection().removeAllRanges();
    expect(selectedWords(window.getSelection(), talk)).toBeNull();
  });
});
