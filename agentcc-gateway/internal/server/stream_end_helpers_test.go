package server

import "testing"

func TestKeepsAliveTokenNormalizesKnownTokens(t *testing.T) {
	tests := []struct {
		token string
		want  bool
	}{
		{"ping", true},
		{" PING ", true},
		{"KeepAlive", true},
		{"heartbeat", true},
		{"message", false},
		{"", false},
	}
	for _, tc := range tests {
		t.Run(tc.token, func(t *testing.T) {
			if got := keepsAliveToken(tc.token); got != tc.want {
				t.Fatalf("keepsAliveToken(%q) = %v, want %v", tc.token, got, tc.want)
			}
		})
	}
}
