import { paths } from "src/routes/paths";

const RESET_ROUTE = `${paths.auth.jwt.verify}/`;

// Take the path off the link rather than following it: it is built from the
// backend's APP_URL, which need not match the origin serving the app.
export const toResetPath = (resetLink) => {
  const start = resetLink?.indexOf(RESET_ROUTE) ?? -1;
  return start === -1 ? null : resetLink.slice(start);
};

// A self-hosted install without email answers 200 and says so in the message:
// nothing was sent, so callers must not report it as sent.
export const isResetMailUnavailable = (message) =>
  /not configured/i.test(message || "");
