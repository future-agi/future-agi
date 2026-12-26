package expression

import (
	"regexp"
	"regexp/syntax"
	"runtime"
	"strings"
	"sync/atomic"
	"unicode/utf8"
)

// pattern is a pattern that stands in a rule. It keeps what was compiled of it when it is
// plain and small and there is room, so that it is not compiled for each request. What it
// keeps goes with its rule, when a policy is changed or deleted. Each other pattern is
// compiled for each check. None is compiled when its rule is read: only a check has a time
// limit.
type pattern struct {
	kept atomic.Pointer[regexp.Regexp]
	room atomic.Int64 // that it takes, 0 until it is counted
}

const (
	maxPatterns   = 16 << 20 // the room of all patterns that are kept, of all rules together
	maxPattern    = 64 << 10 // of one
	maxPatternLen = 400
	maxRepeats    = 50
	maxRanges     = 32 // of a class
)

var roomOfPatterns atomic.Int64

// compile is nil for a pattern that cannot be compiled. text is always the same one.
func (p *pattern) compile(text string) *regexp.Regexp {
	if re := p.kept.Load(); re != nil {
		return re
	}
	re, err := regexp.Compile(text)
	if err != nil {
		return nil
	}
	room := p.room.Load()
	if room == 0 {
		room = patternRoom(text)
		p.room.Store(room)
	}
	if room > maxPattern {
		return re
	}
	if roomOfPatterns.Add(room) > maxPatterns || !p.kept.CompareAndSwap(nil, re) {
		roomOfPatterns.Add(-room)
		return re
	}
	runtime.AddCleanup(p, func(room int64) { roomOfPatterns.Add(-room) }, room)
	return re
}

// patternRoom is at least the memory that a compiled pattern takes, in bytes, and more
// than maxPattern for one that is not kept. For one that is tied to both ends of a text,
// regexp keeps for each instruction the characters that can come next: a bracket, a choice
// or an end has a copy of those of what follows it. No copy has more than all the
// characters of the pattern.
func patternRoom(text string) int64 {
	if len(text) > maxPatternLen || !plain(text) {
		return maxPattern + 1
	}
	re, err := syntax.Parse(text, syntax.Perl)
	if err != nil {
		return maxPattern + 1
	}
	const fixed, ofInstruction, ofCharacter = 512, 160, 10
	size := patternSize{jumps: 2} // the match and the failure
	size.add(re, 1)
	if size.repeats > maxRepeats {
		return maxPattern + 1
	}
	copies := int64(1)
	if size.tied {
		copies += size.jumps
	}
	return fixed + (size.reads+size.jumps)*ofInstruction + copies*size.characters*ofCharacter + size.read*4
}

// patternSize is the instructions of a compiled pattern, those that read a character and
// the others, and the ends of the ranges of characters that the first ones read. read is
// all that was read of these ends: the compiled pattern holds on to it, however few of
// them are left. repeats is how often its most repeated part stands in it.
type patternSize struct {
	reads, jumps, characters, read, repeats int64
	tied                                    bool // to the beginning of a text
}

func (s *patternSize) add(re *syntax.Regexp, times int64) {
	s.read += int64(cap(re.Rune))
	s.repeats = max(s.repeats, times)
	switch re.Op {
	case syntax.OpLiteral:
		ends := int64(2)
		if re.Flags&syntax.FoldCase != 0 {
			ends = 8 // up to four letters are the same one
		}
		s.reads += times * int64(len(re.Rune))
		s.characters += times * int64(len(re.Rune)) * ends
	case syntax.OpCharClass:
		s.reads += times
		s.characters += times * int64(len(re.Rune))
	case syntax.OpAnyChar, syntax.OpAnyCharNotNL:
		s.reads += times
		s.characters += times * 4
	case syntax.OpConcat:
	case syntax.OpAlternate:
		s.jumps += times * int64(len(re.Sub))
	case syntax.OpRepeat:
		s.jumps += times * 2 * int64(1+max(re.Max-re.Min, 0)) // one for each that can be left out
		times *= int64(max(re.Min, re.Max, 1))
	default:
		s.tied = s.tied || re.Op == syntax.OpBeginText
		s.jumps += times * 2
	}
	for _, sub := range re.Sub {
		s.add(sub, times)
	}
}

// plain says that text has nothing but ASCII signs, and that its classes are short lists of
// them. What such a pattern takes, in memory and in time to read, grows with its text. A
// class that names a table, as \pL or a range up to some far letter, can take any amount
// of both, also when nothing is left of it.
func plain(text string) bool {
	for ok := true; text != ""; {
		if inClass, isClass := strings.CutPrefix(text, "["); isClass {
			text, ok = afterClass(inClass)
		} else {
			text, ok = afterSign(text, "ABDSWbdswz")
		}
		if !ok {
			return false
		}
	}
	return true
}

// afterClass is what follows a class, given what follows its opening bracket.
func afterClass(text string) (rest string, ok bool) {
	named := "dsw"
	if rest, isOpposite := strings.CutPrefix(text, "^"); isOpposite {
		text, named = rest, ""
	}
	for ranges := range maxRanges + 1 {
		if rest, ends := strings.CutPrefix(text, "]"); ends && ranges > 0 {
			return rest, true
		}
		if strings.HasPrefix(text, "[:") {
			break
		}
		if text, ok = afterSign(text, named); !ok {
			break
		}
		if len(text) > 1 && text[0] == '-' && text[1] != ']' {
			if text, ok = afterSign(text[1:], ""); !ok {
				break
			}
		}
	}
	return "", false
}

// afterSign is text without its first sign, which can have a backslash before it. named are
// the letters that may stand behind one, beside those for a tab or a line.
func afterSign(text, named string) (rest string, ok bool) {
	sign, escaped := strings.CutPrefix(text, `\`)
	if sign == "" || sign[0] >= utf8.RuneSelf {
		return "", false
	}
	isLetterOrDigit := sign[0]|0x20 >= 'a' && sign[0]|0x20 <= 'z' || sign[0] >= '0' && sign[0] <= '9'
	return sign[1:], !escaped || !isLetterOrDigit || strings.IndexByte("afnrtv"+named, sign[0]) >= 0
}
