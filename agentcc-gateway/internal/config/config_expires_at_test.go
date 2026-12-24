package config

import "testing"

// TestValidateAllowsMalformedKeyExpiresAtForUpgradeSafety verifies that a static
// config containing a key with a non-RFC3339 expires_at still passes Validate()
// so the gateway starts and serves healthy keys; auth.NewKeyStore() refuses only
// the malformed key fail-closed.
func TestValidateAllowsMalformedKeyExpiresAtForUpgradeSafety(t *testing.T) {
	cases := []struct {
		name      string
		expiresAt string
	}{
		{name: "empty", expiresAt: ""},
		{name: "rfc3339_utc", expiresAt: "2027-01-02T03:04:05Z"},
		{name: "rfc3339_offset", expiresAt: "2027-01-02T03:04:05+05:30"},
		{name: "rfc3339_fractional", expiresAt: "2027-01-02T03:04:05.123456Z"},
		{name: "date_only", expiresAt: "2027-01-02"},
		{name: "space_separator", expiresAt: "2027-01-02 03:04:05Z"},
		{name: "garbage", expiresAt: "not-a-timestamp"},
		{name: "whitespace_only", expiresAt: "   "},
		{name: "missing_zone", expiresAt: "2027-01-02T03:04:05"},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cfg := DefaultConfig()
			cfg.Auth.Keys = []AuthKeyConfig{
				{
					Key:       "sk-agentcc-good-key",
					Name:      "healthy-key",
					ExpiresAt: "2099-01-02T03:04:05Z",
				},
				{
					Key:       "sk-agentcc-test-key",
					Name:      "expiring-key",
					ExpiresAt: tc.expiresAt,
				},
			}
			if err := cfg.Validate(); err != nil {
				t.Fatalf("Validate() returned unexpected error for expires_at %q: %v", tc.expiresAt, err)
			}
		})
	}
}
