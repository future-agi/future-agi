package auth

import (
	"strings"
	"testing"
)

func TestMatchGlob(t *testing.T) {
	cases := []struct {
		name    string
		pattern string
		value   string
		want    bool
	}{
		{"exact match", "gpt-4o", "gpt-4o", true},
		{"exact mismatch", "gpt-4o", "gpt-4o-mini", false},
		{"star all", "*", "anything/here", true},
		{"star empty", "*", "", true},
		{"prefix glob", "gpt-4*", "gpt-4o-mini", true},
		{"prefix glob mismatch", "gpt-4*", "gpt-3.5-turbo", false},
		{"suffix glob", "*-mini", "gpt-4o-mini", true},
		{"provider slash glob", "anthropic/*", "anthropic/claude-3-5-sonnet", true},
		{"multi star", "openai/*-4*-mini", "openai/gpt-4o-mini", true},
		{"consecutive stars", "gpt-**", "gpt-4o", true},
		{"case sensitive exact", "GPT-4", "gpt-4", false},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := MatchGlob(tc.pattern, tc.value); got != tc.want {
				t.Fatalf("MatchGlob(%q, %q) = %v, want %v", tc.pattern, tc.value, got, tc.want)
			}
		})
	}
}

func TestMatchesPatternListAndCSV(t *testing.T) {
	cases := []struct {
		name     string
		patterns []string
		value    string
		want     bool
	}{
		{"empty allows any", nil, "gpt-4o", true},
		{"exact allow hit", []string{"gpt-4", "gpt-3.5-turbo"}, "gpt-4", true},
		{"exact allow miss", []string{"gpt-4", "gpt-3.5-turbo"}, "claude-3", false},
		{"wildcard include hit", []string{"gpt-4*"}, "gpt-4o-mini", true},
		{"wildcard include miss", []string{"gpt-4*"}, "claude-3", false},
		{"exclude wins after include", []string{"gpt-4*", "-gpt-4-vision*"}, "gpt-4-vision-preview", false},
		{"exclude wins before include", []string{"-gpt-4-vision*", "gpt-4*"}, "gpt-4-vision-preview", false},
		{"include allowed when not excluded", []string{"gpt-4*", "-gpt-4-vision*"}, "gpt-4o", true},
		{"exclude only allows others", []string{"-openai", "-azure*"}, "anthropic", true},
		{"exclude only blocks match", []string{"-openai", "-azure*"}, "azure-east", false},
		{"star with exclude", []string{"*", "-o1*"}, "gpt-4o", true},
		{"star with exclude blocks", []string{"*", "-o1*"}, "o1-preview", false},
		{"trimmed entries", []string{" gpt-4* ", " -gpt-4o "}, "gpt-4o", false},
		{"bare dash ignored", []string{"-", "gpt-4"}, "gpt-4", true},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			if got := MatchesPatternList(tc.patterns, tc.value); got != tc.want {
				t.Fatalf("MatchesPatternList(%v, %q) = %v, want %v", tc.patterns, tc.value, got, tc.want)
			}
			csv := strings.Join(tc.patterns, ",")
			if got := MatchesPatternCSV(csv, tc.value); got != tc.want {
				t.Fatalf("MatchesPatternCSV(%q, %q) = %v, want %v", csv, tc.value, got, tc.want)
			}
			k := &APIKey{AllowedModels: tc.patterns, AllowedProviders: tc.patterns}
			if got := k.CanAccessModel(tc.value); got != tc.want {
				t.Fatalf("CanAccessModel(%q) = %v, want %v", tc.value, got, tc.want)
			}
			if got := k.CanAccessProvider(tc.value); got != tc.want {
				t.Fatalf("CanAccessProvider(%q) = %v, want %v", tc.value, got, tc.want)
			}
		})
	}
}
