import json
from datetime import datetime, timezone

import pytest

from trustnet import github

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


class Fake:
    """Stands in for GitHub: trust files by repository, one user, and their recent pull requests."""

    def __init__(self, files, created='2020-01-01T00:00:00Z', pulls=(), comments=()):
        self.files, self.created, self.pulls, self.comments, self.sent = files, created, pulls, list(comments), []

    def get(self, path, raw=False, **params):
        if path.endswith('/.trustnet.json'):
            repo = path[len('/repos/'):-len('/contents/.trustnet.json')].lower()
            data = self.files.get(repo)
            return None if data is None else data if isinstance(data, bytes) else json.dumps(data).encode()
        if path.startswith('/users/'):
            return {'created_at': self.created}
        if path == '/search/issues':
            return {'items': [{'id': i, 'repository_url': f'https://api.github.com/repos/{repo}',
                               'created_at': '2026-12-01T10:00:00Z'} for i, repo in enumerate(self.pulls)]}
        return self.comments

    def send(self, method, path, body):
        self.sent.append((method, path, body))


HOME = {'trusts': [{'repo': 'Friend/App', 'weight': 0.9}]}
FRIEND = {'vouches': [{'handle': 'Asha', 'date': '2026-01-01'}]}


def test_a_vouch_from_a_trusted_repository_lets_the_author_in():
    client = Fake({'me/tool': HOME, 'friend/app': FRIEND})
    decision, _, projects = github.judge(client, 'Me/Tool', 'asha', now=NOW)
    assert decision.decision == 'ACCEPT' and set(projects) == {'me/tool', 'friend/app'}


def test_a_stranger_waits_and_a_new_account_spraying_repositories_is_stopped():
    files = {'me/tool': HOME, 'friend/app': FRIEND}
    assert github.judge(Fake(files), 'me/tool', 'nobody', now=NOW)[0].decision == 'PROVISIONAL'
    spray = Fake(files, created='2026-11-30T00:00:00Z', pulls=[f'org{i}/repo' for i in range(6)])
    assert github.judge(spray, 'me/tool', 'sprayer', now=NOW)[0].decision == 'HOLD'


def test_a_broken_friend_file_is_skipped_and_a_missing_home_file_is_an_error():
    decision, notes, _ = github.judge(Fake({'me/tool': HOME, 'friend/app': b'{nope'}), 'me/tool', 'asha', now=NOW)
    assert decision.decision == 'PROVISIONAL' and any('skipped' in n for n in notes)
    with pytest.raises(ValueError, match='has no .trustnet.json'):
        github.judge(Fake({}), 'me/tool', 'asha', now=NOW)
    with pytest.raises(ValueError):
        github.judge(Fake({'me/tool': HOME}), 'me/tool', 'bad name!', now=NOW)


def test_a_timer_run_comments_only_on_pull_requests_without_a_comment(tmp_path, monkeypatch):
    class Timer(Fake):
        def get(self, path, raw=False, **params):
            if path == '/repos/me/tool/pulls':
                return [{'number': n, 'user': {'login': 'asha'}} for n in (1, 2)]
            if path.endswith('/comments'):
                return [{'id': 3, 'body': github.MARKER, 'user': {'type': 'Bot'}}] if '/1/' in path else []
            return super().get(path, raw, **params)

    event = tmp_path / 'event.json'
    event.write_text('{"schedule": "x"}')
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event))
    monkeypatch.setenv('GITHUB_REPOSITORY', 'me/tool')
    client = Timer({'me/tool': HOME, 'friend/app': FRIEND})
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'schedule')
    github.run_action(client)
    assert [(m, p) for m, p, _ in client.sent] == [('POST', '/repos/me/tool/issues/2/comments')]

    client.sent.clear()
    monkeypatch.setenv('GITHUB_EVENT_NAME', 'workflow_dispatch')      # by hand: judge everything again
    github.run_action(client)
    assert [m for m, _, _ in client.sent] == ['PATCH', 'POST']


def test_the_comment_is_updated_instead_of_repeated(tmp_path, monkeypatch):
    event = tmp_path / 'event.json'
    event.write_text(json.dumps({'pull_request': {'number': 7, 'user': {'login': 'asha'}}}))
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event))
    monkeypatch.setenv('GITHUB_REPOSITORY', 'me/tool')
    client = Fake({'me/tool': HOME, 'friend/app': FRIEND},
                  comments=[{'id': 3, 'body': github.MARKER + ' old', 'user': {'type': 'Bot'}}])
    github.run_action(client)
    assert [(m, p) for m, p, _ in client.sent] == [('PATCH', '/repos/me/tool/issues/comments/3')]
    assert 'Approve' in client.sent[0][2]['body']


@pytest.mark.parametrize('bad', [
    b'[' * 100_000,
    {'vouches': [{'handle': None}]},
    {'vouches': [{'handle': 'asha', 'date': '9999-12-31T23:00:00-05:00'}]},
])
def test_a_hostile_friend_file_is_skipped(bad):
    _, notes, projects = github.judge(Fake({'me/tool': HOME, 'friend/app': bad}), 'me/tool', 'none', now=NOW)
    assert set(projects) == {'me/tool'} and any('skipped' in n for n in notes)


def test_repeated_and_unread_trust_entries_are_dropped():
    rows = [{'repo': 'friend/app', 'weight': w} for w in (0.1, 0.9, 0.2)] * 500 + [{'repo': 'x/..', 'weight': 1}]
    decision, notes, projects = github.judge(Fake({'me/tool': {'trusts': rows}, 'friend/app': FRIEND}),
                                             'me/tool', 'asha', now=NOW)
    assert [(e.project, e.weight) for e in projects['me/tool'].trusts] == [('friend/app', 0.9)]
    assert decision.decision == 'ACCEPT' and not any('skipped' in n for n in notes)


def test_a_bot_is_not_mentioned_and_an_underscore_login_is_judged():
    for author, shown in (('dependabot[bot]', '**dependabot[bot]**'), ('asha_corp', '**@asha_corp**')):
        assert shown in github.comment(*github.judge(Fake({'me/tool': {}}), 'me/tool', author, now=NOW))


def test_the_old_comment_is_found_past_the_first_page():
    class Paged(Fake):
        def get(self, path, raw=False, **params):
            if params['page'] == 1:
                return [{'id': 1, 'body': None, 'user': None}] * 100
            return [{'id': 2, 'body': github.MARKER, 'user': {'type': 'Bot'}}]

    client = Paged({})
    github.post(client, 'me/tool', 7, 'new')
    assert client.sent[0][:2] == ('PATCH', '/repos/me/tool/issues/comments/2')


def test_an_unknown_user_is_an_error_not_a_verdict():
    class Nobody(Fake):
        def get(self, path, raw=False, **params):
            return None if path.startswith('/users/') else super().get(path, raw, **params)

    with pytest.raises(ValueError, match='no user called'):
        github.judge(Nobody({'me/tool': {}}), 'me/tool', 'ghost', now=NOW)


def test_one_failing_pull_request_does_not_stop_the_rest(tmp_path, monkeypatch):
    class Half(Fake):
        def get(self, path, raw=False, **params):
            if path == '/repos/me/tool/pulls':
                return [{'number': 1, 'user': {'login': 'bad name!'}}, {'number': 2, 'user': {'login': 'asha'}}]
            return [] if path.endswith('/comments') else super().get(path, raw, **params)

    event = tmp_path / 'event.json'
    event.write_text('{}')
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event))
    monkeypatch.setenv('GITHUB_REPOSITORY', 'me/tool')
    client = Half({'me/tool': {}})
    with pytest.raises(ValueError, match='#1'):
        github.run_action(client)
    assert [p for _, p, _ in client.sent] == ['/repos/me/tool/issues/2/comments']


def test_a_fork_pull_request_event_that_may_not_comment_does_not_fail(tmp_path, monkeypatch):
    class ReadOnly(Fake):
        def send(self, method, path, body):
            raise github.requests.HTTPError(response=type('R', (), {'status_code': 403})())

    event = tmp_path / 'event.json'
    event.write_text(json.dumps({'pull_request': {'number': 7, 'user': {'login': 'asha'}}}))
    monkeypatch.setenv('GITHUB_EVENT_PATH', str(event))
    monkeypatch.setenv('GITHUB_REPOSITORY', 'me/tool')
    github.run_action(ReadOnly({'me/tool': {}}))


def test_a_stranger_is_told_where_to_add_the_vouch():
    text = github.comment(*github.judge(Fake({'me/tool': {}}), 'me/tool', 'newbie', now=NOW))
    assert "add a vouch for newbie to me/tool's `.trustnet.json`" in text
