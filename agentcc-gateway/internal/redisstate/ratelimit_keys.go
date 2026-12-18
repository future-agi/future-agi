package redisstate

import (
	"crypto/sha256"
	"encoding/hex"
	"strings"
)

// KeyPart returns s unchanged when it is non-empty, at most 64 bytes, does not
// start with '#', and contains none of ':', '{', or '}'. Otherwise it returns
// "#" followed by the first 128 bits of SHA-256(s) in hex so counter keys are
// collision-resistant, bounded, and safe inside Redis Cluster hash tags.
func KeyPart(s string) string {
	if s != "" && len(s) <= 64 && !strings.ContainsAny(s, ":{}") && s[0] != '#' {
		return s
	}
	sum := sha256.Sum256([]byte(s))
	return "#" + hex.EncodeToString(sum[:16])
}

// OrgHashTag returns the Redis Cluster hash tag shared by every rate-limit key
// belonging to orgID, ensuring multi-key Lua scripts execute in one hash slot.
func OrgHashTag(orgID string) string {
	return "{org:" + KeyPart(orgID) + "}"
}

// OrgScopeKey builds a cluster-safe counter or lease key for an organization-wide
// dimension (for example unit = "rpm", "tpm", "rps", or "conc").
func OrgScopeKey(orgID, unit string) string {
	return OrgHashTag(orgID) + ":" + unit
}

// OrgEntityKey builds a cluster-safe counter or lease key for one entity inside
// an organization (for example scope = "team"|"key"|"user"|"model"|"provider").
func OrgEntityKey(orgID, scope, entity, unit string) string {
	return OrgHashTag(orgID) + ":" + scope + ":" + KeyPart(entity) + ":" + unit
}

// ProviderGlobalKey builds a cluster-safe counter or lease key for an
// operator-level provider rate limit shared across replicas.
func ProviderGlobalKey(providerID, unit string) string {
	return "{prov:" + KeyPart(providerID) + "}:" + unit
}
