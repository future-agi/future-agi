import { beforeEach, describe, expect, it, vi } from "vitest";

const snack = vi.hoisted(() => vi.fn());
vi.mock("notistack", () => ({ enqueueSnackbar: snack }));

import { handleError } from "../queryErrorHandler";

beforeEach(() => snack.mockClear());

describe("handleError waitlisted", () => {
  it("does not toast a waitlisted 403", () => {
    handleError({
      statusCode: 403,
      code: "waitlisted",
      result: "You're on the early-access list.",
    });
    expect(snack).not.toHaveBeenCalled();
  });

  it("still toasts another 403 (parity)", () => {
    handleError({
      statusCode: 403,
      code: "permission_denied",
      result: "Forbidden",
    });
    expect(snack).toHaveBeenCalledTimes(1);
  });

  it("lets a read report only some of its failures itself", () => {
    const query = {
      options: { meta: { errorHandled: (e) => e.statusCode === 403 } },
    };
    handleError({ statusCode: 403, result: "Forbidden" }, query);
    expect(snack).not.toHaveBeenCalled();
    handleError({ statusCode: 500, result: "Down" }, query);
    expect(snack).toHaveBeenCalledTimes(1);
  });

  it("still toasts a non-403 error carrying the waitlisted code", () => {
    handleError({ statusCode: 400, code: "waitlisted", result: "Bad" });
    expect(snack).toHaveBeenCalledTimes(1);
  });
});
