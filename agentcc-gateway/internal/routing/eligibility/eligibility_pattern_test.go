package eligibility

import "testing"

func TestCSVContains_WildcardsAndExcludes(t *testing.T) {
	cases := []struct {
		name string
		list string
		item string
		want bool
	}{
		{"empty returns false", "", "gpt-4o", false},
		{"exact match", "gpt-4o, o3", "o3", true},
		{"wildcard include", "gpt-4*, claude-*", "gpt-4o-mini", true},
		{"wildcard miss", "gpt-4*, claude-*", "gemini-2.0", false},
		{"exclude overrides include", "gpt-4*, -gpt-4-vision*", "gpt-4-vision-preview", false},
		{"exclude before include still wins", "-gpt-4-vision*, gpt-4*", "gpt-4-vision-preview", false},
		{"exclude only permits non-match", "-openai", "anthropic", true},
		{"exclude only denies match", "-openai", "openai", false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := CSVContains(tc.list, tc.item); got != tc.want {
				t.Fatalf("CSVContains(%q, %q) = %v, want %v", tc.list, tc.item, got, tc.want)
			}
		})
	}
}

func TestCheckKeyACL_WildcardAndExcludeRules(t *testing.T) {
	in := &Input{
		Model:      "gpt-4o-mini",
		ProviderID: "openai",
		Key: KeyACL{
			AllowedModels:    "gpt-4*, -gpt-4-vision*",
			AllowedProviders: "open*, -openrouter",
		},
	}
	if code, _ := CheckKeyACL(in); code != "" {
		t.Fatalf("expected allowed, got %s", code)
	}

	in.Model = "gpt-4-vision-preview"
	if code, _ := CheckKeyACL(in); code != CodeKeyModelDenied {
		t.Fatalf("expected %s, got %s", CodeKeyModelDenied, code)
	}

	in.Model = "gpt-4o"
	in.ProviderID = "openrouter"
	if code, _ := CheckKeyACL(in); code != CodeKeyProviderDenied {
		t.Fatalf("expected %s, got %s", CodeKeyProviderDenied, code)
	}
}
