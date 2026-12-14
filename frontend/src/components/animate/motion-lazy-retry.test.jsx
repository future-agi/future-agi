import React from "react";
import { m } from "framer-motion";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CHUNK_IMPORT_MAX_RETRIES } from "src/config/runtime_limits";
import { retryImport } from "src/utils/lazyWithRetry";

import { MotionLazy } from "./motion-lazy";

vi.mock("src/utils/lazyWithRetry", () => ({
  retryImport: vi.fn((importFn) => importFn()),
}));

afterEach(cleanup);

describe("MotionLazy feature loading", () => {
  it("loads animation features through the shared chunk retry", async () => {
    const onComplete = vi.fn();
    render(
      <MotionLazy>
        <m.div
          data-testid="animated"
          initial={{ opacity: 0.5 }}
          animate={{ opacity: 1 }}
          transition={{ duration: 0 }}
          onAnimationComplete={onComplete}
        >
          Animated content
        </m.div>
      </MotionLazy>,
    );

    await waitFor(() => expect(onComplete).toHaveBeenCalled());
    expect(screen.getByTestId("animated")).toHaveStyle({ opacity: "1" });
    expect(retryImport).toHaveBeenCalledWith(
      expect.any(Function),
      CHUNK_IMPORT_MAX_RETRIES,
    );

    const [importFeatures] = retryImport.mock.calls[0];
    const loaded = await importFeatures();
    expect(loaded.default).toBe((await import("./motion-features")).default);
  });
});
