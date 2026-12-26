package toolview

import (
	"context"
	"slices"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Named is a tool on an MCP server that the request itself names. It is no tool of the
// request, as the server is, but a policy that denies its name keeps it from the
// provider, which calls it on its own. A server whose entry names no tools gives none.
type Named struct {
	id     ToolID
	name   string
	node   *nativeNode // the name in a list of the server's entry; nil where it cannot be taken out: in a choice, or in a call that is answered with yes
	server int         // whose entry it is in, of the snapshot's tools
	limits bool        // the list says which tools the server offers: the entry goes with the last name
	whole  bool        // the entry offers the tool anyway, so it goes with the name
}

func (n Named) ID() ToolID { return n.id }

// Name is "" for a call that the request says yes to and that the gateway cannot see.
func (n Named) Name() string { return n.name }

// Named holds the tools on MCP servers that the request names. ApplyToolFilter keeps
// those whose id it is given.
func (s Snapshot) Named() []Named { return s.named }

// NamedCount is how many tools on servers the entries of the request name. A name that
// stands in several lists of one entry is one tool.
func (s Snapshot) NamedCount() int {
	type tool struct {
		server int
		name   string
	}
	tools := map[tool]bool{}
	for _, n := range s.named {
		if n.node != nil {
			tools[tool{n.server, n.name}] = true
		}
	}
	return len(tools)
}

func (s *Snapshot) name(n Named) {
	n.id = ToolID(len(s.tools) + len(s.named) + 1)
	s.named = append(s.named, n)
}

// nameOffered reads the names in the entries of MCP servers. The Responses API has them
// in allowed_tools, as a list or with tool_names, and names the tools whose calls are
// asked for or not. The Messages API has them in tool_configuration. A list that the
// gateway cannot read gives a name that it cannot see: a list of denied tools may mean it.
func (s *Snapshot) nameOffered() {
	for i, d := range s.tools {
		if d.group != "mcp" {
			continue
		}
		entry := s.declarations[i]
		list := func(names *nativeNode, limits, whole bool) {
			if !nativeSet(names) {
				return
			}
			items, ok := nativeList(names, false)
			for _, item := range items {
				if item.str() == "" {
					ok = false
					continue
				}
				s.name(Named{name: item.text, node: item, server: i, limits: limits, whole: whole})
			}
			if !ok {
				s.name(Named{server: i})
			}
		}
		offered := entry.field("allowed_tools")
		if s.owner != nil && s.owner.protocol == models.NativeMessages {
			offered = entry.field("tool_configuration").field("allowed_tools")
		}
		if offered != nil && offered.kind == '{' {
			offered = offered.field("tool_names")
		}
		approval := entry.field("require_approval")
		list(offered, true, false)
		list(approval.field("always").field("tool_names"), false, !nativeSet(offered))
		list(approval.field("never").field("tool_names"), false, !nativeSet(offered))
	}
}

// nameChosen reads the names that a request with an MCP server gives beside the
// server's entry: in tool_choice, and in the calls it says yes to.
func (r *NativeRequest) nameChosen(s *Snapshot) {
	if !slices.ContainsFunc(s.tools, func(d Descriptor) bool { return d.group == "mcp" }) {
		return
	}
	choice := s.root.field("tool_choice")
	choices := []*nativeNode{choice}
	if choice.field("type").str() == "allowed_tools" {
		several, _ := nativeList(choice.field("tools"), false)
		choices = append(choices, several...)
	}
	for _, c := range choices {
		if c.field("type").str() == "mcp" && nativeSet(c.field("name")) {
			s.name(Named{name: c.field("name").str()})
		}
	}
	items, _ := nativeList(s.root.field("input"), false)
	asked, yes := map[string][]string{}, []string{} // the names under each id
	ask := func(items []*nativeNode) {
		for _, item := range items {
			if item.field("type").str() == "mcp_approval_request" {
				id := item.field("id").str()
				asked[id] = append(asked[id], item.field("name").str())
			}
		}
	}
	ask(items)
	for _, item := range items {
		if approve := item.field("approve"); item.field("type").str() == "mcp_approval_response" && (approve == nil || approve.kind != 'f') {
			yes = append(yes, item.field("approval_request_id").str())
		}
	}
	// The request can repeat a question of the stored response: the names of both count.
	if previous := s.root.field("previous_response_id").str(); len(yes) > 0 && previous != "" && r.stored != nil {
		if response, err := parseNative(context.Background(), r.stored(previous)); err == nil {
			items, _ := nativeList(response.field("output"), false)
			ask(items)
		}
	}
	for _, id := range yes {
		if asked[id] == nil {
			s.name(Named{})
		}
		for _, name := range asked[id] {
			s.name(Named{name: name})
		}
	}
}

// withoutNames takes the names that are not wanted out of their lists: it adds what goes
// to removed and what stands in its place to replaced, and takes the entry of a server
// that goes with them from wanted. It is false for a name that cannot be taken out.
func (s Snapshot) withoutNames(wanted map[ToolID]bool, removed map[*nativeNode]bool, replaced map[*nativeNode]string) bool {
	left := map[int]bool{} // servers with a name left in the list of what they offer
	for _, n := range s.named {
		left[n.server] = left[n.server] || (n.limits && wanted[n.id])
	}
	asks := map[int]bool{} // servers with an approval that loses a name
	for _, n := range s.named {
		if wanted[n.id] {
			continue
		}
		if n.node == nil {
			return false
		}
		removed[n.node] = true
		if n.whole || (n.limits && !left[n.server]) {
			delete(wanted, s.tools[n.server].id)
		}
		if !n.limits {
			asks[n.server] = true
		}
	}
	for server := range asks { // once for each: it reads the whole list
		askAlways(s.declarations[server].field("require_approval"), removed, replaced)
	}
	return true
}

// askAlways keeps an approval that lost names from asking less than before. A filter of
// calls that need no question goes with its last name, whatever else stands in it:
// without names it can match more tools. When no filter is left, every call needs one.
func askAlways(approval *nativeNode, removed map[*nativeNode]bool, replaced map[*nativeNode]string) {
	left := false
	for i, when := range approval.keys {
		filter := approval.children[i]
		names := filter.field("tool_names")
		lost := names != nil && len(names.children) > 0 &&
			!slices.ContainsFunc(names.children, func(name *nativeNode) bool { return !removed[name] })
		if lost && (when == "never" || len(filter.keys) == 1) {
			removed[filter] = true
		} else {
			left = true // as it is, or it asks for more calls than before
		}
	}
	if !left {
		replaced[approval] = `"always"`
	}
}
