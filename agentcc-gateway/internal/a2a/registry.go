package a2a

import (
	"context"
	"encoding/json"
	"log/slog"
	"net/http"
	"sync"
	"sync/atomic"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Agent represents a configured external A2A agent.
type Agent struct {
	Name        string  `json:"name"`
	URL         string  `json:"url"`
	Auth        A2AAuth `json:"-"`
	Description string  `json:"description,omitempty"`
	Skills      []Skill `json:"skills,omitempty"`
	card        atomic.Pointer[AgentCard]
	healthy     atomic.Bool
}

// Card returns the last fetched agent card, if any.
// Safe for concurrent use with FetchCards.
func (a *Agent) Card() *AgentCard {
	return a.card.Load()
}

// Healthy returns whether this agent is reachable.
func (a *Agent) Healthy() bool {
	return a.healthy.Load()
}

// Registry manages configured external A2A agents.
type Registry struct {
	mu     sync.RWMutex
	agents map[string]*Agent
	egress *egress.Dialer
}

// SetEgress configures the dial-time egress guard used by FetchCards and
// A2A provider outbound requests. Only tests set it today: the server's only
// registry holds the operator's config-file agents, which keep a plain client
// (configA2ARegistry in internal/server).
func (r *Registry) SetEgress(d *egress.Dialer) {
	r.mu.Lock()
	r.egress = d
	r.mu.Unlock()
}

// Egress returns the configured egress dialer, or nil if unset.
func (r *Registry) Egress() *egress.Dialer {
	r.mu.RLock()
	d := r.egress
	r.mu.RUnlock()
	return d
}

// NewRegistry creates an agent registry from config.
func NewRegistry(agents map[string]AgentConfig) *Registry {
	r := &Registry{
		agents: make(map[string]*Agent, len(agents)),
	}
	for name, cfg := range agents {
		a := &Agent{
			Name:        name,
			URL:         cfg.URL,
			Auth:        cfg.Auth,
			Description: cfg.Description,
			Skills:      cfg.Skills,
		}
		a.healthy.Store(true) // assume healthy until proven otherwise
		r.agents[name] = a
	}
	return r
}

// AgentConfig holds configuration for a single external agent.
type AgentConfig struct {
	URL         string  `yaml:"url" json:"url"`
	Auth        A2AAuth `yaml:"auth" json:"auth"`
	Description string  `yaml:"description" json:"description"`
	Skills      []Skill `yaml:"skills" json:"skills"`
}

// Get retrieves an agent by name.
func (r *Registry) Get(name string) (*Agent, bool) {
	r.mu.RLock()
	defer r.mu.RUnlock()
	a, ok := r.agents[name]
	return a, ok
}

// List returns all registered agents.
func (r *Registry) List() []*Agent {
	r.mu.RLock()
	defer r.mu.RUnlock()
	result := make([]*Agent, 0, len(r.agents))
	for _, a := range r.agents {
		result = append(result, a)
	}
	return result
}

// Names returns all agent names.
func (r *Registry) Names() []string {
	r.mu.RLock()
	defer r.mu.RUnlock()
	names := make([]string, 0, len(r.agents))
	for name := range r.agents {
		names = append(names, name)
	}
	return names
}

// Count returns the number of registered agents.
func (r *Registry) Count() int {
	r.mu.RLock()
	defer r.mu.RUnlock()
	return len(r.agents)
}

// FetchCards fetches agent cards from all agents in the background.
// Non-blocking — logs warnings on failures.
func (r *Registry) FetchCards(ctx context.Context) {
	r.mu.RLock()
	agents := make([]*Agent, 0, len(r.agents))
	for _, a := range r.agents {
		agents = append(agents, a)
	}
	r.mu.RUnlock()

	var client *http.Client
	if guard := r.Egress(); guard != nil {
		client = guard.HTTPClient(10 * time.Second)
	} else {
		client = &http.Client{Timeout: 10 * time.Second}
	}

	for _, agent := range agents {
		go func(a *Agent) {
			cardURL := a.URL + "/.well-known/agent.json"
			req, err := http.NewRequestWithContext(ctx, "GET", cardURL, nil)
			if err != nil {
				slog.Warn("a2a: failed to create card request", "agent", a.Name, "error", models.RedactRequestError(err))
				return
			}

			applyAuth(req, a.Auth)

			resp, err := client.Do(req)
			if err != nil {
				slog.Warn("a2a: failed to fetch agent card", "agent", a.Name,
					"url", models.RedactCredentials(cardURL), "error", models.RedactSecrets(err.Error()))
				a.healthy.Store(false)
				return
			}
			defer resp.Body.Close()

			if resp.StatusCode != http.StatusOK {
				slog.Warn("a2a: agent card non-200", "agent", a.Name, "status", resp.StatusCode)
				return
			}

			var card AgentCard
			if err := json.NewDecoder(resp.Body).Decode(&card); err != nil {
				slog.Warn("a2a: invalid agent card", "agent", a.Name, "error", err)
				return
			}

			a.card.Store(&card)
			a.healthy.Store(true)
			slog.Info("a2a: fetched agent card", "agent", a.Name, "skills", len(card.Skills))
		}(agent)
	}
}

func applyAuth(req *http.Request, auth A2AAuth) {
	switch auth.Type {
	case "bearer":
		req.Header.Set("Authorization", "Bearer "+auth.Token)
	case "api_key":
		if auth.Header != "" {
			req.Header.Set(auth.Header, auth.Key)
		}
	}
}
