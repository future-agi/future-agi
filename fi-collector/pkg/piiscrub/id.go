package piiscrub

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"strconv"
	"unicode/utf8"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// IDTokenSigner returns the first 12 lowercase hex digits of a project HMAC.
// A nil signer means no project key is configured.
type IDTokenSigner func(value string) string

// IDTokenKeySource supplies a signer for the authenticated, stamped project.
// The source owns key provisioning; the collector needs no backend secret.
type IDTokenKeySource interface {
	SignerForProject(projectID string) IDTokenSigner
}

// NewIDTokenSigner takes an already derived key, not the backend secret:
// SHA256(UTF8("tracer.span-row.id-token.v1:" + projectID) || SECRET_KEY).
func NewIDTokenSigner(key [sha256.Size]byte) IDTokenSigner {
	return func(value string) string {
		mac := hmac.New(sha256.New, key[:])
		mac.Write([]byte(value))
		return hex.EncodeToString(mac.Sum(nil)[:6])
	}
}

// NewProjectCache binds the signer once for all groups of a single project.
func NewProjectCache(b *RequestBudget, projectID string, source IDTokenKeySource) *Cache {
	c := NewCacheWithBudget(b)
	if source != nil {
		c.sign = source.SignerForProject(projectID)
	}
	return c
}

func isEndUserID(key string) bool {
	switch key {
	case "user.id", "user.id.hash", "langfuse.user.id":
		return true
	}
	return false
}

// EndUser.user_id and user_id_hash are 255-character fields. Use the same
// representation for the attributes and the identity derived from them.
const endUserIDMaxRunes = 255

func idText(v pcommon.Value) (string, bool) {
	switch v.Type() {
	case pcommon.ValueTypeStr:
		return v.Str(), true
	case pcommon.ValueTypeInt:
		return strconv.FormatInt(v.Int(), 10), true
	case pcommon.ValueTypeBytes:
		return string(v.Bytes().AsRaw()), true
	}
	return "", false
}

func scrubEndUserID(v pcommon.Value, c *Cache) int {
	text, scalar := idText(v)
	if !scalar {
		// The backend scrubs non-scalar IDs by its ordinary whole-value rule.
		return valueScrubOne(v, c)
	}
	out, err := c.scanText(text, true, true)
	if err != nil {
		out = UnscannableValue
	}
	if out == text {
		return 0 // keep the original value and type
	}
	if out == UnscannableValue {
		if c.sign != nil {
			out = "<UNSCANNABLE:" + c.sign(text) + ">"
		}
		v.SetStr(out)
		return 1
	}
	if len(out) > endUserIDMaxRunes && utf8.RuneCountInString(out) > endUserIDMaxRunes {
		out = "<LONG_ID>"
		if c.sign != nil {
			out = "<LONG_ID:" + c.sign(text) + ">"
		}
	}
	v.SetStr(out)
	return 0
}
