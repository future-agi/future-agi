package server

import (
	"net/http"
	"slices"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	rbacplugin "github.com/futureagi/agentcc-gateway/internal/plugins/rbac"
	rbacpkg "github.com/futureagi/agentcc-gateway/internal/rbac"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

func withTeamModelCheck(srv *Server, teamName string, teamModels []string, rolePermissions ...string) {
	store := rbacpkg.NewStore(config.RBACConfig{
		Enabled:     true,
		DefaultRole: "restricted",
		Roles: map[string]config.RBACRoleConfig{
			"restricted": {Permissions: append([]string{"providers:*"}, rolePermissions...)},
		},
		Teams: map[string]config.RBACTeamConfig{
			teamName: {
				Role:   "restricted",
				Models: teamModels,
			},
		},
	})
	srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), rbacplugin.New(store, true))
}

func TestModelFallbackSkipsModelsOutsideTeamPermissions(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"primary": {"fallback", "allowed-fallback"}}
		srv, gateway, up := newFallbackAdmissionServerWith(t, stream, orgChains, chains, nil, func(cfg *config.Config) {
			cfg.Auth.Keys[0].Metadata["team"] = "alpha"
		})
		withTeamModelCheck(srv, "alpha", []string{"primary", "allowed-fallback"}, "models:*")

		status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
			t.Fatalf("status=%d body=%s, want the team-allowed fallback answer", status, body)
		}
		if got := up.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
			t.Fatalf("fallback provider served %v, want only team-allowed fallback", got)
		}
	})
}

func TestModelFallbackAllRefusedByTeamKeepsPrimaryError(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"primary": {"fallback"}}
		srv, gateway, up := newFallbackAdmissionServerWith(t, stream, orgChains, chains, nil, func(cfg *config.Config) {
			cfg.Auth.Keys[0].Metadata["team"] = "alpha"
		})
		withTeamModelCheck(srv, "alpha", []string{"primary"}, "models:*")

		status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
		if status == http.StatusOK {
			t.Fatalf("status=%d body=%s, want primary failure", status, body)
		}
		assertNoFallbackDetail(t, body)
		if got := up.served(); len(got) != 0 {
			t.Fatalf("fallback provider served %v for a model refused by team", got)
		}
	})
}

func TestResolvedModelFallbackRefusedByTeamTriesLaterFallbacks(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"missing": {"fallback", "allowed-fallback"}}
		srv, gateway, up := newFallbackAdmissionServerWith(t, stream, orgChains, chains, nil, func(cfg *config.Config) {
			cfg.Auth.Keys[0].Metadata["team"] = "alpha"
		})
		withTeamModelCheck(srv, "alpha", []string{"missing", "allowed-fallback"}, "models:*")

		status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
			t.Fatalf("status=%d body=%s, want later team-allowed fallback", status, body)
		}
		if got := up.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
			t.Fatalf("fallback provider served %v, want only allowed-fallback", got)
		}
	})
}

func TestModelFallbackSkipsModelsOutsideAccessGroups(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"primary": {"fallback", "allowed-fallback"}}
		srv, gateway, up := newFallbackAdmissionServerWith(t, stream, orgChains, chains, nil, func(cfg *config.Config) {
			cfg.Auth.Keys[0].Metadata["access_groups"] = "tier-basic"
			cfg.Routing.AccessGroups = config.AccessGroupsConfig{
				"tier-basic": {Models: []string{"primary", "allowed-fallback"}},
			}
		})
		srv.handlers.accessGroupChecker = routing.NewAccessGroupChecker(config.AccessGroupsConfig{
			"tier-basic": {Models: []string{"primary", "allowed-fallback"}},
		})

		status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
			t.Fatalf("status=%d body=%s, want access-group-allowed fallback", status, body)
		}
		if got := up.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
			t.Fatalf("fallback provider served %v, want only access-group-allowed fallback", got)
		}
	})
}

func TestModelFallbackAllRefusedByAccessGroupsKeepsPrimaryError(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"primary": {"fallback"}}
		srv, gateway, up := newFallbackAdmissionServerWith(t, stream, orgChains, chains, nil, func(cfg *config.Config) {
			cfg.Auth.Keys[0].Metadata["access_groups"] = "tier-basic"
			cfg.Routing.AccessGroups = config.AccessGroupsConfig{
				"tier-basic": {Models: []string{"primary"}},
			}
		})
		srv.handlers.accessGroupChecker = routing.NewAccessGroupChecker(config.AccessGroupsConfig{
			"tier-basic": {Models: []string{"primary"}},
		})

		status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
		if status == http.StatusOK {
			t.Fatalf("status=%d body=%s, want primary failure", status, body)
		}
		assertNoFallbackDetail(t, body)
		if got := up.served(); len(got) != 0 {
			t.Fatalf("fallback provider served %v for a model outside key access groups", got)
		}
	})
}

func TestResolvedModelFallbackRefusedByAccessGroupsTriesLaterFallbacks(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"missing": {"fallback", "allowed-fallback"}}
		srv, gateway, up := newFallbackAdmissionServerWith(t, stream, orgChains, chains, nil, func(cfg *config.Config) {
			cfg.Auth.Keys[0].Metadata["access_groups"] = "tier-basic"
			cfg.Routing.AccessGroups = config.AccessGroupsConfig{
				"tier-basic": {Models: []string{"missing", "allowed-fallback"}},
			}
		})
		srv.handlers.accessGroupChecker = routing.NewAccessGroupChecker(config.AccessGroupsConfig{
			"tier-basic": {Models: []string{"missing", "allowed-fallback"}},
		})

		status, body := probeRequest(t, gateway, "missing", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
			t.Fatalf("status=%d body=%s, want later access-group-allowed fallback", status, body)
		}
		if got := up.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
			t.Fatalf("fallback provider served %v, want only allowed-fallback", got)
		}
	})
}

func TestModelFallbackEnforcesRoleTeamAndAccessGroupTogether(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		chains := map[string][]string{"primary": {"fb-role", "fb-team", "fb-group", "allowed-fallback"}}
		srv, gateway, up := newFallbackAdmissionServerWith(t, stream, orgChains, chains, nil, func(cfg *config.Config) {
			shared := cfg.Providers["shared"]
			shared.Models = []string{"fb-role", "fb-team", "fb-group", "allowed-fallback"}
			cfg.Providers["shared"] = shared
			cfg.Auth.Keys[0].Metadata["team"] = "alpha"
			cfg.Auth.Keys[0].Metadata["access_groups"] = "tier-basic"
			cfg.Routing.AccessGroups = config.AccessGroupsConfig{
				"tier-basic": {Models: []string{"primary", "fb-role", "fb-team", "allowed-fallback"}},
			}
		})
		srv.handlers.accessGroupChecker = routing.NewAccessGroupChecker(config.AccessGroupsConfig{
			"tier-basic": {Models: []string{"primary", "fb-role", "fb-team", "allowed-fallback"}},
		})
		// Role omits fb-role; team omits fb-team; access group omits fb-group;
		// only allowed-fallback satisfies all three checks.
		withTeamModelCheck(
			srv,
			"alpha",
			[]string{"primary", "fb-role", "fb-group", "allowed-fallback"},
			"models:primary", "models:fb-team", "models:fb-group", "models:allowed-fallback",
		)

		status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
		if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
			t.Fatalf("status=%d body=%s, want allowed-fallback after role, team, and access-group refusals", status, body)
		}
		if got := up.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
			t.Fatalf("fallback provider served %v, want only allowed-fallback", got)
		}
	})
}
