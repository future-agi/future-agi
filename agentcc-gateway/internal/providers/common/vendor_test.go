package common

import "testing"

func TestVendorAt(t *testing.T) {
	for base, want := range map[string]string{
		"https://api.openai.com/v1": "openai", "https://API.openai.com": "openai", "https://eu.api.openai.com/v1": "openai",
		"http://api.openai.com": "", "https://api.openai.com.example.test": "", "https://notapi.openai.com": "",
		"https://proxy.example.test/api.openai.com": "", "https://api.openai.com@example.test": "", "": "", "://": "",
	} {
		if got := VendorAt(base, "openai", "api.openai.com", ".api.openai.com"); got != want {
			t.Errorf("VendorAt(%q) = %q, want %q", base, got, want)
		}
	}
}
