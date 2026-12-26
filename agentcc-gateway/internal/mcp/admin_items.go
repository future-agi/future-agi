package mcp

import "github.com/futureagi/agentcc-gateway/internal/mcp/vserver"

// What an admin opens from the lists of an org (AdminResources, AdminPrompts).
// The lists name an item by its server. A virtual server names it by its
// member, which can be <server>@<account>, and with flat naming a prompt by its
// name alone. So the item goes with the call, and the view finds it.

// The settings of a virtual server that leave a listed item out, named to the
// admin as an access rule is (withAdminRule).
const (
	ruleMembers = "virtual_server.members" // the item's server is no member
	ruleNaming  = "virtual_server.naming"  // another item has its name, or the gateway itself
)

// listedItem is an item's server and its own URI or name there.
type listedItem struct{ server, name string }

// listedResource finds the resource that uri names, by its ref or by its own
// URI, which the first server with it has, and answers with the ref. An org
// that is served the operator's registry has no such names. What no server
// lists keeps its URI, for the chain to answer.
func (s *Server) listedResource(orgID, vs, uri string) (*listedItem, string, error) {
	return s.listed(orgID, vs, uri, resourceName, func(ps PoolServer) (names []string) {
		for _, r := range ps.Resources {
			names = append(names, r.URI)
		}
		return names
	})
}

// listedPrompt is listedResource for a prompt.
func (s *Server) listedPrompt(orgID, vs, name string) (*listedItem, string, error) {
	return s.listed(orgID, vs, name, vserver.EncodePrefixed, func(ps PoolServer) (names []string) {
		for _, p := range ps.Prompts {
			names = append(names, p.Name)
		}
		return names
	})
}

func (s *Server) listed(orgID, vs, wanted string, ref func(server, name string) string, names func(PoolServer) []string) (*listedItem, string, error) {
	if vs != "" && !s.virtualServersEnabled {
		return nil, "", ErrUnknownVirtualServer
	}
	v, err := s.orgPool(orgID)
	if err != nil {
		return nil, "", err
	}
	servers, err := v.servers(vs)
	if err != nil {
		return nil, "", err
	}
	if !v.vsNames {
		return nil, wanted, nil
	}
	var first *listedItem
	for _, ps := range servers {
		for _, name := range names(ps) {
			if ref(ps.ID, name) == wanted {
				return &listedItem{ps.ID, name}, wanted, nil
			}
			if first == nil && name == wanted {
				first = &listedItem{ps.ID, name}
			}
		}
	}
	if first == nil {
		return nil, wanted, nil
	}
	return first, ref(first.server, first.name), nil
}

// listedResource is the item as the view serves it, by the member that opens it
// best (openRank).
func (v *callView) listedResource(cc *CallContext, item *listedItem) (m vserver.Member, res Resource, ok bool) {
	best := 0
	for _, r := range v.source.MemberResources(item.server) {
		if r.URI != item.name {
			continue
		}
		for _, member := range v.members {
			if member.Server != item.server {
				continue
			}
			rank := openRank(member, v.itemRefusal(cc, member, r.URI, resourceName(member.Key(), r.URI)))
			if !ok || rank < best {
				m, res, ok, best = member, r, true, rank
			}
		}
	}
	return m, res, ok
}

// listedPrompt is listedResource for a prompt.
func (v *callView) listedPrompt(cc *CallContext, item *listedItem) (e vserver.Entry, ok bool) {
	best := 0
	for _, entry := range v.prompts.Entries {
		if entry.Member.Server != item.server || entry.Name != item.name {
			continue
		}
		rank := openRank(entry.Member, v.itemRefusal(cc, entry.Member, entry.Name, entry.Exposed))
		if !ok || rank < best {
			e, ok, best = entry, true, rank
		}
	}
	return e, ok
}

// openRank orders the members of one server that serve an item: first one that
// no rule refuses, then the server itself before its accounts.
func openRank(m vserver.Member, rule string) (rank int) {
	if rule != "" {
		rank = 2
	}
	if m.Account != "" {
		rank++
	}
	return rank
}

// leftOut is the setting that keeps an item out of the view, or "".
func (v *callView) leftOut(item *listedItem, rejected []vserver.Rejection) string {
	member := false
	for _, id := range v.vs.Members {
		member = member || vserver.ParseMember(id).Server == item.server
	}
	if !member {
		return ruleMembers
	}
	for _, r := range rejected {
		if r.Tool.Member.Server == item.server && r.Tool.Name == item.name && r.Reason != vserver.ReasonAccountLabel {
			return ruleNaming
		}
	}
	return ""
}
