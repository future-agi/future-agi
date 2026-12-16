package auth

import (
	"crypto/hmac"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/hex"
	"fmt"
	"strings"
)

const (
	secretHashScheme         = "hmac-sha256"
	minAPISecretPepperLength = 32
	pepperIDLabel            = "futureagi/api-secret-pepper-id/v1\x00"
	revocationIDPrefix       = "apikey:"
)

var absentSecretDigest = []byte(strings.Repeat("0", 64))

type apiPepper struct {
	id  string
	key []byte
}

type secretMatcher struct {
	current *apiPepper
	known   map[string]apiPepper
}

// APIKeyRevocationID returns the plaintext-independent revocation token
// “apikey:<sha256(api_key)>“ shared with Django's revocation publisher.
func APIKeyRevocationID(apiKey string) string {
	if apiKey == "" {
		return ""
	}
	sum := sha256.Sum256([]byte(apiKey))
	return revocationIDPrefix + hex.EncodeToString(sum[:])
}

func pepperID(key []byte) string {
	h := sha256.New()
	h.Write([]byte(pepperIDLabel))
	h.Write(key)
	return hex.EncodeToString(h.Sum(nil))[:8]
}

func hmacHexDigest(pepperKey []byte, secret string) []byte {
	mac := hmac.New(sha256.New, pepperKey)
	mac.Write([]byte(secret))
	dst := make([]byte, hex.EncodedLen(mac.Size()))
	hex.Encode(dst, mac.Sum(nil))
	return dst
}

func newSecretMatcher(configured, retired string) (*secretMatcher, error) {
	known := make(map[string]apiPepper)
	var current *apiPepper
	if configured != "" {
		if len(configured) < minAPISecretPepperLength {
			return nil, fmt.Errorf("FI_API_SECRET_PEPPER must be at least %d characters", minAPISecretPepperLength)
		}
		key := []byte(configured)
		p := apiPepper{id: pepperID(key), key: key}
		current = &p
		known[p.id] = p
	}
	for _, part := range strings.Split(retired, ",") {
		trimmed := strings.TrimSpace(part)
		if trimmed == "" {
			continue
		}
		key := []byte(trimmed)
		pid := pepperID(key)
		if _, exists := known[pid]; !exists {
			known[pid] = apiPepper{id: pid, key: key}
		}
	}
	return &secretMatcher{current: current, known: known}, nil
}

func (m *secretMatcher) fallbackKey() []byte {
	if m != nil && m.current != nil {
		return m.current.key
	}
	for _, p := range m.known {
		return p.key
	}
	return nil
}

func (m *secretMatcher) dummyVerify(presented string) {
	if m == nil || presented == "" {
		return
	}
	if key := m.fallbackKey(); len(key) > 0 {
		candidate := hmacHexDigest(key, presented)
		subtle.ConstantTimeCompare(candidate, absentSecretDigest)
	}
}

func parseSecretHash(storedHash string) (pid string, expected []byte, ok bool) {
	parts := strings.Split(storedHash, "$")
	if len(parts) != 3 || parts[0] != secretHashScheme {
		return "", nil, false
	}
	if !isLowerHex(parts[1], 8) || !isLowerHex(parts[2], 64) {
		return "", nil, false
	}
	return parts[1], []byte(parts[2]), true
}

func (m *secretMatcher) verify(rowSecret, rowSecretHash, presented string) bool {
	if presented == "" {
		return false
	}
	if rowSecretHash != "" {
		pid, expected, parsedOK := parseSecretHash(rowSecretHash)
		var pepper apiPepper
		var knownOK bool
		if m != nil && m.known != nil {
			pepper, knownOK = m.known[pid]
		}
		key := pepper.key
		if !knownOK {
			key = m.fallbackKey()
		}
		target := expected
		if !parsedOK {
			target = absentSecretDigest
		}
		var candidate []byte
		if len(key) > 0 {
			candidate = hmacHexDigest(key, presented)
		} else {
			candidate = make([]byte, len(absentSecretDigest))
		}
		match := subtle.ConstantTimeCompare(candidate, target) == 1
		if parsedOK && knownOK && len(key) > 0 {
			return match
		}
		if parsedOK && !knownOK && rowSecret != "" && !strings.HasPrefix(rowSecret, encryptedSecretPrefix) {
			return subtle.ConstantTimeCompare([]byte(rowSecret), []byte(presented)) == 1
		}
		return false
	}

	m.dummyVerify(presented)
	if rowSecret == "" || strings.HasPrefix(rowSecret, encryptedSecretPrefix) {
		return false
	}
	return subtle.ConstantTimeCompare([]byte(rowSecret), []byte(presented)) == 1
}

// verifyOrgApiSecret validates presented against either a keyed HMAC-SHA256 hash
// (hmac-sha256$<pepper_id>$<hex>) or a legacy plaintext row using the matcher's
// configured pepper(s). Unhashed encrypted rows always fail closed.
func verifyOrgApiSecret(configuredPepper, retired, rowSecret, rowSecretHash, presented string) (bool, error) {
	matcher, err := newSecretMatcher(configuredPepper, retired)
	if err != nil {
		return false, err
	}
	return matcher.verify(rowSecret, rowSecretHash, presented), nil
}
