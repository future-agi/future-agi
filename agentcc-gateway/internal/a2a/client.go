package a2a

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// errUnparseableAgentURL is returned when an agent's URL does not parse.
var errUnparseableAgentURL = errors.New("create request: the agent URL does not parse")

// httpStatusError records a non-200 HTTP response from a remote A2A agent.
type httpStatusError struct {
	statusCode int
	body       string
}

func (e *httpStatusError) Error() string {
	return fmt.Sprintf("a2a http %d: %s", e.statusCode, e.body)
}

// rpcFailureError records a JSON-RPC error returned by a remote A2A agent.
type rpcFailureError struct {
	code     int
	withCode bool
	message  string
}

func (e *rpcFailureError) Error() string {
	if e.withCode {
		return fmt.Sprintf("a2a error %d: %s", e.code, e.message)
	}
	return fmt.Sprintf("a2a error: %s", e.message)
}

// Client sends A2A messages to external agents.
type Client struct {
	httpClient *http.Client
	agent      *Agent
}

// NewClient creates an A2A client for a specific agent.
func NewClient(agent *Agent) *Client {
	return &Client{
		httpClient: &http.Client{
			Timeout: 120 * time.Second,
			Transport: &http.Transport{
				MaxIdleConnsPerHost: 5,
				IdleConnTimeout:     90 * time.Second,
			},
		},
		agent: agent,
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

	// Errors from building and sending the request quote the agent's URL,
	// which can hold a password or a query key; they are returned without it.
	// A URL that does not parse is not quoted at all, since its parse error
	// can quote a piece of the userinfo on its own.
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
		return nil, fmt.Errorf("http request: %w", models.RedactURLError(err))
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, &httpStatusError{statusCode: resp.StatusCode, body: upstreamBody(resp)}
	}

	// Parse JSON-RPC response.
	var rpcResp mcp.Message
	if err := json.NewDecoder(resp.Body).Decode(&rpcResp); err != nil {
		return nil, fmt.Errorf("decode response: %w", err)
	}

	if rpcResp.Error != nil {
		return nil, &rpcFailureError{
			code:     rpcResp.Error.Code,
			withCode: true,
			message:  models.RedactForCaller(rpcResp.Error.Message),
		}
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
		return nil, models.RedactURLError(err)
	}
	defer resp.Body.Close()

	if resp.StatusCode != http.StatusOK {
		return nil, &httpStatusError{statusCode: resp.StatusCode, body: upstreamBody(resp)}
	}

	var rpcResp mcp.Message
	if err := json.NewDecoder(resp.Body).Decode(&rpcResp); err != nil {
		return nil, err
	}
	if rpcResp.Error != nil {
		return nil, &rpcFailureError{
			code:    rpcResp.Error.Code,
			message: models.RedactForCaller(rpcResp.Error.Message),
		}
	}

	var task Task
	if err := json.Unmarshal(rpcResp.Result, &task); err != nil {
		return nil, err
	}
	return &task, nil
}

// upstreamBody is the start of an agent's error response, for the error the
// client returns. An agent can quote back a credential the gateway sent it, so
// the gateway's configured credentials and any in a URL are removed.
func upstreamBody(resp *http.Response) string {
	return models.ReadForCaller(resp.Body, 4096)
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
