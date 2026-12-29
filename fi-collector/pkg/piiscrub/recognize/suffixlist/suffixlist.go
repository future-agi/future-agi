// Package suffixlist matches the ICANN rules in tldextract's packaged snapshot.
package suffixlist

import (
	_ "embed"
	"strings"
	"sync"

	"golang.org/x/net/idna"
	"golang.org/x/text/cases"
	"golang.org/x/text/language"
)

//go:embed tld_set_snapshot.dat
var snapshot string

var icann = parseSnapshot(snapshot)

// Unlike cases.Fold, cases.Lower can be stateful. Reuse casers without
// sharing one between concurrent lookups; full lowercasing matches str.lower.
var lowerCasers = sync.Pool{New: func() any {
	c := cases.Lower(language.Und)
	return &c
}}

// A node represents a suffix; children add a label on its left.
type node struct {
	children  map[string]*node
	exact     bool
	wildcard  bool // *.suffix
	exception bool // !suffix
}

func parseSnapshot(data string) *node {
	_, data, hasBegin := strings.Cut(data, "// ===BEGIN ICANN DOMAINS===")
	data, _, hasEnd := strings.Cut(data, "// ===END ICANN DOMAINS===")
	if !hasBegin || !hasEnd {
		panic("suffixlist: missing ICANN section in embedded snapshot")
	}

	root := new(node)
	for line := range strings.Lines(data) {
		rule, _, _ := strings.Cut(line, "//")
		rule = strings.TrimSpace(rule)
		if rule == "" {
			continue
		}
		rule, exception := strings.CutPrefix(rule, "!")
		rule, wildcard := strings.CutPrefix(rule, "*.")
		labels := strings.Split(rule, ".")
		n := root
		for i := len(labels) - 1; i >= 0; i-- {
			n = n.addLabel(labels[i])
		}
		switch {
		case exception:
			n.exception = true
		case wildcard:
			n.wildcard = true
		default:
			n.exact = true
		}
	}
	return root
}

func (n *node) addLabel(label string) *node {
	if child := n.children[label]; child != nil {
		return child
	}
	if n.children == nil {
		n.children = make(map[string]*node)
	}
	child := new(node)
	n.children[label] = child
	// tldextract decodes xn-- labels before comparing with the Unicode PSL.
	// Index the corresponding valid A-label once instead; unlisted or malformed
	// labels have no exact match, but can still be covered by a wildcard rule.
	if ascii, err := idna.Registration.ToASCII(label); err == nil && ascii != label {
		n.children[ascii] = child
	}
	return child
}

// SuffixStart returns the index of the first label in the longest listed
// ICANN suffix. Like tldextract, it returns len(labels) for an unknown TLD
// rather than applying an implicit wildcard.
func SuffixStart(labels []string) int {
	start := len(labels)
	n := icann
	for i := len(labels) - 1; i >= 0; i-- {
		if n.wildcard {
			start = i
		}
		if len(n.children) == 0 {
			break
		}
		label := labels[i]
		child := n.children[label]
		if child == nil {
			c := lowerCasers.Get().(*cases.Caser)
			child = n.children[c.String(label)]
			lowerCasers.Put(c)
		}
		if child == nil {
			break
		}
		if child.exception {
			return i + 1
		}
		if child.exact {
			start = i
		}
		n = child
	}
	return start
}
