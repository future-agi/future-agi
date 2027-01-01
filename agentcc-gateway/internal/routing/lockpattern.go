package routing

import "strings"

// matchesLockPattern reports whether s matches pattern, case-insensitively,
// where "*" matches any run of characters. Every other character, "?" and "["
// included, stands for itself. It is the rule that package eligibility applies
// to an organization's provider lists when it judges a route, so a provider
// lock and the route it asks for get the same answer.
func matchesLockPattern(pattern, s string) bool {
	pattern, s = strings.ToLower(pattern), strings.ToLower(s)
	star := strings.IndexByte(pattern, '*')
	if star < 0 {
		return pattern == s
	}
	if !strings.HasPrefix(s, pattern[:star]) {
		return false
	}
	s, pattern = s[star:], pattern[star+1:]
	for {
		next := strings.IndexByte(pattern, '*')
		if next < 0 {
			return strings.HasSuffix(s, pattern)
		}
		i := strings.Index(s, pattern[:next])
		if i < 0 {
			return false
		}
		s, pattern = s[i+next:], pattern[next+1:]
	}
}

// matchesAnyLockPattern reports whether any pattern matches s.
func matchesAnyLockPattern(patterns []string, s string) bool {
	for _, pattern := range patterns {
		if matchesLockPattern(pattern, s) {
			return true
		}
	}
	return false
}
