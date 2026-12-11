package recognize

import "testing"

func TestAPIKey(t *testing.T) {
	runScrubCases(t, []scrubCase{
		{"apikey-pos-01", "sk-live-EXAMPLEabcdefghijklm", "<API_KEY>"},
		{"apikey-pos-02", "pk_test_EXAMPLEabcdefghij0123456789", "<API_KEY>"},
		{"apikey-pos-03", "deploy with sk-prod-EXAMPLEabcdefghijklmnopqrstuvwxyz0123456 now", "deploy with <API_KEY> now"},
		{"apikey-pos-04", "sk-live_EXAMPLEabcdefghijklm", "<API_KEY>"},
		{"apikey-case-01", "SK-LIVE-EXAMPLEabcdefghijklm", "<API_KEY>"},
		{"apikey-short-01", "sk-live-EXAMPLEabcdefghijkl", "sk-live-EXAMPLEabcdefghijkl"},
		{"apikey-env-01", "sk-dev-EXAMPLEabcdefghijklm", "sk-dev-EXAMPLEabcdefghijklm"},
		{"apikey-prefix-01", "rk-live-EXAMPLEabcdefghijklm", "rk-live-EXAMPLEabcdefghijklm"},
		{"apikey-boundary-01", "sk-live-EXAMPLEabcdefghijklm_x", "sk-live-EXAMPLEabcdefghijklm_x"},
		{"apikey-boundary-02", "xsk-live-EXAMPLEabcdefghijklm", "xsk-live-EXAMPLEabcdefghijklm"},
		{"apikey-boundary-03", "sk-live-EXAMPLEabcdefghijklm-x", "<API_KEY>-x"},
		{"apikey-unicode-01", "sk-live-EXAMPLEabcdefghijklmé", "sk-live-EXAMPLEabcdefghijklmé"},
		{"apikey-fold-01", "ſk-live-EXAMPLEabcdefghijklm", "<API_KEY>"},
		{"word-rune-before", "ésk-live-EXAMPLEabcdefghijklm", "ésk-live-EXAMPLEabcdefghijklm"},
		{"mixed-contained-03", "sk-live-EXAMPLE1BvBMSEYstWetqTFn5Au4m4GFg7xJaNVN2", "<API_KEY>"},
	})
}
