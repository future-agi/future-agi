package piiscrub

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"math"
	"strconv"
	"unicode/utf8"

	"go.opentelemetry.io/collector/pdata/pcommon"
)

// IDTokenSigner returns the first 12 lowercase hex digits of a project HMAC.
// A nil signer means no project key is configured.
type IDTokenSigner func(value string) string

// IDTokenKeySource supplies a signer for the authenticated, stamped project.
// The source owns key provisioning and derivation.
type IDTokenKeySource interface {
	SignerForProject(projectID string) IDTokenSigner
}

// NewIDTokenSigner takes the derived project key:
// SHA256(UTF8("tracer.span-row.id-token.v1:" + projectID) || <dedicated id-token secret>).
func NewIDTokenSigner(key [sha256.Size]byte) IDTokenSigner {
	return func(value string) string {
		mac := hmac.New(sha256.New, key[:])
		mac.Write([]byte(value))
		return hex.EncodeToString(mac.Sum(nil)[:6])
	}
}

type projectIDKeys func(string) IDTokenSigner

// NewIDTokenKeySource uses only the dedicated span-row ID redaction key.
// An empty secret selects plain tokens, not another key source.
func NewIDTokenKeySource(secret string) IDTokenKeySource {
	if secret == "" {
		return nil
	}
	return projectIDKeys(func(id string) IDTokenSigner {
		return NewIDTokenSigner(sha256.Sum256([]byte("tracer.span-row.id-token.v1:" + id + secret)))
	})
}

func (keys projectIDKeys) SignerForProject(id string) IDTokenSigner { return keys(id) }

// NewProjectCache binds the signer once for all groups of a single project.
func NewProjectCache(b *RequestBudget, projectID string, source IDTokenKeySource) *Cache {
	return NewProjectCacheWithPhoneMatcher(b, projectID, source, PhoneSuperset)
}

// NewProjectCacheWithPhoneMatcher binds the signer and phone matcher once for
// all groups of a single project.
func NewProjectCacheWithPhoneMatcher(b *RequestBudget, projectID string, source IDTokenKeySource, phone PhoneMatcher) *Cache {
	c := NewCacheWithPhoneMatcher(b, phone)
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

const plainUnscannableID = "<UNSCANNABLE>"

func idText(v pcommon.Value) (string, bool) {
	switch v.Type() {
	case pcommon.ValueTypeStr:
		return v.Str(), true
	case pcommon.ValueTypeInt:
		return strconv.FormatInt(v.Int(), 10), true
	case pcommon.ValueTypeDouble:
		if f := v.Double(); !math.IsInf(f, 0) && math.Trunc(f) == f {
			return strconv.FormatFloat(f, 'f', 0, 64), true
		}
	case pcommon.ValueTypeBytes:
		return string(v.Bytes().AsRaw()), true
	}
	return "", false
}

type idLeafScanner struct{ *Cache }

func (s idLeafScanner) ScanText(text string, strict bool) (string, error) {
	return s.scanText(text, strict, scanIDContentPhones)
}

// From 2^53 on, a binary64 ID can be a rounded neighbour of the sent number
// (2^53+1 rounds to 2^53), so its original low digits cannot be inferred.
// A checksum miss in the 16–19 digit range is not evidence against a card.
func impreciseCardID(v pcommon.Value) bool {
	if v.Type() != pcommon.ValueTypeDouble {
		return false
	}
	a := math.Abs(v.Double())
	return a >= 1<<53 && a < 1e19
}

func cardIDToken(text string, c *Cache) string {
	if c.sign != nil {
		return "<CREDIT_CARD:" + c.sign(text) + ">"
	}
	return "<CREDIT_CARD>"
}

func scrubEndUserID(v pcommon.Value, c *Cache, mode scanMode) (int, bool) {
	text, scalar := idText(v)
	if !scalar {
		// Walk native containers as content, but sign the detected leaves.
		masked, drop := valueScrubResult(v, idLeafScanner{c}, "")
		if masked != 0 && c.sign == nil && v.Type() == pcommon.ValueTypeStr && v.Str() == UnscannableValue {
			// The walk replaced the whole container, not just one of its leaves.
			v.SetStr(plainUnscannableID)
		}
		return masked, drop
	}
	if impreciseCardID(v) {
		v.SetStr(cardIDToken(text, c))
		return 0, false
	}
	out, err := c.scanText(text, true, mode)
	if err != nil {
		out = UnscannableValue
	}
	if out == text {
		return 0, false // keep the original value and type
	}
	if out == UnscannableValue {
		out = plainUnscannableID
		if c.sign != nil {
			out = "<UNSCANNABLE:" + c.sign(text) + ">"
		}
		v.SetStr(out)
		return 1, false
	}
	if len(out) > endUserIDMaxRunes && utf8.RuneCountInString(out) > endUserIDMaxRunes {
		out = "<LONG_ID>"
		if c.sign != nil {
			out = "<LONG_ID:" + c.sign(text) + ">"
		}
	}
	v.SetStr(out)
	return 0, false
}
