package policy

import (
	"bytes"
	"encoding/json"
	"errors"
	"fmt"
	"math"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

const (
	maxExprLen        = 4096
	maxTokens         = 256
	maxASTDepth       = 32
	maxEvalSteps      = 1024
	maxGlobPatternLen = 1024
	maxGlobInputLen   = 65536
)

var (
	errExprTooLong       = errors.New("policy expression exceeds max length")
	errExprTooComplex    = errors.New("policy expression exceeds complexity limit")
	errExprSyntax        = errors.New("policy expression syntax error")
	errMissingField      = errors.New("policy expression referenced missing field")
	errTypeMismatch      = errors.New("policy expression compared incompatible types")
	errGlobBoundExceeded = errors.New("policy glob exceeds max length")
)

// EvalContext holds the safe, read-only data available to a policy "when"
// predicate. Credentials and secrets are never placed here.
type EvalContext struct {
	Args          map[string]any
	Tool          string
	UpstreamTool  string
	Server        string
	Agent         string
	Step          string
	Env           string
	OrgID         string
	VirtualServer string
	RunID         string
}

// CompiledExpr is a parsed, immutable AST for a policy "when" predicate.
type CompiledExpr struct {
	root exprNode
}

// CompileExpr parses a policy "when" expression into an AST without eval or
// backtracking regexes.
func CompileExpr(src string) (*CompiledExpr, error) {
	if len(src) > maxExprLen {
		return nil, errExprTooLong
	}
	trimmed := strings.TrimSpace(src)
	if trimmed == "" {
		return nil, nil
	}
	tokens, err := tokenize(trimmed)
	if err != nil {
		return nil, err
	}
	p := &exprParser{tokens: tokens}
	root, err := p.parseOr(0)
	if err != nil {
		return nil, err
	}
	if p.cur().kind != tokEOF {
		return nil, fmt.Errorf("%w: unexpected token %q", errExprSyntax, p.cur().val)
	}
	return &CompiledExpr{root: root}, nil
}

// Eval evaluates the compiled predicate against ctx and returns a boolean.
// Missing fields, misspelled identifiers, and incomparable types return an
// explicit error so the policy engine fails closed.
func (c *CompiledExpr) Eval(ctx EvalContext) (bool, error) {
	if c == nil || c.root == nil {
		return true, nil
	}
	st := &evalState{ctx: ctx}
	val, err := c.root.eval(st)
	if err != nil {
		return false, err
	}
	return toBool(val), nil
}

// MatchGlob performs glob matching supporting "*" (any sequence of runes) and
// "?" (any single rune) in O(n*m) worst-case time and O(1) extra space, with no
// exponential backtracking. Pattern and input lengths are capped at
// maxGlobPatternLen and maxGlobInputLen bytes.
func MatchGlob(pattern, s string) bool {
	ok, err := MatchGlobChecked(pattern, s)
	return err == nil && ok
}

// MatchGlobChecked performs bounded glob matching and returns an explicit
// errGlobBoundExceeded error when pattern or input exceeds the configured byte
// limits so policy "when" predicates fail closed instead of silently returning
// false on padded inputs.
func MatchGlobChecked(pattern, s string) (bool, error) {
	if len(pattern) > maxGlobPatternLen || len(s) > maxGlobInputLen {
		return false, fmt.Errorf("%w: pattern=%d input=%d", errGlobBoundExceeded, len(pattern), len(s))
	}
	pr := []rune(pattern)
	sr := []rune(s)
	pi, si := 0, 0
	starIdx := -1
	matchIdx := 0

	for si < len(sr) {
		if pi < len(pr) && (pr[pi] == '?' || pr[pi] == sr[si]) {
			pi++
			si++
		} else if pi < len(pr) && pr[pi] == '*' {
			starIdx = pi
			matchIdx = si
			pi++
		} else if starIdx != -1 {
			pi = starIdx + 1
			matchIdx++
			si = matchIdx
		} else {
			return false, nil
		}
	}
	for pi < len(pr) && pr[pi] == '*' {
		pi++
	}
	return pi == len(pr), nil
}

// --- Lexer ---

type tokenKind int

const (
	tokEOF tokenKind = iota
	tokIdent
	tokString
	tokNumber
	tokBool
	tokNull
	tokLParen
	tokRParen
	tokLBracket
	tokRBracket
	tokDot
	tokComma
	tokNot
	tokAnd
	tokOr
	tokEq
	tokNeq
	tokLt
	tokLte
	tokGt
	tokGte
)

type token struct {
	kind tokenKind
	val  string
}

func tokenize(src string) ([]token, error) {
	var out []token
	i := 0
	n := len(src)

	push := func(k tokenKind, v string) error {
		if len(out) >= maxTokens {
			return errExprTooComplex
		}
		out = append(out, token{kind: k, val: v})
		return nil
	}

	for i < n {
		ch := src[i]
		if ch == ' ' || ch == '\t' || ch == '\n' || ch == '\r' {
			i++
			continue
		}
		switch ch {
		case '(':
			if err := push(tokLParen, "("); err != nil {
				return nil, err
			}
			i++
		case ')':
			if err := push(tokRParen, ")"); err != nil {
				return nil, err
			}
			i++
		case '[':
			if err := push(tokLBracket, "["); err != nil {
				return nil, err
			}
			i++
		case ']':
			if err := push(tokRBracket, "]"); err != nil {
				return nil, err
			}
			i++
		case '.':
			if err := push(tokDot, "."); err != nil {
				return nil, err
			}
			i++
		case ',':
			if err := push(tokComma, ","); err != nil {
				return nil, err
			}
			i++
		case '!':
			if i+1 < n && src[i+1] == '=' {
				if err := push(tokNeq, "!="); err != nil {
					return nil, err
				}
				i += 2
			} else {
				if err := push(tokNot, "!"); err != nil {
					return nil, err
				}
				i++
			}
		case '=':
			if i+1 < n && src[i+1] == '=' {
				if err := push(tokEq, "=="); err != nil {
					return nil, err
				}
				i += 2
			} else {
				return nil, fmt.Errorf("%w: expected ==", errExprSyntax)
			}
		case '&':
			if i+1 < n && src[i+1] == '&' {
				if err := push(tokAnd, "&&"); err != nil {
					return nil, err
				}
				i += 2
			} else {
				return nil, fmt.Errorf("%w: expected &&", errExprSyntax)
			}
		case '|':
			if i+1 < n && src[i+1] == '|' {
				if err := push(tokOr, "||"); err != nil {
					return nil, err
				}
				i += 2
			} else {
				return nil, fmt.Errorf("%w: expected ||", errExprSyntax)
			}
		case '<':
			if i+1 < n && src[i+1] == '=' {
				if err := push(tokLte, "<="); err != nil {
					return nil, err
				}
				i += 2
			} else {
				if err := push(tokLt, "<"); err != nil {
					return nil, err
				}
				i++
			}
		case '>':
			if i+1 < n && src[i+1] == '=' {
				if err := push(tokGte, ">="); err != nil {
					return nil, err
				}
				i += 2
			} else {
				if err := push(tokGt, ">"); err != nil {
					return nil, err
				}
				i++
			}
		case '"', '\'':
			quote := ch
			i++
			var sb strings.Builder
			closed := false
			for i < n {
				c := src[i]
				if c == '\\' {
					if i+1 >= n {
						return nil, fmt.Errorf("%w: unterminated escape", errExprSyntax)
					}
					next := src[i+1]
					switch next {
					case 'n':
						sb.WriteByte('\n')
					case 't':
						sb.WriteByte('\t')
					case 'r':
						sb.WriteByte('\r')
					case '\\', '"', '\'':
						sb.WriteByte(next)
					default:
						sb.WriteByte(next)
					}
					i += 2
					continue
				}
				if c == quote {
					closed = true
					i++
					break
				}
				sb.WriteByte(c)
				i++
			}
			if !closed {
				return nil, fmt.Errorf("%w: unterminated string", errExprSyntax)
			}
			if err := push(tokString, sb.String()); err != nil {
				return nil, err
			}
		default:
			if (ch >= '0' && ch <= '9') || (ch == '-' && i+1 < n && src[i+1] >= '0' && src[i+1] <= '9') {
				start := i
				if ch == '-' {
					i++
				}
				seenDot := false
				for i < n {
					c := src[i]
					if c >= '0' && c <= '9' {
						i++
					} else if c == '.' && !seenDot {
						seenDot = true
						i++
					} else {
						break
					}
				}
				if err := push(tokNumber, src[start:i]); err != nil {
					return nil, err
				}
				continue
			}
			r, _ := utf8.DecodeRuneInString(src[i:])
			if unicode.IsLetter(r) || ch == '_' {
				start := i
				for i < n {
					r2, sz := utf8.DecodeRuneInString(src[i:])
					if unicode.IsLetter(r2) || unicode.IsDigit(r2) || r2 == '_' {
						i += sz
					} else {
						break
					}
				}
				word := src[start:i]
				switch word {
				case "true", "false":
					if err := push(tokBool, word); err != nil {
						return nil, err
					}
				case "null":
					if err := push(tokNull, word); err != nil {
						return nil, err
					}
				case "and":
					if err := push(tokAnd, word); err != nil {
						return nil, err
					}
				case "or":
					if err := push(tokOr, word); err != nil {
						return nil, err
					}
				case "not":
					if err := push(tokNot, word); err != nil {
						return nil, err
					}
				default:
					if err := push(tokIdent, word); err != nil {
						return nil, err
					}
				}
				continue
			}
			return nil, fmt.Errorf("%w: unexpected character %q", errExprSyntax, ch)
		}
	}
	out = append(out, token{kind: tokEOF})
	return out, nil
}

// --- AST & Parser ---

type evalState struct {
	ctx   EvalContext
	steps int
}

func (s *evalState) step() error {
	s.steps++
	if s.steps > maxEvalSteps {
		return errExprTooComplex
	}
	return nil
}

type exprNode interface {
	eval(s *evalState) (any, error)
}

type exprParser struct {
	tokens []token
	pos    int
}

func (p *exprParser) cur() token {
	if p.pos >= len(p.tokens) {
		return token{kind: tokEOF}
	}
	return p.tokens[p.pos]
}

func (p *exprParser) advance() token {
	t := p.cur()
	if p.pos < len(p.tokens) {
		p.pos++
	}
	return t
}

func (p *exprParser) parseOr(depth int) (exprNode, error) {
	if depth > maxASTDepth {
		return nil, errExprTooComplex
	}
	left, err := p.parseAnd(depth + 1)
	if err != nil {
		return nil, err
	}
	for p.cur().kind == tokOr {
		p.advance()
		right, err := p.parseAnd(depth + 1)
		if err != nil {
			return nil, err
		}
		left = binaryBoolNode{op: "||", left: left, right: right}
	}
	return left, nil
}

func (p *exprParser) parseAnd(depth int) (exprNode, error) {
	if depth > maxASTDepth {
		return nil, errExprTooComplex
	}
	left, err := p.parseNot(depth + 1)
	if err != nil {
		return nil, err
	}
	for p.cur().kind == tokAnd {
		p.advance()
		right, err := p.parseNot(depth + 1)
		if err != nil {
			return nil, err
		}
		left = binaryBoolNode{op: "&&", left: left, right: right}
	}
	return left, nil
}

func (p *exprParser) parseNot(depth int) (exprNode, error) {
	if depth > maxASTDepth {
		return nil, errExprTooComplex
	}
	if p.cur().kind == tokNot {
		p.advance()
		inner, err := p.parseNot(depth + 1)
		if err != nil {
			return nil, err
		}
		return notNode{inner: inner}, nil
	}
	return p.parseCmp(depth + 1)
}

func (p *exprParser) parseCmp(depth int) (exprNode, error) {
	if depth > maxASTDepth {
		return nil, errExprTooComplex
	}
	left, err := p.parsePrimary(depth + 1)
	if err != nil {
		return nil, err
	}
	t := p.cur()
	switch t.kind {
	case tokEq, tokNeq, tokLt, tokLte, tokGt, tokGte:
		p.advance()
		right, err := p.parsePrimary(depth + 1)
		if err != nil {
			return nil, err
		}
		return cmpNode{op: t.val, left: left, right: right}, nil
	case tokIdent:
		switch t.val {
		case "in", "contains", "startsWith", "starts_with", "endsWith", "ends_with", "matches":
			p.advance()
			right, err := p.parsePrimary(depth + 1)
			if err != nil {
				return nil, err
			}
			return cmpNode{op: t.val, left: left, right: right}, nil
		}
	}
	return left, nil
}

func (p *exprParser) parsePrimary(depth int) (exprNode, error) {
	if depth > maxASTDepth {
		return nil, errExprTooComplex
	}
	t := p.cur()
	switch t.kind {
	case tokLParen:
		p.advance()
		inner, err := p.parseOr(depth + 1)
		if err != nil {
			return nil, err
		}
		if p.cur().kind != tokRParen {
			return nil, fmt.Errorf("%w: expected ')'", errExprSyntax)
		}
		p.advance()
		return p.parsePostfix(inner, depth+1)
	case tokLBracket:
		p.advance()
		var elems []exprNode
		for p.cur().kind != tokRBracket && p.cur().kind != tokEOF {
			elem, err := p.parseOr(depth + 1)
			if err != nil {
				return nil, err
			}
			elems = append(elems, elem)
			if p.cur().kind == tokComma {
				p.advance()
				continue
			}
			break
		}
		if p.cur().kind != tokRBracket {
			return nil, fmt.Errorf("%w: expected ']'", errExprSyntax)
		}
		p.advance()
		return p.parsePostfix(listNode{elems: elems}, depth+1)
	case tokString:
		p.advance()
		return p.parsePostfix(litNode{val: t.val}, depth+1)
	case tokNumber:
		p.advance()
		f, err := strconv.ParseFloat(t.val, 64)
		if err != nil || math.IsNaN(f) || math.IsInf(f, 0) {
			return nil, fmt.Errorf("%w: invalid number %q", errExprSyntax, t.val)
		}
		return p.parsePostfix(litNode{val: f}, depth+1)
	case tokBool:
		p.advance()
		return p.parsePostfix(litNode{val: t.val == "true"}, depth+1)
	case tokNull:
		p.advance()
		return p.parsePostfix(litNode{val: nil}, depth+1)
	case tokIdent:
		p.advance()
		if p.cur().kind == tokLParen {
			args, err := p.parseArgList(depth + 1)
			if err != nil {
				return nil, err
			}
			return p.parsePostfix(funcCallNode{name: t.val, args: args}, depth+1)
		}
		return p.parsePostfix(identNode{name: t.val}, depth+1)
	default:
		return nil, fmt.Errorf("%w: unexpected token %q", errExprSyntax, t.val)
	}
}

func (p *exprParser) parsePostfix(base exprNode, depth int) (exprNode, error) {
	if depth > maxASTDepth {
		return nil, errExprTooComplex
	}
	node := base
	for {
		switch p.cur().kind {
		case tokDot:
			p.advance()
			if p.cur().kind != tokIdent {
				return nil, fmt.Errorf("%w: expected identifier after '.'", errExprSyntax)
			}
			field := p.advance().val
			if p.cur().kind == tokLParen {
				args, err := p.parseArgList(depth + 1)
				if err != nil {
					return nil, err
				}
				node = methodCallNode{recv: node, method: field, args: args}
			} else {
				node = fieldNode{recv: node, field: field}
			}
		case tokLBracket:
			p.advance()
			idxExpr, err := p.parseOr(depth + 1)
			if err != nil {
				return nil, err
			}
			if p.cur().kind != tokRBracket {
				return nil, fmt.Errorf("%w: expected ']'", errExprSyntax)
			}
			p.advance()
			node = indexNode{recv: node, index: idxExpr}
		default:
			return node, nil
		}
	}
}

func (p *exprParser) parseArgList(depth int) ([]exprNode, error) {
	if p.cur().kind != tokLParen {
		return nil, fmt.Errorf("%w: expected '('", errExprSyntax)
	}
	p.advance()
	var args []exprNode
	for p.cur().kind != tokRParen && p.cur().kind != tokEOF {
		arg, err := p.parseOr(depth + 1)
		if err != nil {
			return nil, err
		}
		args = append(args, arg)
		if p.cur().kind == tokComma {
			p.advance()
			continue
		}
		break
	}
	if p.cur().kind != tokRParen {
		return nil, fmt.Errorf("%w: expected ')'", errExprSyntax)
	}
	p.advance()
	return args, nil
}

// --- AST Nodes ---

type litNode struct{ val any }

func (n litNode) eval(s *evalState) (any, error) {
	if err := s.step(); err != nil {
		return nil, err
	}
	return n.val, nil
}

type listNode struct{ elems []exprNode }

func (n listNode) eval(s *evalState) (any, error) {
	if err := s.step(); err != nil {
		return nil, err
	}
	out := make([]any, 0, len(n.elems))
	for _, e := range n.elems {
		v, err := e.eval(s)
		if err != nil {
			return nil, err
		}
		out = append(out, v)
	}
	return out, nil
}

type identNode struct{ name string }

func (n identNode) eval(s *evalState) (any, error) {
	if err := s.step(); err != nil {
		return nil, err
	}
	switch n.name {
	case "args":
		if s.ctx.Args == nil {
			return map[string]any{}, nil
		}
		return s.ctx.Args, nil
	case "tool":
		return s.ctx.Tool, nil
	case "upstream_tool":
		return s.ctx.UpstreamTool, nil
	case "server":
		return s.ctx.Server, nil
	case "agent":
		return s.ctx.Agent, nil
	case "step":
		return s.ctx.Step, nil
	case "env":
		return s.ctx.Env, nil
	case "org_id":
		return s.ctx.OrgID, nil
	case "virtual_server":
		return s.ctx.VirtualServer, nil
	case "run_id":
		return s.ctx.RunID, nil
	default:
		if s.ctx.Args != nil {
			if v, ok := s.ctx.Args[n.name]; ok {
				return v, nil
			}
		}
		return nil, fmt.Errorf("%w: %s", errMissingField, n.name)
	}
}

type fieldNode struct {
	recv  exprNode
	field string
}

func (n fieldNode) eval(s *evalState) (any, error) {
	if err := s.step(); err != nil {
		return nil, err
	}
	rv, err := n.recv.eval(s)
	if err != nil {
		return nil, err
	}
	if n.field == "length" {
		l, ok := valueLength(rv)
		if !ok {
			return nil, fmt.Errorf("%w: cannot take length of %T", errTypeMismatch, rv)
		}
		return l, nil
	}
	m, ok := rv.(map[string]any)
	if !ok {
		return nil, fmt.Errorf("%w: cannot access field .%s on %T", errTypeMismatch, n.field, rv)
	}
	val, exists := m[n.field]
	if !exists {
		return nil, fmt.Errorf("%w: .%s", errMissingField, n.field)
	}
	return val, nil
}

type indexNode struct {
	recv  exprNode
	index exprNode
}

func (n indexNode) eval(s *evalState) (any, error) {
	if err := s.step(); err != nil {
		return nil, err
	}
	rv, err := n.recv.eval(s)
	if err != nil {
		return nil, err
	}
	iv, err := n.index.eval(s)
	if err != nil {
		return nil, err
	}
	switch col := rv.(type) {
	case []any:
		idx, ok := toNumber(iv)
		if !ok {
			return nil, fmt.Errorf("%w: array index must be numeric", errTypeMismatch)
		}
		i := int(idx)
		if i < 0 || i >= len(col) {
			return nil, fmt.Errorf("%w: index %d out of range", errMissingField, i)
		}
		return col[i], nil
	case map[string]any:
		key, ok := iv.(string)
		if !ok {
			return nil, fmt.Errorf("%w: map key must be string", errTypeMismatch)
		}
		val, exists := col[key]
		if !exists {
			return nil, fmt.Errorf("%w: [%q]", errMissingField, key)
		}
		return val, nil
	default:
		return nil, fmt.Errorf("%w: cannot index %T", errTypeMismatch, rv)
	}
}

type funcCallNode struct {
	name string
	args []exprNode
}

func (n funcCallNode) eval(s *evalState) (any, error) {
	if err := s.step(); err != nil {
		return nil, err
	}
	switch n.name {
	case "len":
		if len(n.args) != 1 {
			return nil, fmt.Errorf("%w: len() requires 1 argument", errExprSyntax)
		}
		v, err := n.args[0].eval(s)
		if err != nil {
			return nil, err
		}
		l, ok := valueLength(v)
		if !ok {
			return nil, fmt.Errorf("%w: len() unsupported for %T", errTypeMismatch, v)
		}
		return l, nil
	default:
		return nil, fmt.Errorf("%w: unsupported function %q", errExprSyntax, n.name)
	}
}

type methodCallNode struct {
	recv   exprNode
	method string
	args   []exprNode
}

func (n methodCallNode) eval(s *evalState) (any, error) {
	if err := s.step(); err != nil {
		return nil, err
	}
	rv, err := n.recv.eval(s)
	if err != nil {
		return nil, err
	}
	evalArgs := make([]any, 0, len(n.args))
	for _, a := range n.args {
		v, err := a.eval(s)
		if err != nil {
			return nil, err
		}
		evalArgs = append(evalArgs, v)
	}
	switch n.method {
	case "endsWith", "ends_with":
		if len(evalArgs) != 1 {
			return false, fmt.Errorf("%w: endsWith requires 1 argument", errExprSyntax)
		}
		rs, ok1 := rv.(string)
		as, ok2 := evalArgs[0].(string)
		if !ok1 || !ok2 {
			return false, fmt.Errorf("%w: endsWith requires string operands", errTypeMismatch)
		}
		return strings.HasSuffix(rs, as), nil
	case "startsWith", "starts_with":
		if len(evalArgs) != 1 {
			return false, fmt.Errorf("%w: startsWith requires 1 argument", errExprSyntax)
		}
		rs, ok1 := rv.(string)
		as, ok2 := evalArgs[0].(string)
		if !ok1 || !ok2 {
			return false, fmt.Errorf("%w: startsWith requires string operands", errTypeMismatch)
		}
		return strings.HasPrefix(rs, as), nil
	case "contains", "includes":
		if len(evalArgs) != 1 {
			return false, fmt.Errorf("%w: contains requires 1 argument", errExprSyntax)
		}
		return evalContainsStrict(rv, evalArgs[0])
	case "matches":
		if len(evalArgs) != 1 {
			return false, fmt.Errorf("%w: matches requires 1 argument", errExprSyntax)
		}
		rs, ok1 := rv.(string)
		ps, ok2 := evalArgs[0].(string)
		if !ok1 || !ok2 {
			return false, fmt.Errorf("%w: matches requires string operands", errTypeMismatch)
		}
		return MatchGlobChecked(ps, rs)
	case "toLowerCase", "lower":
		rs, ok := rv.(string)
		if !ok {
			return nil, fmt.Errorf("%w: lower requires string receiver", errTypeMismatch)
		}
		return strings.ToLower(rs), nil
	case "toUpperCase", "upper":
		rs, ok := rv.(string)
		if !ok {
			return nil, fmt.Errorf("%w: upper requires string receiver", errTypeMismatch)
		}
		return strings.ToUpper(rs), nil
	case "trim":
		rs, ok := rv.(string)
		if !ok {
			return nil, fmt.Errorf("%w: trim requires string receiver", errTypeMismatch)
		}
		return strings.TrimSpace(rs), nil
	default:
		return nil, fmt.Errorf("%w: unsupported method %q", errExprSyntax, n.method)
	}
}

type notNode struct{ inner exprNode }

func (n notNode) eval(s *evalState) (any, error) {
	if err := s.step(); err != nil {
		return nil, err
	}
	v, err := n.inner.eval(s)
	if err != nil {
		return nil, err
	}
	return !toBool(v), nil
}

type binaryBoolNode struct {
	op    string
	left  exprNode
	right exprNode
}

func (n binaryBoolNode) eval(s *evalState) (any, error) {
	if err := s.step(); err != nil {
		return nil, err
	}
	lv, err := n.left.eval(s)
	if err != nil {
		return nil, err
	}
	lb := toBool(lv)
	if n.op == "&&" && !lb {
		return false, nil
	}
	if n.op == "||" && lb {
		return true, nil
	}
	rv, err := n.right.eval(s)
	if err != nil {
		return nil, err
	}
	return toBool(rv), nil
}

type cmpNode struct {
	op    string
	left  exprNode
	right exprNode
}

func (n cmpNode) eval(s *evalState) (any, error) {
	if err := s.step(); err != nil {
		return nil, err
	}
	lv, err := n.left.eval(s)
	if err != nil {
		return nil, err
	}
	rv, err := n.right.eval(s)
	if err != nil {
		return nil, err
	}
	switch n.op {
	case "==":
		allowNull := isNullLiteral(n.left) || isNullLiteral(n.right)
		eq, err := valuesEqualStrict(lv, rv, allowNull)
		return eq, err
	case "!=":
		allowNull := isNullLiteral(n.left) || isNullLiteral(n.right)
		eq, err := valuesEqualStrict(lv, rv, allowNull)
		if err != nil {
			return false, err
		}
		return !eq, nil
	case "<", "<=", ">", ">=":
		lf, ok1 := toNumber(lv)
		rf, ok2 := toNumber(rv)
		if !ok1 || !ok2 {
			return false, fmt.Errorf("%w: operator %s requires numeric operands", errTypeMismatch, n.op)
		}
		switch n.op {
		case "<":
			return lf < rf, nil
		case "<=":
			return lf <= rf, nil
		case ">":
			return lf > rf, nil
		case ">=":
			return lf >= rf, nil
		}
	case "in":
		return evalContainsStrict(rv, lv)
	case "contains":
		return evalContainsStrict(lv, rv)
	case "startsWith", "starts_with":
		ls, ok1 := lv.(string)
		rs, ok2 := rv.(string)
		if !ok1 || !ok2 {
			return false, fmt.Errorf("%w: startsWith requires string operands", errTypeMismatch)
		}
		return strings.HasPrefix(ls, rs), nil
	case "endsWith", "ends_with":
		ls, ok1 := lv.(string)
		rs, ok2 := rv.(string)
		if !ok1 || !ok2 {
			return false, fmt.Errorf("%w: endsWith requires string operands", errTypeMismatch)
		}
		return strings.HasSuffix(ls, rs), nil
	case "matches":
		ls, ok1 := lv.(string)
		rs, ok2 := rv.(string)
		if !ok1 || !ok2 {
			return false, fmt.Errorf("%w: matches requires string operands", errTypeMismatch)
		}
		return MatchGlobChecked(rs, ls)
	}
	return false, fmt.Errorf("%w: unsupported operator %s", errExprSyntax, n.op)
}

// --- Value helpers ---

func decodeArgsForEval(raw json.RawMessage) map[string]any {
	trimmed := bytes.TrimSpace(raw)
	if len(trimmed) == 0 {
		return nil
	}
	dec := json.NewDecoder(bytes.NewReader(trimmed))
	dec.UseNumber()
	var obj map[string]any
	if err := dec.Decode(&obj); err != nil {
		return nil
	}
	return obj
}

func toBool(v any) bool {
	switch x := v.(type) {
	case nil:
		return false
	case bool:
		return x
	case string:
		return x != ""
	case float64:
		return x != 0
	case int:
		return x != 0
	case int64:
		return x != 0
	case json.Number:
		f, err := x.Float64()
		return err == nil && f != 0
	case []any:
		return len(x) > 0
	case map[string]any:
		return len(x) > 0
	default:
		return true
	}
}

func toNumber(v any) (float64, bool) {
	switch x := v.(type) {
	case float64:
		return x, true
	case float32:
		return float64(x), true
	case int:
		return float64(x), true
	case int64:
		return float64(x), true
	case json.Number:
		f, err := x.Float64()
		return f, err == nil
	default:
		return 0, false
	}
}

func isNullLiteral(n exprNode) bool {
	lit, ok := n.(litNode)
	return ok && lit.val == nil
}

// valuesEqualStrict compares a and b, returning errTypeMismatch when types are
// incompatible (including null vs non-null unless an explicit literal null
// comparison is written, e.g. args.x == null).
func valuesEqualStrict(a, b any, allowNull bool) (bool, error) {
	if a == nil && b == nil {
		return true, nil
	}
	if a == nil || b == nil {
		if allowNull {
			return false, nil
		}
		return false, fmt.Errorf("%w: cannot compare null with %T/%T", errTypeMismatch, a, b)
	}
	if af, ok1 := toNumber(a); ok1 {
		if bf, ok2 := toNumber(b); ok2 {
			return af == bf, nil
		}
		return false, fmt.Errorf("%w: cannot compare number with %T", errTypeMismatch, b)
	}
	switch ax := a.(type) {
	case string:
		bx, ok := b.(string)
		if !ok {
			return false, fmt.Errorf("%w: cannot compare string with %T", errTypeMismatch, b)
		}
		return ax == bx, nil
	case bool:
		bx, ok := b.(bool)
		if !ok {
			return false, fmt.Errorf("%w: cannot compare bool with %T", errTypeMismatch, b)
		}
		return ax == bx, nil
	default:
		return false, fmt.Errorf("%w: cannot compare %T with %T", errTypeMismatch, a, b)
	}
}

func evalContainsStrict(container, needle any) (bool, error) {
	switch c := container.(type) {
	case string:
		ns, ok := needle.(string)
		if !ok {
			return false, fmt.Errorf("%w: string contains requires string needle", errTypeMismatch)
		}
		return strings.Contains(c, ns), nil
	case []any:
		var typeErr error
		for _, item := range c {
			eq, err := valuesEqualStrict(item, needle, false)
			if err != nil {
				if typeErr == nil {
					typeErr = err
				}
				continue
			}
			if eq {
				return true, nil
			}
		}
		if typeErr != nil {
			return false, typeErr
		}
		return false, nil
	case map[string]any:
		ns, ok := needle.(string)
		if !ok {
			return false, fmt.Errorf("%w: map membership requires string key", errTypeMismatch)
		}
		_, exists := c[ns]
		return exists, nil
	default:
		return false, fmt.Errorf("%w: contains/in requires string, array, or object container", errTypeMismatch)
	}
}

func valueLength(v any) (float64, bool) {
	switch x := v.(type) {
	case string:
		return float64(utf8.RuneCountInString(x)), true
	case []any:
		return float64(len(x)), true
	case map[string]any:
		return float64(len(x)), true
	default:
		return 0, false
	}
}
