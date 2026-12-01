package auth

import "strings"

// MatchPatterns reports whether name passes a key's allow list of model or
// provider patterns.
//
//   - An empty list allows every name.
//   - "*" matches any run of characters, including none and including "/".
//     It is the only special character; a pattern without it matches the
//     whole name exactly, so plain lists behave as before.
//   - A leading "-" makes the pattern an exclude. An exclude always wins over
//     an include.
//   - A list of excludes only allows every name the excludes do not match.
//   - An empty name never passes a non-empty list.
//
// Matching is case-sensitive. The control plane mirrors these rules when it
// previews a rule change, so keep the two in step.
func MatchPatterns(patterns []string, name string) bool {
	if len(patterns) == 0 {
		return true
	}
	if name == "" {
		return false
	}
	included, hasInclude := false, false
	for _, p := range patterns {
		if rest, ok := strings.CutPrefix(p, "-"); ok {
			if globMatch(rest, name) {
				return false
			}
			continue
		}
		hasInclude = true
		if !included && globMatch(p, name) {
			included = true
		}
	}
	return included || !hasInclude
}

// MatchModelPatterns is MatchPatterns for model names. A caller may put a
// "<provider>/" prefix on a model, which routing strips before the upstream
// call, so excludes are also tried against every part of the name that
// follows a "/": "-o3" refuses "openai/o3" too. Includes are not, so a prefix
// never widens what a key may use.
func MatchModelPatterns(patterns []string, model string) bool {
	if !MatchPatterns(patterns, model) {
		return false
	}
	for rest := model; ; {
		_, after, ok := strings.Cut(rest, "/")
		if !ok {
			return true
		}
		rest = after
		for _, p := range patterns {
			if exclude, isExclude := strings.CutPrefix(p, "-"); isExclude && globMatch(exclude, rest) {
				return false
			}
		}
	}
}

// globMatch matches name against pattern, where "*" is the only wildcard.
func globMatch(pattern, name string) bool {
	if !strings.Contains(pattern, "*") {
		return pattern == name
	}
	parts := strings.Split(pattern, "*")
	if !strings.HasPrefix(name, parts[0]) {
		return false
	}
	rest := name[len(parts[0]):]
	// The leftmost match of each middle piece leaves the most room for the
	// pieces after it, so no backtracking is needed.
	for _, part := range parts[1 : len(parts)-1] {
		i := strings.Index(rest, part)
		if i < 0 {
			return false
		}
		rest = rest[i+len(part):]
	}
	return strings.HasSuffix(rest, parts[len(parts)-1])
}
