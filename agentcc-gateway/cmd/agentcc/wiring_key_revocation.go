package main

import (
	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// checkRevokedKeys makes keys ask the shared Redis on each use whether a key is revoked.
// client is nil when the settings of Redis cannot be used: then no key is admitted.
func checkRevokedKeys(keys *auth.KeyStore, client *redisstate.Client) *redisstate.KeyRevocationBroadcaster {
	broadcaster := redisstate.NewKeyRevocationBroadcaster(client)
	keys.SetRevocationCheckTurn(client.CheckTurns().Take)
	keys.SetRevocationIdentityCheck(broadcaster.CheckCredentialRevocation)
	return broadcaster
}
