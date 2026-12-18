import { SS_KEY_TWO_FA_CHALLENGE } from "src/utils/sessionKeys";

// The one writer, reader and clear of the pending second-factor challenge.
// Kept free of React so the entry-module SSO bootstrap can import it.

export function storeTwoFactorChallenge({ challengeToken, methods }) {
  sessionStorage.setItem(
    SS_KEY_TWO_FA_CHALLENGE,
    JSON.stringify({ challengeToken, methods }),
  );
}

export function clearTwoFactorChallenge() {
  sessionStorage.removeItem(SS_KEY_TWO_FA_CHALLENGE);
}

/** The stored challenge, or {} (and the entry removed) when it is invalid. */
export function readTwoFactorChallenge() {
  try {
    const stored = sessionStorage.getItem(SS_KEY_TWO_FA_CHALLENGE);
    if (!stored) return {};
    const data = JSON.parse(stored);
    if (
      typeof data?.challengeToken !== "string" ||
      data.challengeToken.length < 10
    ) {
      clearTwoFactorChallenge();
      return {};
    }
    return data;
  } catch {
    clearTwoFactorChallenge();
    return {};
  }
}
