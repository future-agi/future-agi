// Package startregexp finds a regular expression only where a match can start. Its
// expressions have a few fixed starts, such as "sk-". To look for them takes much less
// time than to run the expression over the whole text, and the matches are the same.
package startregexp

import (
	"regexp"
	"regexp/syntax"
	"slices"
	"strings"
	"unicode"
)

// Before says what comes before a match. The match does not include it.
type Before int

const (
	// Word is \b.
	Word Before = iota
	// Token is the start of the text, a character that no token has, or a JSON escape (a
	// backslash and a letter, or a backslash, u and four hex digits), whose last character
	// would otherwise read as part of the token.
	Token
)

// Regexp is an expression with fixed starts.
type Regexp struct {
	before Before
	starts []string
	fold   bool      // upper and lower case are the same, as with (?i)
	first  [256]bool // the first bytes of starts
	expr   *regexp.Regexp
}

// The two characters beside A-Z that (?i) takes for a letter.
const (
	longS  = "\u017f" // s
	kelvin = "\u212a" // k
)

// MustCompile compiles expr, which may begin with (?i). It panics when a match of expr can
// start with none of starts, when expr itself says what comes before a match (^ or \b), and
// when a start is not in lower case although expr begins with (?i).
func MustCompile(before Before, starts []string, expr string) *Regexp {
	re := &Regexp{before: before, starts: starts, expr: regexp.MustCompile(`\A(?:` + expr + `)`)}
	parsed, err := syntax.Parse(expr, syntax.Perl)
	if err != nil {
		panic(err)
	}
	expr, re.fold = strings.CutPrefix(expr, "(?i)")
	for _, start := range starts {
		if re.fold && start != strings.ToLower(start) {
			panic("startregexp: not in lower case: " + start)
		}
		re.first[start[0]] = true
		if re.fold {
			re.first[start[0]&^0x20] = true
			re.first[longS[0]] = re.first[longS[0]] || start[0] == 's'
			re.first[kelvin[0]] = re.first[kelvin[0]] || start[0] == 'k'
		}
	}
	prog, err := syntax.Compile(parsed.Simplify())
	if err != nil {
		panic(err)
	}
	if !startsWithOneOf(prog, prog.Start, starts, re.fold) {
		panic("startregexp: a match can start with none of " + strings.Join(starts, ", ") + ": " + expr)
	}
	return re
}

// startsWithOneOf reports whether all that prog matches from pc on starts with one of starts.
func startsWithOneOf(prog *syntax.Prog, pc int, starts []string, fold bool) bool {
	if slices.Contains(starts, "") {
		return true
	}
	inst := &prog.Inst[pc]
	switch inst.Op {
	case syntax.InstAlt, syntax.InstAltMatch:
		return startsWithOneOf(prog, int(inst.Out), starts, fold) && startsWithOneOf(prog, int(inst.Arg), starts, fold)
	case syntax.InstCapture, syntax.InstNop:
		return startsWithOneOf(prog, int(inst.Out), starts, fold)
	case syntax.InstRune, syntax.InstRune1:
		runes := inst.Rune
		if len(runes) == 1 {
			if syntax.Flags(inst.Arg)&syntax.FoldCase != 0 && !fold {
				return false // a (?i) further inside
			}
			runes = []rune{runes[0], runes[0]}
		}
		for i := 0; i < len(runes); i += 2 {
			for r := runes[i]; r <= runes[i+1]; r++ {
				var rest []string
				for _, start := range starts {
					if want := rune(start[0]); r == want || fold && sameFold(r, want) {
						rest = append(rest, start[1:])
					}
				}
				if len(rest) == 0 || !startsWithOneOf(prog, int(inst.Out), rest, fold) {
					return false
				}
			}
		}
		return true
	}
	return inst.Op == syntax.InstFail
}

func sameFold(a, b rune) bool {
	for r := unicode.SimpleFold(a); r != a; r = unicode.SimpleFold(r) {
		if r == b {
			return true
		}
	}
	return a == b
}

// MatchString reports whether s has a match.
func (re *Regexp) MatchString(s string) bool { return re.next(s, 0) != nil }

// ReplaceAllString is regexp.Regexp's.
func (re *Regexp) ReplaceAllString(s, template string) string {
	return re.replaceAll(s, func(dst []byte, at []int) []byte { return re.expr.ExpandString(dst, template, s, at) })
}

// ReplaceAllStringFunc is regexp.Regexp's.
func (re *Regexp) ReplaceAllStringFunc(s string, with func(string) string) string {
	return re.replaceAll(s, func(dst []byte, at []int) []byte { return append(dst, with(s[at[0]:at[1]])...) })
}

func (re *Regexp) replaceAll(s string, with func(dst []byte, at []int) []byte) string {
	var out []byte
	end := 0
	for at := re.next(s, 0); at != nil; at = re.next(s, end) {
		out = with(append(out, s[end:at[0]]...), at)
		end = at[1]
	}
	if end == 0 {
		return s
	}
	return string(append(out, s[end:]...))
}

// next is the first match in s at from or later, as FindStringSubmatchIndex gives it. The
// match before it, if any, ends at from.
func (re *Regexp) next(s string, from int) []int {
	for i := from; i < len(s); i++ {
		if !re.first[s[i]] || !re.comesAfter(s, from, i) || !re.startsAt(s[i:]) {
			continue
		}
		if at := re.expr.FindStringSubmatchIndex(s[i:]); at != nil {
			for k := range at {
				if at[k] >= 0 {
					at[k] += i
				}
			}
			return at
		}
	}
	return nil
}

func (re *Regexp) startsAt(s string) bool {
	for _, start := range re.starts {
		if strings.HasPrefix(s, start) || re.fold && hasFoldedPrefix(s, start) {
			return true
		}
	}
	return false
}

// hasFoldedPrefix is strings.HasPrefix in which upper and lower case are the same. prefix is
// in lower case.
func hasFoldedPrefix(s, prefix string) bool {
	for i := range len(prefix) {
		switch want := prefix[i]; {
		case s == "":
			return false
		case s[0] == want || s[0] >= 'A' && s[0] <= 'Z' && s[0]|0x20 == want:
			s = s[1:]
		case want == 's' && strings.HasPrefix(s, longS):
			s = s[len(longS):]
		case want == 'k' && strings.HasPrefix(s, kelvin):
			s = s[len(kelvin):]
		default:
			return false
		}
	}
	return true
}

// comesAfter reports whether a match can start at i: whether before stands there, at from or
// later for a Token.
func (re *Regexp) comesAfter(s string, from, i int) bool {
	if re.before == Word {
		return (i > 0 && isWordByte(s[i-1])) != isWordByte(s[i])
	}
	if i == 0 {
		return true
	}
	if i == from {
		return false // the character before it belongs to the match before
	}
	if !isWordByte(s[i-1]) {
		// With (?i), a class without s and k is one without the two other characters too.
		return !re.fold || !strings.HasSuffix(s[:i], longS) && !strings.HasSuffix(s[:i], kelvin)
	}
	letter := func(b byte) byte {
		if re.fold {
			return b | 0x20
		}
		return b
	}
	return i-2 >= from && s[i-2] == '\\' && strings.IndexByte("bfnrt", letter(s[i-1])) >= 0 ||
		i-6 >= from && s[i-6] == '\\' && letter(s[i-5]) == 'u' && isHex(s[i-4:i])
}

func isWordByte(b byte) bool {
	return b == '_' || b >= '0' && b <= '9' || b >= 'A' && b <= 'Z' || b >= 'a' && b <= 'z'
}

func isHex(s string) bool {
	return strings.Trim(s, "0123456789abcdefABCDEF") == ""
}
