package mcp

import (
	"bytes"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"sort"
	"strconv"
	"sync/atomic"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/mcp/meter"
)

// ArgumentsWithheldRefused is the "withheld" value of the marker a refused
// call's record carries in place of its arguments.
const ArgumentsWithheldRefused = "refused"

// WithheldArguments is what a refused call's record keeps as its
// "arguments", in every content mode (full included): the reason they were
// withheld and, only under an effective content mode full with a refused-
// arguments digest key configured, the keyed HMAC-SHA-256 of their canonical
// JSON (ArgumentsHMAC), never the arguments themselves and never an unkeyed
// hash. Under content mode none or metadata (full tightened by retention
// included) the marker is {"withheld":"refused"} alone. Its tools/call span
// carries the same marker as gen_ai.tool.call.arguments whenever span content
// is captured at all (hook_trace.go). The backend stores the same marker
// (futureagi agentcc/services/mcp_refused_arguments.py).
type WithheldArguments struct {
	Withheld   string `json:"withheld"`
	HMACSHA256 string `json:"hmac_sha256,omitempty"`
}

// refusedArgumentsDigestKey keys the digest in a refused call's marker in tests.
// Production startup wires the configured gateway HMAC/state secret via
// SetRefusedArgumentsDigestKey.
var refusedArgumentsDigestKey []byte

var configuredRefusedArgumentsDigestKey atomic.Pointer[[]byte]

// SetRefusedArgumentsDigestKey configures the gateway HMAC key used to digest
// refused MCP call arguments in production. Passing an empty/nil key clears it.
func SetRefusedArgumentsDigestKey(key []byte) {
	if len(key) == 0 {
		configuredRefusedArgumentsDigestKey.Store(nil)
		return
	}
	cp := append([]byte(nil), key...)
	configuredRefusedArgumentsDigestKey.Store(&cp)
}

func activeRefusedArgumentsDigestKey() []byte {
	if len(refusedArgumentsDigestKey) > 0 {
		return refusedArgumentsDigestKey
	}
	if p := configuredRefusedArgumentsDigestKey.Load(); p != nil && len(*p) > 0 {
		return *p
	}
	return nil
}

// refusedArgumentsPurpose derives the digest subkey from the configured key.
const refusedArgumentsPurpose = "mcp-refused-arguments-v1"

// refusedCall reports whether a call that finished with outcome was refused
// before its tool was called: denied (by ACL, policy, guardrail, run guard,
// rate limit, budget or any other gateway check) and never dispatched to the
// upstream. A call held for a person's approval is not refused here: its
// record keeps its arguments under content mode full, because the approval
// console shows the person exactly those arguments (matched to the
// approval's args_hash) before they decide.
func refusedCall(cc *CallContext, outcome string) bool {
	if outcome != meter.OutcomeDenied || cc.Dispatched {
		return false
	}
	return cc.Decision == nil || cc.Decision.Code != "approval_required" || cc.Decision.heldApprovalID == ""
}

// withheldArguments is the record's arguments marker for cc's arguments in
// the effective content mode: the keyed digest only under mode full with a
// key configured.
func withheldArguments(cc *CallContext, mode string) json.RawMessage {
	w := WithheldArguments{Withheld: ArgumentsWithheldRefused}
	if key := activeRefusedArgumentsDigestKey(); mode == meter.ModeFull && len(key) > 0 {
		w.HMACSHA256 = ArgumentsHMAC(key, cc.Args)
	}
	out, _ := json.Marshal(w)
	return out
}

// ArgumentsHMAC is the lowercase hex keyed digest of the canonical JSON of a
// tool call's arguments (CanonicalArgumentsJSON): subkey = HMAC-SHA256(key,
// "mcp-refused-arguments-v1"), digest = HMAC-SHA256(subkey, canonical).
// Arguments that are not one JSON value digest as their bytes, trimmed of
// surrounding whitespace.
func ArgumentsHMAC(key []byte, raw json.RawMessage) string {
	canonical, ok := CanonicalArgumentsJSON(raw)
	if !ok {
		canonical = bytes.TrimSpace(raw)
	}
	sub := hmac.New(sha256.New, key)
	sub.Write([]byte(refusedArgumentsPurpose))
	mac := hmac.New(sha256.New, sub.Sum(nil))
	mac.Write(canonical)
	return hex.EncodeToString(mac.Sum(nil))
}

// CanonicalArgumentsJSON is the canonical JSON of a tool call's arguments,
// the bytes ArgumentsHMAC digests. The backend's
// canonical_arguments_json (futureagi agentcc/services/mcp_refused_arguments.py)
// writes the same bytes for the same value; the shared golden vectors are
// api_contracts/gateway/mcp-refused-arguments-hash-cases.json.
//
// Canonicalisation:
//   - Absent or empty arguments are the empty object {}.
//   - Object members are sorted by key, comparing the keys' UTF-8 bytes
//     (which is code point order, Python's sort_keys). A key named twice
//     keeps its last value, as both decoders do.
//   - No insignificant whitespace: "," and ":" with nothing around them.
//   - Strings are written as UTF-8, escaping only what JSON requires: \" and
//     \\, \b \f \n \r \t, and every other code point below U+0020 as \u00xx
//     (lowercase hex). Nothing else is escaped: not "/", "<", ">", "&",
//     U+007F, U+2028 or U+2029, nor any non-ASCII text (Python's json.dumps
//     with ensure_ascii=False). An unpaired surrogate escape or invalid
//     UTF-8 is U+FFFD.
//   - true, false and null as such. Numbers as the approval canonical form
//     spells them (canonicalNumber): an integer as written (-0 as 0); any
//     other number in Python's spelling of its float when that is exactly
//     its value (10.50 as 10.5, 1e2 as 100.0, -0.0 as 0.0, 1e16 as
//     10000000000000000, 1e-5 as 1e-05), else as written.
//
// ok is false when raw is not exactly one JSON value.
func CanonicalArgumentsJSON(raw json.RawMessage) (json.RawMessage, bool) {
	raw = bytes.TrimSpace(raw)
	if len(raw) == 0 {
		return json.RawMessage(`{}`), true
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var v any
	if err := dec.Decode(&v); err != nil {
		return nil, false
	}
	if _, err := dec.Token(); err != io.EOF {
		return nil, false
	}
	var buf bytes.Buffer
	writeCanonical(&buf, v)
	return buf.Bytes(), true
}

func writeCanonical(buf *bytes.Buffer, v any) {
	switch t := v.(type) {
	case nil:
		buf.WriteString("null")
	case bool:
		buf.WriteString(strconv.FormatBool(t))
	case json.Number:
		buf.WriteString(canonicalNumber(string(t)))
	case string:
		writeCanonicalString(buf, t)
	case []any:
		buf.WriteByte('[')
		for i, e := range t {
			if i > 0 {
				buf.WriteByte(',')
			}
			writeCanonical(buf, e)
		}
		buf.WriteByte(']')
	case map[string]any:
		keys := make([]string, 0, len(t))
		for k := range t {
			keys = append(keys, k)
		}
		sort.Strings(keys)
		buf.WriteByte('{')
		for i, k := range keys {
			if i > 0 {
				buf.WriteByte(',')
			}
			writeCanonicalString(buf, k)
			buf.WriteByte(':')
			writeCanonical(buf, t[k])
		}
		buf.WriteByte('}')
	}
}

const canonicalHexDigits = "0123456789abcdef"

func writeCanonicalString(buf *bytes.Buffer, s string) {
	buf.WriteByte('"')
	for _, r := range s { // invalid UTF-8 ranges as utf8.RuneError, U+FFFD
		switch r {
		case '"':
			buf.WriteString(`\"`)
		case '\\':
			buf.WriteString(`\\`)
		case '\b':
			buf.WriteString(`\b`)
		case '\f':
			buf.WriteString(`\f`)
		case '\n':
			buf.WriteString(`\n`)
		case '\r':
			buf.WriteString(`\r`)
		case '\t':
			buf.WriteString(`\t`)
		default:
			if r < 0x20 {
				buf.WriteString(`\u00`)
				buf.WriteByte(canonicalHexDigits[r>>4])
				buf.WriteByte(canonicalHexDigits[r&0xF])
				continue
			}
			var b [utf8.UTFMax]byte
			buf.Write(b[:utf8.EncodeRune(b[:], r)])
		}
	}
	buf.WriteByte('"')
}
