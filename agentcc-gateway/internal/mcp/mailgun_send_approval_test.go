package mcp

import (
	"encoding/json"
	"path/filepath"
	"runtime"
	"slices"
	"sort"
	"testing"

	"github.com/futureagi/agentcc-gateway/catalog/connectors"
	"github.com/futureagi/agentcc-gateway/internal/connectorcatalog/manifest"
)

const vsMailgun = "vs_01M4ZEB9E0J3AADR85Z4T4430Z"

// catalogAddPolicy is how adding a connector from the catalog holds one of
// its declared tools (futureagi/agentcc/services/connector_catalog.py,
// tool_policy): deny is denied, a generic tool is denied, and any write,
// destructive or ask tool runs only after an approval.
func catalogAddPolicy(tl manifest.Tool, defaultPosture string) (allowed, approval bool) {
	posture := tl.EffectivePosture(defaultPosture)
	switch {
	case posture == manifest.PostureDeny, tl.Generic:
		return false, false
	case tl.Annotations.DestructiveHint || !tl.Annotations.ReadOnlyHint || posture != manifest.PostureAuto:
		return true, true
	}
	return true, false
}

// TestMailgunSendMessageAsksBeforeItSends: Mailgun's send_message, as the
// catalog declares it, is added behind an approval, and a call with none
// pending answered never reaches the upstream; a read tool of the same
// connector still does.
func TestMailgunSendMessageAsksBeforeItSends(t *testing.T) {
	_, file, _, _ := runtime.Caller(0)
	cat, err := connectors.LoadDir(filepath.Join(filepath.Dir(file), "..", "..", "catalog", "connectors"))
	if err != nil {
		t.Fatal(err)
	}
	app := cat.Records.App("mailgun")
	if app == nil {
		t.Fatal("no mailgun app in the catalog")
	}
	p := app.Providers[0]
	var names, include, approve []string
	for _, tl := range p.AllTools() {
		names = append(names, tl.Name)
		allowed, approval := catalogAddPolicy(tl, p.Tools.DefaultPosture)
		if allowed {
			include = append(include, "mailgun/"+tl.Name)
		}
		if approval {
			approve = append(approve, "mailgun/"+tl.Name)
		}
	}
	if !slices.Contains(approve, "mailgun/send_message") {
		t.Fatalf("send_message is not added behind an approval (approval list %v, tools %v)", approve, names)
	}
	if !slices.Contains(include, "mailgun/list_domains") || slices.Contains(approve, "mailgun/list_domains") {
		t.Fatalf("list_domains should run without an approval (include %v, approval %v)", include, approve)
	}
	sort.Strings(include)

	f := newVSFixture(t, "")
	registerTools(f.Server, "mailgun", names...)
	deps := *f.Deps()
	deps.Approvals = connectorApprovals{}
	f.SetDeps(deps)
	reached := map[string][]string{}
	f.hookObserver = func(hook string, cc *CallContext) {
		if hook == hookCheckApproval || hook == hookCallUpstream {
			reached[cc.Tool.ExposedName] = append(reached[cc.Tool.ExposedName], hook)
		}
	}
	vs := map[string]any{"id": vsMailgun, "title": "Mailgun", "members": []string{"mailgun"},
		"access":   map[string]any{"keys": []string{f.principal.KeyID}},
		"tools":    map[string]any{"include": include},
		"approval": map[string]any{"require": "listed", "tools": approve, "validity": "once"}}
	servers := map[string]any{"mailgun": map[string]any{"url": "https://connectors.example/mailgun/mcp",
		"catalog_ref": "mailgun/futureagi-rest@" + p.Version}}
	raw, err := json.Marshal(map[string]any{"mcp": map[string]any{"servers": servers,
		"virtual_servers": map[string]any{"mailgun": vs}, "access": map[string]any{"default": "allow"}}})
	if err != nil {
		t.Fatal(err)
	}
	f.cfg = orgConfig(t, string(raw))

	requireApprovalRequired(t, f.callResult(t, "", "mailgun__send_message", nil), "mailgun__send_message")
	if slices.Contains(reached["mailgun__send_message"], hookCallUpstream) {
		t.Fatalf("send_message reached the upstream without an approval: %v", reached["mailgun__send_message"])
	}
	f.callResult(t, "", "mailgun__list_domains", nil) // fails upstream (no client), after the approval step
	if !slices.Contains(reached["mailgun__list_domains"], hookCallUpstream) {
		t.Fatalf("list_domains did not reach the upstream: %v", reached["mailgun__list_domains"])
	}
}
