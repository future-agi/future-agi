package manifest

import (
	"encoding/json"
	"strings"
	"testing"
)

// verifyArgsProvider is a rest provider whose verify tool is tool, called
// with the fixed arguments args.
func verifyArgsProvider(tool Tool, args string) (*App, *Provider) {
	a, p := restKeyProvider(KindREST, secretKey)
	p.Tools = Tools{Source: ToolsOperations, DefaultPosture: PostureAsk, Items: []Tool{tool}}
	p.Auth.Verify = &Verify{Tool: tool.Name, Arguments: json.RawMessage(args)}
	return a, p
}

// graphqlQueryTool is a read-only tool that takes one body with a query.
func graphqlQueryTool(readOnly bool) Tool {
	return Tool{
		Name:        "run_query",
		Annotations: Annotations{ReadOnlyHint: readOnly, DestructiveHint: !readOnly},
		InputSchema: json.RawMessage(`{"type":"object","properties":{"body":{"type":"object"}},"required":["body"],"additionalProperties":false,"x-graphqlOperation":"query"}`),
	}
}

const shopQueryArgs = `{"body":{"query":"{ shop { name } }"}}`

// TestVerifyToolMayTakeFixedArguments: a verify tool whose input has a
// required argument is called with the fixed arguments the record gives, so
// a key can be checked with a read-only query such as { shop { name } }.
func TestVerifyToolMayTakeFixedArguments(t *testing.T) {
	a, p := verifyArgsProvider(graphqlQueryTool(true), shopQueryArgs)
	if got := ruleErrors(a, p); got != "" {
		t.Fatalf("a read-only verify tool with arguments that fit its input: %s", got)
	}
	if errs := checkAuthBlocks(p); len(errs) != 0 {
		t.Fatalf("auth blocks: %v", errs)
	}
}

// TestVerifyArgumentsAreHeldToTheToolsInput: the arguments are an object of
// the tool's own properties that gives every required one, the tool is
// read-only, and they are small; anything else is refused at load rather than
// left for the probe to skip at add.
func TestVerifyArgumentsAreHeldToTheToolsInput(t *testing.T) {
	for name, c := range map[string]struct {
		readOnly bool
		args     string
		want     []string
	}{
		"a required argument left out": {true, `{}`, []string{"auth.verify.arguments", "body"}},
		"an argument the tool lacks":   {true, `{"body":{"query":"{ shop { name } }"},"extra":1}`, []string{"auth.verify.arguments", "extra"}},
		"not an object":                {true, `["{ shop { name } }"]`, []string{"auth.verify.arguments", "object"}},
		"a tool that writes":           {false, shopQueryArgs, []string{"auth.verify.tool", "read-only"}},
		"too large":                    {true, `{"body":{"query":"{ shop { name } }` + strings.Repeat(" ", 2048) + `"}}`, []string{"auth.verify.arguments", "bytes"}},
	} {
		t.Run(name, func(t *testing.T) {
			a, p := verifyArgsProvider(graphqlQueryTool(c.readOnly), c.args)
			got := ruleErrors(a, p)
			for _, w := range c.want {
				if !strings.Contains(got, w) {
					t.Fatalf("errors %q do not name %q", got, w)
				}
			}
		})
	}
}

// TestOnlyAVerifyToolTakesArguments: an http check has no arguments.
func TestOnlyAVerifyToolTakesArguments(t *testing.T) {
	_, p := restKeyProvider(KindREST, secretKey)
	p.Auth.Verify = &Verify{HTTP: &VerifyHTTP{Method: "GET", URL: "https://shop.example.com/me"}, Arguments: json.RawMessage(`{}`)}
	var msgs []string
	for _, e := range checkAuthBlocks(p) {
		msgs = append(msgs, e.Error())
	}
	if got := strings.Join(msgs, "\n"); !strings.Contains(got, "/auth/verify/arguments") {
		t.Fatalf("an http check with arguments was accepted: %q", got)
	}
}
