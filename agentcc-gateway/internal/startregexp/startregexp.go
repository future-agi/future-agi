// Package startregexp runs a regular expression only where a match can start. It makes a table
// of how a match can begin from the expression, and to go through that takes much less time
// than to run the expression over the whole text. The matches are the same.
//
// It runs the expression once from each such place. So a part of it without an upper limit
// must not read past a place where the next match can start: with http[^@]+@, a text full
// of "http" would take time that grows with the square of its length.
package startregexp

import (
	"fmt"
	"regexp"
	"regexp/syntax"
	"slices"
	"strings"
	"unicode"
	"unicode/utf8"
)

// tableDepth is how many characters of a match the table knows. The rest is left to the
// expression. maxStates is how many states a table has at most.
const tableDepth, maxStates = 12, 256

// The states of the table with a meaning of their own.
const (
	noMatch  = 0 // no match begins like this
	mayMatch = 1 // the expression has to tell
	begin    = 2 // before the first byte
)

// Regexp is a compiled expression.
type Regexp struct {
	table [][256]uint8   // the state after a byte, for each state
	word  bool           // a match starts with \b
	token bool           // see MustCompileToken
	fold  bool           // the expression begins with (?i)
	first *regexp.Regexp // the expression at the start of a text
	later *regexp.Regexp // the expression behind one byte, which \b looks at
}

// MustCompile is regexp.MustCompile. It panics when expr matches the empty text, and when its
// table would have more than maxStates states.
//
// The table knows ASCII only. At a byte beyond that it leaves the place to the expression
// when expr can have any character beyond ASCII there, such as U+017F, which (?i) takes for
// an s. A match never starts inside such a character. A broken byte is a character of its
// own, as for regexp.
func MustCompile(expr string) *Regexp {
	re := &Regexp{
		fold:  strings.HasPrefix(expr, "(?i)"),
		first: regexp.MustCompile(`\A(?:` + expr + `)`),
		later: regexp.MustCompile(`\A(?s:.)(?:` + expr + `)`),
	}
	parsed, err := syntax.Parse(expr, syntax.Perl)
	if err != nil {
		panic(err)
	}
	prog, err := syntax.Compile(parsed.Simplify())
	if err != nil {
		panic(err)
	}
	start := []uint32{uint32(prog.Start)}
	re.word = len(steps(prog, start, false)) == 0
	states := [][]uint32{noMatch: nil, mayMatch: nil, begin: steps(prog, start, true)}
	if mayEnd(prog, states[begin]) {
		panic("startregexp: matches the empty text: " + expr)
	}
	known := map[string]uint8{}
	depth := []int{begin: 0}
	re.table = make([][256]uint8, begin, len(states))
	for state := begin; state < len(states); state++ {
		var after [256]uint8
		for b := range after {
			after[b] = noMatch
			var next []uint32
			for _, pc := range states[state] {
				inst := &prog.Inst[pc]
				if b < utf8.RuneSelf && inst.MatchRune(rune(b)) {
					next = append(next, inst.Out)
				} else if b >= utf8.RuneSelf && readsBeyondASCII(inst) {
					after[b] = mayMatch // the table does not know longer characters
				}
			}
			if next == nil {
				continue
			}
			reads := steps(prog, next, true)
			key := fmt.Sprint(reads)
			id, seen := known[key]
			switch {
			case len(reads) == 0:
			case seen:
				after[b] = id
			case mayEnd(prog, reads) || depth[state]+1 == tableDepth:
				after[b] = mayMatch
			case len(states) == maxStates:
				panic("startregexp: too many ways for a match to begin: " + expr)
			default:
				after[b] = uint8(len(states))
				known[key] = after[b]
				states, depth = append(states, reads), append(depth, depth[state]+1)
			}
		}
		re.table = append(re.table, after)
	}
	return re
}

func mayEnd(prog *syntax.Prog, reads []uint32) bool {
	return slices.ContainsFunc(reads, func(pc uint32) bool { return prog.Inst[pc].Op == syntax.InstMatch })
}

// MustCompileToken is MustCompile for a token: before a match is the start of the text, a
// character that no token has, or a JSON escape (a backslash and a letter, or a backslash, u
// and four hex digits), whose last character would otherwise read as part of the token. The
// match does not include it, and it is not a part of the match before. expr must not begin
// with ^ or \b: it runs as if the text began at the token.
func MustCompileToken(expr string) *Regexp {
	re := MustCompile(expr)
	re.token = true
	return re
}

// steps is where prog reads its next character, or ends, from each of from. Without
// boundary it does not pass a \b.
func steps(prog *syntax.Prog, from []uint32, boundary bool) (reads []uint32) {
	seen := make([]bool, len(prog.Inst))
	for len(from) > 0 {
		pc := from[len(from)-1]
		from = from[:len(from)-1]
		if seen[pc] {
			continue
		}
		seen[pc] = true
		switch inst := &prog.Inst[pc]; inst.Op {
		case syntax.InstAlt, syntax.InstAltMatch:
			from = append(from, inst.Out, inst.Arg)
		case syntax.InstEmptyWidth:
			if boundary || syntax.EmptyOp(inst.Arg) != syntax.EmptyWordBoundary {
				from = append(from, inst.Out)
			}
		case syntax.InstCapture, syntax.InstNop:
			from = append(from, inst.Out)
		case syntax.InstFail:
		default:
			reads = append(reads, pc)
		}
	}
	slices.Sort(reads)
	return reads
}

func readsBeyondASCII(inst *syntax.Inst) bool {
	if inst.Rune[len(inst.Rune)-1] >= utf8.RuneSelf {
		return true
	}
	// A single letter with (?i) stands for all its cases.
	if len(inst.Rune) == 1 && syntax.Flags(inst.Arg)&syntax.FoldCase != 0 {
		for r := unicode.SimpleFold(inst.Rune[0]); r != inst.Rune[0]; r = unicode.SimpleFold(r) {
			if r >= utf8.RuneSelf {
				return true
			}
		}
	}
	return false
}

// MatchString is regexp.Regexp's.
func (re *Regexp) MatchString(s string) bool { return re.next(s, 0) != nil }

// FindAllStringIndex is regexp.Regexp's.
func (re *Regexp) FindAllStringIndex(s string, n int) (all [][]int) {
	for at := re.next(s, 0); at != nil && (n < 0 || len(all) < n); at = re.next(s, at[1]) {
		all = append(all, at[:2:2])
	}
	return all
}

// ReplaceAllString is regexp.Regexp's.
func (re *Regexp) ReplaceAllString(s, template string) string {
	return re.replaceAll(s, func(dst []byte, at []int) []byte { return re.first.ExpandString(dst, template, s, at) })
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
	first := &re.table[begin]
	for i, size := from, 1; i < len(s); i += size {
		size = 1
		if first[s[i]] == noMatch {
			continue
		}
		if s[i] >= utf8.RuneSelf {
			_, size = utf8.DecodeRuneInString(s[i:]) // no match starts inside a character
		}
		if !re.canStart(s, from, i) {
			continue
		}
		var at []int
		begin := i
		if i == 0 || re.token {
			at = re.first.FindStringSubmatchIndex(s[i:])
		} else if at = re.later.FindStringSubmatchIndex(s[i-1:]); at != nil {
			begin, at[0] = i-1, 1
		}
		if at != nil {
			for k := range at {
				if at[k] >= 0 {
					at[k] += begin
				}
			}
			return at
		}
	}
	return nil
}

// canStart reports whether what is at i and right before it can be a match and what comes
// before one.
func (re *Regexp) canStart(s string, from, i int) bool {
	if re.word && i > 0 && isWordByte(s[i-1]) == isWordByte(s[i]) { // only saves the expression
		return false
	}
	state := uint8(begin)
	for k := i; state != mayMatch; k++ {
		if k == len(s) {
			return false
		}
		if state = re.table[state][s[k]]; state == noMatch {
			return false
		}
	}
	return !re.token || re.tokenCanStart(s, from, i)
}

func (re *Regexp) tokenCanStart(s string, from, i int) bool {
	if i == 0 {
		return true
	}
	if i == from {
		return false // the character before it belongs to the match before
	}
	if !isWordByte(s[i-1]) {
		// With (?i), a class without s and k is one without U+017F and U+212A too.
		return !re.fold || !strings.HasSuffix(s[:i], "\u017f") && !strings.HasSuffix(s[:i], "\u212a")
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
