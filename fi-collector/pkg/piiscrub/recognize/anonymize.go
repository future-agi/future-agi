package recognize

import (
	"cmp"
	"slices"
	"strings"
)

// Keep the documented token selection for large sets of findings.
const exactConflictLimit = 2000

// Anonymize replaces findings with entity tokens. Up to exactConflictLimit
// it applies same-entity overlap merging, containment and score conflicts,
// then the reference space merge. Above it each overlapping run gets one
// token. Findings must lie inside text on rune boundaries.
func Anonymize(text string, findings []Finding) string {
	out, _ := anonymize(text, findings)
	return out
}

type orderedFinding struct {
	Finding
	ordinal int
}

// The work count is local to this call: one unit per finding visited or sort
// comparison. Copying text and inspecting intervening spaces are linear in
// the text length, independent of the number of conflicts.
func anonymize(text string, findings []Finding) (string, int) {
	if len(findings) == 0 {
		return text, 0
	}
	order := make([]orderedFinding, len(findings))
	for i, f := range findings {
		if f.Start < 0 || f.End > len(text) || f.Start > f.End {
			panic("recognize: finding out of range")
		}
		order[i] = orderedFinding{Finding: f, ordinal: i}
	}
	work := len(order)
	cover := len(order) > exactConflictLimit
	slices.SortFunc(order, func(a, b orderedFinding) int {
		work++
		if a.Start != b.Start {
			return cmp.Compare(a.Start, b.Start)
		}
		if a.End != b.End {
			if cover {
				return cmp.Compare(b.End, a.End)
			}
			return cmp.Compare(a.End, b.End)
		}
		return cmp.Compare(a.ordinal, b.ordinal)
	})
	if cover {
		return anonymizeCovering(text, order, work)
	}

	// Within an entity, each nonempty overlap component is passed forward
	// to its last contributor by the reference merge. Keep both orders:
	// first contributor for containment and rendering, last for ties and
	// space merging. Empty ranges don't participate in an overlap.
	type component struct {
		Finding
		last int
		keep bool
	}
	parts := make([]component, 0, len(order))
	active := make(map[string]int)
	owner := make([]int, len(order))
	for i, f := range order {
		work++
		if f.Start < f.End {
			if k, ok := active[f.Entity]; ok && f.Start < parts[k].End {
				p := &parts[k]
				p.End = max(p.End, f.End)
				p.Score = max(p.Score, f.Score)
				p.last, owner[i] = i, k
				continue
			}
			active[f.Entity] = len(parts)
		}
		owner[i] = len(parts)
		parts = append(parts, component{Finding: f.Finding, last: i})
	}

	// Among components starting together, only the longest can survive;
	// for identical ranges, highest score wins, latest contributor on a tie.
	// A prior start contains the winner iff its end reaches the winner's end.
	furthest := -1
	for i := 0; i < len(parts); {
		best := i
		j := i + 1
		work++
		for j < len(parts) && parts[j].Start == parts[i].Start {
			work++
			a, b := &parts[j], &parts[best]
			if a.End > b.End || (a.End == b.End && (a.Score > b.Score || (a.Score == b.Score && a.last > b.last))) {
				best = j
			}
			j++
		}
		if parts[best].End > furthest {
			parts[best].keep = true
			furthest = parts[best].End
		}
		i = j
	}

	// A component's last contributor starts inside it. Thus the spaces
	// inspected between successive contributors never need a second scan.
	prev := -1
	for i, k := range owner {
		work++
		p := &parts[k]
		if !p.keep || p.last != i {
			continue
		}
		if prev >= 0 && parts[prev].Entity == p.Entity && spaceGap(text, parts[prev].End, p.Start) {
			parts[prev].End = p.End
			p.keep = false
		} else {
			prev = k
		}
	}

	// Emit tokens by start, copying only text outside the covered union.
	var b strings.Builder
	b.Grow(len(text))
	pos := 0
	for _, p := range parts {
		work++
		if !p.keep {
			continue
		}
		if pos < p.Start {
			b.WriteString(text[pos:p.Start])
		}
		b.WriteString(token(p.Entity))
		pos = max(pos, p.End)
	}
	b.WriteString(text[pos:])
	return b.String(), work
}

func token(entity string) string {
	if entity == EntitySSN {
		return "<SSN>"
	}
	return "<" + entity + ">"
}

// anonymizeID mirrors _without_overlaps: touching runs stay distinct and
// the highest score in an overlap wins (earliest start, then end on ties).
func anonymizeID(text string, found []Finding, sign func(string) string) string {
	if len(found) == 0 {
		return text
	}
	slices.SortStableFunc(found, func(a, b Finding) int {
		if a.Start != b.Start {
			return cmp.Compare(a.Start, b.Start)
		}
		return cmp.Compare(a.End, b.End)
	})
	var out strings.Builder
	pos := 0
	for i := 0; i < len(found); {
		best := found[i]
		start, end := best.Start, best.End
		i++
		for i < len(found) && found[i].Start < end {
			f := found[i]
			end = max(end, f.End)
			if f.Score > best.Score {
				best = f
			}
			i++
		}
		out.WriteString(text[pos:start])
		label := token(best.Entity)
		if sign == nil {
			out.WriteString(label)
		} else {
			out.WriteString(label[:len(label)-1])
			out.WriteByte(':')
			out.WriteString(sign(text[start:end]))
			out.WriteByte('>')
		}
		pos = end
	}
	out.WriteString(text[pos:])
	return out.String()
}

// spaceGap implements Python's ^( )+$ including its optional final newline.
func spaceGap(text string, from, to int) bool {
	if from >= to {
		return false
	}
	spaces := strings.TrimSuffix(text[from:to], "\n")
	return spaces != "" && strings.Trim(spaces, " ") == ""
}

// The covering strategy keeps the first (start, longest, input order) token
// of each overlapping run. Merely touching findings remain separate.
func anonymizeCovering(text string, order []orderedFinding, work int) (string, int) {
	var b strings.Builder
	b.Grow(len(text))
	pos := 0
	for _, f := range order {
		work++
		if f.Start >= pos {
			b.WriteString(text[pos:f.Start])
			b.WriteString(token(f.Entity))
		}
		pos = max(pos, f.End)
	}
	b.WriteString(text[pos:])
	return b.String(), work
}
