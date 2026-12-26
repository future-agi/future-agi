package expression

import (
	"regexp"
	"strings"
	"sync"
	"sync/atomic"
)

// patterns are the compiled patterns of all rules, so that one is not compiled for each
// request. They are compiled when a check first runs and not when its rule is read: only a
// check has a time limit. They take up to maxPatterns, by cost, and are dropped all at once
// when they are more.
var patterns struct {
	compiled sync.Map // the pattern -> *regexp.Regexp, nil for one that cannot be compiled
	cost     atomic.Int64
}

const (
	maxPatterns = 256 << 10
	maxPattern  = 16 << 10 // a dearer one is compiled each time
)

// patternCost is about the room that a compiled pattern takes: a counted repetition can
// make a short one large.
func patternCost(pattern string) int64 {
	if strings.Contains(pattern, "{") {
		return int64(len(pattern)) * 100
	}
	return int64(len(pattern)) + 1
}

// compilePattern is nil for a pattern that cannot be compiled.
func compilePattern(pattern string) *regexp.Regexp {
	if known, ok := patterns.compiled.Load(pattern); ok {
		return known.(*regexp.Regexp)
	}
	re, _ := regexp.Compile(pattern)
	cost := patternCost(pattern)
	if cost > maxPattern {
		return re
	}
	if patterns.cost.Add(cost) > maxPatterns {
		patterns.compiled.Clear()
		patterns.cost.Store(cost)
	}
	patterns.compiled.Store(pattern, re)
	return re
}
