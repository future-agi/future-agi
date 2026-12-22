package config

import (
	"strings"
	"testing"
)

func TestValidateRejectsMalformedKeyExpiresAt(t *testing.T) {
	cases := []struct {
		name      string
		expiresAt string
		wantErr   bool
	}{
		{name: "empty", expiresAt: "", wantErr: false},
		{name: "rfc3339_utc", expiresAt: "2027-01-02T03:04:05Z", wantErr: false},
		{name: "rfc3339_offset", expiresAt: "2027-01-02T03:04:05+05:30", wantErr: false},
		{name: "rfc3339_fractional", expiresAt: "2027-01-02T03:04:05.123456Z", wantErr: false},
		{name: "date_only", expiresAt: "2027-01-02", wantErr: true},
		{name: "garbage", expiresAt: "not-a-timestamp", wantErr: true},
		{name: "whitespace_only", expiresAt: "   ", wantErr: true},
		{name: "missing_zone", expiresAt: "2027-01-02T03:04:05", wantErr: true},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			cfg := DefaultConfig()
			cfg.Auth.Keys = []AuthKeyConfig{
				{
					Key:       "sk-agentcc-test-key",
					Name:      "expiring-key",
					ExpiresAt: tc.expiresAt,
				},
			}
			err := cfg.Validate()
			if tc.wantErr {
				if err == nil {
					t.Fatalf("Validate() succeeded for malformed expires_at %q, want error", tc.expiresAt)
				}
				if !strings.Contains(err.Error(), "expires_at") {
					t.Fatalf("Validate() error = %q, want mention of expires_at", err.Error())
				}
				return
			}
			if err != nil {
				t.Fatalf("Validate() returned unexpected error for expires_at %q: %v", tc.expiresAt, err)
			}
		})
	}
}
