import React from "react";
import { render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("swiper/react", () => ({
  Swiper: ({ children }) => <div className="swiper-wrapper">{children}</div>,
  SwiperSlide: ({ children }) => <div className="swiper-slide">{children}</div>,
}));
vi.mock("swiper/modules", () => ({ Pagination: {}, Autoplay: {} }));
vi.mock("swiper/css", () => ({}));
vi.mock("swiper/css/pagination", () => ({}));
vi.mock("swiper/css/navigation", () => ({}));

import MUIWithSwiper from "../Slider";
import { slides } from "../contant";
import { authHeroUrl, isAuthHeroPath, preloadAuthHero } from "../heroPreload";

describe("auth hero image", () => {
  it("makes the first slide the high-priority eager image", () => {
    const { container } = render(<MUIWithSwiper />);
    const images = container.querySelectorAll("img");
    expect(images).toHaveLength(slides.length);
    const [first, ...rest] = images;
    expect(first.getAttribute("src")).toBe("/assets/img_observe_auth.svg");
    expect(first.getAttribute("alt")).toBe("LLM Observability");
    expect(first.getAttribute("fetchpriority")).toBe("high");
    expect(first.getAttribute("loading")).toBe("eager");
    expect(first.getAttribute("decoding")).toBe("async");
    rest.forEach((img) => {
      expect(img.getAttribute("fetchpriority")).toBeNull();
      expect(img.getAttribute("loading")).toBeNull();
    });
  });
});

describe("preloadAuthHero", () => {
  afterEach(() => {
    document.head
      .querySelectorAll('link[rel="preload"]')
      .forEach((link) => link.remove());
    document.body.removeAttribute("data-theme");
  });

  const preloads = () => document.head.querySelectorAll('link[rel="preload"]');

  it.each(["/auth/jwt/login", "/auth/jwt/register", "/auth/jwt/login/"])(
    "adds a high-priority image preload on %s",
    (path) => {
      preloadAuthHero(path);
      expect(preloads()).toHaveLength(1);
      const [link] = preloads();
      expect(link.getAttribute("as")).toBe("image");
      expect(link.getAttribute("href")).toBe("/assets/img_observe_auth.svg");
      expect(link.getAttribute("fetchpriority")).toBe("high");
    },
  );

  it.each([
    "/",
    "/dashboard/develop",
    "/auth/jwt/forget-password",
    "/auth/jwt/invitation/accept/u/t",
    "/mcp/authorize",
  ])("adds nothing on %s", (path) => {
    expect(isAuthHeroPath(path)).toBe(false);
    expect(preloadAuthHero(path)).toBeNull();
    expect(preloads()).toHaveLength(0);
  });

  it("does not add the same preload twice", () => {
    preloadAuthHero("/auth/jwt/login");
    preloadAuthHero("/auth/jwt/register");
    expect(preloads()).toHaveLength(1);
  });

  it("preloads the dark illustration when the page boots dark", () => {
    document.body.setAttribute("data-theme", "dark");
    expect(authHeroUrl()).toBe("/assets/img_observe_auth_dark.png");
    preloadAuthHero("/auth/jwt/login");
    expect(preloads()[0].getAttribute("href")).toBe(
      "/assets/img_observe_auth_dark.png",
    );
  });
});
