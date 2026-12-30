#!/usr/bin/env python3
"""Members of a real older install and what each can do after the update.

rehearse_real_standalone.sh runs this with REHEARSAL_MEMBERS=1:

  member_access.py seed STATE API_URL
      On the older release, invites the members below through the API and lets
      them accept. Some then sign in and write, some never make a request, and
      some are removed. STATE (mode 0600) keeps their addresses.
  member_access.py verify STATE API_URL COMMAND...
      On the newer release, runs backfill_default_workspace_access twice with
      COMMAND (the prefix that runs manage.py in the app container), then signs
      every member in and makes a dataset and an annotation label. Active
      members can write, Viewers and removed members cannot, and the second run
      adds nothing and changes no seat. A release that cannot run the command
      passes only when its members can write without it.

MEMBERS_OWNER_EMAIL and MEMBERS_OWNER_PASSWORD name the organization's Owner.
Every line printed is PASS, FAIL or INFO, a tab and a label; the exit code is 1
when a check failed. Needs v1.58.0 or later as the older release.
"""
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from urllib.parse import urlsplit

COMMAND = 'backfill_default_workspace_access'
# The startup guard answers the same for a command the release does not have and
# for one it has but does not let an operator run.
CANNOT_RUN = re.compile(rf"{COMMAND} is disabled during mutation-free startup|Unknown command: '{COMMAND}'")
VIEWER, MEMBER, ADMIN = 1, 3, 8
# name: organization level, invited to the default workspace, writes before the update
MEMBERS = {
    'quiet-member': (MEMBER, False, False),
    'quiet-viewer': (VIEWER, False, False),
    'quiet-admin': (ADMIN, False, False),
    'writer': (MEMBER, False, True),
    'invited': (MEMBER, True, True),
    'removed': (MEMBER, False, True),
    'removed-quiet': (MEMBER, False, False),
    'removed-from-workspace': (MEMBER, False, True),
}
CAN_WRITE = ('quiet-member', 'quiet-admin', 'writer', 'invited')
REFUSED = ('quiet-viewer', 'removed', 'removed-quiet', 'removed-from-workspace')
failed = False


def report(ok, label):
    global failed
    failed = failed or not ok
    print(f"{'PASS' if ok else 'FAIL'}\t{label}", flush=True)


def call(api, method, path, body=None, token=None):
    headers = {'Content-Type': 'application/json'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(api + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            status, raw = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, raw = error.code, error.read()
    try:
        return status, json.loads(raw or b'{}')
    except ValueError:
        return status, {}


def expect(answer, what):
    status, body = answer
    if status >= 300:
        raise SystemExit(f'FAIL\t{what}: HTTP {status}')
    return body.get('result', body)


def sign_in(api, email, password):
    return call(api, 'POST', '/accounts/token/', {'email': email, 'password': password})[1].get('access')


def owner(api):
    token = sign_in(api, os.environ['MEMBERS_OWNER_EMAIL'], os.environ['MEMBERS_OWNER_PASSWORD'])
    if not token:
        raise SystemExit('FAIL\tthe Owner signs in')
    return token


def first_writes(api, email, password):
    """The status of a dataset and an annotation label made after a new sign-in; [] when it is refused."""
    token = sign_in(api, email, password)
    if not token:
        return []
    tag = uuid.uuid4().hex[:8]
    settings = {'options': [{'label': 'A'}, {'label': 'B'}], 'multi_choice': False,
                'rule_prompt': '', 'auto_annotate': False, 'strategy': None}
    return [
        call(api, 'POST', '/model-hub/develops/create-empty-dataset/',
             {'new_dataset_name': f'dataset {tag}', 'model_type': 'GenerativeLLM'}, token)[0],
        call(api, 'POST', '/model-hub/annotations-labels/',
             {'name': f'label {tag}', 'type': 'categorical', 'settings': settings}, token)[0],
    ]


def members(api, token):
    rows = expect(call(api, 'GET', '/accounts/organization/members/?limit=100', token=token), 'list members')['results']
    return {row['email']: row for row in rows}


def access(api, token):
    """Each member's organization level, status and workspace seats, to compare two states."""
    return {email: (row['org_level'], row['status'],
                    sorted((seat['workspace_id'], seat['ws_level']) for seat in row.get('workspaces') or []))
            for email, row in members(api, token).items()}


def seed(state_path, api):
    token = owner(api)
    default = call(api, 'GET', '/accounts/workspace/list/', token=token)[1]['results'][0]['id']
    password = f'Mb-{uuid.uuid4().hex}-9a!'
    people = {name: f'{name}-{uuid.uuid4().hex[:6]}@example.com' for name in MEMBERS}
    for name, (level, seated, writes) in MEMBERS.items():
        seats = [{'workspace_id': default, 'level': level}] if seated else []
        invited = expect(call(api, 'POST', '/accounts/organization/invite/',
                              {'emails': [people[name]], 'org_level': level, 'workspace_access': seats}, token),
                         f'invite {name}')
        user, secret = urlsplit(invited['invites'][0]['invite_link']).path.rstrip('/').split('/')[-2:]
        expect(call(api, 'POST', f'/accounts/accept-invitation/{user}/{secret}/',
                    {'new_password': password, 'repeat_password': password}), f'{name} accepts')
        if writes:
            report(first_writes(api, people[name], password) == [200, 200], f'{name} writes before the update')
    ids = {name: members(api, token)[email]['id'] for name, email in people.items()}
    for name in ('removed', 'removed-quiet'):
        expect(call(api, 'DELETE', '/accounts/organization/members/remove/', {'user_id': ids[name]}, token),
               f'remove {name}')
    name = 'removed-from-workspace'
    expect(call(api, 'DELETE', f'/accounts/team/users/{ids[name]}/?workspace_id={default}', token=token),
           f'remove {name}')
    descriptor = os.open(state_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
        json.dump({'people': people, 'password': password}, handle)
    report(True, f'{len(people)} members joined through the API')


def backfill(command):
    """How many seats the command wrote, or in words why it wrote none."""
    done = subprocess.run([*command, COMMAND, '--apply', '--backup-file', f'/tmp/{uuid.uuid4().hex}.json'],
                          capture_output=True, text=True, timeout=600, stdin=subprocess.DEVNULL)
    if done.returncode and CANNOT_RUN.search(done.stderr):
        return 'cannot run in this release'
    written = re.search(r'^memberships written: (\d+)$', done.stdout, re.M)
    if done.returncode or not written:
        return f'failed with exit {done.returncode}: {(done.stderr.strip().splitlines() or [""])[-1][:200]}'
    return int(written[1])


def verify(state_path, api, command):
    with open(state_path, encoding='utf-8') as handle:
        state = json.load(handle)
    people, password = state['people'], state['password']
    written = backfill(command)
    can_run = written != 'cannot run in this release'
    if can_run:
        report(isinstance(written, int) and written >= 2, f'{COMMAND} adds the members with no seat: {written}')
    else:
        print(f'INFO\t{COMMAND} {written}', flush=True)
    for name in CAN_WRITE:
        statuses = first_writes(api, people[name], password)
        ok = statuses == [200, 200]
        why = '' if ok or can_run else f'; {COMMAND} {written}'
        report(ok, f'{name} writes after the update: {statuses}{why}')
    for name in REFUSED:
        statuses = first_writes(api, people[name], password)
        report(all(status == 403 for status in statuses), f'{name} cannot write after the update: {statuses}')
    if can_run:
        token = owner(api)
        before = access(api, token)
        written = backfill(command)
        report(written == 0, f'a second {COMMAND} adds nothing: {written}')
        report(access(api, token) == before, f'a second {COMMAND} changes no role or seat')


def main(argv):
    if len(argv) == 3 and argv[0] == 'seed':
        seed(argv[1], argv[2])
    elif len(argv) > 3 and argv[0] == 'verify':
        verify(argv[1], argv[2], argv[3:])
    else:
        print(__doc__, file=sys.stderr)
        return 2
    return int(failed)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
