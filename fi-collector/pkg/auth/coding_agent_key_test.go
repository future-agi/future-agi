package auth

import (
	"context"
	"testing"

	"github.com/google/uuid"
)

func TestValidateKeyRefusesACodingAgentOrTrainerKey(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t, pool}
	ctx := context.Background()
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)

	for _, keyType := range []string{"coding_agent", "rl_trainer"} {
		api, secret := f.key(keyType, org, &ws, nil)
		for _, state := range []columnState{columnsPresent, columnsUnknown, columnsMissing} {
			if res, err := routingResolver(pool, state).ValidateKey(ctx, api, secret); err != nil || res != nil {
				t.Fatalf("state %v: %s key = %+v, %v", state, keyType, res, err)
			}
		}
	}
	// A person's key of the same organization still validates.
	api, secret := f.key("user", org, &ws, nil)
	if res, err := routingResolver(pool, columnsPresent).ValidateKey(ctx, api, secret); err != nil || res == nil {
		t.Fatalf("user key = %v, %v", res, err)
	}
}
