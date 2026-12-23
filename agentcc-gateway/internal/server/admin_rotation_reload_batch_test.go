package server

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

func TestAccountPoolAdminTokenAcceptsPreviousTokenDuringRotation(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Admin.Token = "0123456789abcdef0123456789abcdef"
	cfg.Admin.PreviousToken = "fedcba9876543210fedcba9876543210"
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	s := New(cfg, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	defer s.batchProcessor.Stop()

	for _, tc := range []struct {
		name   string
		header string
		value  string
		want   bool
	}{
		{"current bearer", "Authorization", "Bearer " + cfg.Admin.Token, true},
		{"previous bearer", "Authorization", "Bearer " + cfg.Admin.PreviousToken, true},
		{"wrong bearer", "Authorization", "Bearer wrong-token", false},
		{"current x-header", "X-Gateway-Admin-Token", cfg.Admin.Token, true},
		{"previous x-header", "X-Gateway-Admin-Token", cfg.Admin.PreviousToken, true},
		{"wrong x-header", "X-Gateway-Admin-Token", "wrong-token", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodGet, "/-/account-pools", nil)
			req.Header.Set(tc.header, tc.value)
			got := s.matchesAdminBearerToken(req) || s.matchesAdminHeaderToken(req)
			if got != tc.want {
				t.Fatalf("matched = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestAccountPoolAdminTokenRejectsPreviousTokenWhenCurrentEmpty(t *testing.T) {
	cfg := config.DefaultConfig()
	cfg.Admin.Token = ""
	cfg.Admin.PreviousToken = "fedcba9876543210fedcba9876543210"
	reg, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	s := New(cfg, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	defer s.batchProcessor.Stop()

	for _, tc := range []struct {
		name   string
		header string
		value  string
	}{
		{"previous bearer", "Authorization", "Bearer " + cfg.Admin.PreviousToken},
		{"previous x-header", "X-Gateway-Admin-Token", cfg.Admin.PreviousToken},
	} {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodGet, "/-/account-pools", nil)
			req.Header.Set(tc.header, tc.value)
			if s.matchesAdminBearerToken(req) || s.matchesAdminHeaderToken(req) {
				t.Fatalf("expected previous token to be refused when current admin token is empty")
			}
		})
	}
}

func TestApplyReloadRejectsStaleBaseConfig(t *testing.T) {
	base := config.DefaultConfig()
	base.Admin.Token = "0123456789abcdef0123456789abcdef"
	reg, err := providers.NewRegistry(base)
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	s := New(base, "", reg, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	defer s.batchProcessor.Stop()

	newer := config.DefaultConfig()
	newer.Admin.Token = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
	if err := s.applyReload(base, newer); err != nil {
		t.Fatalf("first applyReload: %v", err)
	}
	if s.currentConfig() != newer {
		t.Fatalf("expected newer config to be live")
	}

	stale := config.DefaultConfig()
	stale.Admin.Token = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
	if err := s.applyReload(base, stale); err != errStaleReload {
		t.Fatalf("stale applyReload err = %v, want errStaleReload", err)
	}
	if s.currentConfig() != newer {
		t.Fatalf("stale reload overwrote newer config")
	}
}
