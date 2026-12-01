package auth

import "testing"

// patternCases is shared by the matcher and by both key checks. The control
// plane's preview test (futureagi/agentcc/tests/test_key_access_patterns.py)
// carries the same vectors; change them together.
var patternCases = []struct {
	name     string
	patterns []string
	value    string
	want     bool
}{
	{"nil list allows all", nil, "gpt-4o", true},
	{"empty list allows all", []string{}, "gpt-4o", true},
	{"exact match", []string{"gpt-4o"}, "gpt-4o", true},
	{"exact is not a prefix match", []string{"gpt-4o"}, "gpt-4o-mini", false},
	{"exact in a list", []string{"gpt-4o", "claude-3"}, "claude-3", true},
	{"exact is case-sensitive", []string{"GPT-4o"}, "gpt-4o", false},
	{"trailing glob", []string{"claude-*"}, "claude-sonnet-4", true},
	{"glob matches empty run", []string{"claude-*"}, "claude-", true},
	{"glob is anchored at the start", []string{"claude-*"}, "anthropic/claude-x", false},
	{"bare star matches across slashes", []string{"*"}, "byteplus/seedance-1", true},
	{"star crosses slashes mid-pattern", []string{"*/seedance-*"}, "byteplus/seedance-1-pro", true},
	{"leading glob", []string{"*-mini"}, "gpt-4o-mini", true},
	{"middle glob", []string{"gpt-*-mini"}, "gpt-4o-mini", true},
	{"middle glob needs the suffix", []string{"gpt-*-mini"}, "gpt-4o", false},
	{"prefix and suffix do not overlap", []string{"a*a"}, "a", false},
	{"double star", []string{"a**b"}, "ab", true},
	{"exclude wins over glob include", []string{"claude-*", "-*opus*"}, "claude-opus-4", false},
	{"include passes what the exclude misses", []string{"claude-*", "-*opus*"}, "claude-sonnet-4", true},
	{"exclude wins regardless of order", []string{"-*opus*", "claude-*"}, "claude-opus-4", false},
	{"exclude wins over exact include", []string{"gpt-4o", "-gpt-4o"}, "gpt-4o", false},
	{"excludes only allow the rest", []string{"-claude-opus-4"}, "claude-sonnet-4", true},
	{"excludes only deny their match", []string{"-claude-opus-4"}, "claude-opus-4", false},
	{"exclude everything", []string{"-*"}, "gpt-4o", false},
	{"include list misses other names", []string{"claude-*"}, "gpt-4o", false},
	{"empty name fails an include list", []string{"claude-*"}, "", false},
	{"empty name fails an exclude list", []string{"-openai"}, "", false},
	{"question mark is literal", []string{"gpt-?o"}, "gpt-4o", false},
	{"brackets are literal", []string{"gpt-[4]o"}, "gpt-4o", false},
	{"brackets match themselves", []string{"gpt-[4]o"}, "gpt-[4]o", true},
}

func TestMatchPatterns(t *testing.T) {
	for _, tc := range patternCases {
		t.Run(tc.name, func(t *testing.T) {
			if got := MatchPatterns(tc.patterns, tc.value); got != tc.want {
				t.Errorf("MatchPatterns(%q, %q) = %v, want %v", tc.patterns, tc.value, got, tc.want)
			}
		})
	}
}

func TestCanAccessModel_Patterns(t *testing.T) {
	for _, tc := range patternCases {
		t.Run(tc.name, func(t *testing.T) {
			k := &APIKey{AllowedModels: tc.patterns}
			if got := k.CanAccessModel(tc.value); got != tc.want {
				t.Errorf("CanAccessModel(%q) with %q = %v, want %v", tc.value, tc.patterns, got, tc.want)
			}
		})
	}
}

// modelPrefixCases cover a "<provider>/" prefix on the requested model, which
// routing strips before the upstream call. Excludes see through it; includes
// do not. The control plane's preview test carries the same vectors.
var modelPrefixCases = []struct {
	name     string
	patterns []string
	value    string
	want     bool
}{
	{"exclude sees through a provider prefix", []string{"-o3"}, "openai/o3", false},
	{"exclude glob sees through a provider prefix", []string{"-claude-opus-*"}, "anthropic/claude-opus-4", false},
	{"exclude sees through any prefix case", []string{"*", "-o3"}, "OpenAI/o3", false},
	{"exclude sees through nested prefixes", []string{"-gpt-4o"}, "openrouter/openai/gpt-4o", false},
	{"prefixed name the exclude misses", []string{"-o3"}, "openai/o3-mini", true},
	{"qualified include still matches", []string{"openai/*"}, "openai/o3", true},
	{"qualified include with bare exclude", []string{"openai/*", "-o3"}, "openai/o3", false},
	{"bare include does not grant a prefixed name", []string{"o3"}, "openai/o3", false},
	{"trailing slash", []string{"-o3"}, "openai/", true},
}

func TestCanAccessModel_ProviderPrefix(t *testing.T) {
	for _, tc := range modelPrefixCases {
		t.Run(tc.name, func(t *testing.T) {
			k := &APIKey{AllowedModels: tc.patterns}
			if got := k.CanAccessModel(tc.value); got != tc.want {
				t.Errorf("CanAccessModel(%q) with %q = %v, want %v", tc.value, tc.patterns, got, tc.want)
			}
		})
	}
}

func TestCanAccessProvider_Patterns(t *testing.T) {
	for _, tc := range patternCases {
		t.Run(tc.name, func(t *testing.T) {
			k := &APIKey{AllowedProviders: tc.patterns}
			if got := k.CanAccessProvider(tc.value); got != tc.want {
				t.Errorf("CanAccessProvider(%q) with %q = %v, want %v", tc.value, tc.patterns, got, tc.want)
			}
		})
	}
}
