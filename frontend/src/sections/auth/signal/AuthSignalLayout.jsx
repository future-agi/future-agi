import React, { useContext, useEffect, useRef } from "react";
import { QueryClientContext } from "@tanstack/react-query";
import PropTypes from "prop-types";
import LanguagePopover from "src/layouts/common/language-popover";
import { useAuthTranslate } from "src/locales/use-locales";
import useSignalCanvas from "./use-signal-canvas";
import "./signal.css";

const SITE_LINKS = [
  { label: "Home", href: "https://futureagi.com" },
  { label: "Docs", href: "https://docs.futureagi.com" },
  { label: "Blog", href: "https://futureagi.com/blogs" },
  { label: "Pricing", href: "https://futureagi.com/pricing" },
  { label: "GitHub", href: "https://github.com/future-agi/future-agi" },
];
const SELF_HOSTED_LINKS = ["Docs", "GitHub"];

export function SignalBrand() {
  return (
    <span className="sg-brand" aria-label="Future AGI">
      <span className="sg-mark" />
      <span className="sg-wordmark" />
    </span>
  );
}

// Full-screen Signal drawing, top bar with the site links, the card slot and
// the Terms line at the bottom left. `stepKey` replays the card's entrance
// when the content inside it changes.
export default function AuthSignalLayout({
  mode = "login",
  legal = false,
  wide = false,
  selfHosted,
  stepKey,
  showLanguageSwitcher = false,
  children,
}) {
  const { t, currentLang, dir } = useAuthTranslate();
  const htmlLang = currentLang.value === "cn" ? "zh" : currentLang.value;
  const canvasRef = useSignalCanvas(mode);
  const bodyRef = useRef(null);
  const firstStep = useRef(true);

  // Replays the card's entrance when the step changes, without remounting
  // the content (a remount would drop form state between steps).
  useEffect(() => {
    if (firstStep.current) {
      firstStep.current = false;
      return;
    }
    const el = bodyRef.current;
    if (!el?.animate) return;
    if (window.matchMedia?.("(prefers-reduced-motion: reduce)").matches) return;
    el.animate(
      [
        { opacity: 0, transform: "translateY(6px)" },
        { opacity: 1, transform: "none" },
      ],
      { duration: 320, easing: "cubic-bezier(0.3, 0.8, 0.6, 1)" },
    );
  }, [stepKey]);
  // The router loads deployment info before any page renders, so the cached
  // answer is enough here (and pages rendered without a query client still work).
  const queryClient = useContext(QueryClientContext);
  const deployMode = queryClient?.getQueryData(["deployment-info"])?.data
    ?.result?.mode;
  const isSelfHosted = selfHosted ?? deployMode === "oss";
  const links = isSelfHosted
    ? SITE_LINKS.filter((l) => SELF_HOSTED_LINKS.includes(l.label))
    : SITE_LINKS;

  return (
    <div
      className="sg"
      data-mode={mode}
      lang={showLanguageSwitcher ? htmlLang : undefined}
      dir={showLanguageSwitcher ? dir : undefined}
    >
      <canvas ref={canvasRef} className="sg-canvas" aria-hidden="true" />
      <header className="sg-top">
        <a href="https://futureagi.com" aria-label="Future AGI home">
          <SignalBrand />
        </a>
        <div className="sg-top-right">
          <nav className="sg-nav" aria-label="Future AGI">
            {links.map((l) => (
              <a
                key={l.label}
                href={l.href}
                target="_blank"
                rel="noopener noreferrer"
              >
                {l.label}
              </a>
            ))}
          </nav>
          {showLanguageSwitcher && <LanguagePopover />}
        </div>
      </header>
      <main className={`sg-stage ${legal ? "with-legal" : ""}`}>
        <section className={`sg-card ${wide ? "wide" : ""}`}>
          <div className="sg-body" ref={bodyRef}>
            {children}
          </div>
        </section>
      </main>
      {legal && (
        <p className="sg-legal">
          {showLanguageSwitcher
            ? t("auth.legalPrefix", {
                defaultValue: "By continuing, you agree to the",
              })
            : "By continuing, you agree to the"}{" "}
          <a
            href="https://futureagi.com/terms"
            target="_blank"
            rel="noopener noreferrer"
          >
            {showLanguageSwitcher
              ? t("auth.termsOfService", { defaultValue: "Terms of Service" })
              : "Terms of Service"}
          </a>{" "}
          {showLanguageSwitcher
            ? t("auth.legalAnd", { defaultValue: "and" })
            : "and"}{" "}
          <a
            href="https://futureagi.com/privacy"
            target="_blank"
            rel="noopener noreferrer"
          >
            {showLanguageSwitcher
              ? t("auth.privacyPolicy", { defaultValue: "Privacy Policy" })
              : "Privacy Policy"}
          </a>
          .
        </p>
      )}
    </div>
  );
}

AuthSignalLayout.propTypes = {
  mode: PropTypes.oneOf(["login", "signup"]),
  legal: PropTypes.bool,
  wide: PropTypes.bool,
  selfHosted: PropTypes.bool,
  stepKey: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  showLanguageSwitcher: PropTypes.bool,
  children: PropTypes.node,
};
