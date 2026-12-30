/* eslint-disable react/prop-types */
/* eslint-disable react-refresh/only-export-components */
import React, { useEffect, useId, useRef, useState } from "react";
import { REPLAY_BLOCK_CLASS } from "src/utils/sessionReplayPolicy";
import { createPortal } from "react-dom";
import { Controller, useFormContext } from "react-hook-form";
import { RouterLink } from "src/routes/components";

// ---------------------------------------------------------------- icons
const sv = (size, children, extra = {}) => (
  <svg
    width={size}
    height={size}
    viewBox="0 0 24 24"
    fill="none"
    stroke="currentColor"
    strokeWidth="1.6"
    strokeLinecap="round"
    strokeLinejoin="round"
    aria-hidden="true"
    {...extra}
  >
    {children}
  </svg>
);

export const Ic = {
  // A bundled file: brand colours stay out of the code, and the logo shows
  // straight away, offline and on self-hosted installs too.
  google: (s = 16) => (
    <img src="/assets/icons/auth/google-logo.svg" width={s} height={s} alt="" />
  ),
  github: (s = 16) => (
    <svg
      width={s}
      height={s}
      viewBox="0 0 16 16"
      fill="currentColor"
      aria-hidden="true"
    >
      <path d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.013 8.013 0 0 0 16 8c0-4.42-3.58-8-8-8z" />
    </svg>
  ),
  sso: (s = 16) =>
    sv(
      s,
      <>
        <rect x="4" y="3" width="16" height="18" rx="2" />
        <path d="M9 7h1M14 7h1M9 11h1M14 11h1M10 21v-4h4v4" />
      </>,
    ),
  key: (s = 16) =>
    sv(
      s,
      <>
        <circle cx="8" cy="15" r="4" />
        <path d="m10.8 12.2 8.7-8.7M17 6l2.5 2.5M14.5 8.5 17 11" />
      </>,
    ),
  eye: (s = 16) =>
    sv(
      s,
      <>
        <path d="M2 12s3.6-7 10-7 10 7 10 7-3.6 7-10 7S2 12 2 12z" />
        <circle cx="12" cy="12" r="3" />
      </>,
    ),
  eyeOff: (s = 16) =>
    sv(
      s,
      <>
        <path d="M3 3l18 18M10.6 5.1A10 10 0 0 1 12 5c6.4 0 10 7 10 7a17 17 0 0 1-3.2 4.1M6.6 6.6A17 17 0 0 0 2 12s3.6 7 10 7a9.700 9.700 0 0 0 5.4-1.6" />
        <path d="M9.9 9.9a3 3 0 0 0 4.2 4.2" />
      </>,
    ),
  chev: (s = 14) => sv(s, <path d="m6 9 6 6 6-6" />, { strokeWidth: 1.8 }),
  arrow: (s = 14) =>
    sv(s, <path d="M5 12h14M13 6l6 6-6 6" />, { strokeWidth: 1.8 }),
  globe: (s = 14) =>
    sv(
      s,
      <>
        <circle cx="12" cy="12" r="9" />
        <path d="M3 12h18M12 3c2.5 2.7 3.8 5.7 3.8 9s-1.3 6.3-3.8 9c-2.5-2.7-3.8-5.7-3.8-9S9.5 5.7 12 3z" />
      </>,
    ),
  tick: (s = 10) => sv(s, <path d="m5 12 5 5L20 7" />, { strokeWidth: 3.5 }),
  mail: (s = 20) =>
    sv(
      s,
      <>
        <rect x="3" y="5" width="18" height="14" rx="2" />
        <path d="m3 7 9 6 9-6" />
      </>,
    ),
  back: (s = 14) =>
    sv(s, <path d="M19 12H5M11 6l-6 6 6 6" />, { strokeWidth: 1.8 }),
  alert: (s = 16) =>
    sv(
      s,
      <>
        <circle cx="12" cy="12" r="9" />
        <path d="M12 7.5v5.5M12 16.5h.01" />
      </>,
      { strokeWidth: 1.8 },
    ),
  shield: (s = 20) =>
    sv(
      s,
      <>
        <path d="M12 3 5 6v5c0 4.4 3 8.3 7 10 4-1.7 7-5.6 7-10V6l-7-3z" />
        <path d="m9 12 2 2 4-4" />
      </>,
    ),
  lock: (s = 20) =>
    sv(
      s,
      <>
        <rect x="5" y="11" width="14" height="10" rx="2" />
        <path d="M8 11V8a4 4 0 0 1 8 0v3" />
      </>,
    ),
  clock: (s = 20) =>
    sv(
      s,
      <>
        <circle cx="12" cy="12" r="9" />
        <path d="M12 7v5l3 2" />
      </>,
    ),
  userOff: (s = 20) =>
    sv(
      s,
      <>
        <circle cx="10" cy="8" r="4" />
        <path d="M3 20c.8-3.6 3.6-6 7-6 1.4 0 2.7.4 3.8 1.1M16 16l5 5M21 16l-5 5" />
      </>,
    ),
  users: (s = 20) =>
    sv(
      s,
      <>
        <circle cx="9" cy="8" r="3.5" />
        <path d="M2.5 20c.8-3.5 3.4-5.5 6.5-5.5s5.7 2 6.5 5.5M16 4.5a3.5 3.5 0 0 1 0 7M18.5 14.8c1.6.8 2.7 2.6 3 5.2" />
      </>,
    ),
  link: (s = 20) =>
    sv(
      s,
      <>
        <path d="M9 15l6-6M10 6l1-1a4.200 4.200 0 0 1 6 6l-1 1M14 18l-1 1a4.200 4.200 0 0 1-6-6l1-1" />
      </>,
    ),
  trash: (s = 14) => sv(s, <path d="M4 7h16M9 7V4h6v3M6 7l1 13h10l1-13" />),
  refresh: (s = 14) =>
    sv(
      s,
      <path d="M20 11a8 8 0 0 0-14.9-3.5M4 4v4h4M4 13a8 8 0 0 0 14.9 3.5M20 20v-4h-4" />,
      { strokeWidth: 1.8 },
    ),
  server: (s = 14) =>
    sv(
      s,
      <>
        <rect x="4" y="4" width="16" height="7" rx="1.5" />
        <rect x="4" y="13" width="16" height="7" rx="1.5" />
        <path d="M8 7.5h.01M8 16.5h.01" />
      </>,
    ),
  ok: (s = 16) => (
    <svg
      width={s}
      height={s}
      viewBox="0 0 24 24"
      fill="currentColor"
      aria-hidden="true"
    >
      <path d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm-1.2 14.2-4-4 1.4-1.4 2.6 2.6 5.6-5.6 1.4 1.4-7 7z" />
    </svg>
  ),
  bad: (s = 16) => (
    <svg
      width={s}
      height={s}
      viewBox="0 0 24 24"
      fill="currentColor"
      aria-hidden="true"
    >
      <path d="M12 2a10 10 0 1 0 0 20 10 10 0 0 0 0-20zm3.5 12.1-1.4 1.4L12 13.4l-2.1 2.1-1.4-1.4 2.1-2.1-2.1-2.1 1.4-1.4 2.1 2.1 2.1-2.1 1.4 1.4-2.1 2.1 2.1 2.1z" />
    </svg>
  ),
  warn: (s = 16) => (
    <svg
      width={s}
      height={s}
      viewBox="0 0 24 24"
      fill="currentColor"
      aria-hidden="true"
    >
      <path d="M12 3 1.5 21h21L12 3zm1 15h-2v-2h2v2zm0-4h-2v-4h2v4z" />
    </svg>
  ),
  rocket: (s = 16) =>
    sv(
      s,
      <>
        <path d="M12 15c4-2 7-6 7-11-5 0-9 3-11 7l4 4z" />
        <path d="M8 11 5 12l-2 3 4 1M13 16l-1 3-3 2-1-4" />
      </>,
    ),
  flask: (s = 16) =>
    sv(
      s,
      <>
        <path d="M9 3h6M10 3v6l-5 9a2 2 0 0 0 1.8 3h10.4A2 2 0 0 0 19 18l-5-9V3" />
        <path d="M7.5 15h9" />
      </>,
    ),
  user: (s = 14) =>
    sv(
      s,
      <>
        <circle cx="12" cy="8" r="4" />
        <path d="M4 21c1-4 4-6 8-6s7 2 8 6" />
      </>,
    ),
  code: (s = 14) =>
    sv(
      s,
      <>
        <rect x="3" y="4" width="18" height="16" rx="2" />
        <path d="m9 10-2 2 2 2M15 10l2 2-2 2" />
      </>,
    ),
};

// ---------------------------------------------------------------- text
export function Head({ title, sub, center = false, as = "h1" }) {
  const H = as;
  return (
    <div className={center ? "sg-center" : undefined}>
      <H className="sg-title">{title}</H>
      {sub ? <div className="sg-sub">{sub}</div> : null}
    </div>
  );
}

export function Tile({ children }) {
  return <div className="sg-tile">{children}</div>;
}

export function Alert({ kind = "bad", children, role }) {
  const icon = kind === "ok" ? Ic.tick(14) : Ic.alert(16);
  return (
    <div
      className={`sg-alert ${kind === "bad" ? "" : kind}`}
      role={role || (kind === "bad" || kind === "warn" ? "alert" : "status")}
    >
      {icon}
      <span>{children}</span>
    </div>
  );
}

// With `to`, renders a real link (open in new tab, link semantics);
// `onClick` still runs first for any clean-up.
export function BackLink({ children, onClick, to }) {
  if (to) {
    return (
      <RouterLink href={to} className="sg-back" onClick={onClick}>
        {Ic.back(14)}
        {children}
      </RouterLink>
    );
  }
  return (
    <button type="button" className="sg-back" onClick={onClick}>
      {Ic.back(14)}
      {children}
    </button>
  );
}

export function LinkBtn({
  children,
  onClick,
  disabled,
  to,
  type = "button",
  ...rest
}) {
  if (to) {
    return (
      <RouterLink href={to} className="sg-link" onClick={onClick} {...rest}>
        {children}
      </RouterLink>
    );
  }
  return (
    <button
      type={type}
      className="sg-link"
      onClick={onClick}
      disabled={disabled}
      {...rest}
    >
      {children}
    </button>
  );
}

export function Or({ label = "or" }) {
  return <div className="sg-or">{label}</div>;
}

export function Dots({ n, at }) {
  return (
    <div className="sg-dots" role="img" aria-label={`Step ${at + 1} of ${n}`}>
      {Array.from({ length: n }, (_, i) => (
        <i key={i} className={i === at ? "on" : i < at ? "done" : ""} />
      ))}
    </div>
  );
}

export function Wait({ title, sub, icon }) {
  return (
    <div className="sg-wait" role="status" aria-live="polite">
      {icon || <span className="sg-spin" />}
      <div className="sg-title">{title}</div>
      {sub ? <div className="sg-sub">{sub}</div> : null}
    </div>
  );
}

// Inline `code` spans, as in the pre-flight fixes and next steps.
export function InlineCode({ text }) {
  return String(text)
    .split("`")
    .map((part, i) =>
      i % 2 === 1 ? (
        <code key={`${i}:${part}`} className="sg-codei">
          {part}
        </code>
      ) : (
        <React.Fragment key={`${i}:${part}`}>{part}</React.Fragment>
      ),
    );
}

// ---------------------------------------------------------------- buttons
export function Button({
  variant = "primary",
  busy = false,
  busyLabel,
  children,
  type = "button",
  disabled,
  className = "",
  ...rest
}) {
  return (
    <button
      type={type}
      className={`sg-btn ${variant} ${busy ? "busy" : ""} ${className}`}
      disabled={disabled || busy}
      aria-busy={busy || undefined}
      {...rest}
    >
      {busy && <span className="sg-mini" />}
      {busy && busyLabel ? busyLabel : children}
    </button>
  );
}

export function Provider({
  icon,
  label,
  last,
  lastLabel = "Last used",
  onClick,
  busy,
  disabled,
  ariaLabel,
}) {
  return (
    <button
      type="button"
      className={`sg-btn secondary ${last ? "last" : ""}`}
      onClick={onClick}
      disabled={busy || disabled}
      aria-busy={busy || undefined}
      aria-label={`${ariaLabel || label}${last ? ` (${lastLabel.toLowerCase()})` : ""}`}
    >
      {busy ? <span className="sg-mini" /> : icon}
      {label}
      {last && <span className="sg-last">{lastLabel}</span>}
    </button>
  );
}

// ---------------------------------------------------------------- fields
export function Field({
  label,
  aside,
  error,
  invalid = false,
  help,
  eye = false,
  showPasswordLabel = "Show password",
  hidePasswordLabel = "Hide password",
  readOnly = false,
  dim = false,
  type = "text",
  inputRef,
  trailing,
  id: idProp,
  ...inputProps
}) {
  const auto = useId();
  const id = idProp || auto;
  const [shown, setShown] = useState(false);
  const isPasswordField = Boolean(eye || type === "password");
  const realType = eye ? (shown ? "text" : "password") : type;
  const { className: inputClassName, ...restInputProps } = inputProps;
  const resolvedInputClassName = isPasswordField
    ? [inputClassName, REPLAY_BLOCK_CLASS].filter(Boolean).join(" ")
    : inputClassName;
  const msgId = `${id}-msg`;
  return (
    <div className="sg-field">
      {(label || aside) && (
        <div className="sg-label">
          <label htmlFor={id}>{label}</label>
          {aside}
        </div>
      )}
      <div
        className={`sg-input ${error || invalid ? "err" : ""} ${readOnly ? "ro" : ""} ${dim ? "dim" : ""}`}
      >
        <input
          id={id}
          ref={inputRef}
          type={realType}
          readOnly={readOnly}
          aria-invalid={error || invalid ? true : undefined}
          aria-describedby={error || help ? msgId : undefined}
          data-sentry-mask={isPasswordField ? "" : undefined}
          className={resolvedInputClassName}
          {...restInputProps}
        />
        {readOnly && Ic.lock(14)}
        {trailing}
        {eye && (
          <button
            type="button"
            className="sg-eye"
            onClick={() => setShown((v) => !v)}
            aria-label={shown ? hidePasswordLabel : showPasswordLabel}
          >
            {shown ? Ic.eyeOff(16) : Ic.eye(16)}
          </button>
        )}
      </div>
      {error ? (
        <div id={msgId} className="sg-help err">
          {error}
        </div>
      ) : help ? (
        <div id={msgId} className="sg-help">
          {help}
        </div>
      ) : null}
    </div>
  );
}

// react-hook-form bound field. Uses `control` when given, else the form context.
export function RHFField({
  name,
  control,
  onChange: onChangeExtra,
  error: errorOverride,
  ...rest
}) {
  const ctx = useFormContext();
  return (
    <Controller
      name={name}
      control={control || ctx?.control}
      render={({ field, fieldState: { error } }) => (
        <Field
          {...rest}
          name={field.name}
          value={field.value ?? ""}
          inputRef={field.ref}
          onBlur={field.onBlur}
          onChange={(e) => {
            field.onChange(e);
            onChangeExtra?.(e);
          }}
          error={errorOverride || error?.message}
        />
      )}
    />
  );
}

// Counts code points, like the backend's len(), so emoji count as one.
const codePoints = (s) => Array.from(s ?? "");

// A textarea with a live "n/max" counter. `onChange` receives the string,
// cut at `maxChars` code points (no maxLength: it counts UTF-16 units).
export function TextArea({
  label,
  hint,
  error,
  maxChars,
  value = "",
  onChange,
  rows = 4,
  id: idProp,
  inputRef,
  ...rest
}) {
  const auto = useId();
  const id = idProp || auto;
  const msgId = `${id}-msg`;
  return (
    <div className="sg-field">
      <div className="sg-label">
        <label htmlFor={id}>{label}</label>
        {maxChars ? (
          <span className="sg-count" aria-live="polite">
            {codePoints(value).length}/{maxChars}
          </span>
        ) : null}
      </div>
      <div className={`sg-input area ${error ? "err" : ""}`}>
        <textarea
          id={id}
          ref={inputRef}
          rows={rows}
          value={value}
          aria-invalid={error ? true : undefined}
          aria-describedby={error || hint ? msgId : undefined}
          onChange={(e) => {
            const next = e.target.value;
            onChange?.(
              maxChars ? codePoints(next).slice(0, maxChars).join("") : next,
            );
          }}
          {...rest}
        />
      </div>
      {error ? (
        <div id={msgId} className="sg-help err">
          {error}
        </div>
      ) : hint ? (
        <div id={msgId} className="sg-help">
          {hint}
        </div>
      ) : null}
    </div>
  );
}

export function RHFTextArea({ name, control, ...rest }) {
  const ctx = useFormContext();
  return (
    <Controller
      name={name}
      control={control || ctx?.control}
      render={({ field, fieldState: { error } }) => (
        <TextArea
          {...rest}
          name={field.name}
          value={field.value ?? ""}
          inputRef={field.ref}
          onBlur={field.onBlur}
          onChange={field.onChange}
          error={error?.message}
        />
      )}
    />
  );
}

export function RHFCheck({ name, control, label }) {
  const ctx = useFormContext();
  return (
    <Controller
      name={name}
      control={control || ctx?.control}
      render={({ field }) => (
        <label className="sg-check">
          <input
            type="checkbox"
            name={field.name}
            checked={!!field.value}
            onChange={(e) => field.onChange(e.target.checked)}
          />
          <span className="sg-box">{Ic.tick(9)}</span>
          {label}
        </label>
      )}
    />
  );
}

// Six boxes over one real input, so typing, pasting and one-time-code autofill work.
export function CodeBoxes({
  value,
  onChange,
  error,
  dim,
  autoFocus,
  label = "Authentication code",
}) {
  const [focused, setFocused] = useState(false);
  const digits = value.split("");
  return (
    <div className={`sg-code ${error ? "err" : ""} ${dim ? "dim" : ""}`}>
      {Array.from({ length: 6 }, (_, i) => (
        <span
          key={i}
          className={focused && i === Math.min(value.length, 5) ? "on" : ""}
        >
          {digits[i] || ""}
        </span>
      ))}
      <input
        name="totp-code"
        aria-label={label}
        inputMode="numeric"
        autoComplete="one-time-code"
        maxLength={6}
        value={value}
        autoFocus={autoFocus}
        readOnly={dim}
        aria-busy={dim || undefined}
        onFocus={() => setFocused(true)}
        onBlur={() => setFocused(false)}
        onChange={(e) =>
          onChange(e.target.value.replace(/\D/g, "").slice(0, 6))
        }
      />
    </div>
  );
}

// Where a Select's menu goes for its field's current position (fixed
// coordinates); null once the field is off screen. Opens upward when there
// isn't room below.
const menuPlace = (el, count) => {
  const r = el?.getBoundingClientRect();
  if (!r) return null;
  if (r.bottom < 0 || r.top > window.innerHeight) return null;
  const height = Math.min(260, count * 32 + 10);
  const below = window.innerHeight - r.bottom - 8;
  const up = below < height && r.top > below;
  return {
    left: r.left,
    width: r.width,
    ...(up
      ? { bottom: window.innerHeight - r.top + 4 }
      : { top: r.bottom + 4 }),
  };
};

// A small listbox: data region and member roles.
export function Select({
  label,
  value,
  options,
  onChange,
  disabled,
  ariaLabel,
  icon,
}) {
  const [open, setOpen] = useState(false);
  const [hl, setHl] = useState(-1);
  // The menu is rendered on document.body (position: fixed), outside the
  // card. Inside the card, the card's blur or entrance transform would become
  // the box that "fixed" is measured from and shift the menu, and a scrolling
  // parent such as the invite list would clip it. Opens upward when there's
  // no room below.
  const [place, setPlace] = useState(null);
  const wrap = useRef(null);
  const trigger = useRef(null);
  const menu = useRef(null);
  const id = useId();
  const current = options.find((o) => o.value === value);

  useEffect(() => {
    if (!open) return undefined;
    const inside = (t) =>
      t instanceof Node &&
      (wrap.current?.contains(t) || menu.current?.contains(t));
    const close = (e) => {
      if (!inside(e.target)) setOpen(false);
    };
    // A scroll or resize moves the field, so the menu follows it, and closes
    // only once the field has left the screen. (Closing on every scroll
    // also closed it on the browser's own scroll adjustments while the page
    // settles after load.) Scrolling the menu's own list is ignored.
    const follow = (e) => {
      if (e?.target instanceof Node && menu.current?.contains(e.target)) return;
      const next = menuPlace(trigger.current, options.length);
      if (next) setPlace(next);
      else setOpen(false);
    };
    document.addEventListener("mousedown", close);
    window.addEventListener("resize", follow);
    window.addEventListener("scroll", follow);
    document.addEventListener("scroll", follow, true);
    return () => {
      document.removeEventListener("mousedown", close);
      window.removeEventListener("resize", follow);
      window.removeEventListener("scroll", follow);
      document.removeEventListener("scroll", follow, true);
    };
  }, [open, options.length]);

  const openMenu = () => {
    setPlace(menuPlace(trigger.current, options.length));
    setOpen(true);
  };

  const toggle = () => {
    setHl(options.findIndex((o) => o.value === value));
    if (open) setOpen(false);
    else openMenu();
  };

  const pick = (o) => {
    setOpen(false);
    onChange?.(o.value);
  };
  const onKey = (e) => {
    if (e.key === "Escape") return setOpen(false);
    // Moving focus away closes the menu, like a native select.
    if (e.key === "Tab") return setOpen(false);
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault();
      if (!open) return openMenu();
      const d = e.key === "ArrowDown" ? 1 : -1;
      return setHl((h) => (h + d + options.length) % options.length);
    }
    if ((e.key === "Enter" || e.key === " ") && open && hl >= 0) {
      e.preventDefault();
      pick(options[hl]);
    }
    return undefined;
  };

  return (
    <div className="sg-field" ref={wrap}>
      {label && (
        // A real <label>: clicking it opens the menu, and it names the field.
        <label className="sg-label" id={`${id}-l`} htmlFor={`${id}-trigger`}>
          {label}
        </label>
      )}
      <button
        type="button"
        id={`${id}-trigger`}
        className="sg-input sg-select"
        role="combobox"
        aria-haspopup="listbox"
        aria-expanded={open}
        aria-controls={open ? `${id}-menu` : undefined}
        aria-activedescendant={open && hl >= 0 ? `${id}-o${hl}` : undefined}
        aria-labelledby={label ? `${id}-l` : undefined}
        aria-label={label ? undefined : ariaLabel}
        disabled={disabled}
        ref={trigger}
        // Opens on press, like the product's MUI select did; the click that
        // follows a press is ignored. Keyboard Enter and Space fire a click
        // with no press (detail 0), which toggles.
        onMouseDown={(e) => {
          if (e.button !== 0) return;
          toggle();
        }}
        onClick={(e) => {
          if (e.detail === 0) toggle();
        }}
        onKeyDown={onKey}
      >
        {icon}
        <span className="grow">{current?.label ?? value}</span>
        {!disabled && Ic.chev(14)}
      </button>
      {open &&
        createPortal(
          <div className="sg-layer">
            <div
              className="sg-menu"
              role="listbox"
              id={`${id}-menu`}
              ref={menu}
              aria-label={label || ariaLabel}
              style={{ ...place, minWidth: Math.max(180, place?.width ?? 0) }}
            >
              {options.map((o, i) => (
                <button
                  type="button"
                  role="option"
                  id={`${id}-o${i}`}
                  tabIndex={-1}
                  aria-selected={o.value === value}
                  key={o.value}
                  className={`sg-menu-i ${o.value === value ? "on" : ""} ${i === hl ? "hl" : ""}`}
                  onMouseEnter={() => setHl(i)}
                  onClick={() => pick(o)}
                >
                  {o.label}
                  {o.value === value && Ic.tick(10)}
                </button>
              ))}
            </div>
          </div>,
          document.body,
        )}
    </div>
  );
}

// Single-select chips: a native radio group, so arrow keys and the
// radiogroup role work as in the role step. `onChange` receives the value.
export function ChipGroup({
  label,
  name,
  options,
  value,
  onChange,
  onBlur,
  error,
  id: idProp,
  inputRef,
}) {
  const auto = useId();
  const id = idProp || auto;
  const msgId = `${id}-msg`;
  return (
    <div className="sg-field">
      {label && (
        <div className="sg-label" id={`${id}-l`}>
          {label}
        </div>
      )}
      <div
        className="sg-chips"
        role="radiogroup"
        aria-labelledby={label ? `${id}-l` : undefined}
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? msgId : undefined}
      >
        {options.map((o, i) => (
          <label
            key={o.value}
            className={`sg-chip ${o.value === value ? "on" : ""}`}
          >
            <input
              type="radio"
              name={name || id}
              value={o.value}
              checked={o.value === value}
              ref={i === 0 ? inputRef : undefined}
              onChange={() => onChange?.(o.value)}
              onBlur={onBlur}
            />
            {o.label}
          </label>
        ))}
      </div>
      {error ? (
        <div id={msgId} className="sg-help err">
          {error}
        </div>
      ) : null}
    </div>
  );
}

export function RHFChipGroup({ name, control, ...rest }) {
  const ctx = useFormContext();
  return (
    <Controller
      name={name}
      control={control || ctx?.control}
      render={({ field, fieldState: { error } }) => (
        <ChipGroup
          {...rest}
          name={field.name}
          value={field.value}
          inputRef={field.ref}
          onBlur={field.onBlur}
          onChange={field.onChange}
          error={error?.message}
        />
      )}
    />
  );
}
