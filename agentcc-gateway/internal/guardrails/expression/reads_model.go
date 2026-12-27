package expression

// ReadsModel implements guardrails.ModelRule: the rule has request.model or the whole
// request in it. It goes by the words of the rule, so it can say yes for a field below
// request.model, which no request has.
func (g *ExpressionGuardrail) ReadsModel() bool {
	tokens, _ := tokenizeMode(g.expr, false)
	for i, t := range tokens {
		if t.kind != tokIdent || t.val != "request" || i > 0 && tokens[i-1].kind == tokDot {
			continue
		}
		// The list ends with a token of its own, so there is a next one, and one after a dot.
		if tokens[i+1].kind != tokDot || tokens[i+2].val == "model" {
			return true
		}
	}
	return false
}
