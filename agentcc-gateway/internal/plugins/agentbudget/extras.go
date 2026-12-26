package agentbudget

import (
	"cmp"
	"encoding/json"
	"fmt"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	capbudget "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
)

// listPriceTiers are the values of service_tier that cost the listed price or less.
var listPriceTiers = []string{"", "auto", "default", "standard", "standard_only", "on_demand", "flex"}

// DearerField is the field of a request that can make the provider charge more
// for its tokens than the listed price, "" for none.
func DearerField(serviceTier string, dearSpeed bool) string {
	switch {
	case !slices.Contains(listPriceTiers, serviceTier):
		return "service_tier"
	case dearSpeed:
		return "speed"
	}
	return ""
}

// DearSpeed reports whether the value of speed asks for more than the standard one.
func DearSpeed(raw json.RawMessage) bool {
	return !slices.Contains([]string{"", "standard"}, FieldText(raw))
}

// FieldText is a JSON field that should be a string: "" for one that is missing
// or null, and its bytes for another type.
func FieldText(raw json.RawMessage) string {
	var value any
	_ = json.Unmarshal(raw, &value) // a part of a body that was read already
	if text, ok := value.(string); ok || value == nil {
		return text
	}
	return string(raw)
}

// callerTools begin the tool types that the caller runs, and no provider charges.
var callerTools = []string{"bash_", "text_editor_", "computer_", "memory_"}

// providerTool names what the provider runs for the call besides the model, "" for
// nothing. It has its own fee and adds text to the prompt. A tool type that is
// not known counts as one, and what the adapter does not send does not.
func providerTool(rc *models.RequestContext, model string) string {
	sends := rc.Billing.SendsTool
	for _, tool := range rc.Request.Tools {
		name := tool.Capability()
		callers := tool.IsFunction() || tool.Type == models.ToolTypeCustom || slices.ContainsFunc(callerTools, func(prefix string) bool { return strings.HasPrefix(name, prefix) })
		if !callers && (sends == nil || sends(name)) {
			return cmp.Or(name, "tools")
		}
	}
	if sends == nil {
		for _, field := range []string{"web_search_options", "search_parameters", "mcp_servers"} {
			// The settings of a search are all optional, so an empty object asks for one.
			settings := field != "mcp_servers"
			if anyExtra(rc.Request, field, func(raw json.RawMessage) bool { return asks(raw, settings) }) {
				return field
			}
		}
	}
	switch {
	case rc.Billing.ToOpenRouter && asks(rc.Routing.Plugins, false):
		return "plugins"
	case rc.Billing.ToOpenRouter && strings.HasSuffix(model, ":online"):
		return ":online"
	}
	return ""
}

// anyExtra reports whether is holds for field in the extra fields of req, in any
// spelling: each is sent on as it came.
func anyExtra(req *models.ChatCompletionRequest, field string, is func(json.RawMessage) bool) bool {
	for name, raw := range req.Extra {
		if strings.EqualFold(name, field) && is(raw) {
			return true
		}
	}
	return false
}

// asks reports whether the value of a field asks for something: null, "" and an
// empty list do not. An empty object does only when it is one of settings.
func asks(raw json.RawMessage, settings bool) bool {
	var value any
	_ = json.Unmarshal(raw, &value) // a part of a body that was read already
	switch value := value.(type) {
	case nil:
		return false
	case string:
		return value != ""
	case []any:
		return len(value) > 0
	case map[string]any:
		return settings || len(value) > 0
	}
	return true
}

// unpricedExtra refuses an attempt on an own key that asks for what its price
// per token does not cover. The fee of a tool counts in a run after the call, so
// only a maximum for the single call refuses a tool.
func unpricedExtra(rc *models.RequestContext, model string) *models.APIError {
	if field := cmp.Or(rc.Billing.DearerField, DearerField(rc.Request.ServiceTier, anyExtra(rc.Request, "speed", DearSpeed))); field != "" {
		return capbudget.CapUnenforceable(fmt.Sprintf("The field %q can make this call cost more than its listed price, so its cost limit cannot be kept. "+
			"Leave the field out, or send the call without a cost limit or a run budget.", field))
	}
	if tool := providerTool(rc, model); rc.Billing.Maximum.PerCall && tool != "" {
		return capbudget.CapUnenforceable(fmt.Sprintf("The provider runs %q for this call and charges for it, so the maximum for this call cannot be kept. "+
			"Leave it out, or set a run budget instead of a maximum for the call.", tool))
	}
	return nil
}
