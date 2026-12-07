package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/external"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/toolperm"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// orgFactory is the gateway's dynamic factory for checks that are not
// built-ins, as main wires it.
func orgFactory(name string, cfg map[string]interface{}) guardrails.Guardrail {
	return orgConfiguredGuardrail(name, cfg, false, nil)
}

// orgFactoryPlugin runs one org check, "synthetic-check", built by the
// gateway's factory from checkConfig.
func orgFactoryPlugin(t *testing.T, action string, failOpen bool, checkConfig string) *guardrails.GuardrailPlugin {
	t.Helper()
	raw := fmt.Sprintf(`{"fail_open":%v,"checks":{"synthetic-check":{"enabled":true,"action":"block","confidence_threshold":0.5,"config":%s}}}`, failOpen, checkConfig)
	var gc tenant.GuardrailConfig
	if err := json.Unmarshal([]byte(raw), &gc); err != nil {
		t.Fatal(err)
	}
	store := tenant.NewStore()
	store.Set("synthetic-org", &tenant.OrgConfig{Guardrails: &gc})
	engine := guardrails.NewEngine(config.GuardrailsConfig{MisconfiguredAction: action, DefaultTimeout: time.Second}, nil)
	return guardrails.NewPlugin(engine, map[string]guardrails.Guardrail{}, orgFactory, nil, store)
}

func orgFactoryRequest() *models.RequestContext {
	rc := models.AcquireRequestContext()
	rc.Metadata["org_id"] = "synthetic-org"
	rc.Request = &models.ChatCompletionRequest{Model: "synthetic-model", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"synthetic text"`)}}}
	return rc
}

// misconfiguredLogCount captures slog's default output for the test and
// returns a function counting its guardrail_misconfigured records.
func misconfiguredLogCount(t *testing.T) func() int {
	t.Helper()
	var buf bytes.Buffer
	previous := slog.Default()
	slog.SetDefault(slog.New(slog.NewJSONHandler(&buf, nil)))
	t.Cleanup(func() { slog.SetDefault(previous) })
	return func() int {
		n := 0
		for _, line := range strings.Split(strings.TrimSpace(buf.String()), "\n") {
			var record map[string]any
			if line != "" && json.Unmarshal([]byte(line), &record) == nil && record["msg"] == "guardrail_misconfigured" {
				n++
			}
		}
		return n
	}
}

// A config that names a provider the gateway does not know is built as an
// external check, which reports a configuration failure, instead of no check.
func TestOrgFactoryBuildsAnUnknownProvider(t *testing.T) {
	g := orgFactory("synthetic-check", map[string]interface{}{"provider": "synthetic-unknown"})
	if g == nil {
		t.Fatal("no check was built for an unknown provider")
	}
	if _, ok := g.(*external.ExternalGuardrail); !ok {
		t.Fatalf("built %T, want an external check", g)
	}
	rc := orgFactoryRequest()
	defer rc.Release()
	result := g.Check(context.Background(), &guardrails.CheckInput{Request: rc.Request})
	if result.Pass || !errors.Is(result.Err, guardrails.ErrGuardrailMisconfigured) {
		t.Fatalf("got pass=%v err=%v, want a configuration failure", result.Pass, result.Err)
	}
}

// Through the plugin, an org check with an unknown provider follows
// misconfigured_action alone, whatever the org's fail_open: warn mode admits
// every request, flags each one and reports the check once; block mode refuses
// every request with the unavailable 503. Before, it was skipped and admitted
// in every mode, unflagged.
func TestOrgCheckWithUnknownProviderFollowsMisconfiguredAction(t *testing.T) {
	for _, action := range []string{guardrails.MisconfiguredWarn, guardrails.MisconfiguredBlock} {
		for _, failOpen := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s/fail_open=%v", action, failOpen), func(t *testing.T) {
				logs := misconfiguredLogCount(t)
				p := orgFactoryPlugin(t, action, failOpen, `{"provider":"synthetic-unknown"}`)
				for i := range 2 {
					rc := orgFactoryRequest()
					result := p.ProcessRequest(context.Background(), rc)
					flag := rc.Metadata[guardrails.MisconfiguredMetadataKey]
					rc.Release()
					if action == guardrails.MisconfiguredBlock {
						if result.Error == nil || result.Error.Status != http.StatusServiceUnavailable || result.Error.Code != "guardrail_unavailable" {
							t.Fatalf("request %d: want the unavailable refusal, got %+v", i, result)
						}
						continue
					}
					if result.Action != pipeline.Continue {
						t.Fatalf("request %d: want the request admitted, got %+v", i, result)
					}
					if flag != "1" {
						t.Fatalf("request %d: misconfigured flag = %q, want 1", i, flag)
					}
				}
				wantReports := 0
				if action == guardrails.MisconfiguredWarn {
					wantReports = 1
				}
				if n := logs(); n != wantReports {
					t.Fatalf("reported %d times, want %d", n, wantReports)
				}
			})
		}
	}
}

// The control plane's spelling "tool_permissions" builds the tool permission
// check, not an external check with an unknown provider.
func TestOrgFactoryBuildsToolPermissionsSpelling(t *testing.T) {
	for _, provider := range []string{"tool_permission", "tool_permissions"} {
		g := orgFactory("tool-permissions", map[string]interface{}{"provider": provider, "mode": "denylist", "tools": "synthetic_tool"})
		if _, ok := g.(*toolperm.ToolPermGuardrail); !ok {
			t.Fatalf("provider %q built %T, want the tool permission check", provider, g)
		}
	}
}

// A config that no check claims (no provider and no url) builds nothing. In
// warn mode the org check is skipped and admitted, flagged on each request and
// reported once for that config, not on each stage or request.
func TestOrgCheckWithNoProviderOrURLIsSkippedAndReportedOnce(t *testing.T) {
	if g := orgFactory("synthetic-check", map[string]interface{}{"timeout": "1s"}); g != nil {
		t.Fatalf("built %T for a config no check claims, want none", g)
	}
	logs := misconfiguredLogCount(t)
	p := orgFactoryPlugin(t, guardrails.MisconfiguredWarn, false, `{"timeout":"1s"}`)
	for range 2 {
		rc := orgFactoryRequest()
		if result := p.ProcessRequest(context.Background(), rc); result.Action != pipeline.Continue {
			rc.Release()
			t.Fatalf("want the request admitted, got %+v", result)
		}
		if flag := rc.Metadata[guardrails.MisconfiguredMetadataKey]; flag != "1" {
			rc.Release()
			t.Fatalf("misconfigured flag = %q, want 1", flag)
		}
		rc.Response = &models.ChatCompletionResponse{Choices: []models.Choice{{Message: models.Message{Role: "assistant", Content: json.RawMessage(`"synthetic output"`)}}}}
		if result := p.ProcessResponse(context.Background(), rc); result.Action != pipeline.Continue {
			rc.Release()
			t.Fatalf("want the response admitted, got %+v", result)
		}
		rc.Release()
	}
	if n := logs(); n != 1 {
		t.Fatalf("reported %d times, want once", n)
	}
}

// An operator's rule whose config names a provider, known or not, is built as
// an external check; one that names none is not built here.
func TestStaticRuleNamingAProviderIsBuiltAsAnExternalCheck(t *testing.T) {
	for name, c := range map[string]struct {
		cfg              map[string]interface{}
		built, unknownTo bool
	}{
		"unknown provider": {map[string]interface{}{"provider": "synthetic-unknown"}, true, true},
		"known provider":   {map[string]interface{}{"provider": "lakera", "api_key": "synthetic-key"}, true, false},
		"no provider":      {map[string]interface{}{"timeout": "1s"}, false, false},
	} {
		t.Run(name, func(t *testing.T) {
			g := staticExternalRule(config.GuardrailRuleConfig{Name: "synthetic-rule", Config: c.cfg})
			if (g != nil) != c.built {
				t.Fatalf("built %v, want %v", g != nil, c.built)
			}
			if g == nil {
				return
			}
			ext, ok := g.(*external.ExternalGuardrail)
			if !ok || ext.Name() != "synthetic-rule" || ext.UnknownProvider() != c.unknownTo {
				t.Fatalf("built %T (ok=%v), want an external check with UnknownProvider()=%v", g, ok, c.unknownTo)
			}
		})
	}
}

// A static rule built this way with an unknown provider follows the gateway's
// misconfigured_action alone, whatever its fail_open: warn admits and flags
// the request, block refuses it with the unavailable 503.
func TestStaticRuleWithUnknownProviderFollowsMisconfiguredAction(t *testing.T) {
	for _, action := range []string{guardrails.MisconfiguredWarn, guardrails.MisconfiguredBlock} {
		for _, failOpen := range []bool{true, false} {
			t.Run(fmt.Sprintf("%s/fail_open=%v", action, failOpen), func(t *testing.T) {
				rule := config.GuardrailRuleConfig{
					Name: "synthetic-rule", Stage: "pre", Mode: "sync", Action: "block", Threshold: 0.5,
					Config: map[string]interface{}{"provider": "synthetic-unknown"},
				}
				registry := map[string]guardrails.Guardrail{rule.Name: staticExternalRule(rule)}
				engine := guardrails.NewEngine(config.GuardrailsConfig{
					Enabled:             true,
					FailOpen:            failOpen,
					MisconfiguredAction: action,
					DefaultTimeout:      time.Second,
					Rules:               []config.GuardrailRuleConfig{rule},
				}, registry)
				p := guardrails.NewPlugin(engine, registry, orgFactory, nil, nil)
				rc := orgFactoryRequest()
				defer rc.Release()
				result := p.ProcessRequest(context.Background(), rc)
				if action == guardrails.MisconfiguredBlock {
					if result.Error == nil || result.Error.Status != http.StatusServiceUnavailable || result.Error.Code != "guardrail_unavailable" {
						t.Fatalf("want the unavailable refusal, got %+v", result)
					}
					return
				}
				if result.Action != pipeline.Continue {
					t.Fatalf("want the request admitted, got %+v", result)
				}
				if flag := rc.Metadata[guardrails.MisconfiguredMetadataKey]; flag != "1" {
					t.Fatalf("misconfigured flag = %q, want 1", flag)
				}
			})
		}
	}
}

// In block mode the same org check refuses the request with the unavailable
// 503, whatever the org's fail_open.
func TestOrgCheckWithNoProviderOrURLIsRefusedInBlockMode(t *testing.T) {
	for _, failOpen := range []bool{true, false} {
		t.Run(fmt.Sprintf("fail_open=%v", failOpen), func(t *testing.T) {
			p := orgFactoryPlugin(t, guardrails.MisconfiguredBlock, failOpen, `{"timeout":"1s"}`)
			rc := orgFactoryRequest()
			defer rc.Release()
			result := p.ProcessRequest(context.Background(), rc)
			if result.Error == nil || result.Error.Status != http.StatusServiceUnavailable || result.Error.Code != "guardrail_unavailable" {
				t.Fatalf("want the unavailable refusal, got %+v", result)
			}
		})
	}
}
