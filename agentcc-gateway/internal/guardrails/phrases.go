package guardrails

import (
	"context"
	"slices"
	"sort"
	"strings"
)

// minPhrase is the length of the shortest phrase that is looked for: shorter
// ones are too common to tell.
const minPhrase = 5

// phraseCounter counts many phrases in long texts, reading each text once.
type phraseCounter struct {
	phrases []string          // sorted, each once, none shorter than minPhrase
	inside  []int             // the longest other phrase that each begins with, or -1
	starts  map[string][2]int // where the phrases with these first minPhrase bytes are
}

func newPhraseCounter(phrases []string) phraseCounter {
	slices.Sort(phrases)
	phrases = slices.Compact(phrases)
	c := phraseCounter{phrases: phrases, inside: make([]int, len(phrases)), starts: map[string][2]int{}}
	for i, phrase := range phrases {
		in := i - 1
		for in >= 0 && !strings.HasPrefix(phrase, phrases[in]) {
			in = c.inside[in]
		}
		c.inside[i] = in
		at, ok := c.starts[phrase[:minPhrase]]
		if !ok {
			at[0] = i
		}
		at[1] = i + 1
		c.starts[phrase[:minPhrase]] = at
	}
	return c
}

// count is how often each phrase is in texts, as strings.Count counts it, or
// the error of ctx when that ends first.
func (c phraseCounter) count(ctx context.Context, texts ...string) ([]int, error) {
	counts, ends := make([]int, len(c.phrases)), make([]int, len(c.phrases))
	base := 0 // where text begins in all the texts
	for _, text := range texts {
		for i := 0; i+minPhrase <= len(text); i++ {
			at, ok := c.starts[text[i:i+minPhrase]]
			if (ok || i&0xffff == 0) && ctx.Err() != nil {
				return nil, ctx.Err()
			}
			if !ok {
				continue
			}
			// The last phrase that sorts before the rest of the text is, or
			// begins with, the longest phrase that is here.
			rest := text[i:]
			k := at[0] + sort.Search(at[1]-at[0], func(n int) bool { return c.phrases[at[0]+n] > rest }) - 1
			if k < at[0] {
				continue
			}
			for k >= 0 && !strings.HasPrefix(rest, c.phrases[k]) {
				k = c.inside[k]
			}
			for ; k >= 0; k = c.inside[k] {
				if base+i >= ends[k] {
					counts[k]++
					ends[k] = base + i + len(c.phrases[k])
				}
			}
		}
		base += len(text)
	}
	return counts, nil
}
