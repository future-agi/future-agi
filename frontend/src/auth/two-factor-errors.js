// Only a dead verification session should send the user back to log in.
// The backend says "Invalid or expired verification session." or "Invalid
// verification session." for that. "Invalid code. Please try again.",
// "Invalid or already used recovery code." and "WebAuthn challenge expired."
// are retryable on the two-factor screen.
export const isDeadTwoFactorSession = (error) =>
  /verification session/i.test(error?.error || "");
