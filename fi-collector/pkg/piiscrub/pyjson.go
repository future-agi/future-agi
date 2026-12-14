package piiscrub

import (
	"errors"
	"math"
	"strconv"
	"strings"
	"unicode/utf16"
	"unicode/utf8"
)

// This file reads and writes JSON the way the Python scrubber does, so a
// value the collector re-encodes is byte-identical to what the backend
// would store:
//
//   - pyLoads accepts what Python's json.loads accepts (including NaN,
//     Infinity and -Infinity), reports whether an object repeated a key, and
//     tells text that is not JSON (errPySyntax) from JSON the parser refuses
//     (errPyRefused: an integer literal past Python's digit limit, or
//     nesting past pyLoads' depth limit).
//   - pyDumps writes what json.dumps(value, ensure_ascii=False) writes, or
//     what json.dumps(value) writes when the text would hold a lone
//     surrogate.
//
// encoding/json is not used: it HTML-escapes "<" and ">", escapes U+2028
// and U+2029, formats floats differently, rejects NaN and loses key order.

var (
	// errPySyntax means the text is not JSON; the caller scans it as text.
	errPySyntax = errors.New("piiscrub: text is not JSON")
	// errPyRefused means the text is JSON the parser will not read.
	errPyRefused = errors.New("piiscrub: JSON exceeds the parser limits")
)

// pyMaxIntDigits is Python's default limit on the digits of an integer
// parsed from text (sys.int_info.default_max_str_digits). json.loads raises
// ValueError for a longer integer literal.
const pyMaxIntDigits = 4300

type pyKind uint8

const (
	pyNull pyKind = iota
	pyBool
	pyInt
	pyFloat
	pyStr
	pyList
	pyObject
)

// pyValue is one parsed JSON value.
type pyValue struct {
	kind pyKind
	b    bool
	// num is a pyInt's decimal digits as Python's str(int) prints them: the
	// literal as written, except "-0", which is "0".
	num string
	f   float64
	// s is a pyStr's text. A lone surrogate escape (\ud800) is kept as its
	// three-byte generalized UTF-8 form (ED A0 80), so s is then not valid
	// UTF-8 and the encoder falls back to ASCII escapes, as Python does.
	s       string
	items   []pyValue
	members []pyMember
}

// pyMember is one name and value of a JSON object, in document order.
type pyMember struct {
	key string
	val pyValue
}

// pyLoads parses text as Python's json.loads(text) would, with objects kept
// in order. A repeated key keeps its first position and its last value,
// as Python's dict(pairs) does, and repeated is true. maxDepth bounds the
// number of nested arrays and objects; past it the text is refused.
//
// The error is errPySyntax or errPyRefused. When both apply, the one the
// parser reaches first wins, as in Python, so an over-long integer before a
// syntax error is a refusal. Errors never quote the text.
func pyLoads(text string, maxDepth int) (v pyValue, repeated bool, err error) {
	p := pyParser{s: text, maxDepth: maxDepth}
	p.skipWS()
	v, err = p.value()
	if err != nil {
		return pyValue{}, false, err
	}
	p.skipWS()
	if p.i != len(p.s) {
		return pyValue{}, false, errPySyntax
	}
	return v, p.repeated, nil
}

type pyParser struct {
	s        string
	i        int
	depth    int
	maxDepth int
	repeated bool
}

// skipWS skips the four characters Python's JSON decoder treats as
// whitespace.
func (p *pyParser) skipWS() {
	for p.i < len(p.s) {
		switch p.s[p.i] {
		case ' ', '\t', '\n', '\r':
			p.i++
		default:
			return
		}
	}
}

func (p *pyParser) literal(word string) bool {
	if strings.HasPrefix(p.s[p.i:], word) {
		p.i += len(word)
		return true
	}
	return false
}

func (p *pyParser) value() (pyValue, error) {
	if p.i >= len(p.s) {
		return pyValue{}, errPySyntax
	}
	switch c := p.s[p.i]; {
	case c == '"':
		p.i++
		s, err := p.str()
		if err != nil {
			return pyValue{}, err
		}
		return pyValue{kind: pyStr, s: s}, nil
	case c == '{':
		return p.object()
	case c == '[':
		return p.array()
	case c == 'n':
		if p.literal("null") {
			return pyValue{kind: pyNull}, nil
		}
	case c == 't':
		if p.literal("true") {
			return pyValue{kind: pyBool, b: true}, nil
		}
	case c == 'f':
		if p.literal("false") {
			return pyValue{kind: pyBool}, nil
		}
	case c == 'N':
		if p.literal("NaN") {
			return pyValue{kind: pyFloat, f: math.NaN()}, nil
		}
	case c == 'I':
		if p.literal("Infinity") {
			return pyValue{kind: pyFloat, f: math.Inf(1)}, nil
		}
	case c == '-':
		if p.literal("-Infinity") {
			return pyValue{kind: pyFloat, f: math.Inf(-1)}, nil
		}
		return p.number()
	case c >= '0' && c <= '9':
		return p.number()
	}
	return pyValue{}, errPySyntax
}

// enter counts one more level of nesting, as Python's recursion guard does
// on each array or object.
func (p *pyParser) enter() error {
	p.depth++
	if p.depth > p.maxDepth {
		return errPyRefused
	}
	return nil
}

func (p *pyParser) object() (pyValue, error) {
	if err := p.enter(); err != nil {
		return pyValue{}, err
	}
	p.i++ // '{'
	p.skipWS()
	v := pyValue{kind: pyObject}
	if p.i < len(p.s) && p.s[p.i] == '}' {
		p.i++
		p.depth--
		return v, nil
	}
	var index map[string]int
	for {
		if p.i >= len(p.s) || p.s[p.i] != '"' {
			return pyValue{}, errPySyntax
		}
		p.i++
		key, err := p.str()
		if err != nil {
			return pyValue{}, err
		}
		p.skipWS()
		if p.i >= len(p.s) || p.s[p.i] != ':' {
			return pyValue{}, errPySyntax
		}
		p.i++
		p.skipWS()
		val, err := p.value()
		if err != nil {
			return pyValue{}, err
		}
		if pos, ok := pyFindMember(v.members, index, key); ok {
			v.members[pos].val = val
			p.repeated = true
		} else {
			v.members = append(v.members, pyMember{key: key, val: val})
			index = pyIndexMember(v.members, index)
		}
		p.skipWS()
		if p.i >= len(p.s) {
			return pyValue{}, errPySyntax
		}
		switch p.s[p.i] {
		case ',':
			p.i++
			p.skipWS()
		case '}':
			p.i++
			p.depth--
			return v, nil
		default:
			return pyValue{}, errPySyntax
		}
	}
}

// pyIndexThreshold is the member count from which object keys are looked up
// in a map rather than by a linear scan.
const pyIndexThreshold = 16

// pyFindMember returns the position of key among members.
func pyFindMember(members []pyMember, index map[string]int, key string) (int, bool) {
	if index != nil {
		pos, ok := index[key]
		return pos, ok
	}
	for i := range members {
		if members[i].key == key {
			return i, true
		}
	}
	return 0, false
}

// pyIndexMember records the member just appended, building the index once
// the object is large enough to need one.
func pyIndexMember(members []pyMember, index map[string]int) map[string]int {
	switch {
	case index != nil:
		index[members[len(members)-1].key] = len(members) - 1
	case len(members) >= pyIndexThreshold:
		index = make(map[string]int, 2*len(members))
		for i := range members {
			index[members[i].key] = i
		}
	}
	return index
}

func (p *pyParser) array() (pyValue, error) {
	if err := p.enter(); err != nil {
		return pyValue{}, err
	}
	p.i++ // '['
	p.skipWS()
	v := pyValue{kind: pyList}
	if p.i < len(p.s) && p.s[p.i] == ']' {
		p.i++
		p.depth--
		return v, nil
	}
	for {
		item, err := p.value()
		if err != nil {
			return pyValue{}, err
		}
		v.items = append(v.items, item)
		p.skipWS()
		if p.i >= len(p.s) {
			return pyValue{}, errPySyntax
		}
		switch p.s[p.i] {
		case ',':
			p.i++
			p.skipWS()
		case ']':
			p.i++
			p.depth--
			return v, nil
		default:
			return pyValue{}, errPySyntax
		}
	}
}

// number parses a JSON number as Python's scanner does: an optional minus,
// "0" or a digit run without a leading zero, an optional fraction that
// needs a digit after the point, and an optional exponent that is dropped
// (left for the caller to reject as extra data) when it has no digits.
// A number with a fraction or an exponent is a float; any other is an int,
// refused past pyMaxIntDigits digits.
func (p *pyParser) number() (pyValue, error) {
	start := p.i
	if p.s[p.i] == '-' {
		p.i++
	}
	if p.i >= len(p.s) {
		return pyValue{}, errPySyntax
	}
	switch c := p.s[p.i]; {
	case c == '0':
		p.i++
	case c >= '1' && c <= '9':
		p.i++
		p.digits()
	default:
		return pyValue{}, errPySyntax
	}
	intEnd := p.i
	isFloat := false
	if p.i+1 < len(p.s) && p.s[p.i] == '.' && pyIsDigit(p.s[p.i+1]) {
		p.i += 2
		p.digits()
		isFloat = true
	}
	if p.i < len(p.s) && (p.s[p.i] == 'e' || p.s[p.i] == 'E') {
		expStart := p.i
		p.i++
		if p.i < len(p.s) && (p.s[p.i] == '+' || p.s[p.i] == '-') {
			p.i++
		}
		digitStart := p.i
		p.digits()
		if p.i > digitStart {
			isFloat = true
		} else {
			p.i = expStart
		}
	}
	lit := p.s[start:p.i]
	if isFloat {
		f, err := strconv.ParseFloat(lit, 64)
		if err != nil && !errors.Is(err, strconv.ErrRange) {
			return pyValue{}, errPySyntax
		}
		// Out of range is ±Inf (or 0 on underflow), as Python's float() gives.
		return pyValue{kind: pyFloat, f: f}, nil
	}
	digits := intEnd - start
	if lit[0] == '-' {
		digits--
	}
	if digits > pyMaxIntDigits {
		return pyValue{}, errPyRefused
	}
	if lit == "-0" {
		lit = "0"
	}
	return pyValue{kind: pyInt, num: lit}, nil
}

func (p *pyParser) digits() {
	for p.i < len(p.s) && pyIsDigit(p.s[p.i]) {
		p.i++
	}
}

func pyIsDigit(c byte) bool { return c >= '0' && c <= '9' }

// str parses the rest of a string whose opening quote was consumed.
// Control characters below U+0020 are rejected, as in Python's strict mode.
// A high surrogate escape followed by a low surrogate escape is joined into
// one code point; any other surrogate escape is kept as a lone surrogate.
func (p *pyParser) str() (string, error) {
	start := p.i
	for p.i < len(p.s) {
		c := p.s[p.i]
		if c == '"' {
			s := p.s[start:p.i]
			p.i++
			return s, nil
		}
		if c == '\\' {
			break
		}
		if c < 0x20 {
			return "", errPySyntax
		}
		p.i++
	}
	if p.i >= len(p.s) {
		return "", errPySyntax
	}
	var b strings.Builder
	b.WriteString(p.s[start:p.i])
	for p.i < len(p.s) {
		c := p.s[p.i]
		switch {
		case c == '"':
			p.i++
			return b.String(), nil
		case c < 0x20:
			return "", errPySyntax
		case c != '\\':
			b.WriteByte(c)
			p.i++
			continue
		}
		p.i++ // '\\'
		if p.i >= len(p.s) {
			return "", errPySyntax
		}
		e := p.s[p.i]
		p.i++
		switch e {
		case '"', '\\', '/':
			b.WriteByte(e)
		case 'b':
			b.WriteByte('\b')
		case 'f':
			b.WriteByte('\f')
		case 'n':
			b.WriteByte('\n')
		case 'r':
			b.WriteByte('\r')
		case 't':
			b.WriteByte('\t')
		case 'u':
			r, ok := p.hex4()
			if !ok {
				return "", errPySyntax
			}
			if utf16.IsSurrogate(r) && r < 0xDC00 &&
				p.i+1 < len(p.s) && p.s[p.i] == '\\' && p.s[p.i+1] == 'u' {
				save := p.i
				p.i += 2
				r2, ok := p.hex4()
				if !ok {
					return "", errPySyntax
				}
				if r2 >= 0xDC00 && r2 <= 0xDFFF {
					r = utf16.DecodeRune(r, r2)
				} else {
					p.i = save
				}
			}
			pyWriteRune(&b, r)
		default:
			return "", errPySyntax
		}
	}
	return "", errPySyntax
}

// hex4 reads exactly four hexadecimal digits.
func (p *pyParser) hex4() (rune, bool) {
	if p.i+4 > len(p.s) {
		return 0, false
	}
	var r rune
	for j := p.i; j < p.i+4; j++ {
		c := p.s[j]
		r <<= 4
		switch {
		case c >= '0' && c <= '9':
			r |= rune(c - '0')
		case c >= 'a' && c <= 'f':
			r |= rune(c-'a') + 10
		case c >= 'A' && c <= 'F':
			r |= rune(c-'A') + 10
		default:
			return 0, false
		}
	}
	p.i += 4
	return r, true
}

// pyWriteRune writes r as UTF-8, or a surrogate as its three-byte
// generalized UTF-8 form, which utf8.EncodeRune would turn into U+FFFD.
func pyWriteRune(b *strings.Builder, r rune) {
	if utf16.IsSurrogate(r) {
		b.WriteByte(byte(0xE0 | r>>12))
		b.WriteByte(byte(0x80 | (r>>6)&0x3F))
		b.WriteByte(byte(0x80 | r&0x3F))
		return
	}
	b.WriteRune(r)
}

// pyDecodeRune decodes the first code point of s, including a surrogate in
// generalized UTF-8 form. Other invalid bytes decode as (utf8.RuneError, 1).
func pyDecodeRune(s string) (rune, int) {
	if len(s) >= 3 && s[0] == 0xED && s[1] >= 0xA0 && s[1] <= 0xBF && s[2]&0xC0 == 0x80 {
		return 0xD000 | rune(s[1]&0x3F)<<6 | rune(s[2]&0x3F), 3
	}
	return utf8.DecodeRuneInString(s)
}

// pyDumps encodes v as Python's json.dumps(v, ensure_ascii=False) does, with
// the default separators ", " and ": ". When that text would not be valid
// UTF-8 (it would hold a lone surrogate), v is encoded as json.dumps(v)
// does instead, with every non-ASCII character escaped.
func pyDumps(v pyValue) string {
	var b strings.Builder
	if pyEncode(&b, v, false) {
		return b.String()
	}
	b.Reset()
	pyEncode(&b, v, true)
	return b.String()
}

// pyEncode writes v to b. With ascii false it returns false, leaving b
// partly written, as soon as a string holds a code point UTF-8 cannot
// encode. With ascii true it always succeeds.
func pyEncode(b *strings.Builder, v pyValue, ascii bool) bool {
	switch v.kind {
	case pyNull:
		b.WriteString("null")
	case pyBool:
		if v.b {
			b.WriteString("true")
		} else {
			b.WriteString("false")
		}
	case pyInt:
		b.WriteString(v.num)
	case pyFloat:
		b.WriteString(pyFloatRepr(v.f))
	case pyStr:
		return pyEncodeString(b, v.s, ascii)
	case pyList:
		b.WriteByte('[')
		for i := range v.items {
			if i > 0 {
				b.WriteString(", ")
			}
			if !pyEncode(b, v.items[i], ascii) {
				return false
			}
		}
		b.WriteByte(']')
	case pyObject:
		b.WriteByte('{')
		for i := range v.members {
			if i > 0 {
				b.WriteString(", ")
			}
			if !pyEncodeString(b, v.members[i].key, ascii) {
				return false
			}
			b.WriteString(": ")
			if !pyEncode(b, v.members[i].val, ascii) {
				return false
			}
		}
		b.WriteByte('}')
	}
	return true
}

const pyHexDigits = "0123456789abcdef"

// pyWriteU writes a \uXXXX escape with lower-case hex digits, as Python does.
func pyWriteU(b *strings.Builder, r rune) {
	b.WriteString(`\u`)
	b.WriteByte(pyHexDigits[r>>12&0xF])
	b.WriteByte(pyHexDigits[r>>8&0xF])
	b.WriteByte(pyHexDigits[r>>4&0xF])
	b.WriteByte(pyHexDigits[r&0xF])
}

// pyEncodeString writes s as a JSON string. Both modes escape '"', '\\' and
// the control characters below U+0020 (\b \f \n \r \t by name, the others as
// \u00XX). ASCII mode also escapes U+007F and every non-ASCII code point,
// astral ones as a surrogate pair; a byte that is not UTF-8 becomes �.
func pyEncodeString(b *strings.Builder, s string, ascii bool) bool {
	b.WriteByte('"')
	for i := 0; i < len(s); {
		c := s[i]
		if c < utf8.RuneSelf {
			switch c {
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
				if c < 0x20 || (ascii && c == 0x7F) {
					pyWriteU(b, rune(c))
				} else {
					b.WriteByte(c)
				}
			}
			i++
			continue
		}
		r, size := pyDecodeRune(s[i:])
		invalid := r == utf8.RuneError && size == 1
		switch {
		case !ascii:
			if invalid || utf16.IsSurrogate(r) {
				return false
			}
			b.WriteString(s[i : i+size])
		case invalid:
			pyWriteU(b, utf8.RuneError)
		case r >= 0x10000:
			hi, lo := utf16.EncodeRune(r)
			pyWriteU(b, hi)
			pyWriteU(b, lo)
		default:
			pyWriteU(b, r)
		}
		i += size
	}
	b.WriteByte('"')
	return true
}

// pyFloatRepr formats f as Python's json module does: NaN, Infinity and
// -Infinity by name, any other value as float.__repr__, the shortest text
// that reads back as f. repr uses positional notation, always with a
// fractional part ("2.5", "100.0", "0.0001"), when the decimal exponent is
// from -4 to 15, and otherwise exponent notation with a sign and at least
// two exponent digits ("1e-05", "1e+16", "1.5e+300").
func pyFloatRepr(f float64) string {
	switch {
	case math.IsNaN(f):
		return "NaN"
	case math.IsInf(f, 1):
		return "Infinity"
	case math.IsInf(f, -1):
		return "-Infinity"
	case f == 0:
		if math.Signbit(f) {
			return "-0.0"
		}
		return "0.0"
	}
	e := strconv.FormatFloat(f, 'e', -1, 64) // [-]d[.ddd]e±dd
	sign := ""
	if e[0] == '-' {
		sign, e = "-", e[1:]
	}
	mant, expText, _ := strings.Cut(e, "e")
	exp, _ := strconv.Atoi(expText)
	digits := strings.Replace(mant, ".", "", 1)
	decpt := exp + 1 // the value is 0.<digits> times 10**decpt
	var out string
	switch {
	case decpt <= -4 || decpt > 16:
		m := digits[:1]
		if len(digits) > 1 {
			m += "." + digits[1:]
		}
		expSign := "+"
		if exp < 0 {
			expSign, exp = "-", -exp
		}
		es := strconv.Itoa(exp)
		if len(es) < 2 {
			es = "0" + es
		}
		out = m + "e" + expSign + es
	case decpt <= 0:
		out = "0." + strings.Repeat("0", -decpt) + digits
	case decpt >= len(digits):
		out = digits + strings.Repeat("0", decpt-len(digits)) + ".0"
	default:
		out = digits[:decpt] + "." + digits[decpt:]
	}
	return sign + out
}
