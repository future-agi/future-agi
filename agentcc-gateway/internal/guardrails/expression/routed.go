package expression

import (
	"context"
	"maps"
	"math/bits"
	"slices"
	"sync/atomic"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
)

// unlistedNames are names that no provider has and no rule lists. A rule that refuses one
// of them does not name the model that it refuses: it lists those that it allows, or it is
// about the length or the form of a name. So they are of many lengths, some of small
// letters alone, one with every letter and digit, and one with a provider in front.
var unlistedNames = [...]string{"zx", "zqx", "vkwzj", "qzxvjkwb", "jqxzvkwpfhgyb",
	"zxjqkvwb-hdfgcpmt-ynrlsuoiea-9081726354", "Bqxj/Kvwz_9081.7:hdfg"}

const allUnlisted = 1<<len(unlistedNames) - 1 // the set of all of them, a bit for each

// cases tells how a rule, or a part of one, can be true for a name. A case is one way, with
// all its conditions together. Bit s stands for the cases that fail for the unlisted names
// of the set s, and no bit is a rule that is not true. One with the bit allUnlisted names
// the model.
type cases [(allUnlisted + 1) / 64]uint64

func (c *cases) add(set uint32)     { c[set/64] |= 1 << (set % 64) }
func (c cases) has(set uint32) bool { return c[set/64]>>(set%64)&1 != 0 }

func (c cases) or(other cases) cases {
	for i := range c {
		c[i] |= other[i]
	}
	return c
}

// and is the cases of two parts that have to be true together.
func (c cases) and(other cases) (both cases) {
	for i := range c {
		for a := c[i]; a != 0; a &= a - 1 {
			of := uint32(i*64 + bits.TrailingZeros64(a))
			for j := range other {
				for b := other[j]; b != 0; b &= b - 1 {
					both.add(of | uint32(j*64+bits.TrailingZeros64(b)))
				}
			}
		}
	}
	return both
}

// part is a rule that reads the model of the request, split at its &&, || and !, down to
// its conditions.
type part struct {
	op        byte   // '&' or '|' between parts, '!' of the one part, 0 for a condition
	parts     []part // of op
	condition node

	// is is '=' or '!' for request.model == text and request.model != text, the usual ones.
	is   byte
	text string

	readsModel, readsOther bool
	// holdsFor is the set of unlisted names for which a condition holds that reads nothing
	// but the model, with known. It is computed when it is first asked for.
	holdsFor atomic.Uint32
}

const known = allUnlisted + 1

// split makes p the rule n.
func (p *part) split(n node) {
	p.condition = n
	switch v := n.(type) {
	case *unaryNode:
		not := true
		for inner, ok := v.operand.(*unaryNode); ok; inner, ok = v.operand.(*unaryNode) {
			v, not = inner, !not
		}
		if !not {
			p.split(v.operand)
			return
		}
		p.op, p.parts = '!', make([]part, 1)
		p.parts[0].split(v.operand)
	case *chainNode:
		p.op, p.parts = v.op[0], make([]part, len(v.parts))
		for i := range v.parts {
			p.parts[i].split(v.parts[i])
		}
	default:
		p.reads(n)
		if v, ok := n.(*binaryNode); ok && p.readsModel && !p.readsOther && (v.op == "==" || v.op == "!=") {
			_, isField := v.left.(*fieldNode)
			if text, ok := v.right.(*literalNode); ok && isField && text.isText {
				p.is, p.text = v.op[0], text.value.(string)
			}
		}
		return
	}
	for i := range p.parts {
		p.readsModel, p.readsOther = p.readsModel || p.parts[i].readsModel, p.readsOther || p.parts[i].readsOther
	}
	if !p.readsModel {
		p.op, p.parts = 0, nil // one condition, the same for every name
	}
}

// reads notes which fields the condition n reads.
func (p *part) reads(n node) {
	switch v := n.(type) {
	case *fieldNode:
		if v.isModel() {
			p.readsModel = true
			return
		}
		p.readsOther = true
		p.readsModel = p.readsModel || v.isRequest()
	case *unaryNode:
		p.reads(v.operand)
	case *callNode:
		p.reads(v.arg)
	case *listNode:
		if v.fixed != nil {
			return
		}
		for _, item := range v.items {
			p.reads(item)
		}
	case *chainNode:
		for _, item := range v.parts {
			p.reads(item)
		}
	case *binaryNode:
		p.reads(v.left)
		p.reads(v.right)
	}
}

// isRequest says that n is the whole request, with its model, and isModel that it is that.
func (n *fieldNode) isRequest() bool { return len(n.parts) == 1 && n.parts[0] == "request" }
func (n *fieldNode) isModel() bool {
	return len(n.parts) == 2 && n.parts[0] == "request" && n.parts[1] == "model"
}

// namesAtOnce is how many names a rule is asked about in one walk.
const namesAtOnce = 4

// question asks a rule about names of the model, in one walk. Each condition is asked about
// all of them together, so a pattern is compiled once at most.
type question struct {
	ctx     context.Context
	env     env
	request map[string]interface{} // of env
	names   int
	each    []interface{} // the names, and the unlisted ones after them
	stopped bool
}

// answers are for each name the cases in which a part is true, and those in which it is not.
type answers [namesAtOnce]struct{ yes, no cases }

// ask puts the answers of p into out, which has none yet.
func (p *part) ask(q *question, out *answers) {
	switch p.op {
	case 0:
		p.askCondition(q, out)
		return
	case '!':
		p.parts[0].ask(q, out)
		for i := range out {
			out[i].yes, out[i].no = out[i].no, out[i].yes
		}
		return
	}
	p.parts[0].ask(q, out)
	next := new(answers)
	for i := 1; i < len(p.parts) && !q.stopped; i++ {
		*next = answers{}
		p.parts[i].ask(q, next)
		out.join(p.op, next, q.names)
	}
}

// join makes out the answers of two parts with op between them.
func (out *answers) join(op byte, next *answers, names int) {
	for name := range names {
		a, b := &out[name], &next[name]
		if op == '&' {
			a.yes, a.no = a.yes.and(b.yes), a.no.or(b.no)
		} else {
			a.yes, a.no = a.yes.or(b.yes), a.no.and(b.no)
		}
	}
}

func (p *part) askCondition(q *question, out *answers) {
	if q.stopped = q.ctx.Err() != nil; q.stopped {
		return
	}
	if !p.readsModel {
		holds := triggers(p.condition, q.env)
		for name := range q.names {
			if holds {
				out[name].yes.add(0)
			} else {
				out[name].no.add(0)
			}
		}
		return
	}
	names, set := q.each[:q.names], p.holdsFor.Load()
	if set == 0 {
		names = q.each
	}
	holds := p.holds(q, names)
	if set == 0 {
		set = holds>>q.names | known
		if !p.readsOther {
			p.holdsFor.Store(set)
		}
	}
	set &^= known
	for name := range q.names {
		if holds>>name&1 != 0 {
			out[name].yes.add(allUnlisted &^ set)
		} else {
			out[name].no.add(set)
		}
	}
}

// holds is the set of names for which the condition p holds.
func (p *part) holds(q *question, names []interface{}) (set uint32) {
	if p.is != 0 {
		for i, name := range names {
			if (toString(name) == p.text) == (p.is == '=') {
				set |= 1 << i
			}
		}
		return set
	}
	values := q.evalEach(p.condition, names)
	for i := range names {
		if holds, _ := toBool(values.of(i)); holds {
			set |= 1 << i
		}
	}
	return set
}

// valueOfEach is what a part of a condition is for each of several names, or the same for
// all of them.
type valueOfEach struct {
	same interface{}
	each []interface{}
}

func (v valueOfEach) of(name int) interface{} {
	if v.each != nil {
		return v.each[name]
	}
	return v.same
}

// evalEach is eval for each of names in place of the model.
func (q *question) evalEach(n node, names []interface{}) valueOfEach {
	switch v := n.(type) {
	case *fieldNode:
		return q.fieldOfEach(v, names)
	case *callNode:
		return q.evalEach(v.arg, names).to(called(v.fn))
	case *unaryNode:
		return q.evalEach(v.operand, names).to(opposite)
	case *binaryNode:
		left := q.evalEach(v.left, names)
		return computeEach(v.op, left, q.evalEach(v.right, names))
	case *chainNode:
		return combine(len(names), q.evalAll(v.parts, names), chainOf(v.op))
	case *listNode:
		if v.fixed == nil {
			return combine(len(names), q.evalAll(v.items, names), listOf)
		}
	}
	return valueOfEach{same: eval(n, q.env)}
}

func called(fn string) func(interface{}) interface{} {
	return func(value interface{}) interface{} { return call(fn, value) }
}

func opposite(value interface{}) interface{} { return not(value) }

func listOf(items []interface{}) interface{} { return slices.Clone(items) }

func (q *question) evalAll(nodes []node, names []interface{}) []valueOfEach {
	all := make([]valueOfEach, len(nodes))
	for i, n := range nodes {
		all[i] = q.evalEach(n, names)
	}
	return all
}

func (q *question) fieldOfEach(field *fieldNode, names []interface{}) valueOfEach {
	switch {
	case field.isRequest():
		requests := make([]interface{}, len(names))
		for i, name := range names {
			request := maps.Clone(q.request)
			request["model"] = name
			requests[i] = request
		}
		return valueOfEach{each: requests}
	case field.isModel():
		return valueOfEach{each: names}
	}
	return valueOfEach{same: resolveField(q.env, field.parts)}
}

// to is what of makes of v. It is not put into evalEach, which calls itself and stays small
// on the stack.
//
//go:noinline
func (v valueOfEach) to(of func(interface{}) interface{}) valueOfEach {
	if v.each == nil {
		return valueOfEach{same: of(v.same)}
	}
	each := make([]interface{}, len(v.each))
	for i, value := range v.each {
		each[i] = of(value)
	}
	return valueOfEach{each: each}
}

// computeEach is left op right. A pattern that is the same for all names is compiled once.
func computeEach(op string, left, right valueOfEach) valueOfEach {
	switch {
	case op == "matches" && right.each == nil:
		re := compilePattern(toString(right.same))
		return left.to(func(value interface{}) interface{} { return re != nil && re.MatchString(toString(value)) })
	case right.each == nil:
		return left.to(func(value interface{}) interface{} { return compute(op, value, right.same) })
	case left.each == nil:
		return right.to(func(value interface{}) interface{} { return compute(op, left.same, value) })
	}
	each := make([]interface{}, len(left.each))
	for i := range each {
		each[i] = compute(op, left.each[i], right.each[i])
	}
	return valueOfEach{each: each}
}

// chainOf is the value of parts with op, && or ||, between them.
func chainOf(op string) func(parts []interface{}) interface{} {
	return func(parts []interface{}) interface{} {
		for _, value := range parts {
			if holds, _ := toBool(value); holds != (op == "&&") {
				return holds
			}
		}
		return op == "&&"
	}
}

// combine is what of makes of the parts, for each name, and once when they are the same for
// all of them.
func combine(names int, parts []valueOfEach, of func([]interface{}) interface{}) valueOfEach {
	values := make([]interface{}, len(parts))
	if !slices.ContainsFunc(parts, func(part valueOfEach) bool { return part.each != nil }) {
		for i, part := range parts {
			values[i] = part.same
		}
		return valueOfEach{same: of(values)}
	}
	each := make([]interface{}, names)
	for name := range each {
		for i, part := range parts {
			values[i] = part.of(name)
		}
		each[name] = of(values)
	}
	return valueOfEach{each: each}
}

// split is the rule of g, split when it is first asked for.
func (g *ExpressionGuardrail) split() *part {
	g.once.Do(func() { g.rule.split(g.parsed) })
	return &g.rule
}

// checkRoute asks the rule about the model that the request in e asks for and about the
// names under which it is sent. An allow rule and a deny rule can stand in one expression,
// so what counts for a routed name is that one case of the rule names it.
func (g *ExpressionGuardrail) checkRoute(ctx context.Context, e env, request map[string]interface{}, route guardrails.Route) *guardrails.CheckResult {
	rule, unlisted := g.split(), route.Another
	for routed := range slices.Chunk(route.Names, namesAtOnce-1) {
		q := question{ctx: ctx, env: e, request: request, names: 1 + len(routed), each: []interface{}{request["model"]}}
		for _, name := range slices.Concat(routed, unlistedNames[:]) {
			q.each = append(q.each, name)
		}
		var got answers
		rule.ask(&q, &got)
		if q.stopped {
			return &guardrails.CheckResult{Err: ctx.Err()}
		}
		if got[0].yes != (cases{}) {
			return g.refusal()
		}
		for i := range routed {
			if got[1+i].yes.has(allUnlisted) {
				return g.refusal()
			}
			unlisted = unlisted && got[1+i].yes != (cases{})
		}
	}
	return &guardrails.CheckResult{Pass: true, Unlisted: unlisted}
}
