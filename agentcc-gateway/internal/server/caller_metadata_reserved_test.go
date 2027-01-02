package server

import (
	"bufio"
	"encoding/json"
	"go/ast"
	"go/parser"
	"go/token"
	"net/http/httptest"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strconv"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Request metadata, the x-agentcc-metadata header and the body's metadata field, is
// the caller's dimension channel, and it lands in the same map the gateway
// writes its own billing, cost, telemetry, routing and identity keys into.
// The deny-list that kept the two apart named the keys someone remembered;
// the rest were open: a caller's audio_seconds priced a
// transcription, its model_alias scaled a BYOK price by the operator's alias
// cost factor, and its routing evidence came back as the gateway's own
// response headers.
//
// The rule now: every name the gateway itself writes into or reads out of
// request metadata is the gateway's, unless the caller-settable list below names it
// as one a caller may set, with the reason. A caller's value for a reserved
// name is dropped, never refused, so a request carrying one still runs.

// The caller-settable list: the names the gateway also writes or reads that stay
// the caller's, each with why that is safe. It is this test's own copy of the
// gateway's allow-list on purpose: a change to that list has to change this
// one too.
var rf14CallerSettable = map[string]string{
	// Caller requests the gateway reads by design; no plugin writes them.
	"provider_lock": "the x-agentcc-provider-lock header's metadata form, checked against provider_lock's allow and deny lists like the header",
	// Ordinary caller dimensions the gateway writes only on one path, after
	// intake and unconditionally there, so its own value always wins.
	"customer_id":  "written by the auth plugin (priority 20, after intake) from the license claims under license auth",
	"instance_id":  "written by the auth plugin (priority 20, after intake) from the license claims under license auth",
	"thread_id":    "written by the Assistants handlers from the URL after setupAssistantsRC",
	"message_id":   "written by the Assistants handlers from the URL after setupAssistantsRC",
	"assistant_id": "written by the Assistants handlers from the URL after setupAssistantsRC",
	// The speech relay's session evidence: written only by the relay
	// (handlers_speech.go), which reads no caller metadata, so on a relayed
	// session no caller value is there; elsewhere they are the caller's own.
	"voice":        "written only by the speech relay, which takes no caller metadata, when the session names a voice",
	"close_reason": "written only by the speech relay, which takes no caller metadata, when the session ends",
	// Correlation the guardrails' trajectory context reads
	// (guardrails.TrajectoryContextFromContext): the caller's conversation and
	// agent, unauthenticated by design. The gateway writes none of them and
	// never treats one as an identity; its own agent dimensions stay in the
	// reserved agent_ family.
	"gen_ai.conversation.id": "the caller's conversation (OTel GenAI form), read only into a guardrail's trajectory context as correlation",
	"conversation_id":        "the caller's conversation, the trajectory context's fallback for gen_ai.conversation.id, read only as correlation",
	"gen_ai.agent.id":        "the caller's agent (OTel GenAI form), read only into a guardrail's trajectory context as correlation, never as an authorization identity",
}

// Reserved names that were found caller-settable,
// grouped by what a caller value would have changed. Each is dropped from both
// channels in any letter case.
var rf14Reserved = []string{
	// Six of them: pricing inputs and the privacy mode.
	"audio_seconds", "input_characters", "images_generated", "quality", "model_alias", "privacy_mode",
	// Identity and policy.
	"access_groups", "access_group_matched", "x-guardrail-policy", "answer_unavailable", "request_unavailable",
	"a2a_task_id", "a2a_context_id",
	// Billing and usage evidence.
	"input_tokens", "output_tokens", "prompt_tokens", "completion_tokens",
	"response_content_type", "response_size_bytes",
	// Routing evidence (several come back as x-agentcc-* response headers).
	"routing_strategy", "routing_strategy_applied", "routing_rule",
	"provider_locked", "provider_lock_target",
	"complexity_tier", "complexity_score", "complexity_source", "complexity_provider",
	"complexity_override", "complexity_original_model",
	"fallback_model", "fallback_provider", "failover_attempts", "failover_original_provider",
	"original_model", "original_provider", "model_map_matched", "model_map_provider",
	"model_deprecated", "model_max_output_tokens", "input_token_warning",
	"route_reason.strategy", "route_reason.conditional_rule", "route_reason.complexity_tier",
	// Telemetry.
	"endpoint_type", "endpoint_format", "translation_drops", "responses_store", "privacy_redacted",
	"decision_format", "decision_question_count",
	"tools_requested", "tools_filtered", "assistants_operation", "vector_stores_operation", "files_operation",
	"edge_cache", "edge_cache_control", "edge_cache_etag", "edge_cache_vary", "no_perf_disclosure",
}

// Ordinary dimension names callers send today (the e2e request-log
// tags flow sends application, service and team) or that sit next to a
// reserved family: none of them is the gateway's.
var rf14Ordinary = []string{
	"tenant", "application", "service", "team", "user_id", "session_id", "environment",
	"cost_center", "cost_code", "costing_model", "model_version", "response_style",
	"routing_team", "audio_language", "image_style", "quality_tier", "privacy",
	"decision_team", "decision_source",
	"edge", "complexity", "fallback", "original", "provider", "endpoint",
	"edge_region", "edge_worker_version", "async_request",
	// A connector poll target has settings of these names; they are never
	// read from a request.
	"userId", "UserID", "userid", "labelId", "labelid",
}

func TestCallerCannotSetServerOwnedMetadata(t *testing.T) {
	for _, key := range rf14Reserved {
		for _, k := range []string{key, strings.ToUpper(key)} {
			if !isBlockedMetadataKey(k) {
				t.Errorf("caller metadata key %q is not reserved; the gateway owns it", k)
			}
		}
	}
	for key, why := range rf14CallerSettable {
		if isBlockedMetadataKey(key) {
			t.Errorf("caller metadata key %q is reserved; it stays the caller's (%s)", key, why)
		}
	}
	for _, key := range rf14Ordinary {
		if isBlockedMetadataKey(key) {
			t.Errorf("caller metadata key %q is reserved; it is an ordinary dimension", key)
		}
	}
}

// Through both channels at once: every reserved name is dropped from the
// header and from the body, never recorded as the caller's, and the caller's
// other dimensions (allow-listed names included) still land.
func TestCallerReservedMetadataIsDroppedFromBothChannels(t *testing.T) {
	header := map[string]string{}
	body := map[string]string{}
	for _, key := range rf14Reserved {
		header[key] = "rf14-header"
		body[strings.ToUpper(key)] = "rf14-body"
	}
	want := map[string]string{"tenant": "acme", "application": "billing-bot"}
	for key := range rf14CallerSettable {
		want[key] = "caller-" + key
	}
	for k, v := range want {
		header[k] = v
	}
	hb, _ := json.Marshal(header)
	bb, _ := json.Marshal(body)

	rc := models.AcquireRequestContext()
	defer rc.Release()
	r := httptest.NewRequest("POST", "/v1/chat/completions", nil)
	r.Header.Set("x-agentcc-metadata", string(hb))
	applyCallerMetadata(rc, r, bb)

	for _, key := range rf14Reserved {
		for _, k := range []string{key, strings.ToUpper(key)} {
			if v, ok := rc.Metadata[k]; ok {
				t.Errorf("rc.Metadata[%q] = %q: a caller value for a reserved key landed", k, v)
			}
			if slices.Contains(rc.CustomMetadataKeys, k) {
				t.Errorf("reserved key %q recorded as a caller dimension", k)
			}
		}
	}
	for k, v := range want {
		if rc.Metadata[k] != v {
			t.Errorf("rc.Metadata[%q] = %q, want the caller's %q", k, rc.Metadata[k], v)
		}
		if !slices.Contains(rc.CustomMetadataKeys, k) {
			t.Errorf("caller dimension %q not recorded in CustomMetadataKeys", k)
		}
	}
}

// The .Metadata maps the source scan finds that
// are not request metadata and hold a name request metadata leaves open: an
// API key's own metadata and a Pinecone match's. Matched on file, receiver
// and key, so a request-metadata use of the same name anywhere else is still
// audited. (API key metadata also holds org_id and access_groups, which are
// reserved in request metadata anyway.)
var rf14NotRequestMetadata = map[[3]string]string{
	{"internal/server/handlers.go", "apiKey", "log_content"}:   "the API key's log_content setting, copied into key_log_content",
	{"internal/server/hook_privacy.go", "key", "log_content"}:  "the API key's log_content setting",
	{"cmd/agentcc/wiring_mcp_meter.go", "key", "log_content"}:  "the API key's log_content setting, read for the MCP tool-call record",
	{"internal/cache/semantic_pinecone.go", "hit", "response"}: "a Pinecone match's stored response",
	// The delegated principal is an ephemeral API key verified from the fe1
	// envelope; peekDelegatedKey copies its metadata into key_* request names.
	{"internal/server/delegated.go", "key", "user_id"}:                "the delegated principal key's user_id, copied into key_user_id",
	{"internal/server/delegated.go", "key", "workspace_id"}:           "the delegated principal key's workspace_id, copied into key_workspace_id",
	{"internal/server/delegated.go", "key", "log_content"}:            "the delegated principal key's log_content setting, copied into key_log_content",
	{"internal/server/capabilities_routes.go", "key", "workspace_id"}: "the API key's workspace_id, copied into key_workspace_id",
	// OME-1057: resolution-time fallback judges a hop before the auth plugin
	// runs, with the key's identity mirrored as writeKeyAuthority writes it.
	{"internal/server/hop_policy.go", "key", "billing"}: "the API key's platform-set billing, mirrored into key_billing while a resolution-time hop is judged",
	// A config key's own metadata: in control-plane mode a deployment identity
	// that names a person is refused at load.
	{"internal/auth/keystore.go", "keyCfg", "user_id"}:         "a config key's own user_id, which refuses the key in control-plane mode",
	{"internal/auth/keystore.go", "key", "user_id"}:            "the API key's reserved user_id, read under the store lock only for trusted issuance, never request metadata",
	{"internal/mcp/principal.go", "tuiKey", "user_id"}:         "the verified TUI session principal's user_id, never request metadata",
	{"internal/auth/keystore.go", "k", "ephemeral"}:            "an admin-created key's own ephemeral flag, which a key sync holds until the key's expiry",
	{"internal/auth/keystore.go", "k", "rate_limits_enforced"}: "the names of a key's own limits that hold, set by the control plane",
	// The scenario mock's control plane (agentcc-mockup) stands in for the
	// app: a key registered with it must name its person, as the app lists
	// only person-owned keys (733). Never request metadata.
	{"cmd/agentcc-mockup/mock/control_plane.go", "k", "user_id"}: "a key registered with the scenario mock's control plane: its own user_id",
	// Account pool caller resolution reads the authenticated API key's own metadata, never request metadata.
	{"internal/server/routes_account_pools.go", "key", "workspace_id"}:     "the API key's workspace_id for account pool scoping",
	{"internal/server/routes_account_pools.go", "key", "user_id"}:          "the API key's user_id for account pool caller identity",
	{"internal/server/routes_account_pools.go", "key", "role"}:             "the API key's role for account pool admin check",
	{"internal/server/routes_account_pools.go", "key", "internal_service"}: "the operator-configured API key's internal_service proxy flag",
	{"internal/server/routes_key.go", "key", "user_id"}:                    "the API key's user_id for canonical limits account pool caller identity",
	// A connector poll target's own metadata, which only the control plane
	// fills (HTTPPollControlPlane.PollTargets), never a request.
	{"internal/connectortriggers/gmail_poller.go", "target", "userId"}:  "the poll target's mailbox user",
	{"internal/connectortriggers/gmail_poller.go", "target", "labelId"}: "the poll target's mailbox label",
	// An OAuth credential grant's own metadata returned by Django's token channel
	// (QuickBooks realmId captured on the Intuit callback), never request metadata.
	{"internal/mcp/credentials/grant_lifetime.go", "tok", "realmId"}: "the OAuth token grant's QuickBooks realmId, forwarded as an internal routing header",
	{"internal/mcp/credentials/resolver.go", "tok", "realmId"}:       "the shared OAuth token's QuickBooks realmId, forwarded as an internal routing header",
}

// TestEveryGatewayMetadataKeyIsReservedOrCallerSettable holds the reserved
// list complete against the gateway's own source: every constant key any
// non-test file of the module writes into or reads out of a .Metadata map
// (X.Metadata[K], X.SetMetadata(K, ...)), whether K is a literal or a
// constant of any package of the module, must be reserved, allow-listed as
// caller-settable, or named above as not request metadata. A new gateway key
// that is none of these fails here, so the list cannot fall behind the code
// the way the old deny-list did.
//
// Keys built at run time (a loop copying one map into another) are copies of
// keys found elsewhere and are not audited.
func TestEveryGatewayMetadataKeyIsReservedOrCallerSettable(t *testing.T) {
	root, module := rf14ModuleRoot(t)
	sites := rf14MetadataKeySites(t, root, module)
	if len(sites) < 300 {
		t.Fatalf("the audit found %d metadata key sites; it is not reading the gateway's source", len(sites))
	}
	byKey := map[string][]string{}
	for _, s := range sites {
		if _, ok := rf14NotRequestMetadata[[3]string{s.file, s.recv, s.key}]; ok {
			continue
		}
		if isBlockedMetadataKey(s.key) {
			continue
		}
		if _, ok := rf14CallerSettable[strings.ToLower(s.key)]; ok {
			continue
		}
		byKey[s.key] = append(byKey[s.key], s.pos)
	}
	keys := make([]string, 0, len(byKey))
	for k := range byKey {
		keys = append(keys, k)
	}
	sort.Strings(keys)
	for _, k := range keys {
		t.Errorf("metadata key %q is the gateway's (%s) but a caller can set it: reserve it in isBlockedMetadataKey, "+
			"or allow-list it as caller-settable with the reason (the gateway's list and rf14CallerSettable), "+
			"or, if that map is not request metadata, name it in rf14NotRequestMetadata", k, strings.Join(byKey[k], ", "))
	}
}

type rf14Site struct{ key, recv, file, pos string }

// The gateway module's directory and its module path.
func rf14ModuleRoot(t *testing.T) (string, string) {
	t.Helper()
	root, err := filepath.Abs("../..")
	if err != nil {
		t.Fatal(err)
	}
	f, err := os.Open(filepath.Join(root, "go.mod"))
	if err != nil {
		t.Fatalf("go.mod: %v", err)
	}
	defer f.Close()
	sc := bufio.NewScanner(f)
	for sc.Scan() {
		if mod, ok := strings.CutPrefix(strings.TrimSpace(sc.Text()), "module "); ok {
			return root, strings.TrimSpace(mod)
		}
	}
	t.Fatal("go.mod names no module")
	return "", ""
}

type rf14File struct {
	dir string // package directory, relative to the module root
	rel string // file path, relative to the module root
	f   *ast.File
}

// Parses every non-test Go file of the module and
// returns each constant metadata key it writes or reads.
func rf14MetadataKeySites(t *testing.T, root, module string) []rf14Site {
	t.Helper()
	fset := token.NewFileSet()
	var files []rf14File
	err := filepath.WalkDir(root, func(p string, d os.DirEntry, err error) error {
		if err != nil {
			return err
		}
		if d.IsDir() {
			if p != root && (d.Name() == "vendor" || d.Name() == "testdata" || strings.HasPrefix(d.Name(), ".")) {
				return filepath.SkipDir
			}
			return nil
		}
		if !strings.HasSuffix(p, ".go") || strings.HasSuffix(p, "_test.go") {
			return nil
		}
		f, err := parser.ParseFile(fset, p, nil, parser.SkipObjectResolution)
		if err != nil {
			return err
		}
		rel, _ := filepath.Rel(root, p)
		files = append(files, rf14File{dir: filepath.ToSlash(filepath.Dir(rel)), rel: filepath.ToSlash(rel), f: f})
		return nil
	})
	if err != nil {
		t.Fatalf("reading the module source: %v", err)
	}

	// String constants of every package, keyed "<dir>.<Name>"; a constant
	// defined from another one resolves on a later pass.
	consts := map[string]string{}
	for pass := 0; pass < 4; pass++ {
		for _, x := range files {
			for _, decl := range x.f.Decls {
				gd, ok := decl.(*ast.GenDecl)
				if !ok || gd.Tok != token.CONST {
					continue
				}
				for _, spec := range gd.Specs {
					vs := spec.(*ast.ValueSpec)
					for i, name := range vs.Names {
						if i < len(vs.Values) {
							if v, ok := rf14Resolve(vs.Values[i], x, module, consts); ok {
								consts[x.dir+"."+name.Name] = v
							}
						}
					}
				}
			}
		}
	}

	var sites []rf14Site
	for _, x := range files {
		ast.Inspect(x.f, func(n ast.Node) bool {
			var key, recv ast.Expr
			switch e := n.(type) {
			case *ast.IndexExpr:
				if sel, ok := e.X.(*ast.SelectorExpr); ok && sel.Sel.Name == "Metadata" {
					key, recv = e.Index, sel.X
				}
			case *ast.CallExpr:
				if sel, ok := e.Fun.(*ast.SelectorExpr); ok && sel.Sel.Name == "SetMetadata" && len(e.Args) > 0 {
					key, recv = e.Args[0], sel.X
				}
			}
			if key == nil {
				return true
			}
			if v, ok := rf14Resolve(key, x, module, consts); ok {
				pos := fset.Position(key.Pos())
				sites = append(sites, rf14Site{key: v, recv: rf14ExprName(recv), file: x.rel, pos: x.rel + ":" + strconv.Itoa(pos.Line)})
			}
			return true
		})
	}
	return sites
}

// The string value of a literal or constant key expression.
func rf14Resolve(e ast.Expr, x rf14File, module string, consts map[string]string) (string, bool) {
	switch t := e.(type) {
	case *ast.BasicLit:
		if t.Kind == token.STRING {
			s, err := strconv.Unquote(t.Value)
			return s, err == nil
		}
	case *ast.Ident:
		v, ok := consts[x.dir+"."+t.Name]
		return v, ok
	case *ast.SelectorExpr:
		pkg, ok := t.X.(*ast.Ident)
		if !ok {
			return "", false
		}
		for _, imp := range x.f.Imports {
			path, _ := strconv.Unquote(imp.Path.Value)
			name := filepath.Base(path)
			if imp.Name != nil {
				name = imp.Name.Name
			}
			if name == pkg.Name {
				dir, ok := strings.CutPrefix(path, module+"/")
				if !ok {
					return "", false
				}
				v, ok := consts[dir+"."+t.Sel.Name]
				return v, ok
			}
		}
	case *ast.BinaryExpr:
		if t.Op == token.ADD {
			a, okA := rf14Resolve(t.X, x, module, consts)
			b, okB := rf14Resolve(t.Y, x, module, consts)
			return a + b, okA && okB
		}
	case *ast.ParenExpr:
		return rf14Resolve(t.X, x, module, consts)
	}
	return "", false
}

// A receiver expression as source-like text (rc, h.rc, f()).
func rf14ExprName(e ast.Expr) string {
	switch t := e.(type) {
	case *ast.Ident:
		return t.Name
	case *ast.SelectorExpr:
		return rf14ExprName(t.X) + "." + t.Sel.Name
	case *ast.CallExpr:
		return rf14ExprName(t.Fun) + "()"
	case *ast.IndexExpr:
		return rf14ExprName(t.X) + "[]"
	case *ast.StarExpr:
		return "*" + rf14ExprName(t.X)
	case *ast.ParenExpr:
		return rf14ExprName(t.X)
	}
	return "?"
}

// The gateway's allow-list is this test's copy, name for name, and none of
// its names falls in a reserved family or the reserved names (the allow-list
// is checked first, so one that did would reopen a gateway key).
func TestCallerSettableMetadataKeysAreOutsideReservedFamilies(t *testing.T) {
	for key := range callerSettableMetadataKeys {
		if _, ok := rf14CallerSettable[key]; !ok {
			t.Errorf("the gateway allows caller key %q, which rf14CallerSettable does not list", key)
		}
		if key != strings.ToLower(key) {
			t.Errorf("allow-listed key %q is not lower case; isBlockedMetadataKey looks keys up lower-cased", key)
		}
		for _, prefix := range reservedMetadataPrefixes {
			if strings.HasPrefix(key, prefix) {
				t.Errorf("allow-listed key %q falls in the reserved family %q", key, prefix)
			}
		}
		if _, ok := reservedMetadataKeys[key]; ok {
			t.Errorf("allow-listed key %q is also reserved", key)
		}
	}
	for key := range rf14CallerSettable {
		if _, ok := callerSettableMetadataKeys[key]; !ok {
			t.Errorf("rf14CallerSettable lists %q, which the gateway does not allow", key)
		}
	}
}
