"""TrustNet on real GitHub: judge one pull request author from one repository's point of view.

Each repository keeps a `.trustnet.json` on its default branch. This reads ours, follows the repositories
we trust (up to max_hops), asks GitHub how old the author's account is and where they have been opening
pull requests, and writes the verdict as a comment. No server and no database.

It never checks out or runs the pull request's code.
"""
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import requests

from .campaigns import campaign_policy, detect_fanout
from .loaders import load_policy, project_from_dict
from .models import Account, Network, PR, parse_time
from .trust import evaluate_author

API = 'https://api.github.com'
FILE = '.trustnet.json'
MARKER = '<!-- trustnet -->'
REPO = re.compile(r'[A-Za-z0-9-]+/[A-Za-z0-9._-]+')
LOGIN = re.compile(r'[A-Za-z0-9-]+(\[bot\])?')
MAX_REPOS = 50          # trusted repositories read per run
MAX_BYTES = 200_000     # one trust file
STAMPS = {'ACCEPT': ('🟢', 'LET IN'), 'PROVISIONAL': ('🟡', 'WAIT'), 'HOLD': ('🔴', 'STOP')}


class Client:
    def __init__(self, token=None):
        self.session = requests.Session()
        self.session.headers.update({'Accept': 'application/vnd.github+json', 'User-Agent': 'trustnet'})
        if token:
            self.session.headers['Authorization'] = f'Bearer {token}'

    def get(self, path, raw=False, **params):
        headers = {'Accept': 'application/vnd.github.raw+json'} if raw else {}
        response = self.session.get(API + path, params=params, headers=headers, timeout=20)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.content if raw else response.json()

    def send(self, method, path, body):
        self.session.request(method, API + path, json=body, timeout=20).raise_for_status()


def read_trust_file(client, repo):
    """The repository's trust file as a Project, or None if it has none. Bad input raises ValueError."""
    raw = client.get(f'/repos/{repo}/contents/{FILE}', raw=True)
    if raw is None:
        return None
    if len(raw) > MAX_BYTES:
        raise ValueError(f'{repo}: {FILE} is larger than {MAX_BYTES} bytes')
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f'{repo}: {FILE} is not valid JSON: {exc}') from exc
    if not isinstance(data, dict):
        raise ValueError(f'{repo}: {FILE} must be an object')
    # GitHub names ignore case, so compare everything in lower case.
    data = dict(data, id=repo.lower())
    for key, field in (('trusts', 'repo'), ('vouches', 'handle'), ('denounces', 'handle')):
        rows = data.get(key, [])
        if isinstance(rows, list):
            data[key] = [dict(row, **{'project' if key == 'trusts' else 'handle': str(row.get(field, '')).lower()})
                         if isinstance(row, dict) else row for row in rows]
    return project_from_dict(data, f'{repo}/{FILE}')


def load_trust(client, repo, max_hops):
    """Our trust file plus every repository reachable through trust lists. Returns (projects, problems)."""
    home = read_trust_file(client, repo)
    if home is None:
        raise ValueError(f'{repo} has no {FILE} on its default branch')
    projects, problems, frontier, seen = {home.id: home}, [], [home], {home.id}
    for _ in range(max_hops):
        following = []
        for edge in (edge for project in frontier for edge in project.trusts):
            name = edge.project
            if name in seen or not REPO.fullmatch(name) or len(seen) > MAX_REPOS:
                continue
            seen.add(name)
            try:
                project = read_trust_file(client, name)
            except (ValueError, requests.RequestException) as exc:
                problems.append(f'skipped `{name}`: its trust file could not be read')
                print(exc, file=sys.stderr)
                continue
            if project:
                projects[name] = project
                following.append(project)
        frontier = following
    return projects, problems


def recent_pull_requests(client, author, now):
    """The author's public pull requests from the last two days, for the spray-across-projects alarm."""
    since = (now - timedelta(days=2)).strftime('%Y-%m-%dT%H:%M:%SZ')
    found = client.get('/search/issues', q=f'author:{author} type:pr created:>={since}', per_page=100)
    return [PR(id=str(item['id']), project=item['repository_url'].split('/repos/', 1)[1].lower(),
               author=author.lower(), created_at=item['created_at'], title=item.get('title') or '',
               body='', diff_text='')
            for item in (found or {}).get('items', [])]


def judge(client, repo, author, now=None):
    """Return (Decision, notes, projects) for `author` as seen by `repo`."""
    if not REPO.fullmatch(repo) or not LOGIN.fullmatch(author):
        raise ValueError(f'not a repository and a GitHub user: {repo!r}, {author!r}')
    now = now or datetime.now(timezone.utc)
    policy = load_policy()[0]
    projects, notes = load_trust(client, repo, int(policy['trust']['max_hops']))
    handle = author.lower()
    account = client.get(f'/users/{author}')
    net = Network(projects=projects)
    if account and account.get('created_at'):
        net.accounts[handle] = Account(handle=handle, created_at=account['created_at'])
        notes.append(f'the account is {(now - parse_time(account["created_at"])).days} days old')
    flagged = False
    try:
        net.prs = recent_pull_requests(client, author, now)
        settings, digest = campaign_policy()
        flagged = any(c.flagged for c in detect_fanout(net, settings, digest))
        repos = len({pr.project for pr in net.prs})
        notes.append(f'{len(net.prs)} pull requests in {repos} repositories in the last two days')
    except requests.RequestException as exc:
        notes.append('recent pull requests could not be checked')
        print(exc, file=sys.stderr)
    decision = evaluate_author(net, repo.lower(), handle, now=now,
                               behavior_handles=frozenset([handle]) if flagged else frozenset())
    return decision, notes, projects


def comment(decision, notes, projects):
    """The pull request comment. Only repository names and numbers from trust files appear in it."""
    colour, word = STAMPS[decision.decision]
    meaning = {'ACCEPT': 'Projects this repository trusts speak up for this author.',
               'PROVISIONAL': 'Not enough is known yet. Review as usual. This is not a rejection.',
               'HOLD': 'Please have a maintainer look closely before doing anything with this.'}[decision.decision]
    lines = [MARKER, f'### {colour} TrustNet: {word}', '', f'**@{decision.author}**: {meaning}', '',
             '<details><summary>Why</summary>', '']
    lines += [f'- {text}' for text in decision.reasons + decision.ignored + decision.next_steps + notes]
    lines += ['', f'Trust files read: {len(projects)}. Belief {decision.belief:.2f}, '
                  f'disbelief {decision.disbelief:.2f}.', '</details>']
    return '\n'.join(lines)


def post(client, repo, number, body):
    """Create the TrustNet comment, or update the one already there."""
    path = f'/repos/{repo}/issues/{number}/comments'
    for old in client.get(path, per_page=100) or []:
        if old.get('body', '').startswith(MARKER) and old.get('user', {}).get('type') == 'Bot':
            return client.send('PATCH', f'/repos/{repo}/issues/comments/{old["id"]}', {'body': body})
    client.send('POST', path, {'body': body})


def run_action(client=None):
    """Entry point inside GitHub Actions."""
    with open(os.environ['GITHUB_EVENT_PATH'], encoding='utf-8') as handle:
        event = json.load(handle)
    repo, pull = os.environ['GITHUB_REPOSITORY'], event['pull_request']
    client = client or Client(os.environ.get('GITHUB_TOKEN'))
    decision, notes, projects = judge(client, repo, pull['user']['login'])
    body = comment(decision, notes, projects)
    post(client, repo, int(pull['number']), body)
    print(body)
