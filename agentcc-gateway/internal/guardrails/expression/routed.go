package expression

import (
	"context"
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
)

// noModel is a name that no provider has and no rule lists: a character for private use.
// A rule that refuses it too does not name the model that it refuses: it lists those
// that it allows.
const noModel = "\uE000"

// maxCases bounds the cases of a rule. One with more is read as a single case.
const maxCases = 1024

// condition is a part of a rule without && and || of its own, or the opposite of one.
type condition struct {
	part node
	not  bool
}

// casesOf splits a rule at its ||, && and ! into the cases that make it true, or that
// make it false (not). All conditions of one case hold together. nil is too many.
func casesOf(n node, not bool) [][]condition {
	switch v := n.(type) {
	case *unaryNode:
		return casesOf(v.operand, !not)
	case *binaryNode:
		if v.op != "&&" && v.op != "||" {
			break
		}
		left, right := casesOf(v.left, not), casesOf(v.right, not)
		if left == nil || right == nil {
			return nil
		}
		if either := (v.op == "||") != not; either {
			if len(left)+len(right) > maxCases {
				return nil
			}
			return append(left, right...)
		}
		if len(left)*len(right) > maxCases {
			return nil
		}
		both := make([][]condition, 0, len(left)*len(right))
		for _, l := range left {
			for _, r := range right {
				both = append(both, slices.Concat(l, r))
			}
		}
		return both
	}
	return [][]condition{{{part: n, not: not}}}
}

// modelCases is casesOf for a rule that reads the model of the request, and nil for any
// other rule: that one decides the same whatever the model is called.
func modelCases(rule node) [][]condition {
	if !readsModel(rule) {
		return nil
	}
	if cases := casesOf(rule, false); cases != nil {
		return cases
	}
	return [][]condition{{{part: rule}}}
}

func readsModel(n node) bool {
	switch v := n.(type) {
	case *fieldNode:
		path := splitFieldPath(v.path)
		return len(path) > 0 && path[0] == "request" && (len(path) == 1 || path[1] == "model")
	case *unaryNode:
		return readsModel(v.operand)
	case *callNode:
		return readsModel(v.arg)
	case *listNode:
		return slices.ContainsFunc(v.items, readsModel)
	case *binaryNode:
		return readsModel(v.left) || readsModel(v.right)
	}
	return false
}

// CheckRouted implements guardrails.RoutedModelCheck. An allow rule and a deny rule can
// stand in one expression, so each of its cases is looked at alone.
func (g *ExpressionGuardrail) CheckRouted(_ context.Context, input *guardrails.CheckInput, routed []string) *guardrails.CheckResult {
	if g.parsed == nil || input == nil {
		return &guardrails.CheckResult{Pass: true}
	}
	env := buildEnv(input) // its own copy of the request
	if triggers(g.parsed, env) {
		return g.refusal()
	}
	request, ok := env["request"].(map[string]interface{})
	if !ok || len(routed) == 0 || g.cases == nil {
		return &guardrails.CheckResult{Pass: true}
	}
	// under says for each case whether the rule refuses a model called name by it.
	under := func(name string) []bool {
		request["model"] = name
		known := make(map[node]bool, len(g.cases))
		refuses := make([]bool, len(g.cases))
		for i, conditions := range g.cases {
			refuses[i] = !slices.ContainsFunc(conditions, func(c condition) bool {
				holds, seen := known[c.part]
				if !seen {
					holds = triggers(c.part, env)
					known[c.part] = holds
				}
				return holds == c.not
			})
		}
		return refuses
	}
	var others []bool // by which cases it refuses any model that it does not list
	unlisted := true
	for _, name := range routed {
		refused := under(name)
		if !slices.Contains(refused, true) {
			unlisted = false
			continue
		}
		if others == nil {
			others = under(noModel)
		}
		for i := range refused {
			if refused[i] && !others[i] {
				return g.refusal()
			}
		}
	}
	return &guardrails.CheckResult{Pass: true, Unlisted: unlisted}
}
