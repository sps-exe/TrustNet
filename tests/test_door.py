from trustnet import campaigns, door
from trustnet.simulate import generate
from trustnet.trust import evaluate_pr


def test_every_stamp_on_the_desk_is_the_engines_own_decision():
    net, _ = generate(n_projects=30, seed=42)
    found = campaigns.detect(net, use_embeddings=False)
    desk = door.data(net, 'proj-01', found)
    assert [c['label'] for c in desk['cases']] == [
        'A trusted friend', 'A brand-new person', 'A spam robot', 'Someone reported', 'Fake accusers']
    prs = {pr.id: pr for pr in net.prs}
    for case in desk['cases']:
        for viewer, shown in case['by'].items():
            assert shown['stamp'] == door.STAMPS[evaluate_pr(net, viewer, prs[case['pr']], found).decision]
            assert shown['means'] == door.MEANS[shown['stamp']]
    assert desk['cases'][1]['author'].startswith('newcomer-')


def test_a_pr_title_cannot_break_out_of_the_page_script():
    net, _ = generate(n_projects=30, seed=42)
    for pr in net.prs:
        pr_fields = dict(pr.__dict__, title='</script><script>alert(1)</script>')
        net.prs[net.prs.index(pr)] = type(pr)(**pr_fields)
    html = door.section(net, 'proj-01', campaigns.detect(net, use_embeddings=False))
    assert '<script>alert(1)' not in html


def test_thirty_fakes_fool_a_vote_counter_but_not_trustnet():
    net, _ = generate(n_projects=30, seed=42)
    desk = door.data(net, 'proj-01', campaigns.detect(net, use_embeddings=False))
    for case in desk['cases']:
        for shown in case['by'].values():
            assert shown['under'] == shown['stamp']
        mine = case['by']['proj-01']
        assert (mine['score'] + door.FAKES > 0) if mine['praise'] else (mine['score'] - door.FAKES < 0)


def test_the_replay_stops_at_the_first_request_that_proves_the_flood():
    net, labels = generate(n_projects=30, seed=42)
    found = campaigns.detect(net, use_embeddings=False)
    shown = door.replay(net, found)
    assert 8 <= shown['caught'] <= len(shown['prs'])
    assert [p['minute'] for p in shown['prs']] == sorted(p['minute'] for p in shown['prs'])
