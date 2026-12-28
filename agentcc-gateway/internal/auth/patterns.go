package auth

import "strings"

// MatchGlob matches value against pattern where '*' matches any run of zero
// or more bytes (including '/'). It runs in linear time with no allocations.
func MatchGlob(pattern, value string) bool {
	pi, vi := 0, 0
	starIdx, matchIdx := -1, 0
	for vi < len(value) {
		switch {
		case pi < len(pattern) && pattern[pi] == value[vi]:
			pi++
			vi++
		case pi < len(pattern) && pattern[pi] == '*':
			starIdx = pi
			matchIdx = vi
			pi++
		case starIdx != -1:
			pi = starIdx + 1
			matchIdx++
			vi = matchIdx
		default:
			return false
		}
	}
	for pi < len(pattern) && pattern[pi] == '*' {
		pi++
	}
	return pi == len(pattern)
}

// MatchesPatternList evaluates per-key model or provider access rules.
//
// An empty list allows every value. Each non-empty trimmed entry is either an
// exclude rule (leading '-') or an include rule; '*' acts as a wildcard.
// Exclude rules take precedence over include rules regardless of order. When a
// list contains only exclude rules, every value not matched by an exclude rule
// is allowed.
func MatchesPatternList(patterns []string, value string) bool {
	if len(patterns) == 0 {
		return true
	}
	hasInclude := false
	included := false
	for _, raw := range patterns {
		p := strings.TrimSpace(raw)
		if p == "" {
			continue
		}
		if strings.HasPrefix(p, "-") {
			excl := p[1:]
			if excl == "" {
				continue
			}
			if MatchGlob(excl, value) {
				return false
			}
			continue
		}
		hasInclude = true
		if !included && MatchGlob(p, value) {
			included = true
		}
	}
	if !hasInclude {
		return true
	}
	return included
}

// MatchesPatternCSV evaluates a comma-separated pattern list without
// allocating, using the same wildcard and exclude-wins semantics as
// MatchesPatternList. An empty or whitespace-only list allows every value.
func MatchesPatternCSV(csv, value string) bool {
	hasInclude := false
	included := false
	for csv != "" {
		var raw string
		raw, csv, _ = strings.Cut(csv, ",")
		p := strings.TrimSpace(raw)
		if p == "" {
			continue
		}
		if strings.HasPrefix(p, "-") {
			excl := p[1:]
			if excl == "" {
				continue
			}
			if MatchGlob(excl, value) {
				return false
			}
			continue
		}
		hasInclude = true
		if !included && MatchGlob(p, value) {
			included = true
		}
	}
	if !hasInclude {
		return true
	}
	return included
}

// IsPatternExcluded reports whether any exclude rule (leading '-') in patterns
// matches value.
func IsPatternExcluded(patterns []string, value string) bool {
	for _, raw := range patterns {
		p := strings.TrimSpace(raw)
		if len(p) > 1 && strings.HasPrefix(p, "-") && MatchGlob(p[1:], value) {
			return true
		}
	}
	return false
}
