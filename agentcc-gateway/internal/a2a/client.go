package a2a

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// errUnparseableAgentURL is returned when an agent's URL does not parse.
var errUnparseableAgentURL = errors.New("create request: the agent URL does not parse")

// Client sends A2A messages to external agents.
type Client struct {
	httpClient *http.Client
	agent      *Agent
}

// NewClient creates an A2A client for a specific agent.
func NewClient(agent *Agent) *Client {
	return NewClientWithEgress(agent, nil)
}

// NewClientWithEgress creates an A2A client whose outbound HTTP connections
// dial through guard when non-nil, enforcing SSRF/egress rules at dial time.
func NewClientWithEgress(agent *Agent, guard *egress.Dialer) *Client {
	var httpClient *http.Client
	if guard != nil {
		httpClient = guard.HTTPClient(120 * time.Second)
		// A task may run the whole 120 s before its response starts: only
		// the client's own timeout bounds it, not the guard's 30 s wait for
		// response headers.
		if transport, ok := httpClient.Transport.(*http.Transport); ok {
			transport.ResponseHeaderTimeout = 0
		}
	} else {
		httpClient = &http.Client{
			Timeout: 120 * time.Second,
			Transport: &http.Transport{
				MaxIdleConnsPerHost: 5,
				IdleConnTimeout:     90 * time.Second,
			},
		}
	}
	return &Client{
		httpClient: httpClient,
		agent:      agent,
	}
}

// SendMessage sends a message to the agent and returns the completed task.
func (c *Client) SendMessage(ctx context.Context, msg *Message) (*Task, error) {
	params := MessageSendParams{
		Message: *msg,
	}
	paramsData, err := json.Marshal(params)
	if err != nil {
		return nil, fmt.Errorf("marshal params: %w", err)
	}

	// Build JSON-RPC request (reuse MCP's JSON-RPC message type).
	rpcMsg := &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  MethodMessageSend,
		Params:  paramsData,
	}

	body, err := json.Marshal(rpcMsg)
	if err != nil {
		return nil, fmt.Errorf("marshal rpc: %w", err)
	}

	req, err := http.NewRequestWithContext(ctx, "POST", c.agent.URL, bytes.NewReader(body))
	if err != nil {
		return nil, errUnparseableAgentURL
	}

	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json")
	applyAuth(req, c.agent.Auth)

	resp, err := c.httpClient.Do(req)
	if err != nil {
		c.agent.healthy.Store(false)
		var refused *egress.RefusedError
		if errors.As(err, &refused) {
			return nil, fmt.Errorf("http request: %w", refused)
		}
		return nil, fmt.Errorf("http request: %w", models.RedactURLError(err))
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("a2a http %d: %s", resp.StatusCode, readErrorBody(resp.Body))
	}

	// Parse JSON-RPC response.
	var rpcResp mcp.Message
	if err := json.NewDecoder(resp.Body).Decode(&rpcResp); err != nil {
		return nil, fmt.Errorf("decode response: %w", err)
	}

	if rpcResp.Error != nil {
		return nil, fmt.Errorf("a2a error %d: %s", rpcResp.Error.Code, models.RedactForCaller(rpcResp.Error.Message))
	}

	var task Task
	if err := json.Unmarshal(rpcResp.Result, &task); err != nil {
		return nil, fmt.Errorf("decode task: %w", err)
	}

	c.agent.healthy.Store(true)
	return &task, nil
}

// GetTask retrieves a task by ID from the agent.
func (c *Client) GetTask(ctx context.Context, taskID string) (*Task, error) {
	params := TaskGetParams{TaskID: taskID}
	paramsData, _ := json.Marshal(params)

	rpcMsg := &mcp.Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  MethodTasksGet,
		Params:  paramsData,
	}

	body, _ := json.Marshal(rpcMsg)

	req, err := http.NewRequestWithContext(ctx, "POST", c.agent.URL, bytes.NewReader(body))
	if err != nil {
		return nil, errUnparseableAgentURL
	}

	req.Header.Set("Content-Type", "application/json")
	applyAuth(req, c.agent.Auth)

	resp, err := c.httpClient.Do(req)
	if err != nil {
		var refused *egress.RefusedError
		if errors.As(err, &refused) {
			return nil, refused
		}
		return nil, models.RedactURLError(err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, fmt.Errorf("a2a http %d: %s", resp.StatusCode, readErrorBody(resp.Body))
	}

	var rpcResp mcp.Message
	if err := json.NewDecoder(resp.Body).Decode(&rpcResp); err != nil {
		return nil, err
	}
	if rpcResp.Error != nil {
		return nil, fmt.Errorf("a2a error: %s", models.RedactForCaller(rpcResp.Error.Message))
	}

	var task Task
	if err := json.Unmarshal(rpcResp.Result, &task); err != nil {
		return nil, err
	}
	return &task, nil
}

// ExtractText collects all text parts from a task's artifacts into a single string.
func ExtractText(task *Task) string {
	var text string
	for _, a := range task.Artifacts {
		for _, p := range a.Parts {
			if p.Type == "text" {
				if text != "" {
					text += "\n"
				}
				text += p.Text
			}
		}
	}
	return text
}

// TextMessage creates a simple text message.
func TextMessage(role, text string) *Message {
	return &Message{
		Role: role,
		Parts: []MessagePart{
			{Type: "text", Text: text},
		},
	}
}

// errorBodyLimit is how much of an agent's error body an error keeps;
// errorBodyReadLimit is how much is read to redact it first.
const (
	errorBodyLimit     = 4096
	errorBodyReadLimit = 64 << 10
)

// readErrorBody is the front of an agent's error body with its URL
// credentials removed. It redacts before it cuts: a URL cut inside its
// userinfo or its query leaves no "@" or name for the redactor to find, and
// the front of the credential would go out.
func readErrorBody(r io.Reader) string {
	body, _ := io.ReadAll(io.LimitReader(r, errorBodyReadLimit+1))
	cut := len(body) > errorBodyReadLimit
	if cut {
		body = body[:errorBodyReadLimit]
	}
	// A body read only in part may end inside a URL whose credential's
	// marker ("@", the parameter name) was not read: RedactCutText drops it.
	msg := models.RedactForCaller(models.RedactCutText(string(body), cut))
	if len(msg) > errorBodyLimit {
		msg = msg[:errorBodyLimit]
	}
	return msg
}
