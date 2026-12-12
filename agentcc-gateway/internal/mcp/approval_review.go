package mcp

import (
	"bytes"
	"encoding/json"
	"errors"
	"math"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/mcp/meter"
)

// An approval's review verdict: whether the console can list the arguments
// it binds whole, so an approve may name them. It is computed once, when the
// approval is made from the canonical arguments, and kept in the private
// approvalState (never the public record). An approval stored without one
// (made before verdicts were kept) is not approvable.
const (
	reviewApprovable = "approvable"
	reviewTooLarge   = "too_large"
	reviewNotShown   = "not_shown"
)

// The console's display caps (futureagi agentcc/services/mcp_approval_summary
// LEAF_LIMIT and TOTAL_LIMIT): a line is a leaf's JSON path plus its displayed
// JSON literal, in UTF-8 bytes.
const (
	reviewLeafLimit  = 2 * 1024
	reviewTotalLimit = 16 * 1024
)

var (
	// ErrApprovalStale is an approve that names an args_hash other than the
	// approval's own: the arguments shown are not the ones it binds.
	ErrApprovalStale = errors.New("approval arguments shown are not the ones it binds")
	// ErrApprovalTooLarge is an approve of arguments too large to show whole.
	ErrApprovalTooLarge = errors.New("approval arguments are too large to show")
	// ErrApprovalNotShown is an approve of arguments the console cannot show.
	ErrApprovalNotShown = errors.New("approval arguments are not shown")
)

// approvalReview is the verdict for canonical, the arguments the approval
// binds and the call sends, as the call's record will keep them. When in
// doubt it is not approvable.
func approvalReview(cc *CallContext, canonical json.RawMessage) string {
	// The console reads the arguments from the call's record: they must be
	// kept there whole and unchanged (content mode full, no redactor that
	// rewrites them, under the record's content cap).
	recorded := meter.Content(canonical, recordContentMode(cc), meter.Default().Redactor(cc.Principal.OrgID))
	if recorded == nil {
		return reviewNotShown
	}
	again, err := CanonicalApprovalBytes(recorded)
	if err != nil || !bytes.Equal(again, canonical) {
		if len(recorded) >= meter.MaxContentBytes || len(canonical) > meter.MaxContentBytes {
			return reviewTooLarge
		}
		return reviewNotShown
	}
	return reviewFields(canonical)
}

// reviewFields is the Go port of the console's fields_view sizing: one line
// per leaf (every string, number, boolean, null, empty object and empty
// array), its JSON path and its displayed JSON literal; too large when any
// line is over reviewLeafLimit or all of them over reviewTotalLimit. A value
// the console would not show exactly as sent is not approvable, and neither
// is a key the console's store rewrites (reviewRewritten).
func reviewFields(canonical json.RawMessage) string {
	if reviewDecoderRewrites(canonical) {
		return reviewNotShown
	}
	dec := json.NewDecoder(bytes.NewReader(canonical))
	dec.UseNumber()
	var root map[string]any
	if dec.Decode(&root) != nil || root == nil {
		return reviewNotShown
	}
	total := 0
	verdict := reviewApprovable
	type frame struct {
		path  string
		value any
	}
	stack := []frame{{"", root}}
	for len(stack) > 0 && verdict == reviewApprovable {
		f := stack[len(stack)-1]
		stack = stack[:len(stack)-1]
		if len(f.path) > reviewLeafLimit {
			// A path longer than a line may be: whatever lies below it.
			return reviewTooLarge
		}
		switch v := f.value.(type) {
		case map[string]any:
			if len(v) > 0 {
				keys := make([]string, 0, len(v))
				for k := range v {
					if reviewRewritten(k) {
						return reviewNotShown
					}
					keys = append(keys, k)
				}
				sort.Sort(sort.Reverse(sort.StringSlice(keys)))
				for _, k := range keys {
					stack = append(stack, frame{reviewKey(f.path, k), v[k]})
				}
				continue
			}
		case []any:
			if len(v) > 0 {
				for i := len(v) - 1; i >= 0; i-- {
					stack = append(stack, frame{f.path + "[" + strconv.Itoa(i) + "]", v[i]})
				}
				continue
			}
		}
		literal, ok := reviewLiteral(f.value)
		if !ok {
			return reviewNotShown
		}
		name := f.path
		if name == "" {
			name = "$"
		}
		size := len(name) + literal
		total += size
		if size > reviewLeafLimit || total > reviewTotalLimit {
			verdict = reviewTooLarge
		}
	}
	return verdict
}

// reviewRewritten reports whether s holds a character the console's store
// rewrites to U+FFFD before it keeps a call's arguments: the set of
// _sanitize_text (futureagi agentcc/services/mcp_tool_call_ingestion.py),
// NUL and every UTF-16 surrogate code point, U+D800 to U+DFFF, in a key or a
// value alike. The stored call then does not hash to the approval's
// args_hash, so the console offers deny only.
func reviewRewritten(s string) bool {
	for _, r := range s {
		if r == 0 || (r >= 0xD800 && r <= 0xDFFF) {
			return true
		}
	}
	return false
}

// reviewDecoderRewrites reports whether Go's JSON decoder would read a
// character of canonical as another one: a byte that is not UTF-8, or a
// \uXXXX escape of a surrogate that is not a high one followed at once by
// a low one, each of which it reads as U+FFFD. The decoded arguments then
// are not the ones written, and the surrogate is one the console's store
// rewrites (reviewRewritten), so they are not shown. An escaped backslash
// (\\) is skipped whole, so the text after it is not read as an escape.
func reviewDecoderRewrites(canonical []byte) bool {
	if !utf8.Valid(canonical) {
		return true
	}
	// escape is the code point of the \uXXXX escape at i, or -1.
	escape := func(i int) int {
		if i+6 > len(canonical) || canonical[i] != '\\' || canonical[i+1] != 'u' {
			return -1
		}
		n, err := strconv.ParseUint(string(canonical[i+2:i+6]), 16, 32)
		if err != nil {
			return -1
		}
		return int(n)
	}
	for i := 0; i < len(canonical); i++ {
		if canonical[i] != '\\' {
			continue
		}
		r := escape(i)
		switch {
		case r < 0:
			i++ // a two-character escape such as \\ or \"
		case r >= 0xD800 && r <= 0xDBFF:
			if low := escape(i + 6); low < 0xDC00 || low > 0xDFFF {
				return true
			}
			i += 11
		case r >= 0xDC00 && r <= 0xDFFF:
			return true
		default:
			i += 5
		}
	}
	return false
}

var reviewIdentifier = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]*$`)

// reviewKey is the console's _key: a dotted name for an identifier, else the
// key as a displayed JSON string in brackets.
func reviewKey(path, key string) string {
	if reviewIdentifier.MatchString(key) {
		if path == "" {
			return key
		}
		return path + "." + key
	}
	return path + "[" + reviewString(key) + "]"
}

// reviewPlainInteger is an integer as the console shows it: Python reads it
// as an int and writes it back as sent.
var reviewPlainInteger = regexp.MustCompile(`^-?(0|[1-9][0-9]*)$`)

// reviewNumber is the byte length of the number s as the console shows it,
// and false when the console would show another spelling. The canonical
// arguments spell a number as the console reads it back whenever that is the
// same value (canonicalNumber), so it is shown as sent exactly when it is
// already that spelling: an integer other than -0, or a number the console
// reads as a float whose console spelling (consoleFloat: Python's repr after
// the jsonb round trip, 100.0, 1.5, 1e-05) is s itself. A number kept as
// written because the console would read another value (0.10000000000000000001,
// 1e400) is not shown, as the console finds its stored call does not match.
func reviewNumber(s string) (int, bool) {
	if !strings.ContainsAny(s, ".eE") {
		if s == "-0" || !reviewPlainInteger.MatchString(s) {
			return 0, false
		}
		return len(s), true
	}
	f, err := strconv.ParseFloat(s, 64)
	if err != nil || math.IsInf(f, 0) || math.IsNaN(f) || consoleFloat(f) != s {
		return 0, false
	}
	return len(s), true
}

// reviewLiteral is the byte length of a leaf's displayed JSON literal, and
// false for a value the console would not show as sent.
func reviewLiteral(v any) (int, bool) {
	switch t := v.(type) {
	case string:
		if reviewRewritten(t) {
			// The console's store rewrites such a character to U+FFFD,
			// so the stored call does not hash to the approval's args_hash.
			return 0, false
		}
		return len(reviewString(t)), true
	case bool:
		if t {
			return 4, true
		}
		return 5, true
	case nil:
		return 4, true
	case json.Number:
		return reviewNumber(string(t))
	case map[string]any:
		return 2, true // {}
	case []any:
		return 2, true // []
	}
	return 0, false
}

// reviewString is the console's displayed JSON string: Python's json.dumps
// (ensure_ascii off) with every character that prints nothing or moves text
// written as its \uXXXX escape.
func reviewString(s string) string {
	var b strings.Builder
	b.WriteByte('"')
	for _, r := range s {
		switch r {
		case '"':
			b.WriteString(`\"`)
		case '\\':
			b.WriteString(`\\`)
		case '\n':
			b.WriteString(`\n`)
		case '\r':
			b.WriteString(`\r`)
		case '\t':
			b.WriteString(`\t`)
		case '\b':
			b.WriteString(`\b`)
		case '\f':
			b.WriteString(`\f`)
		default:
			if r < 0x20 || reviewHidden(r) {
				reviewEscape(&b, r)
			} else {
				b.WriteRune(r)
			}
		}
	}
	b.WriteByte('"')
	return b.String()
}

func reviewEscape(b *strings.Builder, r rune) {
	const hex = "0123456789abcdef"
	write := func(c rune) {
		b.WriteString(`\u`)
		for shift := 12; shift >= 0; shift -= 4 {
			b.WriteByte(hex[(c>>shift)&0xf])
		}
	}
	if r <= 0xFFFF {
		write(r)
		return
	}
	r -= 0x10000
	write(0xD800 + (r >> 10))
	write(0xDC00 + (r & 0x3FF))
}

// The console's _IGNORABLE and _BLANK characters.
var reviewIgnorable = &unicode.RangeTable{
	R16: []unicode.Range16{
		{0x00ad, 0x00ad, 1}, {0x034f, 0x034f, 1}, {0x061c, 0x061c, 1},
		{0x115f, 0x1160, 1}, {0x17b4, 0x17b5, 1}, {0x180b, 0x180f, 1},
		{0x200b, 0x200f, 1}, {0x202a, 0x202e, 1}, {0x2060, 0x206f, 1},
		{0x2800, 0x2800, 1}, {0x3164, 0x3164, 1}, {0xfe00, 0xfe0f, 1},
		{0xfeff, 0xfeff, 1}, {0xffa0, 0xffa0, 1}, {0xfff0, 0xfff8, 1},
	},
	R32: []unicode.Range32{
		{0x1bca0, 0x1bca3, 1}, {0x1d173, 0x1d17a, 1}, {0xe0000, 0xe0fff, 1},
	},
}

// reviewHidden is the console's _hidden: a character that prints nothing,
// moves text around it or is a nonspacing or enclosing combining mark (Mn,
// Me), drawn on the character before it, which the console writes as its
// escape too. A code point the console's Unicode tables do not
// file as a letter, mark, number, punctuation or symbol counts as hidden, as
// it does in the console: that includes a character Go's newer tables know
// but the console's do not (one assigned after reviewConsoleUnicodeVersion),
// which the console shows as its escape. When the two disagree, the longer
// escape is the size counted, so a disagreement can only refuse an approve.
func reviewHidden(r rune) bool {
	if r == ' ' {
		return false
	}
	if r < utf8.RuneSelf {
		return r < 0x20 || r == 0x7f
	}
	if unicode.In(r, unicode.Cc, unicode.Cf, unicode.Cs, unicode.Co, unicode.Zl, unicode.Zp, unicode.Zs, unicode.Mn, unicode.Me, reviewIgnorable) {
		return true
	}
	if !unicode.Is(reviewConsoleAssigned, r) {
		return true
	}
	return !unicode.In(r, unicode.L, unicode.M, unicode.N, unicode.P, unicode.S)
}
