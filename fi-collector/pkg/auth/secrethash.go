package auth

import (
	"crypto/hmac"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"os"
	"strings"
)

const (
	secretHashScheme    = "hmac-sha256"
	revocationKeyPrefix = "apikey:"
	pepperIDLabel       = "futureagi/api-secret-pepper-id/v1\x00"
	localPepperLabel    = "futureagi/api-secret-pepper/local-v1"
	absentDigest        = "0000000000000000000000000000000000000000000000000000000000000000"
)

// Pepper is one server-side HMAC key identified by its 8-hex-char fingerprint.
type Pepper struct {
	ID  string
	Key []byte
}

// PepperID matches futureagi/accounts/api_secrets.py::pepper_id.
func PepperID(key []byte) string {
	h := sha256.New()
	h.Write([]byte(pepperIDLabel))
	h.Write(key)
	return hex.EncodeToString(h.Sum(nil))[:8]
}

// LocalPepperFromSecretKey matches futureagi/accounts/api_secrets.py::local_pepper_from_secret_key.
func LocalPepperFromSecretKey(secretKey []byte) []byte {
	mac := hmac.New(sha256.New, secretKey)
	mac.Write([]byte(localPepperLabel))
	return []byte(hex.EncodeToString(mac.Sum(nil)))
}

// APIKeyDigest returns sha256(apiKey) hex-encoded, matching the suffix of
// Django's `apikey:<sha256>` revocation payload on fi:auth:revoke.
func APIKeyDigest(apiKey string) string {
	sum := sha256.Sum256([]byte(apiKey))
	return hex.EncodeToString(sum[:])
}

// SecretVerifier verifies sealed API key secrets (hmac-sha256$<pid>$<hex>)
// and legacy unsealed plaintext rows in constant time.
type SecretVerifier struct {
	current *Pepper
	known   map[string]Pepper
}

// NewSecretVerifier builds a verifier from a primary pepper and optional retired peppers.
func NewSecretVerifier(primary string, retired []string) *SecretVerifier {
	v := &SecretVerifier{known: make(map[string]Pepper)}
	if primary != "" {
		p := Pepper{ID: PepperID([]byte(primary)), Key: []byte(primary)}
		v.current = &p
		v.known[p.ID] = p
	}
	for _, raw := range retired {
		raw = strings.TrimSpace(raw)
		if raw == "" {
			continue
		}
		p := Pepper{ID: PepperID([]byte(raw)), Key: []byte(raw)}
		if _, exists := v.known[p.ID]; !exists {
			v.known[p.ID] = p
		}
	}
	return v
}

// NewSecretVerifierFromEnv loads FI_API_SECRET_PEPPER and FI_API_SECRET_PEPPERS_RETIRED
// from getenv (or derives the local pepper from SECRET_KEY when ENV_TYPE is local/test).
func NewSecretVerifierFromEnv(getenv func(string) string) *SecretVerifier {
	if getenv == nil {
		getenv = os.Getenv
	}
	primary := strings.TrimSpace(getenv("FI_API_SECRET_PEPPER"))
	if primary == "" {
		envType := strings.ToLower(strings.TrimSpace(getenv("ENV_TYPE")))
		if envType == "local" || envType == "test" {
			if sk := getenv("SECRET_KEY"); sk != "" {
				primary = string(LocalPepperFromSecretKey([]byte(sk)))
			}
		}
	}
	var retired []string
	if raw := getenv("FI_API_SECRET_PEPPERS_RETIRED"); raw != "" {
		retired = strings.Split(raw, ",")
	}
	return NewSecretVerifier(primary, retired)
}

// HashSecret produces hmac-sha256$<pepper_id>$<hex> matching accounts/api_secrets.py.
func HashSecret(secret string, pepper Pepper) string {
	return secretHashScheme + "$" + pepper.ID + "$" + computeSecretDigest(pepper.Key, secret)
}

func computeSecretDigest(key []byte, secret string) string {
	mac := hmac.New(sha256.New, key)
	mac.Write([]byte(secret))
	return hex.EncodeToString(mac.Sum(nil))
}

func parseStoredHash(storedHash string) (string, string, bool) {
	parts := strings.Split(storedHash, "$")
	if len(parts) != 3 || parts[0] != secretHashScheme || len(parts[2]) != 64 {
		return "", "", false
	}
	return parts[1], parts[2], true
}

// Verify checks presented against storedHash (when non-empty) or legacyPlaintext
// (only when storedHash is empty) in constant time.
func (v *SecretVerifier) Verify(storedHash, legacyPlaintext, presented string) bool {
	if presented == "" || len(presented) > 255 {
		return false
	}
	if storedHash == "" {
		if legacyPlaintext == "" {
			return false
		}
		return subtle.ConstantTimeCompare([]byte(legacyPlaintext), []byte(presented)) == 1
	}
	if v == nil || len(v.known) == 0 {
		return false
	}
	pid, expected, parsed := parseStoredHash(storedHash)
	if !parsed {
		expected = absentDigest
	}
	pepper, hasPepper := v.known[pid]
	key := pepper.Key
	if !hasPepper && v.current != nil {
		key = v.current.Key
	}
	candidate := computeSecretDigest(key, presented)
	match := subtle.ConstantTimeCompare([]byte(candidate), []byte(expected)) == 1
	return match && hasPepper && parsed
}
