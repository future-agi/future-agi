-- Atomic quota check (READ-ONLY — does NOT increment).
-- Consumer handles all incrementing.
--
-- KEYS[1] = usage:{org_id}:{dimension}:{period}
-- ARGV[1] = limit (-1 = unlimited, 0 = strict zero allowance)
-- ARGV[2] = amount to check against
--
-- Returns:
--   current total (int) if under limit or unlimited
--   -1 if adding amount would exceed limit
--
local key = KEYS[1]
local limit = tonumber(ARGV[1])
local amount = tonumber(ARGV[2]) or 1
local current = tonumber(redis.call('GET', key) or '0')

-- Unlimited (-1): always allow; 0 is a strict zero allowance (never unlimited)
if limit < 0 then
    return current
end

-- Would exceed limit?
if (current + amount) > limit then
    return -1
end

return current
