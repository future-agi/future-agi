package models

import (
	"strconv"
	"strings"
)

// claudeVersion reads the family and the version, as major*100+minor, out of a
// Claude model's id in any form ("claude-opus-4-6", "claude-opus-4.6",
// "us.anthropic.claude-sonnet-5-v1:0", "claude-haiku-4-5-20251001"). An id of
// the older form, with the version before the family, has no family here.
func claudeVersion(model string) (family string, version int) {
	parts := strings.FieldsFunc(strings.ToLower(model), func(r rune) bool { return strings.ContainsRune("-./:@", r) })
	for i, part := range parts {
		if part != "claude" || i+1 == len(parts) {
			continue
		}
		family = parts[i+1]
		if i+2 < len(parts) && len(parts[i+2]) <= 2 {
			major, err := strconv.Atoi(parts[i+2])
			if err != nil {
				return family, 0
			}
			version = major * 100
			if i+3 < len(parts) && len(parts[i+3]) <= 2 {
				if minor, err := strconv.Atoi(parts[i+3]); err == nil {
					version += minor
				}
			}
		}
		return family, version
	}
	return "", 0
}
