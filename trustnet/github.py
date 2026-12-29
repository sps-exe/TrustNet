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
REPO = re.compile(r'[A-Za-z0-9-]+/(?!\.\.?$)[A-Za-z0-9._-]+')
LOGIN = re.compile(r'[A-Za-z0-9_-]+(\[bot\])?')      # "_" appears in enterprise-managed accounts
MAX_REPOS = 50          # trusted repositories read per run
MAX_BYTES = 200_000     # one trust file
STAMPS = {'ACCEPT': ('🟢', 'Approve'), 'PROVISIONAL': ('🟡', 'Review'), 'HOLD': ('🔴', 'Block')}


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
    except (ValueError, RecursionError) as exc:      # RecursionError: absurdly deep nesting
        raise ValueError(f'{repo}: {FILE} is not valid JSON: {exc}') from exc
    if not isinstance(data, dict):
        raise ValueError(f'{repo}: {FILE} must be an object')
    # GitHub names ignore case, so compare everything in lower case.
    data = dict(data, id=repo.lower())
    for key, field in (('trusts', 'repo'), ('vouches', 'handle'), ('denounces', 'handle')):
        rows = data.get(key, [])
        if isinstance(rows, list):
            name = 'project' if key == 'trusts' else 'handle'
            # Anything that is not text stays as it is, so validation rejects it (null must not become "none").
            data[key] = [dict(row, **{name: value.lower() if isinstance(value := row.get(field), str) else value})
                         if isinstance(row, dict) else row for row in rows]
    project = project_from_dict(data, f'{repo}/{FILE}')
    # A repository listed twice counts once, at its highest weight; thousands of repeats would stall the path search.
    project.trusts = list({edge.project: edge for edge in sorted(project.trusts, key=lambda e: e.weight)}.values())
    return project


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
    # Edges to repositories we did not read cannot change a verdict, only slow the search down.
    for project in projects.values():
        project.trusts = [edge for edge in project.trusts if edge.project in projects]
    return projects, problems


def recent_pull_requests(client, author, now):
    """The author's public pull requests from the last two days, for the spray-across-projects alarm."""
    since = (now - timedelta(days=2)).strftime('%Y-%m-%dT%H:%M:%SZ')
    found = client.get('/search/issues', q=f'author:{author} type:pr created:>={since}',
                       sort='created', per_page=100)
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
    if account is None:
        raise ValueError(f'GitHub has no user called {author!r}')
    net = Network(projects=projects)
    if account.get('created_at'):
        net.accounts[handle] = Account(handle=handle, created_at=account['created_at'])
        notes.append(f'the account is {(now - parse_time(account["created_at"])).days} days old')
    flagged = False
    try:
        net.prs = recent_pull_requests(client, author, now)
        settings, digest = campaign_policy()
        flagged = any(c.flagged for c in detect_fanout(net, settings, digest))
        repos = len({pr.project for pr in net.prs})
        more = ' or more' if len(net.prs) == 100 else ''      # one page of search results
        notes.append(f'{len(net.prs)}{more} pull requests in {repos} repositories in the last two days')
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
    # "@dependabot[bot]" would notify the user called dependabot, so bots are named without the "@".
    who = decision.author if decision.author.endswith('[bot]') else f'@{decision.author}'
    lines = [MARKER, f'### {colour} TrustNet: {word}', '', f'**{who}**: {meaning}', '',
             '<details><summary>Why</summary>', '']
    # "a project me/tool trusts, for example me/tool" reads oddly when the only option is yourself.
    steps = [f'to reach ACCEPT: add a vouch for {decision.author} to {decision.viewer}\'s `{FILE}`'
             if step.endswith(f'for example {decision.viewer} (1.00)') else step for step in decision.next_steps]
    lines += [f'- {text}' for text in decision.reasons + decision.ignored + steps + notes]
    lines += ['', f'Trust files read: {len(projects)}. Belief {decision.belief:.2f}, '
                  f'disbelief {decision.disbelief:.2f}.', '</details>']
    return '\n'.join(lines)


def existing_comment(client, repo, number):
    """The id of the TrustNet comment on this pull request, or None."""
    for page in range(1, 11):
        found = client.get(f'/repos/{repo}/issues/{number}/comments', per_page=100, page=page) or []
        for old in found:
            if (old.get('body') or '').startswith(MARKER) and (old.get('user') or {}).get('type') == 'Bot':
                return old['id']
        if len(found) < 100:
            return None


def post(client, repo, number, body):
    """Create the TrustNet comment, or update the one already there."""
    old = existing_comment(client, repo, number)
    if old:
        return client.send('PATCH', f'/repos/{repo}/issues/comments/{old}', {'body': body})
    client.send('POST', f'/repos/{repo}/issues/{number}/comments', {'body': body})


def check_pull(client, repo, pull):
    decision, notes, projects = judge(client, repo, pull['user']['login'])
    body = comment(decision, notes, projects)
    print(body)      # first, so the verdict is in the log even if commenting is not allowed
    post(client, repo, int(pull['number']), body)


def run_action(client=None):
    """Entry point inside GitHub Actions.

    A pull request event judges that pull request. A timer run judges every open pull request that has no
    TrustNet comment yet (newest 30), which needs no special permission for forks. A manual run judges all
    of them again, so a new vouch or report shows up.
    """
    path, repo = os.environ.get('GITHUB_EVENT_PATH'), os.environ.get('GITHUB_REPOSITORY')
    if not path or not repo:
        raise ValueError('`action` only runs inside GitHub Actions; try `check --repo OWNER/NAME --author USER`')
    with open(path, encoding='utf-8') as handle:
        pull = json.load(handle).get('pull_request')
    client = client or Client(os.environ.get('GITHUB_TOKEN'))
    if pull:
        try:
            return check_pull(client, repo, pull)
        except requests.HTTPError as exc:
            if getattr(exc.response, 'status_code', None) != 403:
                raise
            # A pull request from a fork gets a read-only token. The timer run comments on it instead.
            print('not allowed to comment from this event; the next timer run will', file=sys.stderr)
            return None
    again = os.environ.get('GITHUB_EVENT_NAME') == 'workflow_dispatch'
    waiting = [p for p in client.get(f'/repos/{repo}/pulls', state='open', sort='created', direction='desc',
                                     per_page=30) or []
               if again or not existing_comment(client, repo, p['number'])]
    print(f'{len(waiting)} pull request(s) to check')
    failed = []
    for pull in waiting:
        try:        # one bad pull request must not stop the others from being checked
            check_pull(client, repo, pull)
        except (ValueError, requests.RequestException) as exc:
            print(f'#{pull["number"]}: {exc}', file=sys.stderr)
            failed.append(f'#{pull["number"]}')
    if failed:
        raise ValueError(f'could not check {", ".join(failed)}')
