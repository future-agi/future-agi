import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  accepted,
  begin,
  confirm,
  current,
  refused,
  subscribe,
} from "../reauthSignal";

const CLEAR = { needed: false, refusedWrites: 0 };
let leave;
let heard;
beforeEach(() => {
  heard = vi.fn();
  leave = subscribe(heard);
});
afterEach(() => leave());

describe("whether Omega wants a confirmation", () => {
  it("is known after a refusal and over after an accepted exchange", () => {
    refused(begin());
    expect(current()).toEqual({ needed: true, refusedWrites: 0 });
    accepted(begin());
    expect(current()).toEqual(CLEAR);
    expect(heard).toHaveBeenCalledTimes(2);
  });

  it("counts only what a person pressed, and tells nobody twice about a poll", () => {
    refused(begin());
    refused(begin());
    expect(heard).toHaveBeenCalledTimes(1);
    refused(begin(), { changes: true });
    refused(begin(), { changes: true });
    expect(current().refusedWrites).toBe(2);
  });

  it("is not wanted again because an older exchange was refused late", () => {
    const slow = begin();
    refused(begin());
    accepted(begin());
    refused(slow, { changes: true });
    expect(current()).toEqual(CLEAR);
  });

  it("is still wanted when an older exchange was accepted late", () => {
    const slow = begin();
    refused(begin());
    accepted(slow);
    expect(current().needed).toBe(true);
  });

  it("goes by the newest answer, in whatever order the older ones come", () => {
    const [first, second, third] = [begin(), begin(), begin()];
    refused(third);
    refused(first);
    accepted(second);
    expect(current().needed).toBe(true);
    const [fourth, fifth, sixth] = [begin(), begin(), begin()];
    accepted(sixth);
    accepted(fourth);
    refused(fifth);
    expect(current()).toEqual(CLEAR);
  });

  it("is over once the person confirmed, whatever was asked before", () => {
    const slow = begin();
    refused(begin());
    confirm();
    refused(slow);
    expect(current()).toEqual(CLEAR);
  });
});

describe("with nobody there to tell", () => {
  it("remembers nothing", () => {
    leave();
    refused(begin(), { changes: true });
    expect(current()).toEqual(CLEAR);
  });

  it("starts over, also for a refusal that was on its way when the page was left", () => {
    refused(begin(), { changes: true });
    const onItsWay = begin();
    leave();
    expect(current()).toEqual(CLEAR);
    leave = subscribe(heard);
    refused(onItsWay, { changes: true });
    expect(current()).toEqual(CLEAR);
    refused(begin());
    expect(current().needed).toBe(true);
  });

  it("goes on while one of two is still there", () => {
    const leaveToo = subscribe(vi.fn());
    refused(begin());
    leave();
    expect(current().needed).toBe(true);
    leaveToo();
    expect(current()).toEqual(CLEAR);
  });
});
