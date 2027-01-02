package topic

import (
	"context"
	"fmt"
	"regexp"
	"strings"
	"unicode/utf8"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
)

// TopicGuardrail restricts conversations to allowed topics or blocks forbidden topics.
type TopicGuardrail struct {
	allowedTopics   []topicMatcher
	forbiddenTopics []topicMatcher
	configErr       error
}

type topicMatcher struct {
	name     string
	patterns []*regexp.Regexp
}

// New creates a TopicGuardrail from rule config.
func New(cfg map[string]interface{}) *TopicGuardrail {
	g := &TopicGuardrail{configErr: validateConfig(cfg)}
	if cfg == nil {
		return g
	}

	if v, ok := cfg["allowed_topics"]; ok {
		g.allowedTopics = parseTopics(v)
	}
	if v, ok := cfg["forbidden_topics"]; ok {
		g.forbiddenTopics = parseTopics(v)
	}

	return g
}

// ValidateConfig reports constructor-time topic shape errors for selected
// policies. Validation is opt-in; legacy Check still skips malformed entries.
func (g *TopicGuardrail) ValidateConfig() error { return g.configErr }

func validateConfig(cfg map[string]interface{}) error {
	for _, key := range []string{"allowed_topics", "forbidden_topics"} {
		value, present := cfg[key]
		if !present {
			continue
		}
		list, ok := value.([]interface{})
		if !ok {
			return fmt.Errorf("topic-restriction %s must be an array of topic objects", key)
		}
		for _, item := range list {
			entry, ok := item.(map[string]interface{})
			if !ok {
				return fmt.Errorf("topic-restriction %s must contain only topic objects", key)
			}
			if name, present := entry["name"]; present {
				if _, ok := name.(string); !ok {
					return fmt.Errorf("topic-restriction %s topic name must be a string", key)
				}
			}
			keywords, ok := entry["keywords"].([]interface{})
			if !ok || len(keywords) == 0 {
				return fmt.Errorf("topic-restriction %s keywords must be a nonempty array of strings", key)
			}
			for _, keyword := range keywords {
				text, ok := keyword.(string)
				if !ok || !utf8.ValidString(text) {
					return fmt.Errorf("topic-restriction %s keywords must contain only valid text strings", key)
				}
			}
		}
	}
	return nil
}

func (g *TopicGuardrail) Name() string            { return "topic-restriction" }
func (g *TopicGuardrail) Stage() guardrails.Stage { return guardrails.StagePre }

// ChecksRequestOnly marks that Check never reads the InspectionRequest.
func (g *TopicGuardrail) ChecksRequestOnly() {}

// ComputesOnly marks that Check only computes.
func (g *TopicGuardrail) ComputesOnly() bool { return true }

// ChecksRequestTextOnly marks that Check reads only request messages.
func (g *TopicGuardrail) ChecksRequestTextOnly() {}

// Check enforces topic restrictions.
func (g *TopicGuardrail) Check(ctx context.Context, input *guardrails.CheckInput) *guardrails.CheckResult {
	if input == nil || input.Request == nil {
		return &guardrails.CheckResult{Pass: true}
	}

	text := extractAllText(ctx, input)
	if text == "" {
		return &guardrails.CheckResult{Pass: true}
	}

	lower := strings.ToLower(text)

	// Check forbidden topics first.
	for _, topic := range g.forbiddenTopics {
		for _, p := range topic.patterns {
			if p.MatchString(lower) {
				return &guardrails.CheckResult{
					Pass:    false,
					Score:   1.0,
					Message: fmt.Sprintf("Forbidden topic detected: %s", topic.name),
					Details: map[string]interface{}{
						"topic":  topic.name,
						"reason": "forbidden",
					},
				}
			}
		}
	}

	// Check allowed topics (if configured, at least one must match).
	if len(g.allowedTopics) > 0 {
		for _, topic := range g.allowedTopics {
			for _, p := range topic.patterns {
				if p.MatchString(lower) {
					return &guardrails.CheckResult{Pass: true, Score: 0}
				}
			}
		}
		return &guardrails.CheckResult{
			Pass:    false,
			Score:   1.0,
			Message: "Message does not match any allowed topic",
			Details: map[string]interface{}{
				"reason": "off_topic",
			},
		}
	}

	return &guardrails.CheckResult{Pass: true}
}

func parseTopics(v interface{}) []topicMatcher {
	list, ok := v.([]interface{})
	if !ok {
		return nil
	}
	var topics []topicMatcher
	for _, item := range list {
		m, ok := item.(map[string]interface{})
		if !ok {
			continue
		}
		name, _ := m["name"].(string)
		var patterns []*regexp.Regexp
		if kw, ok := m["keywords"].([]interface{}); ok {
			for _, k := range kw {
				if s, ok := k.(string); ok {
					re, err := regexp.Compile("(?i)" + regexp.QuoteMeta(s))
					if err == nil {
						patterns = append(patterns, re)
					}
				}
			}
		}
		if len(patterns) > 0 {
			topics = append(topics, topicMatcher{name: name, patterns: patterns})
		}
	}
	return topics
}

func extractAllText(ctx context.Context, input *guardrails.CheckInput) string {
	var parts []string
	if input.Request != nil {
		// Each message's text and its tool calls' arguments
		// (guardrails.MessageText).
		for i := range input.Request.Messages {
			if input.Request.Messages[i].Option {
				continue // beside what the caller asks for
			}
			if t, ok := guardrails.MessageText(ctx, &input.Request.Messages[i]); ok {
				parts = append(parts, t)
			}
		}
	}
	return strings.Join(parts, " ")
}
