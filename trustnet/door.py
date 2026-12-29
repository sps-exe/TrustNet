"""The front of the report: what the bot does, shown as a few simple pictures.

Every verdict here is computed by trust.evaluate_pr for every viewer; the page only displays them.
"""
import json
from datetime import timedelta
from html import escape

from .campaigns import campaign_policy, detect
from .models import Network, Project, Denounce, Vouch, parse_time
from .trust import evaluate_pr, naive_score

STAMPS = {'ACCEPT': 'Approve', 'PROVISIONAL': 'Review', 'HOLD': 'Block'}
FAKES = 30  # fake accounts sent against the trusted contributor


def _newcomer(net, pr):
    # 14 to 60 days: new, but past the age where the spam detector treats an account as throwaway.
    account = net.accounts.get(pr.author)
    return bool(account) and timedelta(days=14) <= parse_time(pr.created_at) - parse_time(account.created_at) < timedelta(days=60)


# (icon, button label, test on (net, pr, decision for the default viewer))
_STORIES = (
    ('&#x1F91D;', 'A trusted friend', lambda n, p, d: d.decision == 'ACCEPT'),
    ('&#x1F331;', 'A brand-new person', lambda n, p, d: d.decision == 'PROVISIONAL' and _newcomer(n, p) and not d.ignored),
    ('&#x1F916;', 'A spam robot', lambda n, p, d: d.decision == 'HOLD' and d.in_campaign),
    ('&#x1F6A9;', 'Someone reported', lambda n, p, d: d.decision == 'HOLD' and not d.in_campaign),
    ('&#x1F3AD;', 'Fake accusers', lambda n, p, d: d.decision != 'HOLD' and any('denounce' in i for i in d.ignored)),
)


# (button label, test on (net, pr, decision))
_STORIES = (
    ('Known contributor', lambda n, p, d: d.decision == 'ACCEPT' and d.paths and len(d.paths[0]) > 1),
    ('New contributor', lambda n, p, d: d.decision == 'PROVISIONAL' and _newcomer(n, p) and not d.ignored),
    ('Spam account', lambda n, p, d: d.decision == 'HOLD' and d.in_campaign),
    ('Reported user', lambda n, p, d: d.decision == 'HOLD' and not d.in_campaign),
)


def _cases(net, viewer, campaigns):
    """One example per kind that exists in this network."""
    cases, used = [], set()
    decided = [(pr, evaluate_pr(net, viewer, pr, campaigns)) for pr in net.prs]
    for label, matches in _STORIES:
        for pr, decision in decided:
            if pr.author not in used and matches(net, pr, decision):
                used.add(pr.author)
                cases.append((label, pr, decision))
                break
    return cases


def _picture(net, viewer, campaigns, pr, decision):
    """(boxes, arrows, one sentence) explaining the decision: at most three boxes."""
    name = lambda pid: net.projects[pid].name
    author = pr.author
    if decision.in_campaign:
        flood = next((c for c in campaigns if c.flagged and pr.id in c.pr_ids), None)
        count, spread = (len(flood.pr_ids), len(flood.projects)) if flood else (1, 1)
        return (['Your project', author, f'{spread} other projects'],
                ['got a request from', f'who is part of {count} look-alike requests to'],
                'The same request was sent to many projects at once.')
    if decision.decision == 'PROVISIONAL' and not decision.paths:
        return (['Your project', 'Projects you trust', author], ['trusts', 'know nothing about'],
                'Nobody knows them yet, so a person looks first. New is not the same as bad.')
    path = decision.paths[0]
    heard = 'reported' if decision.decision == 'HOLD' else 'vouches for'
    if len(path) == 1:
        return (['Your project', author], [f'has {heard.replace("vouches for", "vouched for")}'],
                'You reported them yourself.' if decision.decision == 'HOLD' else 'You vouched for them yourself.')
    last = name(path[-1])
    via = 'trusts' if len(path) == 2 else 'trusts, through a friend,'
    sentence = ('A project you trust reported them.' if decision.decision == 'HOLD'
                else 'A project you trust speaks up for them.' if decision.decision == 'ACCEPT'
                else 'Someone you trust knows them a little, but not enough.')
    return (['Your project', last, author], [via, heard], sentence)


def data(net, viewer, campaigns):
    examples = []
    for label, pr, decision in _cases(net, viewer, campaigns):
        boxes, arrows, sentence = _picture(net, viewer, campaigns, pr, decision)
        examples.append({'label': label, 'author': pr.author, 'pr': pr.id, 'boxes': boxes, 'arrows': arrows,
                         'why': sentence, 'verdict': STAMPS[decision.decision], 'kind': decision.decision.lower()})
    cheat = None
    for _, pr, decision in _cases(net, viewer, campaigns)[:1]:
        score = int(naive_score(net, pr.author)) - FAKES
        attacked = evaluate_pr(_flooded(net, pr.author, praise=False), viewer, pr, campaigns)
        cheat = {'author': pr.author, 'counter': 'Approve' if score > 0 else 'Block' if score < 0 else 'Review',
                 'trustnet': STAMPS[attacked.decision], 'before': STAMPS[decision.decision]}
    return {'examples': examples, 'cheat': cheat, 'replay': replay(net, campaigns)}


_KIND = {'Approve': 'accept', 'Review': 'provisional', 'Block': 'hold'}


def _chain(example):
    parts = []
    for i, box in enumerate(example['boxes']):
        if i:
            parts.append(f'<div class="arrow"><span>{escape(example["arrows"][i - 1])}</span></div>')
        who = 'box you' if box == 'Your project' else 'box them' if box == example['author'] else 'box'
        parts.append(f'<div class="{who}">{escape(box)}</div>')
    return ''.join(parts)


def section(net, viewer, campaigns):
    """HTML for the front page, or '' when the network has nothing to show."""
    page = data(net, viewer, campaigns)
    examples = page['examples']
    if not examples:
        return ''
    tabs = ''.join(f'<button type="button" class="tab" aria-pressed="{str(i == 0).lower()}" data-case="{i}">'
                   f'{escape(e["label"])}</button>' for i, e in enumerate(examples))
    panels = ''.join(
        f'<div class="example" data-panel="{i}"{" hidden" if i else ""}><div class="chain">{_chain(e)}</div>'
        f'<div class="result {e["kind"]}"><b>{e["verdict"]}</b><span>{escape(e["why"])}</span></div></div>'
        for i, e in enumerate(examples))
    first = examples[0]
    cheat = ''
    if page['cheat']:
        c = page['cheat']
        cheat = f'''<section class="block"><h2>Fake accounts cannot swing it</h2>
<p class="sub">{FAKES} brand-new accounts all accuse <b>{escape(c['author'])}</b>, a contributor you trust.</p>
<div class="versus"><div><h3>Counting votes</h3><p class="word {_KIND[c['counter']]}">{c['counter']}</p><p>Every account counts, so the fakes win.</p></div>
<div><h3>TrustNet</h3><p class="word {_KIND[c['trustnet']]}">{c['trustnet']}</p><p>You never chose to listen to them.</p></div></div></section>'''
    spam = ''
    if page['replay']:
        # "</" would end the script tag early if a title contained it.
        payload = json.dumps(page['replay']).replace('<', '\\u003c')
        spam = f'''<section class="block" id="spam"><h2>Spam is caught across projects</h2>
<p class="sub">Each square is a project. One project sees only one or two requests; together they show a pattern.</p>
<button type="button" id="r-play" class="primary">Play the attack</button>
<p class="meter" aria-live="polite"><b id="r-count">0</b> requests <span id="r-caught" hidden>Caught</span></p>
<div id="r-grid" class="grid"></div>
<script type="application/json" id="replay-data">{payload}</script></section>'''
    return f'''<div id="front">
<section class="hero"><div><h1>Know who is sending you code.</h1>
<p>TrustNet is a GitHub bot. For every new pull request it tells the maintainer:
<b class="accept">Approve</b>, <b class="provisional">Review</b> or <b class="hold">Block</b>.</p>
<a class="primary" href="https://github.com/sps-exe/TrustNet#use-it-on-your-own-repository">Add it to your repository</a></div>
<figure class="comment"><figcaption>What you see on GitHub</figcaption><div><p class="by"><b>TrustNet bot</b> commented</p>
<p class="word accept">Approve</p><p><b>@{escape(first['author'])}</b>: {escape(first['why'])}</p></div></figure></section>
<section class="block" id="examples"><h2>How it decides</h2>
<p class="sub">You choose which projects you trust. TrustNet asks them what they know. Pick a person:</p>
<div class="tabs" role="group" aria-label="Pick a person">{tabs}</div>{panels}</section>
{spam}{cheat}
<p class="note">These examples use a made-up network. Every answer above comes from the real TrustNet code.</p>
<script>{_JS}</script></div>'''


def _flooded(net, author, praise):
    """The same network plus FAKES strangers who all praise (or all accuse) the author."""
    projects = dict(net.projects)
    for i in range(FAKES):
        fake = Project(id=f'fake-new-{i:02d}', name='Fake account')
        if praise:
            fake.vouches = [Vouch(handle=author, date='2026-01-01')]
        else:
            fake.denounces = [Denounce(handle=author, reason_code='spam', evidence_url='https://example.com/fake')]
        projects[fake.id] = fake
    return Network(projects=projects, accounts=net.accounts, prs=net.prs)


def replay(net, campaigns):
    """The first flagged spam flood, pull request by pull request, and the one at which it gets caught."""
    flood = next((c for c in campaigns if c.flagged and c.kind == 'text'), None)
    if not flood:
        return None
    prs = sorted((pr for pr in net.prs if pr.id in flood.pr_ids), key=lambda pr: (parse_time(pr.created_at), pr.id))
    settings = campaign_policy()[0]
    for count in range(int(settings['min_prs']), len(prs) + 1):
        # Keep the ordinary PRs: keyword scores depend on the whole collection.
        later = {pr.id for pr in prs[count:]}
        seen = Network(projects=net.projects, accounts=net.accounts, prs=[pr for pr in net.prs if pr.id not in later])
        if any(c.flagged and c.kind == 'text' for c in detect(seen, use_embeddings=False)):
            break
    else:
        return None
    start = parse_time(prs[0].created_at)
    return {'caught': count,
            'prs': [{'project': pr.project, 'author': pr.author, 'title': pr.title,
                     'minute': int((parse_time(pr.created_at) - start).total_seconds() // 60)} for pr in prs]}


_JS = r"""
(() => {
const tabs = document.querySelectorAll('.tab');
tabs.forEach(tab => tab.addEventListener('click', () => {
  tabs.forEach(t => t.setAttribute('aria-pressed', String(t === tab)));
  document.querySelectorAll('.example').forEach(p => p.hidden = p.dataset.panel !== tab.dataset.case);
}));
const source = document.getElementById('replay-data');
if (!source) return;
const R = JSON.parse(source.textContent), grid = document.getElementById('r-grid');
const play = document.getElementById('r-play'), caught = document.getElementById('r-caught');
const tiles = {};
for (const id of [...new Set(R.prs.map(p => p.project))].sort()) tiles[id] = grid.appendChild(document.createElement('i'));
let timer = null;
play.addEventListener('click', () => {
  clearInterval(timer);
  grid.classList.remove('caught');
  Object.values(tiles).forEach(t => t.className = '');
  caught.hidden = true;
  let i = 0;
  const step = () => {
    tiles[R.prs[i++].project].className = 'hit';
    document.getElementById('r-count').textContent = i;
    if (i === R.caught) { grid.classList.add('caught'); caught.hidden = false; }
    if (i === R.prs.length) { clearInterval(timer); play.textContent = 'Play again'; }
  };
  step();
  timer = setInterval(step, 140);
});
})();
"""

CSS = """
:root{--bg:#fff;--surface:#fff;--ink:#14181f;--muted:#56606e;--line:#dfe3e8;--accent:#1f5eff;--accept:#0f7b4b;--amber:#9a5b00;--red:#c0262d}
body{background:var(--bg)}header{background:#fff;border-top:0;border-bottom:1px solid var(--line)}
#front{max-width:960px;margin:auto}
#front h1{font-size:clamp(32px,5vw,52px);line-height:1.1;letter-spacing:-1.5px;margin:0 0 14px}
#front h2{font-size:clamp(22px,3vw,28px)}#front h3{font-size:15px}
#front p{font-size:17px;line-height:1.55}
.accept{color:var(--accept)}.provisional{color:var(--amber)}.hold{color:var(--red)}
.hero{display:grid;grid-template-columns:1.3fr 1fr;gap:40px;align-items:center;margin:16px 0 0}
.primary{display:inline-block;padding:11px 20px;border:0;border-radius:8px;background:var(--accent);color:#fff;font-weight:650;font-size:15px;text-decoration:none;cursor:pointer}
.comment{margin:0;border:1px solid var(--line);border-radius:12px;overflow:hidden;box-shadow:0 12px 30px #14181f12}
.comment figcaption{padding:9px 16px;background:#f5f7f9;border-bottom:1px solid var(--line);font-size:13px;color:var(--muted)}
.comment div{padding:6px 18px}.comment p{margin:10px 0}#front .comment p{font-size:15px}
#front .word{font-size:32px;font-weight:750;margin:6px 0}
.block{margin-top:64px;border-top:1px solid var(--line);padding-top:32px}
.sub{color:var(--muted)}
.tabs{display:flex;flex-wrap:wrap;gap:8px;margin:18px 0}
.tab{padding:10px 16px;border:1px solid var(--line);border-radius:8px;background:#fff;color:var(--ink);font-weight:600;font-size:14px;cursor:pointer}
.tab[aria-pressed=true]{background:var(--ink);border-color:var(--ink);color:#fff}
.chain{display:flex;align-items:center;gap:8px;padding:28px 20px;background:#f5f7f9;border-radius:12px}
.box{flex:0 1 180px;padding:16px 10px;border:1.5px solid var(--line);border-radius:10px;background:#fff;text-align:center;font-weight:650;font-size:15px;overflow-wrap:anywhere}
.box.you{border-color:var(--accent);color:var(--accent)}.box.them{border-color:var(--ink);border-width:2px}
.arrow{flex:1;min-width:60px;text-align:center;font-size:13px;line-height:1.35;color:var(--muted)}
.arrow::after{content:'\\2192';display:block;font-size:30px;line-height:1;color:#8994a3}
.arrow span{display:block}
.result{display:flex;align-items:center;gap:18px;margin-top:12px;padding:16px 20px;border:1.5px solid currentColor;border-radius:12px}
.result b{font-size:28px}.result span{color:var(--ink);font-size:16px}
.meter{display:flex;align-items:center;gap:8px;min-height:44px}.meter b{font-size:28px}
#r-caught{margin-left:12px;padding:5px 14px;border-radius:6px;background:var(--red);color:#fff;font-weight:700}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(34px,1fr));gap:6px}
.grid i{aspect-ratio:1;border-radius:6px;background:#e9edf1;transition:background .25s}
.grid i.hit{background:#f2b33d}.grid.caught i.hit{background:var(--red)}
.versus{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.versus>div{border:1px solid var(--line);border-radius:12px;padding:18px 22px}#front .versus p:last-child{font-size:14px;color:var(--muted);margin:0}
#front .note{margin-top:40px;font-size:13px;color:var(--muted)}
.full{margin-top:40px;border-top:1px solid var(--line);padding-top:18px}.full>summary{font-weight:700;font-size:17px;cursor:pointer}
.full .proof{margin-top:24px;border-top:0;padding-top:0}
.full :is(.pipeline li,.repo-controls,.repo-card,.campaign-card,.table-wrap,.repo-menu,.callout,.decision,.pr-record,.repo-trigger,.repo-count,.badge,input){border-width:1px!important;border-color:var(--line);box-shadow:none!important}
.full .pipeline li,.full .repo-controls{background:#f5f7f9!important;color:var(--ink)}
.full .repo-trigger{background:#fff}.full .callout{background:#fff}.full thead th{background:#f5f7f9;color:var(--ink)}
.full h2{font-size:22px}.full h3,.full .repo-heading h3{font-size:17px}.full .eyebrow{color:var(--muted)}
.full .badge.provisional{background:#fff3d6;color:var(--amber)}.full .repo-card .pr-record:hover,.full .repo-card .pr-record[open]{background:#f5f7f9}
.full .repo-heading>.badge{background:#f5f7f9;color:var(--ink)}
@media(max-width:700px){.hero,.versus{grid-template-columns:1fr}.chain{flex-direction:column}.box{flex:none;width:100%;box-sizing:border-box}.arrow::after{content:'\\2193'}.result{flex-direction:column;gap:4px;text-align:center}}
"""
