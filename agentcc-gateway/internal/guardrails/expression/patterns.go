package expression

import (
	"regexp"
	"regexp/syntax"
	"strings"
	"sync"
)

// patterns are the compiled patterns of all rules, so that one is not compiled for each
// request. They are compiled when a check first runs and not when its rule is read: only a
// check has a time limit. They are kept for all rules together and not with each rule, so
// that one limit holds for the memory of all. When they would take more than
// maxPatternRoom, all are dropped.
var patterns struct {
	compiled sync.Map // the pattern -> *regexp.Regexp, nil for one that cannot be compiled

	mu   sync.Mutex // held to keep or to drop
	room int64
}

const (
	maxPatternRoom = 16 << 20
	maxPattern     = 64 << 10 // the room of one; a larger one is compiled for each check
	maxPatternText = 400
)

// compilePattern is nil for a pattern that cannot be compiled.
func compilePattern(pattern string) *regexp.Regexp {
	if known, ok := patterns.compiled.Load(pattern); ok {
		return known.(*regexp.Regexp)
	}
	pattern = strings.Clone(pattern) // else it holds on to the text of its whole rule
	room := patternRoom(pattern)
	re, _ := regexp.Compile(pattern)
	if room > maxPattern {
		return re
	}
	patterns.mu.Lock()
	defer patterns.mu.Unlock()
	if patterns.room+room > maxPatternRoom {
		patterns.compiled.Clear()
		patterns.room = 0
	}
	if _, ok := patterns.compiled.LoadOrStore(pattern, re); !ok {
		patterns.room += room
	}
	return re
}

// patternRoom is at least the memory that a compiled pattern takes, in bytes. For one
// that is tied to both ends of the text, regexp keeps for each instruction the characters
// that can come next: a bracket, a choice or an end has a copy of those of what follows
// it. No copy has more than all the characters of the pattern.
func patternRoom(pattern string) int64 {
	if len(pattern) > maxPatternText {
		return maxPattern + 1
	}
	const fixed, ofInstruction, ofCharacter = 512, 160, 10
	size := patternSize{jumps: 2} // the match and the failure
	if re, err := syntax.Parse(pattern, syntax.Perl); err == nil {
		size.add(re, 1)
	}
	return fixed + (size.reads+size.jumps)*ofInstruction + (1+size.jumps)*size.characters*ofCharacter
}

// patternSize is the instructions of a compiled pattern, those that read a character and
// the others, and the ends of the ranges of characters that the first ones read.
type patternSize struct{ reads, jumps, characters int64 }

func (s *patternSize) add(re *syntax.Regexp, times int64) {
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
		times *= int64(max(re.Min, re.Max, 1))
		s.jumps += times * 2
	default:
		s.jumps += times * 2
	}
	for _, sub := range re.Sub {
		s.add(sub, times)
	}
}
