import { describe, expect, it } from "vitest";
import { isCellControl } from "../rowClickGuard";

const cellWith = (html) => {
  const cell = document.createElement("div");
  cell.className = "ag-cell";
  cell.innerHTML = html;
  return cell;
};

describe("results grid row click", () => {
  it("leaves a seek on the audio waveform to the player", () => {
    const cell = cellWith(
      '<div class="audio-control-btn" data-audio-cell="paused"><svg><rect class="bar"></rect></svg></div>',
    );
    expect(isCellControl(cell.querySelector(".bar"))).toBe(true);
  });

  it("leaves buttons, links and chips alone", () => {
    const cell = cellWith(
      '<button><span class="i"></span></button><a href="#">x</a><div class="MuiChip-root"><span class="c"></span></div>',
    );
    expect(isCellControl(cell.querySelector(".i"))).toBe(true);
    expect(isCellControl(cell.querySelector("a"))).toBe(true);
    expect(isCellControl(cell.querySelector(".c"))).toBe(true);
  });

  it("opens the row from plain cell text", () => {
    const cell = cellWith("<span>Answer</span>");
    expect(isCellControl(cell.querySelector("span"))).toBe(false);
    expect(isCellControl(null)).toBe(false);
  });
});
