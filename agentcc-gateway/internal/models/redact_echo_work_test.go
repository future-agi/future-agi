package models

import (
	"bytes"
	"flag"
	"fmt"
	"go/ast"
	"go/format"
	"go/importer"
	"go/parser"
	"go/printer"
	"go/token"
	"go/types"
	"os"
	"strconv"
	"strings"
	"testing"
)

// The echo replacer's linearity is gated by counting its work, not by
// timing it. redact_echo_work_counted_test.go holds two copies of the
// replacer, both made from redact.go by echoWorkSource and both compiled
// only into the test binary:
//
//   - redactSecretEchoesCounted: redactSecretEchoes and every function and
//     method of redact.go it calls, renamed with the suffix "Counted", with
//     echoWork.step(site) as the first statement of every loop body and each
//     strings.Index, IndexByte, IndexAny, Contains and Split call routed
//     through echoWork, which makes the same call and counts it;
//   - redactSecretEchoesRescan: the same, with the suffix "Rescan" and one
//     change, the quadratic mutant. After each match, mark goes back to the
//     byte after the match's start and reads the piece again from nothing
//     (i, n = start, 0), instead of keeping the matched border
//     (n = int(border[n-1])). It finds the same matches, so its output is
//     the same; only its cost differs.
//
// The production code has no counter, hook or seam: redact.go is not
// changed, and the copies cannot drift from it, because
// TestEchoWorkCopyIsCurrent fails unless the file is exactly what
// echoWorkSource makes from redact.go now.

var updateEchoWork = flag.Bool("update-echo-work", false,
	"rewrite "+echoWorkFile+" from redact.go")

const echoWorkFile = "redact_echo_work_counted_test.go"

// echoWorkProbes are the strings functions whose calls the copies count.
var echoWorkProbes = map[string]bool{"Index": true, "IndexByte": true, "IndexAny": true, "Contains": true, "Split": true}

// echoWorkCounter counts the work of one run of a copy: each loop
// iteration, at the loop it belongs to, and each strings probe with the
// bytes it is charged. The charge is a fixed weight from the probe's
// result, the text up to and including the match or the whole text when
// there is none (Split: the whole text); it is not a measure of the bytes
// the library reads, which may be fewer.
type echoWorkCounter struct {
	loops              []int64
	probes, probeBytes int64
}

// echoWork is the counter the copies report to. Tests in this package do not
// call t.Parallel, so only one copy runs at a time.
var echoWork echoWorkCounter

func (w *echoWorkCounter) reset() {
	*w = echoWorkCounter{loops: make([]int64, len(echoWorkSites))}
}

func (w *echoWorkCounter) step(site int) { w.loops[site]++ }

func (w *echoWorkCounter) probe(read int) {
	w.probes++
	w.probeBytes += int64(read)
}

func (w *echoWorkCounter) Index(s, sub string) int {
	i := strings.Index(s, sub)
	if i < 0 {
		w.probe(len(s))
	} else {
		w.probe(i + len(sub))
	}
	return i
}

func (w *echoWorkCounter) IndexByte(s string, c byte) int {
	i := strings.IndexByte(s, c)
	if i < 0 {
		w.probe(len(s))
	} else {
		w.probe(i + 1)
	}
	return i
}

func (w *echoWorkCounter) IndexAny(s, chars string) int {
	i := strings.IndexAny(s, chars)
	if i < 0 {
		w.probe(len(s))
	} else {
		w.probe(i + 1)
	}
	return i
}

func (w *echoWorkCounter) Contains(s, sub string) bool { return w.Index(s, sub) >= 0 }

func (w *echoWorkCounter) Split(s, sep string) []string {
	w.probe(len(s))
	return strings.Split(s, sep)
}

// echoWorkCount is the work of one run: steps are loop iterations, and work
// is steps plus charged probe bytes.
type echoWorkCount struct {
	steps, probes, probeBytes int64
}

func (c echoWorkCount) work() int64 { return c.steps + c.probeBytes }

func (c echoWorkCount) String() string {
	return fmt.Sprintf("work %d (steps %d, probes %d, probe bytes %d)", c.work(), c.steps, c.probes, c.probeBytes)
}

// countEchoWork runs one copy on msg and returns its count and output.
func countEchoWork(replace func(string, []string) string, msg string, secrets []string) (echoWorkCount, string) {
	echoWork.reset()
	out := replace(msg, secrets)
	var c echoWorkCount
	for _, n := range echoWork.loops {
		c.steps += n
	}
	c.probes, c.probeBytes = echoWork.probes, echoWork.probeBytes
	return c, out
}

// maxEchoWorkRatio16To4 bounds how much more work redacting echoes may do on
// a message four times as long, of the same shape. Linear work is four times
// as much (less where a part of it does not grow); a quadratic one is
// sixteen times.
const maxEchoWorkRatio16To4 = 4.2

// echoWorkGate is what TestRedactSecretEchoesWorkIsLinearInTheInput runs:
// the counted copy, at 4 MB and 16 MB. The test-only build tag
// echowork_rescan swaps in the rescanning mutant (see
// redact_echo_work_rescan_test.go), so that build shows the gate RED.
var echoWorkGate = struct {
	name         string
	replace      func(string, []string) string
	small, large int
}{"replacer", redactSecretEchoesCounted, 4 << 20, 16 << 20}

// checkEchoWorkLinear counts replace's work on each shape at
// small and large bytes (large is four times small) and reports, through
// tb.Errorf, each shape whose work, steps or probe bytes grow more than
// maxEchoWorkRatio16To4 times, with no work counted at a size, whose output
// differs from redactSecretEchoes's, or whose output still holds a
// fixture's SYNTH credential (LEAK). It checks every shape of costShapes:
// the six adversarial ones and "plain".
func checkEchoWorkLinear(tb testing.TB, name string, replace func(string, []string) string, small, large int) {
	tb.Helper()
	if large != 4*small {
		tb.Fatalf("sizes %d and %d are not 1:4", small, large)
	}
	for _, shape := range costShapes {
		var counts [2]echoWorkCount
		for k, size := range []int{small, large} {
			msg, secrets := costMessage(shape, size)
			c, out := countEchoWork(replace, msg, secrets)
			counts[k] = c
			if c.work() == 0 {
				tb.Errorf("%s %s at %d bytes: no work counted, so the replacer run is not a counted copy", name, shape, size)
			}
			if out != redactSecretEchoes(msg, secrets) {
				tb.Errorf("%s %s at %d bytes: output differs from redactSecretEchoes", name, shape, size)
			}
			leak := "OK"
			if strings.Contains(out, "SYNTH") {
				leak = "LEAK"
				tb.Errorf("%s %s at %d bytes: LEAK", name, shape, size)
			}
			tb.Logf("%s %s at %d bytes: %v, %s", name, shape, size, c, leak)
		}
		for _, m := range []struct {
			what         string
			small, large int64
		}{
			{"work", counts[0].work(), counts[1].work()},
			{"steps", counts[0].steps, counts[1].steps},
			{"probe bytes", counts[0].probeBytes, counts[1].probeBytes},
		} {
			if m.small == 0 {
				if m.large != 0 {
					tb.Errorf("%s %s: %s 0 at %d bytes, %d at %d bytes", name, shape, m.what, small, m.large, large)
				}
				continue
			}
			ratio := float64(m.large) / float64(m.small)
			if m.what == "work" {
				tb.Logf("%s %s: work ratio %.4f (limit %.1f)", name, shape, ratio, maxEchoWorkRatio16To4)
			}
			if ratio > maxEchoWorkRatio16To4 {
				tb.Errorf("%s %s: %s %d at %d bytes is %.2fx the %d at %d bytes (limit %.1fx)",
					name, shape, m.what, m.large, large, ratio, m.small, small, maxEchoWorkRatio16To4)
			}
		}
	}
}

// Redacting echoes does work linear in the input in every shape of
// costShapes, the six adversarial ones and "plain": on 16 MB it does at
// most maxEchoWorkRatio16To4 times the work it does on 4 MB, counted in loop iterations and bytes probed, so the gate
// does not depend on the machine or its load. The counted copy's output is
// checked against redactSecretEchoes on every message, and for the
// fixtures' SYNTH credentials (LEAK/OK).
//
// The counts are the same on every run. Under -race and -short the sizes are
// 256 KB and 1 MB, the same 1:4: the race detector does not change a count,
// and a 16 MB run under it takes minutes.
func TestRedactSecretEchoesWorkIsLinearInTheInput(t *testing.T) {
	g := echoWorkGate
	if (raceEnabled || testing.Short()) && g.large > 1<<20 {
		g.small, g.large = 256<<10, 1<<20
	}
	checkEchoWorkLinear(t, g.name, g.replace, g.small, g.large)
}

// recordTB records what a check reports as an error instead of failing.
type recordTB struct {
	testing.TB
	errors []string
}

func (r *recordTB) Helper() {}

func (r *recordTB) Errorf(format string, args ...any) {
	r.errors = append(r.errors, fmt.Sprintf(format, args...))
}

// The gate fails a replacer whose match loop rescans: the mutant's work on
// the periodic shape, whose pieces are half the message and match at every
// other byte, grows with the square of the message. The counted replacer
// passes the same check at the same sizes, and the mutant's output is the
// same as redactSecretEchoes's, so the failure is its cost alone. The sizes
// are 2 KB and 8 KB, because the mutant's periodic run at 4 MB is about
// 1.8 * 10^13 loop steps.
func TestRedactSecretEchoesWorkGateFailsARescanningMutant(t *testing.T) {
	const small, large = 2 << 10, 8 << 10
	control := &recordTB{TB: t}
	checkEchoWorkLinear(control, "replacer", redactSecretEchoesCounted, small, large)
	if len(control.errors) > 0 {
		t.Fatalf("the counted replacer fails at %d and %d bytes: %q", small, large, control.errors)
	}
	mutant := &recordTB{TB: t}
	checkEchoWorkLinear(mutant, "rescan mutant", redactSecretEchoesRescan, small, large)
	if len(mutant.errors) == 0 {
		t.Fatal("the gate passes a replacer whose match loop rescans after every match")
	}
	for _, e := range mutant.errors {
		if strings.Contains(e, "output differs") || strings.Contains(e, "LEAK") {
			t.Errorf("the mutant should differ in cost only: %s", e)
		}
		t.Logf("RED as expected: %s", e)
	}
}

// The counted copies are exactly what echoWorkSource makes from redact.go
// now, so a change to the replacer that is not regenerated fails here, and
// the counted code is the production code. Run with -update-echo-work to
// regenerate.
func TestEchoWorkCopyIsCurrent(t *testing.T) {
	src, err := os.ReadFile("redact.go")
	if err != nil {
		t.Fatal(err)
	}
	want, err := echoWorkSource(src)
	if err != nil {
		t.Fatal(err)
	}
	if *updateEchoWork {
		if err := os.WriteFile(echoWorkFile, want, 0o644); err != nil {
			t.Fatal(err)
		}
		return
	}
	got, err := os.ReadFile(echoWorkFile)
	if err != nil {
		t.Fatal(err)
	}
	if !bytes.Equal(got, want) {
		t.Fatalf("%s is not what redact.go makes now; run go test -run TestEchoWorkCopyIsCurrent -update-echo-work", echoWorkFile)
	}
}

// echoWorkSource makes the counted copies from redact.go's source: a
// "Counted" copy and a "Rescan" mutant of redactSecretEchoes and every
// function and method of redact.go it calls, directly or not. It makes none,
// and fails, where checkEchoReplacer finds work the copies could not count.
func echoWorkSource(src []byte) ([]byte, error) {
	var sites []string
	var body bytes.Buffer
	for _, sfx := range []string{"Counted", "Rescan"} {
		fset := token.NewFileSet()
		f, err := parser.ParseFile(fset, "redact.go", src, parser.SkipObjectResolution)
		if err != nil {
			return nil, err
		}
		r, err := checkEchoReplacer(fset, f)
		if err != nil {
			return nil, err
		}
		mutated := 0
		for _, d := range r.decls {
			name := funcName(d)
			r.rename(d, sfx)
			if sfx == "Rescan" && name == "(*echoMarks).mark" {
				mutated += rescanAfterMatch(d.Body)
			}
			k := 0
			ast.Inspect(d.Body, func(n ast.Node) bool {
				var loop *ast.BlockStmt
				switch x := n.(type) {
				case *ast.ForStmt:
					loop = x.Body
				case *ast.RangeStmt:
					loop = x.Body
				}
				if loop != nil {
					k++
					sites = append(sites, fmt.Sprintf("%s %s loop %d", sfx, name, k))
					loop.List = append([]ast.Stmt{&ast.ExprStmt{X: &ast.CallExpr{
						Fun:  &ast.SelectorExpr{X: ast.NewIdent("echoWork"), Sel: ast.NewIdent("step")},
						Args: []ast.Expr{&ast.BasicLit{Kind: token.INT, Value: strconv.Itoa(len(sites) - 1)}},
					}}}, loop.List...)
				}
				return true
			})
			d.Name.Name += sfx
			body.WriteString("\n")
			if err := printer.Fprint(&body, fset, d); err != nil {
				return nil, err
			}
			body.WriteString("\n")
		}
		if sfx == "Rescan" && mutated != 1 {
			return nil, fmt.Errorf("the rescan mutation applies %d times in (*echoMarks).mark, not once", mutated)
		}
	}
	var out bytes.Buffer
	out.WriteString("// Code generated by echoWorkSource from redact.go; DO NOT EDIT.\n")
	out.WriteString("// Regenerate: go test -run TestEchoWorkCopyIsCurrent -update-echo-work\n\npackage models\n\nimport (\n")
	for _, imp := range []string{"math/bits", "strings"} {
		if bytes.Contains(body.Bytes(), []byte(imp[strings.LastIndex(imp, "/")+1:]+".")) {
			fmt.Fprintf(&out, "\t%q\n", imp)
		}
	}
	out.WriteString(")\n\n// echoWorkSites names each counted loop, by copy, function and order.\nvar echoWorkSites = []string{\n")
	for _, s := range sites {
		fmt.Fprintf(&out, "\t%q,\n", s)
	}
	out.WriteString("}\n")
	out.Write(body.Bytes())
	return format.Source(out.Bytes())
}

// echoReplacer is redact.go's echo replacer as the type checker sees it:
// redactSecretEchoes and every function and method of the package it calls,
// directly or not, in source order, and the call each identifier makes.
type echoReplacer struct {
	decls []*ast.FuncDecl
	info  *types.Info
}

// checkEchoReplacer type-checks redact.go on its own and finds the echo
// replacer in it, following each call to the function or method object it
// resolves to. It fails, so no copy is made, wherever the replacer does
// work the copies could not count:
//
//   - it uses something not declared in redact.go (a helper in another file
//     of the package): redact.go alone does not type-check there;
//   - it uses a function or method of the package other than by calling it
//     (a method value or a function value), or calls a function value, a
//     func-typed field or parameter, or an interface method of the package;
//     the only function variables it may call are local closures (see
//     notLocalClosure);
//   - it calls a function of package strings or bytes that is not one of
//     echoWorkProbes, or any other library function that is not in
//     package math/bits.
func checkEchoReplacer(fset *token.FileSet, f *ast.File) (*echoReplacer, error) {
	var typeErrs []types.Error
	conf := types.Config{
		Importer: importer.ForCompiler(fset, "source", nil),
		Error:    func(err error) { typeErrs = append(typeErrs, err.(types.Error)) },
	}
	info := &types.Info{Defs: map[*ast.Ident]types.Object{}, Uses: map[*ast.Ident]types.Object{}}
	pkg, _ := conf.Check("models", fset, []*ast.File{f}, info)
	declOf := map[types.Object]*ast.FuncDecl{}
	for _, d := range f.Decls {
		if fd, ok := d.(*ast.FuncDecl); ok {
			declOf[info.Defs[fd.Name]] = fd
		}
	}
	root := pkg.Scope().Lookup("redactSecretEchoes")
	if declOf[root] == nil {
		return nil, fmt.Errorf("redact.go declares no function redactSecretEchoes")
	}
	in := map[*ast.FuncDecl]bool{}
	queue := []*ast.FuncDecl{declOf[root]}
	for len(queue) > 0 {
		d := queue[0]
		queue = queue[1:]
		if in[d] {
			continue
		}
		in[d] = true
		for _, e := range typeErrs {
			if e.Pos >= d.Pos() && e.Pos < d.End() {
				return nil, fmt.Errorf("%s uses something redact.go does not declare: %v", funcName(d), e)
			}
		}
		called := map[*ast.Ident]bool{}
		var bad error
		ast.Inspect(d.Body, func(n ast.Node) bool {
			call, ok := n.(*ast.CallExpr)
			if !ok || bad != nil {
				return bad == nil
			}
			id := calleeIdent(call.Fun)
			if id == nil {
				if _, lit := ast.Unparen(call.Fun).(*ast.FuncLit); !lit {
					bad = fmt.Errorf("%s calls %s, which cannot be followed", funcName(d), exprString(call.Fun))
				}
				return true
			}
			called[id] = true
			switch obj := info.Uses[id].(type) {
			case *types.Func:
				if obj.Pkg() == pkg {
					if declOf[obj] == nil {
						bad = fmt.Errorf("%s calls %s, which has no body in redact.go", funcName(d), obj.Name())
					} else {
						queue = append(queue, declOf[obj])
					}
					return true
				}
				sig := obj.Type().(*types.Signature)
				path := obj.Pkg().Path()
				switch {
				case sig.Recv() != nil:
					// A method of a library type (strings.Builder) writes
					// what it is given once.
				case path == "math/bits":
				case path == "strings" && echoWorkProbes[obj.Name()]:
				default:
					bad = fmt.Errorf("%s calls %s.%s, which is not counted", funcName(d), path, obj.Name())
				}
			case *types.Var:
				if why := notLocalClosure(info, d.Body, obj); why != "" {
					bad = fmt.Errorf("%s calls the function value %s, which cannot be followed: %s", funcName(d), id.Name, why)
				}
			case *types.Builtin, *types.TypeName, nil:
				// Builtins and conversions; nil is a type-check error, reported above.
			default:
				bad = fmt.Errorf("%s calls %s, which cannot be followed", funcName(d), id.Name)
			}
			return true
		})
		if bad != nil {
			return nil, bad
		}
		for id, obj := range info.Uses {
			if fn, ok := obj.(*types.Func); ok && fn.Pkg() == pkg && !called[id] && id.Pos() >= d.Pos() && id.Pos() < d.End() {
				return nil, fmt.Errorf("%s uses %s other than by calling it", funcName(d), id.Name)
			}
		}
	}
	r := &echoReplacer{info: info}
	for _, d := range f.Decls {
		if fd, ok := d.(*ast.FuncDecl); ok && in[fd] {
			r.decls = append(r.decls, fd)
		}
	}
	return r, nil
}

// notLocalClosure says why a call through the variable v, in a function
// with the given body, could reach code the copies do not count, or returns
// "" when it cannot. That is when v is a local closure: it is declared in
// the body, by := or var, with a function literal as its value, and every
// later assignment to it also gives it a function literal, so each call runs
// a literal of the body, whose loops and probes are copied and counted. It
// fails closed on any other function variable: a parameter or result (of
// the function or of a literal), a range or type-switch variable, a package
// variable, a value from another function (strings.LastIndex), a local
// assigned by a range loop (for _, f = range ...), and a local whose
// address is taken, which may be assigned through the pointer, explicitly
// (&f) or by a method selected on it (f.m(), with a pointer receiver on a
// named function type): no selector on it is accepted.
func notLocalClosure(info *types.Info, body *ast.BlockStmt, v *types.Var) string {
	if v.Pos() < body.Pos() || v.Pos() >= body.End() {
		return "it is not declared in the body"
	}
	defined, why := false, ""
	isLit := func(e ast.Expr) bool {
		_, ok := ast.Unparen(e).(*ast.FuncLit)
		return ok
	}
	ast.Inspect(body, func(n ast.Node) bool {
		if why != "" {
			return false
		}
		switch x := n.(type) {
		case *ast.AssignStmt:
			for k, l := range x.Lhs {
				id, ok := ast.Unparen(l).(*ast.Ident)
				if !ok || (info.Defs[id] != v && info.Uses[id] != v) {
					continue
				}
				if len(x.Rhs) != len(x.Lhs) || !isLit(x.Rhs[k]) {
					why = "it is assigned something other than a function literal"
					return false
				}
				if info.Defs[id] == v {
					defined = true
				}
			}
		case *ast.ValueSpec:
			for k, id := range x.Names {
				if info.Defs[id] != v {
					continue
				}
				if len(x.Values) != len(x.Names) || !isLit(x.Values[k]) {
					why = "it is declared without a function literal as its value"
					return false
				}
				defined = true
			}
		case *ast.RangeStmt:
			for _, e := range []ast.Expr{x.Key, x.Value} {
				if id, ok := ast.Unparen(e).(*ast.Ident); ok && x.Tok == token.ASSIGN && info.Uses[id] == v {
					why = "it is assigned by a range loop"
					return false
				}
			}
		case *ast.UnaryExpr:
			if id, ok := ast.Unparen(x.X).(*ast.Ident); ok && x.Op == token.AND && info.Uses[id] == v {
				why = "its address is taken"
				return false
			}
		case *ast.SelectorExpr:
			if id, ok := ast.Unparen(x.X).(*ast.Ident); ok && info.Uses[id] == v {
				why = "a method is selected on it, which may take its address"
				return false
			}
		}
		return true
	})
	if why == "" && !defined {
		why = "it is not declared by := or var with a function literal"
	}
	return why
}

// calleeIdent is the identifier a call names: f in f(x), Sel in x.f(y).
func calleeIdent(fun ast.Expr) *ast.Ident {
	switch x := ast.Unparen(fun).(type) {
	case *ast.Ident:
		return x
	case *ast.SelectorExpr:
		return x.Sel
	}
	return nil
}

// rename gives every call in d to a function or method of the replacer the
// copy's suffix, and sends each counted strings probe to echoWork.
func (r *echoReplacer) rename(d *ast.FuncDecl, sfx string) {
	copied := map[types.Object]bool{}
	for _, c := range r.decls {
		copied[r.info.Defs[c.Name]] = true
	}
	ast.Inspect(d.Body, func(n ast.Node) bool {
		call, ok := n.(*ast.CallExpr)
		if !ok {
			return true
		}
		id := calleeIdent(call.Fun)
		if id == nil {
			return true
		}
		obj := r.info.Uses[id]
		if copied[obj] {
			id.Name += sfx
			return true
		}
		if sel, ok := ast.Unparen(call.Fun).(*ast.SelectorExpr); ok && obj != nil && obj.Pkg() != nil &&
			obj.Pkg().Path() == "strings" && echoWorkProbes[obj.Name()] {
			sel.X = ast.NewIdent("echoWork")
		}
		return true
	})
}

// rescanAfterMatch replaces, in mark's body, the statement that keeps the
// matched border after a match (n = int(border[n-1])) with one that goes
// back to the byte after the match's start and matches from nothing
// (i, n = start, 0). It returns how many statements it replaced.
func rescanAfterMatch(body *ast.BlockStmt) int {
	replaced := 0
	ast.Inspect(body, func(n ast.Node) bool {
		ifs, ok := n.(*ast.IfStmt)
		if !ok || exprString(ifs.Cond) != "n == size" {
			return true
		}
		for k, s := range ifs.Body.List {
			if a, ok := s.(*ast.AssignStmt); ok && stmtString(a) == "n = int(border[n-1])" {
				ifs.Body.List[k] = &ast.AssignStmt{
					Lhs: []ast.Expr{ast.NewIdent("i"), ast.NewIdent("n")},
					Tok: token.ASSIGN,
					Rhs: []ast.Expr{ast.NewIdent("start"), &ast.BasicLit{Kind: token.INT, Value: "0"}},
				}
				replaced++
			}
		}
		return true
	})
	return replaced
}

func funcName(d *ast.FuncDecl) string {
	if d.Recv == nil || len(d.Recv.List) == 0 {
		return d.Name.Name
	}
	return "(" + exprString(d.Recv.List[0].Type) + ")." + d.Name.Name
}

func exprString(e ast.Expr) string {
	var b bytes.Buffer
	printer.Fprint(&b, token.NewFileSet(), e)
	return b.String()
}

func stmtString(s ast.Stmt) string {
	var b bytes.Buffer
	printer.Fprint(&b, token.NewFileSet(), s)
	return b.String()
}

// echoWorkSource makes no copy, and fails, where the replacer does work the
// copies could not count: a method value, a helper declared outside
// redact.go, a library search that is not counted, or a call through a
// local function variable that is not a local closure (one holding a
// library function, one reassigned, one assigned by a range loop, one
// whose address is taken explicitly or by a pointer-receiver method, a
// literal's parameter, a range variable). A local closure still passes.
func TestEchoWorkSourceFailsOnUncountedWork(t *testing.T) {
	src, err := os.ReadFile("redact.go")
	if err != nil {
		t.Fatal(err)
	}
	const at = "\tkept := 0\n"
	if bytes.Count(src, []byte(at)) != 1 {
		t.Fatalf("redact.go does not hold %q once", at)
	}
	for _, c := range []struct{ name, add, want string }{
		{"method value", "\tnextOf := m.cover.next\n\t_ = nextOf\n", "other than by calling it"},
		{"helper outside redact.go", "\tkept += echoHelperElsewhere(s)\n", "does not declare"},
		{"uncounted library search", "\tkept += 0 * strings.LastIndex(s, redacted)\n", "not counted"},
		{"local func var holding a library search",
			"\tlast := strings.LastIndex\n\tkept += 0 * last(s, redacted)\n",
			"calls the function value last, which cannot be followed: it is assigned something other than a function literal"},
		{"var-declared func var holding a library search",
			"\tvar last = strings.LastIndex\n\tkept += 0 * last(s, redacted)\n",
			"calls the function value last, which cannot be followed: it is declared without a function literal"},
		{"local closure reassigned to a library search",
			"\tlast := func(a, b string) int { return 0 }\n\tlast = strings.LastIndex\n\tkept += 0 * last(s, redacted)\n",
			"calls the function value last, which cannot be followed: it is assigned something other than a function literal"},
		{"local closure assigned through its address",
			"\tlast := func(a, b string) int { return 0 }\n\tp := &last\n\t*p = strings.LastIndex\n\tkept += 0 * last(s, redacted)\n",
			"calls the function value last, which cannot be followed: its address is taken"},
		{"func literal parameter",
			"\tkept += 0 * func(last func(string, string) int) int { return last(s, redacted) }(strings.LastIndex)\n",
			"calls the function value last, which cannot be followed: it is not declared by := or var"},
		{"range variable",
			"\tfor _, last := range []func(string, string) int{strings.LastIndex} {\n\t\tkept += 0 * last(s, redacted)\n\t}\n",
			"calls the function value last, which cannot be followed: it is not declared by := or var"},
		{"local closure assigned by a range loop",
			"\tlast := func(a, b string) int { return 0 }\n\tfor _, last = range []func(string, string) int{strings.LastIndex} {\n\t\tkept += 0 * last(s, redacted)\n\t}\n",
			"calls the function value last, which cannot be followed: it is assigned by a range loop"},
		{"local closure reset by a pointer-receiver method",
			"\tvar last echoFnForTest = func(a, b string) int { return 0 }\n\tlast.reset()\n\tkept += 0 * last(s, redacted)\n",
			"calls the function value last, which cannot be followed: a method is selected on it"},
	} {
		changed := bytes.Replace(src, []byte(at), []byte(at+c.add), 1)
		if strings.Contains(c.add, "echoFnForTest") {
			changed = append(changed, "\ntype echoFnForTest func(string, string) int\n\nfunc (f *echoFnForTest) reset() { *f = strings.LastIndex }\n"...)
		}
		if _, err := echoWorkSource(changed); err == nil || !strings.Contains(err.Error(), c.want) {
			t.Errorf("%s: got error %v, want one saying %q", c.name, err, c.want)
		}
	}
	for _, c := range []struct{ name, add string }{
		{"local closure", "\tone := func(a string) int { return len(a) }\n\tkept += 0 * one(s)\n"},
		{"var-declared local closure", "\tvar one = func(a string) int { return len(a) }\n\tkept += 0 * one(s)\n"},
		{"local closure reassigned a literal", "\tone := func(a string) int { return 0 }\n\tone = func(a string) int { return len(a) }\n\tkept += 0 * one(s)\n"},
	} {
		changed := bytes.Replace(src, []byte(at), []byte(at+c.add), 1)
		if _, err := echoWorkSource(changed); err != nil {
			t.Errorf("%s: got error %v, want none", c.name, err)
		}
	}
}
