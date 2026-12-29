from trustnet import campaigns, door
from trustnet.simulate import generate
from trustnet.trust import evaluate_pr


def made():
    net, _ = generate(n_projects=30, seed=42)
    return net, campaigns.detect(net, use_embeddings=False)


def test_every_answer_on_the_page_is_the_engines_own_decision():
    net, found = made()
    page = door.data(net, 'proj-01', found)
    assert [e['label'] for e in page['examples']] == [
        'Known contributor', 'New contributor', 'Spam account', 'Reported user']
    prs = {pr.id: pr for pr in net.prs}
    for e in page['examples']:
        assert e['verdict'] == door.STAMPS[evaluate_pr(net, 'proj-01', prs[e['pr']], found).decision]
        assert [step['fn'] for step in e['steps']] == [
            'load_network()', 'project_trust()', 'detect()', 'evaluate_author()', 'the decision rule']
        rules = e['steps'][-1]
        assert rules['rules'][rules['fired']][1] == e['verdict']  # the highlighted rule gives the verdict
    assert [e['verdict'] for e in page['examples']] == ['Approve', 'Review', 'Block', 'Block']


def test_thirty_fakes_fool_a_vote_counter_but_not_trustnet():
    net, found = made()
    cheat = door.data(net, 'proj-01', found)['cheat']
    assert (cheat['counter'], cheat['trustnet']) == ('Block', cheat['before'])


def test_a_project_name_or_spam_title_cannot_inject_markup():
    net, _ = made()
    for i, pr in enumerate(net.prs):
        net.prs[i] = type(pr)(**dict(pr.__dict__, title='</script><script>alert(1)</script>'))
    for project in net.projects.values():
        project.name = '<img src=x onerror=alert(1)>'
    html = door.section(net, 'proj-01', campaigns.detect(net, use_embeddings=False))
    assert '<script>alert(1)' not in html and '<img src=x' not in html


def test_the_replay_stops_at_the_first_request_that_proves_the_flood():
    net, found = made()
    shown = door.replay(net, found)
    assert 8 <= shown['caught'] <= len(shown['prs'])
    assert [p['minute'] for p in shown['prs']] == sorted(p['minute'] for p in shown['prs'])
