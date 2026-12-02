import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { cwd } from "node:process";
import { describe, expect, it } from "vitest";

// Source-text pins: these call sites sit inside route modules and views that
// are costly to mount, so removing one must fail here instead of passing
// silently.
const read = (path) => readFileSync(resolve(cwd(), path), "utf8");

const authRoutes = read("src/routes/sections/auth.jsx");
const loginView = read("src/sections/auth/jwt/jwt-login-view.jsx");
const registerView = read("src/sections/auth/jwt/jwt-register-view.jsx");
const deploymentMode = read("src/hooks/useDeploymentMode.js");

describe("boot-time auth chunk preload", () => {
  it("runs preloadAuthPage at module load, guarded for non-browser use", () => {
    expect(authRoutes).toContain("export function preloadAuthPage(");
    expect(authRoutes).toMatch(
      /if \(typeof window !== "undefined"\) preloadAuthPage\(\);/,
    );
  });

  it("preloads the login chunk on login and the register chunk on register", () => {
    expect(authRoutes).toMatch(
      /"\/auth\/jwt\/login"\)\s*\{\s*JwtLoginPage\.preload\(\{ countAsHover: false \}\);/,
    );
    expect(authRoutes).toMatch(
      /"\/auth\/jwt\/register"\)\s*\{\s*JwtRegisterPage\.preload\(\{ countAsHover: false \}\);/,
    );
    expect(authRoutes).toContain("preloadAuthHero(path);");
  });
});

describe("auth_page_timing wiring", () => {
  it("marks auth_chunk_loaded_ms when the login and register chunks load", () => {
    expect(authRoutes).toContain('markAuthTiming("auth_chunk_loaded_ms")');
    expect(authRoutes).toMatch(
      /import\("src\/pages\/auth\/jwt\/login"\)\.then\(markAuthChunkLoaded\)/,
    );
    expect(authRoutes).toMatch(
      /import\("src\/pages\/auth\/jwt\/register"\)\.then\(markAuthChunkLoaded\)/,
    );
  });

  it("marks deployment_info_ms in useDeploymentMode", () => {
    expect(deploymentMode).toContain('markAuthTiming("deployment_info_ms")');
  });

  it("reports the timing from the login and register views", () => {
    expect(loginView).toContain('reportAuthPageTiming("login")');
    expect(registerView).toContain('reportAuthPageTiming("register")');
  });
});
