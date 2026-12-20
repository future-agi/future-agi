import { describe, expect, it } from "vitest";
import { endpoints } from "src/utils/axios";
import { absentTemplates } from "src/launch/absentPathGuard";

// The remote scorer editor, Test panel and Score-run dialog read these
// entries; the backend serves and publishes each route.
describe("remote scorer routes", () => {
  const w7 = endpoints.develop.w7;

  it("has an entry for every served remote scorer route", () => {
    expect(w7.createRemote).toBe("/model-hub/eval-templates/create-remote/");
    expect(w7.remote("t-1")).toBe("/model-hub/eval-templates/t-1/remote/");
    expect(w7.remoteTest).toBe("/model-hub/eval-templates/remote/test/");
    expect(w7.remoteScoreRun("t-1")).toBe(
      "/model-hub/eval-templates/t-1/remote/score-run/",
    );
    expect(w7.remoteJob("j-1")).toBe(
      "/model-hub/eval-templates/remote/jobs/j-1/",
    );
  });

  it("keeps the routes refused in a launch build until a walk claims them", () => {
    const absent = absentTemplates();
    for (const path of [
      "/model-hub/eval-templates/create-remote/",
      "/model-hub/eval-templates/{template_id}/remote/",
      "/model-hub/eval-templates/remote/test/",
      "/model-hub/eval-templates/{template_id}/remote/score-run/",
      "/model-hub/eval-templates/remote/jobs/{job_id}/",
    ])
      expect(absent, path).toContain(path);
  });
});
