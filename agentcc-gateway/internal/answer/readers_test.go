package answer

import (
	"bytes"
	"go/ast"
	"go/parser"
	"go/printer"
	"go/token"
	"io/fs"
	"maps"
	"path/filepath"
	"slices"
	"strings"
	"testing"
)

// otherReaders are the functions that read what a provider or an agent sends without
// Read or Decode, and why that is right.
var otherReaders = map[string]string{
	"a2a/client.go readErrorBody":                "64 KiB of an error text, not decoded",
	"a2a/server.go HandleMessage":                "the caller's request",
	"accountpool/handlers.go decodeJSONBody":     "the caller's request",
	"providers/bedrock/auth.go signRequest":      "our own request",
	"providers/bedrock/named_files.go download":  "a picture, not JSON",
	"providers/bedrock/stream.go readLength":     "one message, checked by readEventStreamMessage",
	"providers/gauth/gauth.go cacheResponse":     "at most 1 MiB, into two fields",
	"providers/gemini/vertex_partner.go address": "our own request",
}

// smallLimits are the limits of error texts, cache objects, and tokens.
var smallLimits = []string{"1024", "1024*1024", "1024*1024+1", "4096", "64<<10", "256<<10", "512<<10", "1<<20", "maxErrorBodyBytes", "maxVertexErrorInspectionBytes", "maxCacheObjectBytes+1"}

// A new reader of an answer that does not use this package fails here. Read one with Read
// or Decode, and give each event of a stream to Check before anything decodes it.
func TestEveryReaderOfAnAnswerCountsIt(t *testing.T) {
	source := func(n ast.Node) string {
		var b bytes.Buffer
		_ = printer.Fprint(&b, token.NewFileSet(), n)
		return strings.Join(strings.Fields(b.String()), "")
	}
	calls := func(n ast.Node, name string) bool {
		found := false
		ast.Inspect(n, func(n ast.Node) bool {
			if call, ok := n.(*ast.CallExpr); ok && source(call.Fun) == name {
				found = true
			}
			return !found
		})
		return found
	}
	seen, read := map[string]bool{}, 0
	for _, dir := range []string{"a2a", "accountpool", "cache", "guardrails/external", "providers", "secrets"} {
		err := filepath.WalkDir(filepath.Join("..", dir), func(path string, d fs.DirEntry, err error) error {
			if err != nil || d.IsDir() || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") || strings.Contains(path, "videotest") {
				return err
			}
			file, err := parser.ParseFile(token.NewFileSet(), path, nil, 0)
			if err != nil {
				return err
			}
			for _, decl := range file.Decls {
				fn, ok := decl.(*ast.FuncDecl)
				if !ok || fn.Body == nil {
					continue
				}
				if calls(fn.Body, "answer.Read") || calls(fn.Body, "answer.Decode") || calls(fn.Body, "answer.DecodeInTurn") || calls(fn.Body, "answer.Check") {
					read++
				}
				text := "" // the variable that has the answer
				ast.Inspect(fn.Body, func(n ast.Node) bool {
					if set, ok := n.(*ast.AssignStmt); ok && calls(set.Rhs[0], "answer.Read") {
						text = source(set.Lhs[0])
					}
					call, ok := n.(*ast.CallExpr)
					if !ok || len(call.Args) == 0 {
						return true
					}
					if text != "" && source(call.Fun) == "json.Unmarshal" && source(call.Args[0]) == text {
						t.Errorf("%s %s decodes an answer without answer.Unmarshal, which waits for its turn", path, fn.Name.Name)
					}
					from, reader := source(call.Args[0]), source(call.Fun)
					if reader == "io.Copy" && len(call.Args) == 2 && source(call.Args[0]) != "io.Discard" {
						from = source(call.Args[1])
					} else if strings.HasSuffix(reader, ".ReadFrom") {
						reader = "io.Copy"
					} else if reader == "io.Copy" {
						return true
					}
					switch reader {
					case "bufio.NewScanner":
						// Each line of a stream is an event of its own.
						if calls(fn.Body, "answer.Check") || calls(fn.Body, "nextStreamData") {
							return true
						}
					case "io.ReadAll", "json.NewDecoder", "io.Copy", "bufio.NewReader":
						if strings.HasPrefix(from, "bytes.NewReader(") || strings.HasPrefix(from, "strings.NewReader(") {
							return true // it is in memory
						}
						if limit, ok := strings.CutPrefix(from, "io.LimitReader("); ok {
							_, limit, _ = strings.Cut(strings.TrimSuffix(limit, ")"), ",")
							if slices.Contains(smallLimits, limit) {
								return true
							}
						}
					default:
						return true
					}
					name := strings.TrimPrefix(filepath.ToSlash(path), "../") + " " + fn.Name.Name
					if seen[name] = true; otherReaders[name] == "" {
						t.Errorf("%s reads %s without this package", name, from)
					}
					return true
				})
			}
			return nil
		})
		if err != nil {
			t.Fatal(err)
		}
	}
	for _, name := range slices.Sorted(maps.Keys(otherReaders)) {
		if !seen[name] {
			t.Errorf("%s is listed and reads nothing", name)
		}
	}
	if read < 40 {
		t.Errorf("only %d functions use this package: does the test still read the source?", read)
	}
}
