// Walk finding (t38 staging): /config.js answered 502, so the runtime
// settings never loaded. The API address fell back to http://localhost:8000,
// every request went to the viewer's own computer, and
// /dashboard/evaluations stayed blank. localhost stays the default only in
// development, on a page served from this machine, or when /config.js
// loaded without an address (the OSS image's empty default). Otherwise the
// app shows a Retry screen.
import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import mainSource from "../../main.jsx?raw";
import { apiHostFor } from "src/config-global";
import RuntimeConfigMissing from "src/components/runtime-config-missing";

vi.mock("src/routes/paths", () => ({
  paths: { dashboard: { falconAI: "/dashboard/falcon-ai" } },
}));

const staging = {
  hostname: "app.staging.example.test",
  origin: "https://app.staging.example.test",
  dev: false,
};

describe("the API address when /config.js does not load", () => {
  it("never guesses localhost for a page served elsewhere", () => {
    expect(apiHostFor({ ...staging, runtime: undefined })).toEqual({
      host: "https://app.staging.example.test",
      missing: true,
    });
  });

  it("keeps localhost in development and on this machine", () => {
    expect(apiHostFor({ ...staging, runtime: undefined, dev: true })).toEqual({
      host: "http://localhost:8000",
      missing: false,
    });
    for (const hostname of ["localhost", "127.0.0.1", "[::1]"]) {
      expect(
        apiHostFor({
          runtime: undefined,
          hostname,
          origin: `http://${hostname}:3031`,
          dev: false,
        }),
      ).toEqual({ host: "http://localhost:8000", missing: false });
    }
  });

  it("keeps the loaded, build-time and mapped addresses", () => {
    // /config.js loaded with no address: the OSS image's default stays.
    expect(apiHostFor({ ...staging, runtime: {} })).toEqual({
      host: "http://localhost:8000",
      missing: false,
    });
    expect(
      apiHostFor({
        ...staging,
        runtime: { VITE_HOST_API: "https://api.staging.example.test" },
      }),
    ).toEqual({ host: "https://api.staging.example.test", missing: false });
    expect(
      apiHostFor({
        ...staging,
        runtime: undefined,
        buildHost: "https://api.build.example.test",
      }),
    ).toEqual({ host: "https://api.build.example.test", missing: false });
  });
});

describe("the Retry screen", () => {
  it("says the settings did not load and retries", () => {
    const onRetry = vi.fn();
    render(<RuntimeConfigMissing onRetry={onRetry} />);
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The app's settings did not load",
    );
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(onRetry).toHaveBeenCalledTimes(1);
  });

  it("removes the boot splash so the screen is seen", async () => {
    // index.html draws #boot-splash over #root until a SplashScreen or the
    // app releases it; without the app, this screen has to.
    const splash = document.createElement("div");
    splash.id = "boot-splash";
    document.body.appendChild(splash);
    render(<RuntimeConfigMissing onRetry={() => {}} />);
    await waitFor(() =>
      expect(document.getElementById("boot-splash")).toBeNull(),
    );
  });

  it("is what the app renders when the settings are missing", () => {
    expect(mainSource).toMatch(
      /RUNTIME_CONFIG_MISSING \? \(\s*<RuntimeConfigMissing \/>/,
    );
  });
});
