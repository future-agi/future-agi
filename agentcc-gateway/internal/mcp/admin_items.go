package mcp

import (
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/mcp/vserver"
)

// What an admin opens from the lists of an org (AdminResources, AdminPrompts).
// The lists name an item by its server. A virtual server names it by its
// member, which can be <server>@<account>, and with flat naming a prompt by its
// name alone. So the item goes with the call, and the view finds it.

// The settings of a virtual server that leave a listed item out, named to the
// admin as an access rule is (withAdminRule).
const (
	ruleMembers  = "virtual_server.members"       // the item's server is no member
	ruleLabel    = "virtual_server.account_label" // it is one, under a label that no name can carry
	ruleNaming   = "virtual_server.naming"        // with flat names another server's item has its name
	ruleSameName = "virtual_server.same_name"     // so it is without them, or the item is of the same server
	ruleTaken    = "virtual_server.name_taken"    // the name that an override gives a tool is another tool's, or the gateway's
	ruleGiven    = "virtual_server.name_given"    // an override gives a tool's name to another tool
	ruleRenamed  = "virtual_server.own_name"      // a tool that an override gives another name
	ruleFlat     = "virtual_server.flat_names"    // a tool that has another name because the names are flat
	ruleAccount  = "virtual_server.account"       // so it has because its server is a member by an account
	ruleHidden   = "virtual_server.hidden"        // a tool that an override hides
	ruleTools    = "virtual_server.tools"         // a tool that is excluded or not included
	ruleReview   = "tool_revisions"               // a tool whose definition waits for a review
)

// listedItem is an item's server and its own URI or name there. shared: other
// prompts of the server have the same ref, and the call did not say which.
type listedItem struct {
	server, name string
	shared       bool
}

// exactRef names one item of one server, as a resource's ref does. A prompt has it
// when another one of its server has the same exposed name: that name has "_" for
// every sign but letters, digits, "_", "." and "-", so no exposed name looks like this.
func exactRef(server, name string) string { return resourceName(server, name) }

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
	var byRef, byName *listedItem
	for _, ps := range servers {
		for _, name := range names(ps) {
			item := &listedItem{server: ps.ID, name: name}
			if exactRef(ps.ID, name) == wanted {
				return item, ref(ps.ID, name), nil
			}
			if ref(ps.ID, name) == wanted {
				if byRef == nil {
					byRef = item
				} else {
					byRef.shared = true
				}
			}
			if byName == nil && name == wanted {
				byName = item
			}
		}
	}
	switch {
	case byRef != nil:
		return byRef, wanted, nil
	case byName != nil:
		return byName, ref(byName.server, byName.name), nil
	}
	return nil, wanted, nil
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
	member, usable := false, false
	for _, id := range v.vs.Members {
		if m := vserver.ParseMember(id); m.Server == item.server {
			member, usable = true, usable || m.LabelOK()
		}
	}
	switch {
	case !member:
		return ruleMembers
	case !usable:
		return ruleLabel
	}
	for _, r := range rejected {
		if r.Tool.Member.Server != item.server || r.Tool.Name != item.name || r.Reason == vserver.ReasonAccountLabel {
			continue
		}
		// Prefixed names tell two servers apart, not two items of one.
		if v.vs.Naming == vserver.NamingFlat && !strings.HasPrefix(r.CollidesWith, r.Tool.Member.ID+"/") {
			return ruleNaming
		}
		return ruleSameName
	}
	return ""
}

// toolLeftOut is the setting that keeps a listed tool from being run by the
// name of the list. It only names it: the tool stays "not found".
func (v *callView) toolLeftOut(item *listedItem) string {
	spec := vserver.SpecOf(v.vs)
	// An account of the server says nothing of the server's own tool when the
	// server is a member itself.
	own := slices.Contains(v.vs.Members, item.server)
	chosen := func(t vserver.Tool) bool {
		return t.Member.Server == item.server && t.Name == item.name && (t.Member.Account == "" || !own)
	}
	for _, e := range v.tools.Entries {
		switch {
		case !chosen(e.Tool):
			continue
		case spec.Renames(e.Tool):
			return ruleRenamed
		case e.Member.Account != "":
			return ruleAccount
		case v.vs.Naming == vserver.NamingFlat:
			return ruleFlat
		}
	}
	var rejected []vserver.Rejection
	for _, r := range v.tools.Rejected {
		switch {
		case r.Reason == vserver.ReasonAccountLabel || !chosen(r.Tool):
			continue
		case r.Tool.Member.Account != "":
			return ruleAccount // it stays, whatever becomes of the name
		case spec.Renames(r.Tool):
			return ruleTaken
		case spec.RenamesRef(r.CollidesWith):
			return ruleGiven
		}
		rejected = append(rejected, r)
	}
	if rule := v.leftOut(item, rejected); rule != "" {
		return rule
	}
	for _, m := range v.members {
		if m.Server == item.server && spec.Hides(vserver.Tool{Member: m, Name: item.name}) {
			return ruleHidden
		}
	}
	return ruleTools
}
