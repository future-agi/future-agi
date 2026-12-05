package recognize

import (
	"sort"
	"strings"
)

// exactConflictLimit bounds the number of findings handled with the exact
// anonymizer steps, which compare every finding with every other one. Above
// it, Anonymize replaces each maximal run of overlapping findings with one
// token instead (see anonymizeCovering): every character any finding covers
// is still replaced, so the result never keeps more of the text.
const exactConflictLimit = 2000

// Anonymize replaces findings in text with entity tokens, as Presidio's
// AnonymizerEngine does with the default conflict strategy
// (MERGE_SIMILAR_OR_CONTAINED) and a replace operator per entity: "<SSN>" for
// US_SSN and "<ENTITY>" for every other entity.
//
// The steps, in order:
//  1. Stable sort by (start, end).
//  2. Same-entity merge: each finding is merged into the first other finding
//     of the same entity it overlaps (touching spans do not overlap); the
//     other finding grows in place.
//  3. Conflicts across entities: a finding is dropped when another finding
//     contains it, or has the same span and at least the same score (the
//     earlier one loses a tie). Partial overlaps both stay.
//  4. Consecutive findings of the same entity separated only by ASCII spaces
//     (optionally followed by one final newline, as Python's "$" allows) are
//     merged.
//  5. Replacement from the end of the text backwards; a finding that runs into
//     an already replaced span is clipped at its start.
//
// Findings must lie inside text on rune boundaries; Anonymize panics on a
// finding out of range (without quoting the text).
func Anonymize(text string, findings []Finding) string {
	if len(findings) == 0 {
		return text
	}
	for _, f := range findings {
		if f.Start < 0 || f.End > len(text) || f.Start > f.End {
			panic("recognize: finding out of range")
		}
	}
	if len(findings) > exactConflictLimit {
		return anonymizeCovering(text, findings)
	}
	items := make([]*span, len(findings))
	for i, f := range findings {
		items[i] = &span{entity: f.Entity, start: f.Start, end: f.End, score: f.Score}
	}
	sort.SliceStable(items, func(i, j int) bool {
		if items[i].start != items[j].start {
			return items[i].start < items[j].start
		}
		return items[i].end < items[j].end
	})
	kept := mergeSameEntity(items)
	kept = dropConflicts(kept)
	kept = mergeSpaceSeparated(text, kept)
	return replaceSpans(text, kept)
}

// token is the replacement of one entity (_TOKEN_NAMES, with "<ENTITY>" as
// the fallback).
func token(entity string) string {
	if entity == EntitySSN {
		return "<SSN>"
	}
	return "<" + entity + ">"
}

// span is the anonymizer's mutable RecognizerResult.
type span struct {
	entity     string
	start, end int
	score      float64
}

// removeFirst is Python's list.remove: drop the first element equal to x (same
// span, entity and score).
func removeFirst(list []*span, x *span) []*span {
	for i, s := range list {
		if *s == *x {
			return append(list[:i:i], list[i+1:]...)
		}
	}
	return list
}

// overlap is RecognizerResult.intersects: the overlap length, 0 for spans
// that only touch or are apart.
func overlap(a, b *span) int {
	if a.end < b.start || b.end < a.start {
		return 0
	}
	return min(a.end, b.end) - max(a.start, b.start)
}

// mergeSameEntity is the first loop of
// _remove_conflicts_and_get_text_manipulation_data. "others" holds the
// findings not yet processed, in order, followed by the findings already
// kept; a merge grows the other finding in place.
func mergeSameEntity(sorted []*span) []*span {
	others := append([]*span(nil), sorted...)
	var kept []*span
	for _, r := range sorted {
		others = removeFirst(others, r)
		merged := false
		for _, o := range others {
			if o.entity != r.entity || overlap(r, o) == 0 {
				continue
			}
			o.start = min(r.start, o.start)
			o.end = max(r.end, o.end)
			o.score = max(r.score, o.score)
			merged = true
			break
		}
		if !merged {
			others = append(others, r)
			kept = append(kept, r)
		}
	}
	return kept
}

// dropConflicts is the second loop of
// _remove_conflicts_and_get_text_manipulation_data.
func dropConflicts(in []*span) []*span {
	others := append([]*span(nil), in...)
	var kept []*span
	for _, r := range in {
		others = removeFirst(others, r)
		conflicted := false
		for _, o := range others {
			if hasConflict(r, o) {
				conflicted = true
				break
			}
		}
		if !conflicted {
			others = append(others, r)
			kept = append(kept, r)
		}
	}
	return kept
}

// hasConflict is RecognizerResult.has_conflict.
func hasConflict(r, o *span) bool {
	if r.start == o.start && r.end == o.end {
		return r.score <= o.score
	}
	return o.start <= r.start && o.end >= r.end
}

// mergeSpaceSeparated is _merge_entities_with_whitespace_between, over the
// order the conflict step produced.
func mergeSpaceSeparated(text string, in []*span) []*span {
	var out []*span
	var prev *span
	for _, r := range in {
		if prev != nil && prev.entity == r.entity && spaceGap(text, prev.end, r.start) {
			out = removeFirst(out, prev)
			r.start = prev.start
		}
		out = append(out, r)
		prev = r
	}
	return out
}

// spaceGap reports whether re.search(r"^( )+$", text[from:to]) matches with
// Python's re: one or more U+0020, optionally followed by a single final "\n"
// ("$" also matches before a newline at the end of the string).
func spaceGap(text string, from, to int) bool {
	if from >= to {
		return false
	}
	gap := strings.TrimSuffix(text[from:to], "\n")
	return gap != "" && strings.Trim(gap, " ") == ""
}

// replaceSpans is the anonymizer's _operate with TextReplaceBuilder: spans
// are applied in descending (start, end) order, each one clipped to end no
// later than the start of the span applied before it.
func replaceSpans(text string, spans []*span) string {
	order := append([]*span(nil), spans...)
	sort.SliceStable(order, func(i, j int) bool {
		if order[i].start != order[j].start {
			return order[i].start > order[j].start
		}
		return order[i].end > order[j].end
	})
	type piece struct {
		start, end int
		token      string
	}
	pieces := make([]piece, len(order))
	last := len(text)
	for i, s := range order {
		pieces[i] = piece{start: s.start, end: min(s.end, last), token: token(s.entity)}
		last = s.start
	}
	// Python rebuilds the string once per span; emitting the pieces from the
	// lowest start gives the same text in one pass.
	var b strings.Builder
	b.Grow(len(text))
	pos := 0
	for i := len(pieces) - 1; i >= 0; i-- {
		p := pieces[i]
		b.WriteString(text[pos:p.start])
		b.WriteString(p.token)
		pos = p.end
	}
	b.WriteString(text[pos:])
	return b.String()
}

// anonymizeCovering replaces every maximal run of overlapping findings with
// the token of the run's first finding (by start, then longest). Touching
// findings stay separate tokens. It is used above exactConflictLimit.
func anonymizeCovering(text string, findings []Finding) string {
	order := append([]Finding(nil), findings...)
	sort.SliceStable(order, func(i, j int) bool {
		if order[i].Start != order[j].Start {
			return order[i].Start < order[j].Start
		}
		return order[i].End > order[j].End
	})
	var b strings.Builder
	b.Grow(len(text))
	pos := 0
	for i := 0; i < len(order); {
		start, end, entity := order[i].Start, order[i].End, order[i].Entity
		j := i + 1
		for j < len(order) && order[j].Start < end {
			end = max(end, order[j].End)
			j++
		}
		// The previous run ended at or before this start.
		b.WriteString(text[pos:start])
		b.WriteString(token(entity))
		pos = end
		i = j
	}
	b.WriteString(text[pos:])
	return b.String()
}
