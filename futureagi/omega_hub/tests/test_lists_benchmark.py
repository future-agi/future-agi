"""How long the public lists take on a large Hub. Not part of a normal test run:

HUB_BENCH_ENTRIES=50000 bin/test omega_hub/tests/test_lists_benchmark.py -m benchmark -s

It makes the entries in the test database, each with its own text, sends every request
HUB_BENCH_TRIES times (5) and prints the middle time."""

import os
import statistics
import time

import pytest
from django.db import connection

from omega_hub.models import Entry
from omega_hub.services import cache_keys
from omega_hub.tests.flows import publish

pytestmark = [pytest.mark.django_db, pytest.mark.benchmark]
V1 = "/omega-hub/v1"
REQUESTS = {
    "Browse, as the page opens it": "/entries",
    "New": "/entries?sort=new",
    "Most liked": "/entries?sort=likes",
    "Most installed": "/entries?sort=installs",
    "Trending, page 100": "/entries?sort=trending&page=100",
    "One kind": "/entries?kind=agent",
    "One tag": "/entries?tag=productivity",
    "Search, no match": "/entries?q=zebra",
    "Search, 1 in 1,000 matches": "/entries?q=dental",
    "Search, 1 in 50 matches": "/entries?q=weather",
    "Search, 1 in 5 matches": "/entries?q=forecast",
    "Search, every entry matches": "/entries?q=agent",
    "Search, a publisher's name": "/entries?q=bulk-00001",
    "Publishers": "/publishers",
    "Publishers, new": "/publishers?sort=new",
    "Tags": "/tags",
}

# Words are drawn so that a few are frequent and most are rare, as in real text.
FILL = """
select setseed(0.42);
create temp table w on commit drop as
 select row_number() over (order by md5(a||b||c)) as n, a||b||c as word from
  unnest(array['ba','cor','den','fil','gar','hol','jun','kes','lom','mar','nor','pel','quin','ros','sol','tam','vor','wel']) a,
  unnest(array['a','e','i','o','u','ari','eno','olu']) b,
  unnest(array['ble','ction','der','fy','gent','ling','ment','ner','ring','son','ter','ving','x','zed','ch','ck','sh','st','th','ty','ria']) c;
create temp table p on commit drop as
 select n, gen_random_uuid() as id, now() - random() * interval '400 days' as at
 from generate_series(1, greatest(1, %(entries)s / 17)) n;
insert into omega_hub_publisher (created_at, updated_at, deleted, id, handle, kind, display_name, bio, website, github_login, avatar_key, tier, verification_note, suspended_reason, first_published_at, organization_id)
 select at, at, false, p.id, 'bulk-' || lpad(n::text, 5, '0'), 'organization', 'Bulk publisher ' || n, '', '', '', '', 'community', '', '', at, o.owner
 from p, (select organization_id as owner from omega_hub_publisher where handle = 'future-agi') o;
create temp table e on commit drop as
 select n, gen_random_uuid() as id, gen_random_uuid() as version, gen_random_uuid() as submission,
  1 + floor((select count(*) from p) * power(random(), 2.2))::int as publisher, now() - random() * interval '400 days' as at,
  random() as r1, random() as r2, random() as r3, 40 + floor(520 * power(random(), 1.5))::int as words
 from generate_series(1, %(entries)s) n;
analyze w; analyze p; analyze e;
create temp table t on commit drop as
 with pick as (select e.n, s, 1 + floor((select count(*) from w) * power(random(), 2.5))::int as wn from e, generate_series(1, e.words) s)
 select pick.n, string_agg(w.word, ' ' order by s) as body from pick join w on w.n = pick.wn group by pick.n;
create temp table m on commit drop as
 select e.*, p.id as publisher_id, 'bulk-' || lpad(p.n::text, 5, '0') as handle, split_part(body, ' ', 1) || '-' || e.n as name,
  array[split_part(body, ' ', 5), (array['productivity', 'research', 'support', 'finance', 'coding'])[1 + e.n %% 5]]::varchar[] as tags,
  'An agent that helps with ' || split_part(body, ' ', 3) as tagline,
  case when e.n %% 50 = 0 then 'weather ' else '' end || case when e.n %% 1000 = 0 then 'dental ' else '' end || case when e.n %% 5 = 0 then 'forecast ' else '' end || body as body
 from e join t using (n) join p on p.n = e.publisher;
insert into omega_hub_entry (created_at, updated_at, deleted, id, name, kind, status, removed_category, removed_note, ranked, unranked_reason, unranked_note, like_count, search_text, vendors, tags, no_key_needed, first_published_at, publisher_id)
 select at, at, false, id, name, (array['agent', 'agent', 'plugin', 'skill', 'team', 'mcp', 'workflow', 'app'])[1 + n %% 8], 'listed', '', '', n %% 100 <> 0, '', '',
  case when r1 < 0.6 then 0 else floor(200 * power(r2, 6))::int end, concat_ws(E'\\n', name, tagline, array_to_string(tags, ' '), handle, left(body, 4096)), '{}', tags, n %% 4 = 0, at, publisher_id from m;
insert into omega_hub_submission (created_at, updated_at, deleted, id, channel, raw_key, raw_sha256, raw_bytes, name, version, status, status_reason, notes, decision_reason, publisher_id)
 select at, at, false, submission, 'web', 'bulk/' || n, repeat('0', 64), 1000, name, '1.0.0', 'published', '', '', '', publisher_id from m;
insert into omega_hub_version (created_at, updated_at, deleted, id, version, semver_key, manifest, readme, files, digest, bundle_key, bundle_sha256, bundle_bytes, capabilities, check_summary, disclosure, rules_version, notes, status, yanked_reason, approved_at, entry_id, submission_id)
 select at, at, false, m.version, '1.0.0', o.semver_key, o.manifest || jsonb_build_object('title', name, 'tagline', tagline), body, o.files, 'sha256:' || md5(m.id::text), o.bundle_key, o.bundle_sha256, o.bundle_bytes, o.capabilities, o.check_summary, o.disclosure, o.rules_version, '', 'approved', '', at + r3 * (now() - at), m.id, submission
 from m, (select * from omega_hub_version where id = %(like)s) o;
update omega_hub_entry x set latest_version_id = m.version from m where m.id = x.id;
insert into omega_hub_download_daily (id, day, source, count, version_id)
 select gen_random_uuid(), (now() at time zone 'utc')::date - d, 'cli', 1 + floor(40 * power(random(), 4))::int, version from m, generate_series(0, 29) d where r3 < 0.4 and random() < 0.25;
insert into omega_hub_like (id, user_id, entry_id, created_at)
 select gen_random_uuid(), u.id, m.id, now() - random() * interval '30 days' from m, accounts_user u where random() < 0.05;
set constraints all immediate;
"""
TABLES = ("entry", "version", "submission", "publisher", "download_daily", "like")


def fill(world, entries: int) -> None:
    like = publish(world, "first-agent").latest_version_id
    with connection.cursor() as cursor:
        cursor.execute(FILL, {"entries": entries, "like": like})
        for table in TABLES:
            cursor.execute(f"analyze omega_hub_{table}")
    cache_keys.invalidate_listing()


def test_how_long_the_lists_take(world):
    entries = int(os.environ.get("HUB_BENCH_ENTRIES", "5000"))
    tries = int(os.environ.get("HUB_BENCH_TRIES", "5"))
    fill(world, entries)
    print(f"\n{Entry.objects.count()} entries, middle of {tries} tries")
    for name, path in REQUESTS.items():
        times = []
        for _ in range(tries):
            start = time.perf_counter()
            response = world.c.get(V1 + path)
            times.append((time.perf_counter() - start) * 1000)
            assert response.status_code == 200, response.content
        found = response.json()
        count = len(found) if isinstance(found, list) else found["count"]
        print(f"{name:32}{statistics.median(times):8.0f} ms   found {count}")
