package auth

import (
	"crypto/hmac"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
)

// An API key's secret may also be stored as a peppered hash, the first step
// towards storing hashes only (futureagi/accounts/services/api_key_hash.py,
// docs/runbooks/api-key-hashing.md): "h1$" followed by the hex HMAC-SHA256 of
// the secret under FI_API_SECRET_PEPPER. The two implementations must agree
// byte for byte; TestKeyHashMatchesThePlatform pins one vector both check.
const keyHashScheme = "h1$"

// keyHash is the stored hash of secret under pepper, or "" without either.
func keyHash(pepper []byte, secret string) string {
	if len(pepper) == 0 || secret == "" {
		return ""
	}
	mac := hmac.New(sha256.New, pepper)
	mac.Write([]byte(secret))
	return keyHashScheme + hex.EncodeToString(mac.Sum(nil))
}

// secretMatches reports whether presented is the secret of a key stored with
// storedSecret and storedHash. The stored plaintext decides while there is
// one; the hash is consulted only when the plaintext is empty. An empty
// presented secret never matches. The same rule as the platform's
// secret_matches.
func secretMatches(storedSecret, storedHash, presented string, pepper []byte) bool {
	if presented == "" {
		return false
	}
	if storedSecret != "" {
		return subtle.ConstantTimeCompare([]byte(storedSecret), []byte(presented)) == 1
	}
	if storedHash == "" {
		return false
	}
	expected := keyHash(pepper, presented)
	if expected == "" {
		return false
	}
	return subtle.ConstantTimeCompare([]byte(storedHash), []byte(expected)) == 1
}
