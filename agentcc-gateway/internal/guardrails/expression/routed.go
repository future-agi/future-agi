package expression

import (
	"context"
	"math/bits"
	"sync/atomic"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
)

// unlistedNames are names that no provider has and no rule lists. A rule that refuses one
// of them does not name the model that it refuses: it lists those that it allows, or it is
// about the length or the form of a name. So they are as different as names can be: a short
// one, a long one with every letter and digit, and one with a provider in front.
var unlistedNames = [...]string{"zx", "zxjqkvwb-hdfgcpmt-ynrlsuoiea-9081726354", "Bqxj/Kvwz_9081.7:hdfg"}

const allUnlisted = 1<<len(unlistedNames) - 1 // the set of all of them, a bit for each

// cases tells how a rule, or a part of one, can be true for the routed name. A case is one
// way, with all its conditions together. Bit s stands for the cases that fail for the
// unlisted names of the set s, and 0 is a rule that is not true. One with the bit
// allUnlisted names the routed model.
type cases uint8

// with is the cases of two parts that have to be true together.
func (a cases) with(b cases) (both cases) {
	for ; a != 0; a &= a - 1 {
		of := bits.TrailingZeros8(uint8(a))
		for rest := b; rest != 0; rest &= rest - 1 {
			both |= 1 << (of | bits.TrailingZeros8(uint8(rest)))
		}
	}
	return both
}

// part is a rule that reads the model of the request, split at its &&, || and !, down to
// its conditions.
type part struct {
	op          string // of left and right, "" for a condition
	left, right *part
	condition   node
	is, isNot   string // the text of request.model == "text", or != "text", the usual ones

	readsModel, readsOther bool
	// holdsFor is the set of unlisted names for which a condition holds that reads nothing
	// but the model, with known. It is computed when it is first asked for.
	holdsFor atomic.Uint32
}

const known = allUnlisted + 1

func partOf(n node) *part {
	p := &part{condition: n}
	switch v := n.(type) {
	case *unaryNode:
		p.op, p.left = v.op, partOf(v.operand)
	case *binaryNode:
		if v.op == "&&" || v.op == "||" {
			p.op, p.left, p.right = v.op, partOf(v.left), partOf(v.right)
		}
	}
	if p.op == "" {
		p.reads(n)
		if v, ok := n.(*binaryNode); ok && p.readsModel && !p.readsOther {
			_, isField := v.left.(*fieldNode)
			if text, ok := v.right.(*literalNode); ok && isField && text.isText {
				switch v.op {
				case "==":
					p.is = text.value.(string)
				case "!=":
					p.isNot = text.value.(string)
				}
			}
		}
		return p
	}
	for _, half := range []*part{p.left, p.right} {
		if half != nil {
			p.readsModel, p.readsOther = p.readsModel || half.readsModel, p.readsOther || half.readsOther
		}
	}
	if !p.readsModel {
		p.op, p.left, p.right = "", nil, nil // one condition, the same for every name
	}
	return p
}

// reads notes which fields the condition n reads.
func (p *part) reads(n node) {
	switch v := n.(type) {
	case *fieldNode:
		if len(v.parts) == 2 && v.parts[0] == "request" && v.parts[1] == "model" {
			p.readsModel = true
			return
		}
		p.readsOther = true
		p.readsModel = p.readsModel || len(v.parts) > 0 && v.parts[0] == "request" && (len(v.parts) == 1 || v.parts[1] == "model")
	case *unaryNode:
		p.reads(v.operand)
	case *callNode:
		p.reads(v.arg)
	case *listNode:
		for _, item := range v.items {
			p.reads(item)
		}
	case *binaryNode:
		p.reads(v.left)
		p.reads(v.right)
	}
}

// question asks a rule about one routed name.
type question struct {
	ctx     context.Context
	env     env
	request map[string]interface{} // of env
	name    string
	asked   int // conditions, to look at ctx from time to time
	stopped bool
}

// ask gives the cases in which p is true, and those in which it is not.
func (p *part) ask(q *question) (yes, no cases) {
	if q.stopped {
		return 0, 0
	}
	switch p.op {
	case "!":
		no, yes = p.left.ask(q)
		return yes, no
	case "&&":
		leftYes, leftNo := p.left.ask(q)
		rightYes, rightNo := p.right.ask(q)
		return leftYes.with(rightYes), leftNo | rightNo
	case "||":
		leftYes, leftNo := p.left.ask(q)
		rightYes, rightNo := p.right.ask(q)
		return leftYes | rightYes, leftNo.with(rightNo)
	}
	if q.asked++; q.asked%256 == 0 && q.ctx.Err() != nil {
		q.stopped = true
		return 0, 0
	}
	if p.holds(q, q.name) {
		return 1 << (allUnlisted &^ p.unlisted(q, true)), 0
	}
	return 0, 1 << p.unlisted(q, false)
}

// holds says whether the condition p does for name, which request["model"] is.
func (p *part) holds(q *question, name string) bool {
	switch {
	case p.is != "":
		return name == p.is
	case p.isNot != "":
		return name != p.isNot
	}
	return triggers(p.condition, q.env)
}

// unlisted is the set of unlisted names for which the condition p holds. routed says
// whether it holds for the routed name.
func (p *part) unlisted(q *question, routed bool) uint32 {
	switch {
	case !p.readsModel && routed:
		return allUnlisted
	case !p.readsModel:
		return 0
	case !p.readsOther:
		if set := p.holdsFor.Load(); set&known != 0 {
			return set &^ known
		}
	}
	set := uint32(0)
	for i, name := range unlistedNames {
		q.request["model"] = name
		if p.holds(q, name) {
			set |= 1 << i
		}
	}
	q.request["model"] = q.name
	if !p.readsOther {
		p.holdsFor.Store(set | known)
	}
	return set
}

// checkRoute asks the rule, which lets the request in env pass, about the names under which
// it is sent. An allow rule and a deny rule can stand in one expression, so what counts is
// that one case of it names the routed model.
func (g *ExpressionGuardrail) checkRoute(ctx context.Context, e env, route guardrails.Route) *guardrails.CheckResult {
	request, ok := e["request"].(map[string]interface{})
	if !ok || len(route.Names) == 0 || !g.rule.readsModel {
		return &guardrails.CheckResult{Pass: true}
	}
	q, unlisted := question{ctx: ctx, env: e, request: request}, route.Another
	for _, name := range route.Names {
		q.name, request["model"] = name, name
		refuses, _ := g.rule.ask(&q)
		switch {
		case q.stopped:
			return &guardrails.CheckResult{Err: ctx.Err()}
		case refuses&(1<<allUnlisted) != 0:
			return g.refusal()
		case refuses == 0:
			unlisted = false
		}
	}
	return &guardrails.CheckResult{Pass: true, Unlisted: unlisted}
}
