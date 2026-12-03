import { act, renderHook } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import useSourceConfirmationHold from "../sourceConfirmationHold";

// A list read started from a remembered project source waits here until
// project detail confirms that source (true), or until the grid releases it
// because the datasource was rebuilt or the grid unmounted (false).

const renderHold = (sourceConfirmed) =>
  renderHook(({ confirmed }) => useSourceConfirmationHold(confirmed), {
    initialProps: { confirmed: sourceConfirmed },
  });

const track = (hold) => {
  const outcome = vi.fn();
  hold.then(outcome);
  return outcome;
};

const flush = () => act(async () => {});

describe("useSourceConfirmationHold", () => {
  it("does not hold a read once the source is confirmed", () => {
    const { result } = renderHold(true);
    expect(result.current.waitForSourceConfirmation()).toBeUndefined();
    expect(result.current.hasHeldRequests()).toBe(false);
  });

  it("holds an unconfirmed read and resolves it once on confirmation", async () => {
    const { result, rerender } = renderHold(false);
    const hold = result.current.waitForSourceConfirmation();
    expect(hold).toBeInstanceOf(Promise);
    const outcome = track(hold);
    await flush();
    expect(outcome).not.toHaveBeenCalled();
    expect(result.current.hasHeldRequests()).toBe(true);

    rerender({ confirmed: true });
    await flush();
    expect(outcome).toHaveBeenCalledOnce();
    expect(outcome).toHaveBeenCalledWith(true);
    expect(result.current.hasHeldRequests()).toBe(false);
    expect(result.current.waitForSourceConfirmation()).toBeUndefined();
  });

  it("drops held reads on release", async () => {
    const { result, rerender } = renderHold(false);
    const first = track(result.current.waitForSourceConfirmation());
    const second = track(result.current.waitForSourceConfirmation());

    act(() => result.current.releaseHeldRequests());
    await flush();
    expect(first).toHaveBeenCalledWith(false);
    expect(second).toHaveBeenCalledWith(false);
    expect(result.current.hasHeldRequests()).toBe(false);

    // A later confirmation does not settle a released read again.
    rerender({ confirmed: true });
    await flush();
    expect(first).toHaveBeenCalledOnce();
    expect(second).toHaveBeenCalledOnce();
  });

  it("drops held reads on unmount", async () => {
    const { result, unmount } = renderHold(false);
    const outcome = track(result.current.waitForSourceConfirmation());

    unmount();
    await flush();
    expect(outcome).toHaveBeenCalledOnce();
    expect(outcome).toHaveBeenCalledWith(false);
  });

  it("drops a read whose response arrives after unmount", async () => {
    const { result, unmount } = renderHold(false);
    const { waitForSourceConfirmation, hasHeldRequests } = result.current;

    unmount();
    const outcome = track(waitForSourceConfirmation());
    await flush();
    expect(outcome).toHaveBeenCalledOnce();
    expect(outcome).toHaveBeenCalledWith(false);
    expect(hasHeldRequests()).toBe(false);
  });

  it("settles each read once across true, false, true", async () => {
    const { result, rerender } = renderHold(false);
    const early = track(result.current.waitForSourceConfirmation());

    rerender({ confirmed: true });
    await flush();
    expect(early).toHaveBeenCalledOnce();

    rerender({ confirmed: false });
    const late = track(result.current.waitForSourceConfirmation());
    await flush();
    expect(late).not.toHaveBeenCalled();

    rerender({ confirmed: true });
    await flush();
    expect(early).toHaveBeenCalledOnce();
    expect(late).toHaveBeenCalledOnce();
    expect(late).toHaveBeenCalledWith(true);
  });
});
