package expression

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"math"
	"regexp"
	"strconv"
	"strings"
	"sync"

	"github.com/futureagi/agentcc-gateway/internal/credentials"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
)

// ExpressionGuardrail evaluates a user-defined expression against
// request/response data to determine if a guardrail should trigger.
type ExpressionGuardrail struct {
	name    string
	expr    string
	message string
	parsed  node

	once sync.Once // for rule
	rule part      // parsed, for checkRoute
}

// New creates an ExpressionGuardrail from config.
func New(name string, cfg map[string]interface{}) *ExpressionGuardrail {
	g := &ExpressionGuardrail{name: name}
	if cfg != nil {
		if v, ok := cfg["expression"].(string); ok {
			g.expr = v
		}
		if v, ok := cfg["message"].(string); ok {
			g.message = v
		}
	}
	if g.expr != "" {
		parsed, err := parse(g.expr)
		if err == nil {
			g.parsed = parsed
		} else {
			// Not the rule itself: it can name customers' models and teams.
			slog.Warn("guardrail expression cannot be read, the check passes everything", "guardrail", name)
		}
	}
	if g.message == "" {
		g.message = "Expression rule triggered: " + g.expr
	}
	return g
}

func (g *ExpressionGuardrail) Name() string            { return g.name }
func (g *ExpressionGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// ChecksRequestOnly marks that Check never reads the InspectionRequest.
func (g *ExpressionGuardrail) ChecksRequestOnly() {}

// ComputesOnly marks that Check only computes.
func (g *ExpressionGuardrail) ComputesOnly() bool { return true }

// RealtimeReady rejects the legacy invalid-expression sentinel before a speech
// provider is dialed. HTTP callers retain their existing Check behavior.
func (g *ExpressionGuardrail) RealtimeReady() error {
	if g.parsed == nil {
		return fmt.Errorf("expression is missing or invalid")
	}
	_, err := parseMode(g.expr, true)
	return err
}

func (g *ExpressionGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if g.parsed == nil || input == nil {
		return &guardrails.CheckResult{Pass: true}
	}

	env := buildEnv(input) // its own copy of the request
	if request, ok := env["request"].(map[string]interface{}); ok && len(input.Route.Names) > 0 && g.split().readsModel {
		return g.checkRoute(ctx, env, request, input.Route)
	}
	if triggers(g.parsed, env) {
		return g.refusal()
	}
	return &guardrails.CheckResult{Pass: true, Score: 0.0}
}

func triggers(n node, e env) bool {
	triggered, _ := toBool(eval(n, e))
	return triggered
}

func (g *ExpressionGuardrail) refusal() *guardrails.CheckResult {
	return &guardrails.CheckResult{
		Pass:    false,
		Score:   1.0,
		Message: g.message,
	}
}

// IsExpressionConfig returns true if the config has an "expression" key.
func IsExpressionConfig(cfg map[string]interface{}) bool {
	if cfg == nil {
		return false
	}
	_, ok := cfg["expression"].(string)
	return ok
}

// --- Environment ---

// env maps field paths to values for expression evaluation.
type env map[string]interface{}

func buildEnv(input *guardrails.CheckInput) env {
	e := make(env)

	if input.Request != nil {
		reqJSON, _ := json.Marshal(input.Request)
		var reqMap map[string]interface{}
		json.Unmarshal(reqJSON, &reqMap)
		e["request"] = reqMap
	}

	if input.Response != nil {
		respJSON, _ := json.Marshal(input.Response)
		var respMap map[string]interface{}
		json.Unmarshal(respJSON, &respMap)
		e["response"] = respMap
	}

	if input.Metadata != nil {
		metaMap := make(map[string]interface{}, len(input.Metadata))
		for k, v := range input.Metadata {
			// An expression never reads a credential (the plugin's copy
			// already leaves them out): it could test it a character at
			// a time.
			if credentials.IsMetadataKey(k) {
				continue
			}
			metaMap[k] = v
		}
		e["metadata"] = metaMap
	}

	return e
}

func resolveField(e env, parts []string) interface{} {
	var current interface{} = map[string]interface{}(e)
	for _, p := range parts {
		switch v := current.(type) {
		case map[string]interface{}:
			current = v[p]
		case []interface{}:
			idx, err := strconv.Atoi(p)
			if err != nil || idx < 0 || idx >= len(v) {
				return nil
			}
			current = v[idx]
		default:
			return nil
		}
	}
	return current
}

func splitFieldPath(path string) []string {
	var parts []string
	var current strings.Builder
	for i := 0; i < len(path); i++ {
		switch path[i] {
		case '.':
			if current.Len() > 0 {
				parts = append(parts, current.String())
				current.Reset()
			}
		case '[':
			if current.Len() > 0 {
				parts = append(parts, current.String())
				current.Reset()
			}
		case ']':
			if current.Len() > 0 {
				parts = append(parts, current.String())
				current.Reset()
			}
		default:
			current.WriteByte(path[i])
		}
	}
	if current.Len() > 0 {
		parts = append(parts, current.String())
	}
	return parts
}

// --- AST ---

type node interface {
	nodeType() string
}

type literalNode struct {
	value  interface{}
	isText bool // a string that is no number, so that compare compares it as text
}

func (n *literalNode) nodeType() string { return "literal" }

// textNode is not put into parsePrimary, as chained.
//
//go:noinline
func textNode(text string) node {
	_, isNumber := toFloat(text)
	return &literalNode{value: text, isText: !isNumber}
}

type fieldNode struct {
	path  string
	parts []string // of path
}

func (n *fieldNode) nodeType() string { return "field" }

type binaryNode struct {
	op      string
	left    node
	right   node
	pattern *pattern // for matches, when its pattern stands in the rule
}

func (n *binaryNode) nodeType() string { return "binary" }

// newBinary is not put into parseComparison, as chained.
//
//go:noinline
func newBinary(op string, left, right node) node {
	n := &binaryNode{op: op, left: left, right: right}
	if literal, ok := right.(*literalNode); ok && op == "matches" {
		if _, ok := literal.value.(string); ok {
			n.pattern = new(pattern)
		}
	}
	return n
}

// chainNode is two or more parts that are joined by && or by ||. It is one node, so that a
// long chain takes no more of the stack than a short one.
type chainNode struct {
	op    string
	parts []node
}

func (n *chainNode) nodeType() string { return "chain" }

// chained is left op right, and left with one part more when it is a chain with op itself.
// It is not put into parseOr and parseAnd, which are called again for brackets in brackets:
// they stay small on the stack.
//
//go:noinline
func chained(left node, op string, right node) node {
	if chain, ok := left.(*chainNode); ok && chain.op == op {
		chain.parts = append(chain.parts, right)
		return chain
	}
	return &chainNode{op: op, parts: []node{left, right}}
}

type unaryNode struct {
	op      string
	operand node
}

func (n *unaryNode) nodeType() string { return "unary" }

type callNode struct {
	fn  string
	arg node
}

func (n *callNode) nodeType() string { return "call" }

type listNode struct {
	items []node
	fixed []interface{} // the values of items when all are literals
}

func (n *listNode) nodeType() string { return "list" }

// --- Tokenizer ---

type tokenKind int

const (
	tokEOF tokenKind = iota
	tokIdent
	tokNumber
	tokString
	tokOp
	tokLParen
	tokRParen
	tokLBrack
	tokRBrack
	tokComma
	tokDot
	tokBang
)

type token struct {
	kind tokenKind
	val  string
}

func tokenizeMode(input string, strict bool) ([]token, error) {
	var tokens []token
	i := 0
	for i < len(input) {
		ch := input[i]

		// Skip whitespace.
		if ch == ' ' || ch == '\t' || ch == '\n' || ch == '\r' {
			i++
			continue
		}

		// String literal.
		if ch == '"' || ch == '\'' {
			quote := ch
			i++
			start := i
			for i < len(input) && input[i] != quote {
				if input[i] == '\\' && i+1 < len(input) {
					i++
				}
				i++
			}
			if strict && i == len(input) {
				return nil, fmt.Errorf("unterminated expression string")
			}
			tokens = append(tokens, token{tokString, input[start:i]})
			if i < len(input) {
				i++ // skip closing quote
			}
			continue
		}

		// Number.
		if ch >= '0' && ch <= '9' {
			start := i
			for i < len(input) && ((input[i] >= '0' && input[i] <= '9') || input[i] == '.') {
				i++
			}
			tokens = append(tokens, token{tokNumber, input[start:i]})
			continue
		}

		// Identifier or keyword.
		if isIdentStart(ch) {
			start := i
			for i < len(input) && isIdentPart(input[i]) {
				i++
			}
			tokens = append(tokens, token{tokIdent, input[start:i]})
			continue
		}

		// Operators.
		if ch == '=' && i+1 < len(input) && input[i+1] == '=' {
			tokens = append(tokens, token{tokOp, "=="})
			i += 2
			continue
		}
		if ch == '!' && i+1 < len(input) && input[i+1] == '=' {
			tokens = append(tokens, token{tokOp, "!="})
			i += 2
			continue
		}
		if ch == '>' && i+1 < len(input) && input[i+1] == '=' {
			tokens = append(tokens, token{tokOp, ">="})
			i += 2
			continue
		}
		if ch == '<' && i+1 < len(input) && input[i+1] == '=' {
			tokens = append(tokens, token{tokOp, "<="})
			i += 2
			continue
		}
		if ch == '&' && i+1 < len(input) && input[i+1] == '&' {
			tokens = append(tokens, token{tokOp, "&&"})
			i += 2
			continue
		}
		if ch == '|' && i+1 < len(input) && input[i+1] == '|' {
			tokens = append(tokens, token{tokOp, "||"})
			i += 2
			continue
		}
		if ch == '>' {
			tokens = append(tokens, token{tokOp, ">"})
			i++
			continue
		}
		if ch == '<' {
			tokens = append(tokens, token{tokOp, "<"})
			i++
			continue
		}
		if ch == '!' {
			tokens = append(tokens, token{tokBang, "!"})
			i++
			continue
		}
		if ch == '(' {
			tokens = append(tokens, token{tokLParen, "("})
			i++
			continue
		}
		if ch == ')' {
			tokens = append(tokens, token{tokRParen, ")"})
			i++
			continue
		}
		if ch == '[' {
			tokens = append(tokens, token{tokLBrack, "["})
			i++
			continue
		}
		if ch == ']' {
			tokens = append(tokens, token{tokRBrack, "]"})
			i++
			continue
		}
		if ch == ',' {
			tokens = append(tokens, token{tokComma, ","})
			i++
			continue
		}
		if ch == '.' {
			tokens = append(tokens, token{tokDot, "."})
			i++
			continue
		}

		// Keep the legacy HTTP parser permissive; realtime cannot discard input.
		if strict {
			return nil, fmt.Errorf("invalid expression character")
		}
		i++
	}
	tokens = append(tokens, token{tokEOF, ""})
	return tokens, nil
}

func isIdentStart(ch byte) bool {
	return (ch >= 'a' && ch <= 'z') || (ch >= 'A' && ch <= 'Z') || ch == '_'
}

func isIdentPart(ch byte) bool {
	return isIdentStart(ch) || (ch >= '0' && ch <= '9')
}

// --- Parser ---

type parser struct {
	tokens []token
	pos    int
	strict bool
	err    error
}

func parse(expr string) (node, error) {
	return parseMode(expr, false)
}

func parseMode(expr string, strict bool) (node, error) {
	tokens, err := tokenizeMode(expr, strict)
	if err != nil {
		return nil, err
	}
	p := &parser{tokens: tokens, strict: strict}
	n := p.parseOr()
	if p.err != nil {
		return nil, p.err
	}
	if strict {
		if err := validateRealtimeNode(n); err != nil {
			return nil, err
		}
	}
	if p.current().kind != tokEOF {
		return nil, fmt.Errorf("unexpected token: %s", p.current().val)
	}
	return n, nil
}

func (p *parser) current() token {
	if p.pos >= len(p.tokens) {
		return token{tokEOF, ""}
	}
	return p.tokens[p.pos]
}

func (p *parser) advance() token {
	t := p.current()
	p.pos++
	return t
}

func (p *parser) parseOr() node {
	left := p.parseAnd()
	for p.current().kind == tokOp && p.current().val == "||" {
		p.advance()
		left = chained(left, "||", p.parseAnd())
	}
	return left
}

func (p *parser) parseAnd() node {
	left := p.parseComparison()
	for p.current().kind == tokOp && p.current().val == "&&" {
		p.advance()
		left = chained(left, "&&", p.parseComparison())
	}
	return left
}

func (p *parser) parseComparison() node {
	left := p.parseUnary()

	// Handle infix operators: ==, !=, >, <, >=, <=, contains, matches, in, startsWith, endsWith.
	// Do NOT consume && or || here — those are handled by parseAnd/parseOr.
	for {
		cur := p.current()
		if cur.kind == tokOp && cur.val != "&&" && cur.val != "||" {
			op := cur.val
			p.advance()
			right := p.parseUnary()
			left = newBinary(op, left, right)
			continue
		}
		if cur.kind == tokIdent {
			switch cur.val {
			case "contains", "matches", "in", "startsWith", "endsWith":
				op := cur.val
				p.advance()
				right := p.parseUnary()
				left = newBinary(op, left, right)
				continue
			}
		}
		break
	}

	return left
}

func (p *parser) parseUnary() node {
	if p.current().kind == tokBang {
		p.advance()
		operand := p.parseUnary()
		return &unaryNode{op: "!", operand: operand}
	}
	return p.parsePrimary()
}

func (p *parser) parsePrimary() node {
	cur := p.current()

	// Parenthesized expression.
	if cur.kind == tokLParen {
		p.advance()
		n := p.parseOr()
		if p.current().kind == tokRParen {
			p.advance()
		} else if p.strict {
			p.err = fmt.Errorf("missing closing parenthesis")
		}
		return n
	}

	// List literal.
	if cur.kind == tokLBrack {
		return p.parseList()
	}

	// String literal.
	if cur.kind == tokString {
		p.advance()
		return textNode(cur.val)
	}

	// Number literal.
	if cur.kind == tokNumber {
		p.advance()
		if p.strict {
			value, err := strconv.ParseFloat(cur.val, 64)
			if err != nil || math.IsNaN(value) || math.IsInf(value, 0) {
				p.err = fmt.Errorf("invalid expression number")
			}
		}
		if strings.Contains(cur.val, ".") {
			f, _ := strconv.ParseFloat(cur.val, 64)
			return &literalNode{value: f}
		}
		i, _ := strconv.ParseInt(cur.val, 10, 64)
		return &literalNode{value: float64(i)}
	}

	// Boolean literals.
	if cur.kind == tokIdent && (cur.val == "true" || cur.val == "false") {
		p.advance()
		return &literalNode{value: cur.val == "true"}
	}

	// Function call: len(...), lower(...), upper(...), has(...).
	if cur.kind == tokIdent && p.peek().kind == tokLParen {
		fn := cur.val
		p.advance() // skip fn name
		p.advance() // skip (
		arg := p.parseOr()
		if p.current().kind == tokRParen {
			p.advance()
		} else if p.strict {
			p.err = fmt.Errorf("missing closing parenthesis")
		}
		return &callNode{fn: fn, arg: arg}
	}

	// Field path: request.model, metadata.key, etc.
	if cur.kind == tokIdent {
		return p.parseFieldPath()
	}

	// Fallback is retained for legacy HTTP only.
	if p.strict {
		p.err = fmt.Errorf("missing expression operand")
	}
	p.advance()
	return &literalNode{value: nil}
}

func (p *parser) parseFieldPath() node {
	var path strings.Builder
	path.WriteString(p.advance().val)

	for {
		if p.current().kind == tokDot {
			p.advance()
			if p.current().kind == tokIdent {
				path.WriteByte('.')
				path.WriteString(p.advance().val)
			} else if p.strict {
				p.err = fmt.Errorf("missing field name")
			}
		} else if p.current().kind == tokLBrack {
			p.advance()
			if p.current().kind == tokNumber {
				if p.strict {
					if _, err := strconv.ParseUint(p.current().val, 10, 32); err != nil {
						p.err = fmt.Errorf("invalid field index")
					}
				}
				path.WriteByte('[')
				path.WriteString(p.advance().val)
				path.WriteByte(']')
			} else if p.strict {
				p.err = fmt.Errorf("missing field index")
			}
			if p.current().kind == tokRBrack {
				p.advance()
			} else if p.strict {
				p.err = fmt.Errorf("missing closing bracket")
			}
		} else {
			break
		}
	}

	return &fieldNode{path: path.String(), parts: splitFieldPath(path.String())}
}

func (p *parser) parseList() node {
	p.advance() // skip [
	var items []node
	for p.current().kind != tokRBrack && p.current().kind != tokEOF {
		items = append(items, p.parseOr())
		if p.current().kind == tokComma {
			p.advance()
		} else if p.strict && p.current().kind != tokRBrack {
			p.err = fmt.Errorf("missing list separator")
		}
	}
	if p.current().kind == tokRBrack {
		p.advance()
	} else if p.strict {
		p.err = fmt.Errorf("missing closing bracket")
	}
	list := &listNode{items: items, fixed: make([]interface{}, 0, len(items))}
	for _, item := range items {
		literal, ok := item.(*literalNode)
		if !ok {
			list.fixed = nil
			break
		}
		list.fixed = append(list.fixed, literal.value)
	}
	return list
}

func (p *parser) peek() token {
	if p.pos+1 >= len(p.tokens) {
		return token{tokEOF, ""}
	}
	return p.tokens[p.pos+1]
}

// validateRealtimeNode rejects operations whose legacy evaluator silently falls
// back to nil/false instead of reporting an unavailable check.
func validateRealtimeNode(n node) error {
	switch v := n.(type) {
	case *literalNode:
		if v.value == nil {
			return fmt.Errorf("invalid expression literal")
		}
	case *fieldNode:
		if v.path != "request" && v.path != "response" && v.path != "metadata" && !strings.HasPrefix(v.path, "request.") && !strings.HasPrefix(v.path, "response.") && !strings.HasPrefix(v.path, "metadata.") {
			return fmt.Errorf("unsupported expression root")
		}
	case *unaryNode:
		return validateRealtimeNode(v.operand)
	case *listNode:
		for _, item := range v.items {
			if err := validateRealtimeNode(item); err != nil {
				return err
			}
		}
	case *callNode:
		switch v.fn {
		case "len", "lower", "upper", "has":
		default:
			return fmt.Errorf("unsupported expression function")
		}
		return validateRealtimeNode(v.arg)
	case *chainNode:
		for _, item := range v.parts {
			if err := validateRealtimeNode(item); err != nil {
				return err
			}
		}
	case *binaryNode:
		if err := validateRealtimeNode(v.left); err != nil {
			return err
		}
		if err := validateRealtimeNode(v.right); err != nil {
			return err
		}
		if v.op == "matches" {
			literal, ok := v.right.(*literalNode)
			if !ok {
				return fmt.Errorf("realtime matches requires a constant pattern")
			}
			pattern, ok := literal.value.(string)
			if !ok {
				return fmt.Errorf("realtime matches requires a string pattern")
			}
			if _, err := regexp.Compile(pattern); err != nil {
				return fmt.Errorf("invalid expression pattern")
			}
		}
	default:
		return fmt.Errorf("unsupported expression node")
	}
	return nil
}

// --- Evaluator ---

func eval(n node, e env) interface{} {
	switch v := n.(type) {
	case *literalNode:
		return v.value
	case *fieldNode:
		return resolveField(e, v.parts)
	case *listNode:
		if v.fixed != nil {
			return v.fixed
		}
		items := make([]interface{}, len(v.items))
		for i, item := range v.items {
			items[i] = eval(item, e)
		}
		return items
	case *callNode:
		return call(v.fn, eval(v.arg, e))
	case *unaryNode:
		return not(eval(v.operand, e))
	case *chainNode:
		for _, item := range v.parts {
			if holds := triggers(item, e); holds != (v.op == "&&") {
				return holds
			}
		}
		return v.op == "&&"
	case *binaryNode:
		left := eval(v.left, e)
		if text, ok := v.right.(*literalNode); ok && text.isText && (v.op == "==" || v.op == "!=") {
			return (toString(left) == text.value) == (v.op == "==")
		}
		return v.compute(left, eval(v.right, e))
	}
	return nil
}

func call(fn string, arg interface{}) interface{} {
	switch fn {
	case "len":
		switch v := arg.(type) {
		case string:
			return float64(len(v))
		case []interface{}:
			return float64(len(v))
		case map[string]interface{}:
			return float64(len(v))
		}
		return float64(0)
	case "lower":
		return strings.ToLower(toString(arg))
	case "upper":
		return strings.ToUpper(toString(arg))
	case "has":
		return arg != nil
	}
	return nil
}

func not(value interface{}) bool {
	holds, _ := toBool(value)
	return !holds
}

// compute is the value of n for these two sides of it.
func (n *binaryNode) compute(left, right interface{}) interface{} {
	switch n.op {
	case "==":
		return compare(left, right) == 0
	case "!=":
		return compare(left, right) != 0
	case ">":
		return compare(left, right) > 0
	case "<":
		return compare(left, right) < 0
	case ">=":
		return compare(left, right) >= 0
	case "<=":
		return compare(left, right) <= 0
	case "contains":
		return strings.Contains(toString(left), toString(right))
	case "startsWith":
		return strings.HasPrefix(toString(left), toString(right))
	case "endsWith":
		return strings.HasSuffix(toString(left), toString(right))
	case "matches":
		return matches(left, n.compiled(right))
	case "in":
		if list, ok := right.([]interface{}); ok {
			for _, item := range list {
				if compare(left, item) == 0 {
					return true
				}
			}
		}
		return false
	}
	return nil
}

// compiled is the pattern on the right of matches, and nil for one that cannot be compiled.
func (n *binaryNode) compiled(right interface{}) *regexp.Regexp {
	if n.pattern != nil {
		return n.pattern.compile(toString(right))
	}
	re, _ := regexp.Compile(toString(right))
	return re
}

func matches(value interface{}, re *regexp.Regexp) bool {
	return re != nil && re.MatchString(toString(value))
}

// --- Helpers ---

func toBool(v interface{}) (bool, bool) {
	switch b := v.(type) {
	case bool:
		return b, true
	case float64:
		return b != 0, true
	case string:
		return b != "", true
	case nil:
		return false, true
	}
	return false, false
}

func toFloat(v interface{}) (float64, bool) {
	switch n := v.(type) {
	case float64:
		return n, true
	case int:
		return float64(n), true
	case string:
		// Most strings are no number, and it is dear to have that found out: a number
		// begins with a digit, a sign, a point, Inf or NaN.
		if n == "" || !strings.Contains("0123456789+-.iInN", n[:1]) {
			return 0, false
		}
		f, err := strconv.ParseFloat(n, 64)
		return f, err == nil
	}
	return 0, false
}

func toString(v interface{}) string {
	switch s := v.(type) {
	case string:
		return s
	case float64:
		if s == float64(int64(s)) {
			return strconv.FormatInt(int64(s), 10)
		}
		return strconv.FormatFloat(s, 'f', -1, 64)
	case bool:
		return strconv.FormatBool(s)
	case nil:
		return ""
	default:
		return fmt.Sprintf("%v", v)
	}
}

func compare(a, b interface{}) int {
	// Try numeric comparison.
	af, aok := toFloat(a)
	bf, bok := toFloat(b)
	if aok && bok {
		if af < bf {
			return -1
		}
		if af > bf {
			return 1
		}
		return 0
	}

	// Fall back to string comparison.
	as := toString(a)
	bs := toString(b)
	if as < bs {
		return -1
	}
	if as > bs {
		return 1
	}
	return 0
}
