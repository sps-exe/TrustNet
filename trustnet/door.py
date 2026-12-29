"""The front of the report: how TrustNet works, shown with real traces from the engine.

Every number on the page is computed here, in Python, by the same functions the bot runs. The page only
reveals them step by step.
"""
import inspect
import json
from datetime import timedelta
from html import escape

from . import campaigns as campaigns_mod
from . import github, trust
from .campaigns import campaign_policy, detect, pr_text
from .loaders import load_policy
from .models import Network, Project, Denounce, Vouch, parse_time
from .similarity import similarity_matrix
from .trust import evaluate_pr, naive_score, project_trust

STAMPS = {'ACCEPT': 'Approve', 'PROVISIONAL': 'Review', 'HOLD': 'Block'}
_KIND = {'Approve': 'accept', 'Review': 'provisional', 'Block': 'hold'}
FAKES = 30  # fake accounts sent against the trusted contributor


def _newcomer(net, pr):
    # 14 to 60 days: new, but past the age where the spam detector treats an account as throwaway.
    account = net.accounts.get(pr.author)
    return bool(account) and timedelta(days=14) <= parse_time(pr.created_at) - parse_time(account.created_at) < timedelta(days=60)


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


def _weight(net, a, b):
    return next((t.weight for t in net.projects[a].trusts if t.project == b), 0)


def _trace(net, viewer, campaigns, pr, decision):
    """The steps the engine took for this pull request, with the real numbers."""
    policy = load_policy()[0]
    cfg = policy['trust']
    account = net.accounts.get(pr.author)
    age = (parse_time(pr.created_at) - parse_time(account.created_at)).days if account else None
    speaking = [p for p in sorted(net.projects) if any(x.handle == pr.author for x in
                net.projects[p].vouches + net.projects[p].denounces)]
    steps = [{'fn': 'load_network()', 'file': 'loaders.py', 'title': 'Read the public trust files',
              'lines': [f'{len(net.projects)} projects, {len(net.accounts)} accounts loaded',
                        f'@{pr.author}: account {age} days old' if age is not None else f'@{pr.author}: age unknown',
                        f'{len(speaking)} project(s) have a record about @{pr.author}']}]

    lines = []
    ranked = sorted(speaking, key=lambda p: -project_trust(net, viewer, p)[0])
    for target in ranked[:4]:
        value, path = project_trust(net, viewer, target)
        if not path:
            lines.append(f'{target}: no path within {cfg["max_hops"]} steps, so trust = 0 (ignored)')
        elif len(path) == 1:
            lines.append(f'{target} is you: trust = 1.00')
        else:
            sums = ' × '.join(f'{_weight(net, a, b):.2f}' for a, b in zip(path, path[1:]))
            decay = f' × {cfg["decay"]}^{len(path) - 2}' if len(path) > 2 else ''
            lines.append(f'{" → ".join(path)}: {sums}{decay} = {value:.2f}')
    if len(ranked) > 4:
        lines.append(f'and {len(ranked) - 4} more, worked out the same way')
    steps.append({'fn': 'project_trust()', 'file': 'trust.py', 'title': 'How much do you trust who is speaking?',
                  'lines': lines or ['nobody has said anything, so there is no path to follow']})

    hit = next((c for c in campaigns if c.flagged and pr.id in c.pr_ids), None)
    steps.append({'fn': 'detect()', 'file': 'campaigns.py', 'title': 'Is this part of a spam flood?',
                  'lines': ([f'yes: one of {len(hit.pr_ids)} look-alike requests in {len(hit.projects)} projects',
                             f'campaign score {hit.score:.2f} (flagged at {campaign_policy()[0]["flag_threshold"]})']
                            if hit else [f'no: compared with {len(net.prs) - 1} other requests, not in any flagged group'])})

    said = [r for r in decision.reasons if r.startswith(('vouched', 'denounced'))]
    steps.append({'fn': 'evaluate_author()', 'file': 'trust.py', 'title': 'Add up belief and disbelief',
                  'lines': said + [f'belief  b = 1 − Π(1 − {cfg["vouch_weight"]} × trust) = {decision.belief:.2f}',
                                   f'disbelief  d (same sum over reports) = {decision.disbelief:.2f}',
                                   f'uncertainty  1 − b − d = {decision.uncertainty:.2f}']})

    hold, accept = policy['decision']['hold_threshold'], policy['decision']['accept_threshold']
    rules = [('in a spam flood', 'Block'), (f'd ≥ {hold} and d > b', 'Block'), (f'b ≥ {accept}', 'Approve'),
             ('otherwise', 'Review')]
    fired = (0 if decision.in_campaign else 1 if decision.decision == 'HOLD'
             else 2 if decision.decision == 'ACCEPT' else 3)
    steps.append({'fn': 'the decision rule', 'file': 'policy.json', 'title': 'First rule that matches wins',
                  'rules': rules, 'fired': fired, 'lines': []})
    return steps


def _graph(net, viewer, pr, decision):
    """An SVG of the trust links that matter for this decision."""
    path = decision.paths[0] if decision.paths else [viewer]
    bad = decision.decision == 'HOLD' and not decision.in_campaign
    name = lambda pid: 'Your project' if pid == viewer else net.projects[pid].name
    others = [t for t in net.projects[viewer].trusts if t.project in net.projects and t.project not in path][:3]
    step = 440 / max(len(path), 2)
    at = {pid: (70 + i * step, 180) for i, pid in enumerate(path)}
    for spot, edge in zip((55, 285, 375), others):
        at[edge.project] = (70 + step, spot)
    who = (530, 180)
    out = []

    def line(a, b, label, tone=''):
        length = ((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** .5
        out.append(f'<path class="edge {tone}" pathLength="1" d="M{a[0]:.0f} {a[1]}L{b[0]:.0f} {b[1]}"/>')
        if label and length > 90:
            out.append(f'<text class="w" x="{a[0] + (b[0] - a[0]) * .6:.0f}" y="{a[1] + (b[1] - a[1]) * .6 - 9:.0f}">{escape(label)}</text>')

    for edge in others:
        line(at[viewer], at[edge.project], f'{edge.weight:.2f}')
    for a, b in zip(path, path[1:]):
        line(at[a], at[b], f'trust {_weight(net, a, b):.2f}', 'hot')
    if decision.paths:
        line(at[path[-1]], who, 'reports' if bad else 'vouches', 'hot bad' if bad else 'hot good')

    def node(spot, label, tone, sub=''):
        x, y = spot
        out.append(f'<g class="n {tone}"><circle cx="{x:.0f}" cy="{y}" r="26"/>'
                   f'<text x="{x:.0f}" y="{y + 46}">{escape(label)}</text>'
                   + (f'<text class="w" x="{x:.0f}" y="{y + 64}">{escape(sub)}</text>' if sub else '') + '</g>')

    for edge in others:
        node(at[edge.project], name(edge.project), '')
    for i, pid in enumerate(path):
        node(at[pid], name(pid), 'you' if i == 0 else 'hot', pid)
    tone = {'ACCEPT': 'good', 'HOLD': 'bad', 'PROVISIONAL': 'unknown'}[decision.decision]
    node(who, '@' + pr.author, tone, 'spam flood' if decision.in_campaign else '' if decision.paths else 'no links')
    return ('<svg viewBox="0 0 600 440" role="img" aria-label="Trust links behind this decision">'
            + ''.join(out) + '</svg>')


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
    rows = []
    for pr in prs:
        account = net.accounts.get(pr.author)
        young = bool(account) and (parse_time(pr.created_at) - parse_time(account.created_at)).days < settings['young_days']
        rows.append({'project': pr.project, 'author': pr.author, 'title': pr.title, 'young': young,
                     'minute': int((parse_time(pr.created_at) - start).total_seconds() // 60)})
    return {'caught': count, 'prs': rows,
            'need': {k: settings[k] for k in ('min_prs', 'min_projects', 'window_hours', 'min_young_share', 'young_days')}}


def evidence(net, campaigns):
    """Two look-alike spam requests and one ordinary one, scored by the real similarity function."""
    flood = next((c for c in campaigns if c.flagged and c.kind == 'text'), None)
    if not flood:
        return None
    matrix, _ = similarity_matrix([pr_text(pr) for pr in net.prs], use_embeddings=False)
    inside = [i for i, pr in enumerate(net.prs) if pr.id in flood.pr_ids]
    threshold = campaign_policy()[0]['similarity_threshold']
    pairs = [(matrix[i, j], i, j) for i in inside for j in inside
             if i < j and net.prs[i].title != net.prs[j].title and matrix[i, j] >= threshold]
    if not pairs:
        return None
    score, i, j = min(pairs)
    other = next((k for k, pr in enumerate(net.prs) if pr.id not in flood.pr_ids), None)
    if other is None:
        return None
    return {'a': net.prs[i], 'b': net.prs[j], 'c': net.prs[other], 'alike': float(score),
            'unlike': float(matrix[i, other]), 'threshold': threshold, 'score': flood.score}


def data(net, viewer, campaigns):
    examples = []
    for label, pr, decision in _cases(net, viewer, campaigns):
        examples.append({'label': label, 'author': pr.author, 'pr': pr.id, 'title': pr.title,
                         'verdict': STAMPS[decision.decision], 'kind': decision.decision.lower(),
                         'why': decision.reasons[-1], 'steps': _trace(net, viewer, campaigns, pr, decision),
                         'graph': _graph(net, viewer, pr, decision)})
    cheat = None
    for _, pr, decision in _cases(net, viewer, campaigns)[:1]:
        score = int(naive_score(net, pr.author))
        attacked = evaluate_pr(_flooded(net, pr.author, praise=False), viewer, pr, campaigns)
        cheat = {'author': pr.author, 'for': score, 'counter': 'Block' if score - FAKES < 0 else 'Approve',
                 'trustnet': STAMPS[attacked.decision], 'before': STAMPS[decision.decision],
                 'belief': attacked.belief, 'disbelief': attacked.disbelief}
    return {'examples': examples, 'cheat': cheat, 'replay': replay(net, campaigns),
            'evidence': evidence(net, campaigns)}


def _source(function):
    """The real source of the function, so the page cannot drift from the code."""
    return escape(inspect.getsource(function))


def _code(label, function):
    return f'<details class="code"><summary>Read the real code: {label}</summary><pre>{_source(function)}</pre></details>'


def _step(number, step):
    body = ''.join(f'<li>{escape(line)}</li>' for line in step['lines'])
    if 'rules' in step:
        body = ''.join(f'<li class="{"fired" if i == step["fired"] else "skipped"}">'
                       f'<span>if {escape(when)}</span><b>{then}</b></li>'
                       for i, (when, then) in enumerate(step['rules']))
    return (f'<li class="step"><div class="step-head"><i>{number}</i><strong>{escape(step["title"])}</strong>'
            f'<code>{escape(step["fn"])} <small>{step["file"]}</small></code></div>'
            f'<ul class="{"rules" if "rules" in step else "log"}">{body}</ul></li>')


def _examples(page):
    tabs = ''.join(f'<button type="button" class="tab" aria-pressed="{str(i == 0).lower()}" data-case="{i}">'
                   f'{escape(e["label"])}</button>' for i, e in enumerate(page['examples']))
    panels = ''.join(
        f'''<div class="example" data-panel="{i}"{" hidden" if i else ""}>
<p class="incoming"><span>New pull request</span> <b>@{escape(e["author"])}</b> “{escape(e["title"])}”</p>
<div class="trace"><figure>{e["graph"]}<figcaption class="verdict {e["kind"]}"><b>{e["verdict"]}</b><span>{escape(e["why"])}</span></figcaption></figure>
<ol class="steps">{"".join(_step(n, s) for n, s in enumerate(e["steps"], 1))}</ol></div></div>'''
        for i, e in enumerate(page['examples']))
    return f'''<section class="block" id="examples"><h2>Press run, watch it decide</h2>
<p class="sub">Four different people open a pull request. Each gets the same five steps.</p>
<div class="tabs" role="group" aria-label="Pick a person">{tabs}<button type="button" id="run" class="primary">Run again</button></div>
{panels}
{_code("project_trust()", project_trust)}{_code("evaluate_author()", trust.evaluate_author)}</section>'''


def _spam(page):
    if not page['replay']:
        return ''
    ev, need = page['evidence'], page['replay']['need']
    compare = ''
    if ev:
        def card(tag, pr):
            return f'<article><small>{tag} · {escape(pr.project)}</small><b>{escape(pr.title)}</b><p>{escape(pr.body[:150])}…</p></article>'
        compare = f'''<h3>Step 1. Turn each request into numbers and compare them</h3>
<p>Each title, description and change becomes a vector (TF-IDF, plus the open model <code>nomic-embed-text</code> when
Ollama is running). Cosine similarity says how alike two are, from 0 to 1.</p>
<div class="compare">{card("Request A", ev["a"])}<div class="score hot"><b>{ev["alike"]:.2f}</b><span>≥ {ev["threshold"]}: linked</span></div>{card("Request B", ev["b"])}</div>
<div class="compare">{card("Request A", ev["a"])}<div class="score"><b>{ev["unlike"]:.2f}</b><span>not linked</span></div>{card("Ordinary request", ev["c"])}</div>'''
    checks = ''.join(f'<li id="c-{key}"><span>{label}</span><b>0</b></li>' for key, label in (
        ('prs', f'linked requests, need {need["min_prs"]}+'),
        ('projects', f'different projects, need {need["min_projects"]}+'),
        ('minutes', f'minutes from first to last, limit {int(need["window_hours"] * 60)}'),
        ('young', f'accounts under {need["young_days"]} days old, need {need["min_young_share"]:.0%}+')))
    # "</" would end the script tag early if a title contained it.
    payload = json.dumps(page['replay']).replace('<', '\\u003c')
    return f'''<section class="block" id="spam"><h2>How it catches spam across projects</h2>
<p class="sub">One project sees a single normal-looking request. The pattern only shows when you look across projects.</p>
{compare}
<h3>Step 2. A linked group must pass all four checks</h3>
<button type="button" id="r-play" class="primary">Play the attack</button>
<div class="live"><ul id="checks">{checks}</ul><div><p class="meter"><b id="r-count">0</b> requests received <span id="r-caught" hidden>Caught</span></p>
<div id="r-grid" class="grid"></div><ul id="r-feed" class="feed" aria-live="polite"></ul></div></div>
<h3>Step 3. Score the group</h3>
<pre class="formula">score = 0.4 × min(1, requests / 20) + 0.3 × min(1, projects / 10) + 0.3 × share of new accounts
      = {ev["score"] if ev else 0:.2f}      flagged at 0.60 or more → every new account in it is blocked</pre>
{_code("detect()", campaigns_mod.detect)}
<script type="application/json" id="replay-data">{payload}</script></section>'''


def _cheat(page):
    c = page['cheat']
    if not c:
        return ''
    dots = '<i></i>' * FAKES
    return f'''<section class="block" id="fakes"><h2>Why fake accounts do not work</h2>
<p class="sub">{FAKES} new accounts all report <b>@{escape(c["author"])}</b>, a contributor you trust.</p>
<div class="swarm" aria-hidden="true">{dots}</div>
<div class="versus"><div><h3>Counting votes</h3><pre>for: {c["for"]}   against: {FAKES}
{c["for"]} − {FAKES} = {c["for"] - FAKES}</pre><p class="word {_KIND[c["counter"]]}">{c["counter"]}</p></div>
<div><h3>TrustNet</h3><pre>no path from you to any fake
trust = 0  &lt;  0.25  → ignored ×{FAKES}
b = {c["belief"]:.2f}   d = {c["disbelief"]:.2f}</pre><p class="word {_KIND[c["trustnet"]]}">{c["trustnet"]}</p></div></div>
<p>Weight comes from <b>your</b> trust list, not from how many accounts shout.</p></section>'''


def _bot():
    flow = (('Pull request opens', 'Someone sends code to your repository.'),
            ('GitHub Actions starts', 'A timer runs <code>python -m trustnet action</code>. No server.'),
            ('Reads trust files', 'Your <code>.trustnet.json</code>, then those of projects you list, 3 steps deep.'),
            ('Asks the GitHub API', 'Account age, and pull requests opened across repositories in the last 2 days.'),
            ('Decides', '<code>evaluate_author()</code>, the same function traced above.'),
            ('Comments', 'Approve, Review or Block, with the reasons.'))
    steps = ''.join(f'<li><i>{n}</i><b>{title}</b><span>{text}</span></li>' for n, (title, text) in enumerate(flow, 1))
    return f'''<section class="block" id="bot"><h2>What happens on real GitHub</h2>
<p class="sub">This is the product. It runs on this project's own repository.</p><ol class="flow">{steps}</ol>
<div class="split"><figure><figcaption>.trustnet.json, the only thing you write</figcaption><pre>{{
  "trusts":   [{{"repo": "friend/project", "weight": 0.9}}],
  "vouches":  [{{"handle": "asha", "date": "2026-12-01"}}],
  "denounces": []
}}</pre></figure>
<figure><figcaption>A real comment from <a href="https://github.com/sps-exe/TrustNet/pull/1">pull request 1</a></figcaption>
<div class="comment"><p><b>github-actions</b> bot</p><p class="word accept">TrustNet: Approve</p><p><b>@sps-exe</b>: Projects this repository trusts speak up for this author.</p>
<pre>vouched by sps-exe/trustnet (strength 0.80)
belief 0.80 is at least 0.5
Trust files read: 1</pre></div></figure></div>
{_code("judge(), the check on real GitHub", github.judge)}</section>
<section class="block" id="stack"><h2>What it is built with</h2><ul class="stack">
<li><b>Python</b><span>the whole engine</span></li><li><b>scikit-learn</b><span>TF-IDF and cosine similarity</span></li>
<li><b>nomic-embed-text</b><span>open model, run locally with Ollama</span></li><li><b>GitHub Actions + REST API</b><span>the bot</span></li>
<li><b>pytest</b><span>230+ tests in CI</span></li></ul></section>'''


def section(net, viewer, campaigns):
    """HTML for the front page, or '' when the network has nothing to show."""
    page = data(net, viewer, campaigns)
    if not page['examples']:
        return ''
    return f'''<div id="front">
<section class="hero"><p class="tag">Built at Hacktoberfest 2026</p><h1>Know who is sending you code.</h1>
<p>TrustNet is a GitHub bot. For every new pull request it tells the maintainer
<b class="accept">Approve</b>, <b class="provisional">Review</b> or <b class="hold">Block</b>, by asking the projects
<em>you</em> trust what they know about that person.</p>
<ol class="pipe"><li>Pull request</li><li>Trust files</li><li>Trust paths</li><li>Spam check</li><li>Verdict</li></ol>
<a class="primary" href="#examples">See how it works</a>
<a class="ghost" href="https://github.com/sps-exe/TrustNet">Code on GitHub</a></section>
{_examples(page)}{_spam(page)}{_cheat(page)}{_bot()}
<p class="note">The examples use a made-up network. Each trace was produced by the TrustNet functions named beside it
when this page was built; the buttons replay it.</p>
<script>{_JS}</script></div>'''


_JS = r"""
(() => {
const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
const tabs = document.querySelectorAll('.tab'), panels = document.querySelectorAll('.example');
let current = 0, timers = [];
function run() {
  timers.forEach(clearTimeout);
  timers = [];
  const panel = panels[current], steps = panel.querySelectorAll('.step');
  panel.classList.remove('lit', 'done');
  steps.forEach(s => s.classList.remove('on'));
  void panel.offsetWidth;
  panel.classList.add('lit');
  const gap = still ? 0 : 750;
  steps.forEach((s, i) => timers.push(setTimeout(() => s.classList.add('on'), gap * (i + 1))));
  timers.push(setTimeout(() => panel.classList.add('done'), gap * (steps.length + 1)));
}
tabs.forEach(tab => tab.addEventListener('click', () => {
  current = +tab.dataset.case;
  tabs.forEach(t => t.setAttribute('aria-pressed', String(t === tab)));
  panels.forEach(p => p.hidden = p.dataset.panel !== tab.dataset.case);
  run();
}));
document.getElementById('run').addEventListener('click', run);
const watch = new IntersectionObserver(seen => {
  if (seen.some(s => s.isIntersecting)) { run(); watch.disconnect(); }
}, {threshold: 0.15});
watch.observe(document.getElementById('examples'));

const source = document.getElementById('replay-data');
if (!source) return;
const R = JSON.parse(source.textContent), grid = document.getElementById('r-grid'), feed = document.getElementById('r-feed');
const play = document.getElementById('r-play'), caught = document.getElementById('r-caught');
const tiles = {};
for (const id of [...new Set(R.prs.map(p => p.project))].sort()) {
  tiles[id] = grid.appendChild(document.createElement('i'));
  tiles[id].title = id;
}
const check = (key, text, ok) => {
  const row = document.getElementById('c-' + key);
  row.lastChild.textContent = text;
  row.className = ok ? 'ok' : '';
};
let timer = null;
play.addEventListener('click', () => {
  clearInterval(timer);
  grid.classList.remove('caught');
  Object.values(tiles).forEach(t => t.className = '');
  feed.replaceChildren();
  caught.hidden = true;
  let i = 0;
  const step = () => {
    const pr = R.prs[i++], seen = R.prs.slice(0, i);
    tiles[pr.project].className = 'hit';
    const projects = new Set(seen.map(p => p.project)).size, young = seen.filter(p => p.young).length / i;
    document.getElementById('r-count').textContent = i;
    check('prs', i, i >= R.need.min_prs);
    check('projects', projects, projects >= R.need.min_projects);
    check('minutes', pr.minute, pr.minute <= R.need.window_hours * 60);
    check('young', Math.round(young * 100) + '%', young >= R.need.min_young_share);
    const line = document.createElement('li');
    line.textContent = pr.project + '  @' + pr.author + '  ' + pr.title;
    feed.prepend(line);
    while (feed.children.length > 4) feed.lastChild.remove();
    if (i === R.caught) { grid.classList.add('caught'); caught.hidden = false; }
    if (i === R.prs.length) { clearInterval(timer); play.textContent = 'Play again'; }
  };
  step();
  timer = setInterval(step, 260);
});
})();
"""

# One theme for the whole page: a blueprint. It also re-colours the technical report below it.
CSS = """
:root{color-scheme:dark;--bg:#0c1b3a;--surface:#12264d;--ink:#eaf2ff;--muted:#a9bddd;--line:#33528a;--accent:#63d4ff;--accept:#4ee0a0;--amber:#ffc857;--red:#ff7a85;--soft:#0a1630;--navy:#0a1630;--sun:#ffc857}
body{background-color:var(--bg);background-image:linear-gradient(#63d4ff12 1px,transparent 1px),linear-gradient(90deg,#63d4ff12 1px,transparent 1px);background-size:32px 32px;color:var(--ink)}
header{background:#0a1630;border:0;border-bottom:1px solid var(--line)}.brand,.brand span,header nav a{color:var(--ink)!important}.brand .brand-mark{background:var(--accent);color:#06122b!important}header nav a:hover{background:#1b3566}
#front{max-width:1120px;margin:auto}
#front h1{font-size:clamp(38px,6.5vw,68px);line-height:1.05;letter-spacing:-2px;margin:6px 0 16px}
#front h2{font-size:clamp(26px,3.6vw,36px)}#front h3{font-size:18px;margin:34px 0 8px;color:var(--accent)}
#front p{font-size:17px;line-height:1.6}#front a{color:var(--accent)}
.accept{color:var(--accept)}.provisional{color:var(--amber)}.hold{color:var(--red)}
.hero{text-align:center;padding:30px 0 6px}.hero>p{max-width:660px;margin-inline:auto}.hero .tag{font:13px ui-monospace,monospace;color:var(--accent)}
.hero em{font-style:normal;color:var(--accent)}
.pipe{display:flex;justify-content:center;flex-wrap:wrap;gap:10px 34px;list-style:none;padding:0;margin:28px 0}
.pipe li{position:relative;padding:10px 16px;border:1.5px solid var(--accent);border-radius:8px;background:var(--surface);font:600 14px ui-monospace,monospace;animation:pulse 5s infinite}
.pipe li+li::before{content:'→';position:absolute;left:-25px;color:var(--accent)}
.pipe li:nth-child(2){animation-delay:1s}.pipe li:nth-child(3){animation-delay:2s}.pipe li:nth-child(4){animation-delay:3s}.pipe li:nth-child(5){animation-delay:4s}
@keyframes pulse{0%,18%{background:#1f5c94;box-shadow:0 0 22px #63d4ff88}30%,100%{background:var(--surface);box-shadow:none}}
#front a.primary,.primary{display:inline-block;padding:12px 22px;border:0;border-radius:8px;background:var(--accent);color:#06122b;font-weight:750;font-size:15px;text-decoration:none;cursor:pointer}
.ghost{display:inline-block;margin-left:10px;padding:11px 20px;border:1px solid var(--line);border-radius:8px;text-decoration:none;font-weight:650}
.block{margin-top:80px}.sub{color:var(--muted)}
.tabs{display:flex;flex-wrap:wrap;gap:8px;margin:18px 0}
.tab{padding:10px 16px;border:1px solid var(--line);border-radius:8px;background:var(--surface);color:var(--ink);font-weight:650;font-size:14px;cursor:pointer}
.tab[aria-pressed=true]{background:var(--ink);border-color:var(--ink);color:#06122b}#run{margin-left:auto}
.incoming{padding:12px 16px;border:1px dashed var(--accent);border-radius:10px;font-size:15px!important;overflow-wrap:anywhere}.incoming span{font:12px ui-monospace,monospace;color:var(--accent);margin-right:10px}
.trace{display:grid;grid-template-columns:minmax(0,1.05fr) minmax(0,1fr);gap:18px;align-items:start}
.trace figure{margin:0;position:sticky;top:12px;background:var(--soft);border:1px solid var(--line);border-radius:14px;padding:10px}
.trace svg{width:100%;max-height:none;display:block}
svg .edge{fill:none;stroke:#3a5a92;stroke-width:2}
.example.lit svg .edge.hot{stroke:var(--accent);stroke-width:5;stroke-dasharray:1;animation:draw 1.4s .7s both}
.example.lit svg .edge.good{stroke:var(--accept);animation-delay:2s}.example.lit svg .edge.bad{stroke:var(--red);animation-delay:2s}
@keyframes draw{from{stroke-dashoffset:1}to{stroke-dashoffset:0}}
svg .n circle{fill:var(--surface);stroke:#6f8fc4;stroke-width:2}
svg .n text{fill:var(--ink);font:600 16px ui-monospace,monospace;text-anchor:middle}
svg text.w,svg .n text.w{fill:var(--muted);font:14px ui-monospace,monospace;text-anchor:middle}
svg .n.you circle{fill:var(--accent);stroke:#fff}svg .n.hot circle{stroke:var(--accent);stroke-width:4}
svg .n.good circle{fill:#13694a;stroke:var(--accept);stroke-width:4}svg .n.bad circle{fill:#7a2530;stroke:var(--red);stroke-width:4}
svg .n.unknown circle{stroke:var(--amber);stroke-width:4;stroke-dasharray:6 6}
.verdict{display:flex;flex-direction:column;gap:4px;margin-top:8px;padding:14px;border:2px solid currentColor;border-radius:10px;text-align:center;opacity:.12;transition:opacity .4s,transform .4s;transform:scale(.97)}
.verdict b{font-size:40px;line-height:1.1}.verdict span{color:var(--ink);font-size:13px;overflow-wrap:anywhere}
.example.done .verdict{opacity:1;transform:none}
.steps,.flow{list-style:none;padding:0;margin:0}
.step{margin-bottom:10px;padding:12px 14px;background:var(--surface);border:1px solid var(--line);border-radius:12px;opacity:.28;transition:opacity .35s,border-color .35s}
.step.on{opacity:1;border-color:var(--accent)}
.step-head{display:flex;flex-wrap:wrap;align-items:center;gap:6px 10px}.step-head i,.flow i{display:grid;place-items:center;width:24px;height:24px;border-radius:50%;background:var(--accent);color:#06122b;font:800 13px ui-monospace,monospace}
.step-head code{width:100%;padding-left:34px;color:var(--accent);font-size:12px}.step-head small{color:var(--muted)}
.log,.rules{list-style:none;margin:8px 0 0;padding:8px 10px;background:var(--soft);border-radius:8px;font:12px/1.7 ui-monospace,monospace;overflow-wrap:anywhere}
.rules li{display:flex;justify-content:space-between;gap:10px;padding:2px 8px;border-radius:6px}.rules .skipped{opacity:.4}.rules .fired{background:var(--accent);color:#06122b;font-weight:800}
.code{margin-top:10px;border:1px solid var(--line);border-radius:10px;background:var(--soft)}.code summary{padding:11px 14px;cursor:pointer;font-weight:650;font-size:14px;color:var(--accent)}
#front pre{margin:0;padding:12px 14px;background:var(--soft);border-radius:8px;font:12px/1.65 ui-monospace,Consolas,monospace;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere}
.code pre{max-height:420px;border-top:1px solid var(--line)}
.compare{display:grid;grid-template-columns:1fr 130px 1fr;gap:12px;align-items:center;margin:12px 0}
.compare article{padding:12px 14px;background:var(--surface);border:1px solid var(--line);border-radius:10px;min-width:0;align-self:stretch}.compare small{color:var(--muted);font:11px ui-monospace,monospace}.compare b{display:block;margin:4px 0;font-size:14px}#front .compare p{font-size:12px;line-height:1.5;margin:0;color:var(--muted)}
.score{text-align:center;border:2px dashed var(--line);border-radius:50%;width:112px;height:112px;margin:auto;display:flex;flex-direction:column;justify-content:center}.score b{font-size:28px}.score span{font-size:11px;color:var(--muted)}.score.hot{border:3px solid var(--red)}
.live{display:grid;grid-template-columns:minmax(230px,.7fr) minmax(0,1.3fr);gap:18px;margin-top:14px}
#checks{list-style:none;margin:0;padding:0}#checks li{display:flex;justify-content:space-between;align-items:center;gap:10px;margin-bottom:8px;padding:12px 14px;background:var(--surface);border:1px solid var(--line);border-radius:10px;font-size:13px}#checks b{font:800 22px ui-monospace,monospace}
#checks li.ok{border-color:var(--accept);background:#123f3a}#checks li.ok b::after{content:' ✓';color:var(--accept)}
.meter{display:flex;align-items:center;gap:8px;margin:0 0 10px;min-height:38px}.meter b{font-size:28px}
#r-caught{margin-left:12px;padding:4px 14px;border-radius:6px;background:var(--red);color:#22060a;font-weight:800}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(32px,1fr));gap:6px}
.grid i{aspect-ratio:1;border-radius:6px;background:var(--surface);border:1px solid var(--line);transition:background .25s}
.grid i.hit{background:var(--amber);border-color:var(--amber)}.grid.caught i.hit{background:var(--red);border-color:var(--red)}
.feed{list-style:none;margin:12px 0 0;padding:8px 10px;background:var(--soft);border-radius:8px;min-height:92px;font:11px/1.9 ui-monospace,monospace;color:var(--muted)}.feed li{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.formula{border:1px solid var(--line)}
.swarm{display:flex;flex-wrap:wrap;gap:8px;margin:16px 0}.swarm i{width:18px;height:18px;border-radius:50%;background:var(--red);animation:blink 1.6s infinite alternate}.swarm i:nth-child(3n){animation-delay:.5s}.swarm i:nth-child(3n+1){animation-delay:1s}
@keyframes blink{to{opacity:.25}}
.versus,.split{display:grid;grid-template-columns:1fr 1fr;gap:16px}
.versus>div{background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:16px 18px;min-width:0}.versus h3{margin-top:0!important}
#front .word{font-size:30px;font-weight:800;margin:8px 0 0}
.flow{display:grid;grid-template-columns:repeat(3,1fr);gap:12px;margin-bottom:22px}.flow li{padding:14px;background:var(--surface);border:1px solid var(--line);border-radius:12px}.flow b{display:block;margin:8px 0 4px}.flow span{font-size:13px;color:var(--muted)}
.split figure{margin:0;min-width:0}.split figcaption{font-size:13px;color:var(--muted);margin-bottom:8px}
.comment{padding:4px 16px 14px;background:var(--surface);border:1px solid var(--line);border-radius:12px}#front .comment p{font-size:14px}#front .comment .word{font-size:20px}
.stack{display:flex;flex-wrap:wrap;gap:10px;list-style:none;padding:0}.stack li{padding:10px 14px;border:1px solid var(--line);border-radius:10px;background:var(--surface)}.stack b{display:block}.stack span{font-size:12px;color:var(--muted)}
#front .note{margin-top:50px;font-size:13px;color:var(--muted);text-align:center}
.full{margin-top:30px;border-top:1px solid var(--line);padding-top:18px}.full>summary{font-weight:700;font-size:17px;cursor:pointer}
.full .proof{margin-top:24px}
.full :is(.pipeline li,.repo-controls,.repo-card,.campaign-card,.table-wrap,.repo-menu,.callout,.decision,.pr-record,.repo-trigger,.repo-count,.badge,input){border-width:1px!important;border-color:var(--line);box-shadow:none!important}
.full :is(.pipeline li,.repo-controls,.repo-trigger,.repo-count,.callout,.repo-menu,input){background:var(--surface)!important;color:var(--ink)!important}
.full :is(.repo-card,.pr-record,.decision,.badge){color:var(--ink)}.full .badge.accept{background:#13694a}.full .badge.provisional{background:#7a5a12;color:#fff}.full .badge.hold{background:#8d2a36}
.full :is(.repo-option,.repo-option strong,.repo-option small){color:var(--ink)}.full .repo-option[aria-selected=true],.full .repo-option:hover{background:#1f4380}
.full h2{font-size:22px}.full h3,.full .repo-heading h3{font-size:17px}
@media(max-width:860px){.trace,.live,.split{grid-template-columns:minmax(0,1fr)}.trace figure{position:static}.flow{grid-template-columns:1fr 1fr}}
@media(max-width:620px){.compare,.versus,.flow{grid-template-columns:minmax(0,1fr)}.pipe{flex-direction:column;align-items:center;gap:26px}.pipe li+li::before{content:'↓';left:50%;top:-25px}.ghost{margin:10px 0 0}#run{margin-left:0}}
@media(max-width:620px){svg .n text{font-size:23px}svg text.w,svg .n text.w{font-size:19px}}
@media(prefers-reduced-motion:reduce){.pipe li,.swarm i,.example.lit svg .edge{animation:none!important}}
"""
