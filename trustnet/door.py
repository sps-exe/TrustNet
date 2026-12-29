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


def _friends(net, viewer, campaigns, pr, decision):
    """Up to three projects you trust, and what each really knows about this person."""
    mine = net.projects[viewer]
    on_path = [p[1] for p in decision.paths if len(p) > 1]
    ids = list(dict.fromkeys(on_path + [t.project for t in mine.trusts if t.project in net.projects]))[:3]
    hit = next((c for c in campaigns if c.flagged and pr.id in c.pr_ids), None)
    friends = []
    for pid in ids:
        friend = net.projects[pid]
        if hit:
            seen = any(p.project == pid and p.id in hit.pr_ids for p in net.prs)
            says = ('too', 'At my door too!') if seen else ('unknown', "I don't know them")
        elif any(d.handle == pr.author for d in friend.denounces):
            says = ('no', 'Keep them out')
        elif any(v.handle == pr.author for v in friend.vouches):
            says = ('yes', 'I know them')
        elif pid in on_path and decision.decision == 'ACCEPT':
            says = ('yes', 'My friend does')
        else:
            says = ('unknown', "I don't know them")
        friends.append({'name': friend.name, 'kind': says[0], 'says': says[1]})
    return friends


def _caption(decision, friends, own):
    ending = {'ACCEPT': 'You open the door. The bot comments Approve.',
              'PROVISIONAL': 'The chain stays on. A person should look first. The bot comments Review.',
              'HOLD': 'The door stays shut. The bot comments Block.'}[decision.decision]
    if decision.in_campaign:
        heard = 'The same visitor is knocking on many doors at once.'
    elif own:
        heard = 'You wrote this name on your own "do not let in" list.'
    elif any(f['kind'] == 'yes' for f in friends):
        heard = 'A friend says they know this person.'
    else:
        heard = 'No friend knows enough about them.'
    return ['Someone new knocks, carrying code.', 'You ask the friends you trust.', heard, ending]


def data(net, viewer, campaigns):
    examples = []
    for label, pr, decision in _cases(net, viewer, campaigns):
        friends = _friends(net, viewer, campaigns, pr, decision)
        own = not decision.in_campaign and any(d.handle == pr.author for d in net.projects[viewer].denounces)
        examples.append({'label': label, 'author': pr.author, 'pr': pr.id, 'title': pr.title,
                         'verdict': STAMPS[decision.decision], 'kind': decision.decision.lower(),
                         'why': decision.reasons[-1], 'steps': _trace(net, viewer, campaigns, pr, decision),
                         'friends': friends, 'own': own, 'captions': _caption(decision, friends, own)})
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
    return f'<details class="code"><summary>Read the code: {label}</summary><pre>{_source(function)}</pre></details>'


def _step(number, step):
    body = ''.join(f'<li>{escape(line)}</li>' for line in step['lines'])
    if 'rules' in step:
        body = ''.join(f'<li class="{"fired" if i == step["fired"] else "skipped"}">'
                       f'<span>if {escape(when)}</span><b>{then}</b></li>'
                       for i, (when, then) in enumerate(step['rules']))
    return (f'<li class="step"><div class="step-head"><i>{number}</i><strong>{escape(step["title"])}</strong>'
            f'<code>{escape(step["fn"])} in {step["file"]}</code></div>'
            f'<ul class="{"rules" if "rules" in step else "log"}">{body}</ul></li>')


def _house(x, y, scale=1.0, cls=''):
    return (f'<g class="house {cls}" transform="translate({x} {y}) scale({scale})">'
            '<path class="paper" d="M-48 0V-58L0 -96L48 -58V0Z"/><path d="M-60 -49L0 -97L60 -49"/>'
            '<path d="M-13 0V-36H13V0"/></g>')


def _person(cls, x, y, extra=''):
    return (f'<g transform="translate({x} {y})"><g class="{cls}"><circle class="paper" cx="0" cy="-92" r="17"/>'
            f'<path d="M0 -75V-34M0 -34L-20 0M0 -34L20 0M0 -62L30 -52"/>{extra}</g></g>')


def _scene(example):
    """One drawn scene. CSS moves it on as data-step goes from 1 to 4."""
    xs = (105, 320, 535)
    marks = {'yes': '✓', 'no': '✕', 'too': '!', 'unknown': '?'}
    friends = ''
    for x, friend in zip(xs, example['friends']):
        friends += (f'<path class="ask" pathLength="1" d="M400 335L{x} 205"/>'
                    f'<g class="friend">{_house(x, 132, .8)}<text x="{x}" y="160">{escape(friend["name"])}</text></g>'
                    f'<g class="say {friend["kind"]}"><rect x="{x - 94}" y="172" width="188" height="42" rx="10"/>'
                    f'<text x="{x}" y="199">{marks[friend["kind"]]}  {escape(friend["says"])}</text></g>')
    note = ('<g class="own"><rect x="508" y="296" width="120" height="86" rx="6"/>'
            '<text x="568" y="322">Your list</text><text x="568" y="348">do not let in:</text>'
            '<text x="568" y="372">this person</text></g>') if example['own'] else ''
    box = '<rect class="parcel" x="26" y="-66" width="40" height="34" rx="3"/>'
    return (f'<svg class="scene" viewBox="0 0 640 500" role="img" aria-label="{escape(example["captions"][3])}">'
            f'<path d="M8 466H632"/>{friends}'
            '<g class="home"><path class="paper" d="M310 466V350L400 280L490 350V466Z"/><path d="M292 364L400 280L508 364"/>'
            '<path class="doorway" d="M370 466V378H430V466Z"/><path class="door" d="M370 466V378H430V466Z"/>'
            '<circle class="knob" cx="418" cy="424" r="4"/><path class="chain" d="M366 420q35 26 68 0"/>'
            '<text x="400" y="492">Your project</text></g>'
            f'{note}{_person("visitor", 215, 466, box)}'
            f'<g class="stamp {example["kind"]}"><rect x="40" y="255" width="190" height="68" rx="12"/>'
            f'<text x="135" y="302">{example["verdict"]}</text></g>'
            f'<text class="who" x="185" y="492">@{escape(example["author"])}</text></svg>')


def _examples(page):
    tabs = ''.join(f'<button type="button" class="tab" aria-pressed="{str(i == 0).lower()}" data-case="{i}">'
                   f'{escape(e["label"])}</button>' for i, e in enumerate(page['examples']))
    panels = ''
    for i, e in enumerate(page['examples']):
        dots = ''.join(f'<button type="button" class="dot" data-go="{n}" data-say="{escape(text)}">'
                       f'<span class="sr">Step {n}: {escape(text)}</span></button>'
                       for n, text in enumerate(e['captions'], 1))
        panels += f'''<div class="example" data-panel="{i}" data-step="4"{" hidden" if i else ""}>
<div class="stage">{_scene(e)}<p class="caption" aria-live="polite">{escape(e["captions"][3])}</p>
<div class="dots">{dots}</div></div>
<details class="how"><summary>Show me what the computer did</summary>
<p>Pull request “{escape(e["title"])}” by @{escape(e["author"])}. Answer: {e["verdict"]}, because {escape(e["why"])}.</p>
<ol class="steps">{"".join(_step(n, s) for n, s in enumerate(e["steps"], 1))}</ol></details></div>'''
    return f'''<section class="block" id="examples"><h2>Who is at the door?</h2>
<p class="sub">Pick a visitor and watch.</p>
<div class="tabs" role="group" aria-label="Pick a visitor">{tabs}<button type="button" id="run">Play again</button></div>
{panels}{_code("project_trust()", project_trust)}{_code("evaluate_author()", trust.evaluate_author)}</section>'''


def _spam(page):
    if not page['replay']:
        return ''
    ev, need = page['evidence'], page['replay']['need']
    how = ''
    if ev:
        def card(pr):
            return f'<article><b>{escape(pr.title)}</b><p>{escape(pr.body[:130])}…</p></article>'
        how = f'''<details class="how"><summary>Show me how it knows they are the same</summary>
<p>Each request’s words and changes are turned into numbers (TF-IDF; also the <code>nomic-embed-text</code> model
when Ollama is running). 1.00 means identical, 0.00 means nothing in common.</p>
<div class="compare">{card(ev["a"])}<div class="score hot"><b>{ev["alike"]:.2f}</b><span>same visitor</span></div>{card(ev["b"])}</div>
<div class="compare">{card(ev["a"])}<div class="score"><b>{ev["unlike"]:.2f}</b><span>different</span></div>{card(ev["c"])}</div>
<p>A group scores 0.4 × size + 0.3 × spread + 0.3 × share of new accounts. This one scores {ev["score"]:.2f};
0.60 or more is blocked.</p></details>'''
    checks = ''.join(f'<li id="c-{key}"><b>0</b><span>{label}</span></li>' for key, label in (
        ('prs', f'look-alike knocks (needs {need["min_prs"]})'),
        ('projects', f'different houses (needs {need["min_projects"]})'),
        ('minutes', f'minutes apart (at most {int(need["window_hours"] * 60)})'),
        ('young', f'brand-new visitors (needs {need["min_young_share"]:.0%})')))
    # "</" would end the script tag early if a title contained it.
    payload = json.dumps(page['replay']).replace('<', '\\u003c')
    return f'''<section class="block" id="spam"><h2>When strangers knock everywhere at once</h2>
<p class="sub">One house sees one polite visitor. When the houses compare notes, they see the crowd.</p>
<div id="r-grid" class="grid" aria-hidden="true"></div>
<p class="meter"><b id="r-count">0</b> knocks <span id="r-caught" hidden>Caught: all shut out</span>
<button type="button" id="r-play">Play</button></p>
<ul id="checks">{checks}</ul><ul id="r-feed" class="feed"></ul>
{how}{_code("detect()", campaigns_mod.detect)}
<script type="application/json" id="replay-data">{payload}</script></section>'''


def _cheat(page):
    c = page['cheat']
    if not c:
        return ''
    crowd = ''.join(f'<g transform="translate({22 + (i % 15) * 42} {62 + (i // 15) * 74}) scale(.5)">'
                    f'<g class="shout" style="animation-delay:{(i % 7) * .17:.2f}s"><circle cx="0" cy="-92" r="17"/>'
                    '<path d="M0 -75V-34M0 -34L-18 0M0 -34L18 0M0 -64L-24 -84M0 -64L24 -84"/></g></g>'
                    for i in range(FAKES))
    return f'''<section class="block" id="fakes"><h2>A shouting crowd changes nothing</h2>
<p class="sub">{FAKES} strangers yell that @{escape(c["author"])} is bad. You trust this person.</p>
<svg class="crowd" viewBox="0 0 640 140" role="img" aria-label="{FAKES} strangers shouting">{crowd}</svg>
<div class="versus"><div><h3>If you count the shouts</h3><p>{c["for"]} say good, {FAKES} say bad.</p><p class="word {_KIND[c["counter"]]}">{c["counter"]}</p><p>The crowd wins.</p></div>
<div><h3>TrustNet</h3><p>You know none of them, so none of them count.</p><p class="word {_KIND[c["trustnet"]]}">{c["trustnet"]}</p><p>Your friends still decide.</p></div></div></section>'''


def _bot():
    icons = ('<path d="M14 8h26l12 12v36H14Z"/><path d="M22 30h22M22 40h22"/>',
             '<circle cx="32" cy="32" r="22"/><path d="M32 18v15l10 7"/>',
             '<path d="M8 56V28L22 16l14 12v28ZM36 56V34l10-9 10 9v22Z"/>',
             '<path d="M8 10h48v32H30L18 54V42H8Z"/><path d="M20 26l8 8 16-16"/>')
    flow = (('A pull request arrives', 'Someone sends code to your repository.'),
            ('The bot wakes up', 'GitHub Actions runs it on a timer. You need no server.'),
            ('It asks around', 'It reads your list, your friends’ lists, and the account’s age on GitHub.'),
            ('It answers', 'It comments Approve, Review or Block, and says why.'))
    steps = ''.join(f'<li><svg viewBox="0 0 64 64" aria-hidden="true">{icon}</svg><b>{title}</b><span>{text}</span></li>'
                    for icon, (title, text) in zip(icons, flow))
    return f'''<section class="block" id="bot"><h2>On real GitHub</h2>
<p class="sub">This is what you actually install.</p><ol class="flow">{steps}</ol>
<div class="split"><figure><figcaption>Your list of friends and names, in .trustnet.json</figcaption><pre>{{
  "trusts":   [{{"repo": "friend/project", "weight": 0.9}}],
  "vouches":  [{{"handle": "asha", "date": "2026-12-01"}}],
  "denounces": []
}}</pre></figure>
<figure><figcaption>A real answer on <a href="https://github.com/sps-exe/TrustNet/pull/1">pull request 1</a></figcaption>
<div class="comment"><p><b>github-actions</b> bot</p><p class="word accept">TrustNet: Approve</p>
<p>Projects this repository trusts speak up for this author.</p></div></figure></div>
{_code("judge(), the check on real GitHub", github.judge)}
<p class="stack">Built with Python, scikit-learn, the open <code>nomic-embed-text</code> model, GitHub Actions and pytest.</p></section>'''


def section(net, viewer, campaigns):
    """HTML for the front page, or '' when the network has nothing to show."""
    page = data(net, viewer, campaigns)
    if not page['examples']:
        return ''
    return f'''<div id="front">
<section class="hero"><h1>Should you let this code in?</h1>
<p>Strangers send code to open projects every day. TrustNet is a GitHub bot that asks the projects you already
trust about the sender, then answers <b class="accept">Approve</b>, <b class="provisional">Review</b> or
<b class="hold">Block</b>.</p>
<p class="tag">A Hacktoberfest 2026 project. <a href="https://github.com/sps-exe/TrustNet">See the code</a></p></section>
{_examples(page)}{_spam(page)}{_cheat(page)}{_bot()}
<p class="note">The visitors and houses are made-up examples. Their answers were worked out by the real TrustNet
code when this page was built; the animation replays them.</p>
<script>{_JS}</script></div>'''


_JS = r"""
(() => {
const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
const tabs = document.querySelectorAll('.tab'), panels = document.querySelectorAll('.example');
let current = 0, timer = null;
function show(step) {
  const panel = panels[current], dots = panel.querySelectorAll('.dot');
  panel.dataset.step = step;
  dots.forEach(d => d.setAttribute('aria-current', String(+d.dataset.go === step)));
  panel.querySelector('.caption').textContent = dots[step - 1].dataset.say;
}
function play() {
  clearInterval(timer);
  if (still) return show(4);
  const panel = panels[current];
  panel.classList.add('reset');
  show(0 + 1);
  panel.dataset.step = 0;
  void panel.offsetWidth;
  panel.classList.remove('reset');
  let step = 1;
  requestAnimationFrame(() => show(1));
  timer = setInterval(() => { show(++step); if (step === 4) clearInterval(timer); }, 2300);
}
tabs.forEach(tab => tab.addEventListener('click', () => {
  current = +tab.dataset.case;
  tabs.forEach(t => t.setAttribute('aria-pressed', String(t === tab)));
  panels.forEach(p => p.hidden = p.dataset.panel !== tab.dataset.case);
  play();
}));
document.getElementById('run').addEventListener('click', play);
document.querySelectorAll('.dot').forEach(dot => dot.addEventListener('click', () => {
  clearInterval(timer);
  show(+dot.dataset.go);
}));
const whenSeen = (element, act) => {
  const watch = new IntersectionObserver(seen => {
    if (seen.some(s => s.isIntersecting)) { watch.disconnect(); act(); }
  }, {threshold: 0.4});
  watch.observe(element);
};
whenSeen(document.querySelector('.stage'), play);

const source = document.getElementById('replay-data');
if (!source) return;
const R = JSON.parse(source.textContent), grid = document.getElementById('r-grid'), feed = document.getElementById('r-feed');
const button = document.getElementById('r-play'), caught = document.getElementById('r-caught');
const houses = {};
for (const id of [...new Set(R.prs.map(p => p.project))].sort()) {
  houses[id] = grid.appendChild(document.createElement('i'));
  houses[id].title = id;
}
const check = (key, text, ok) => {
  const row = document.getElementById('c-' + key);
  row.firstChild.textContent = text;
  row.className = ok ? 'ok' : '';
};
let knocks = null;
function attack() {
  clearInterval(knocks);
  grid.classList.remove('caught');
  Object.values(houses).forEach(h => h.className = '');
  feed.replaceChildren();
  caught.hidden = true;
  let i = 0;
  const knock = () => {
    const pr = R.prs[i++], seen = R.prs.slice(0, i);
    houses[pr.project].className = 'hit';
    const projects = new Set(seen.map(p => p.project)).size, young = seen.filter(p => p.young).length / i;
    document.getElementById('r-count').textContent = i;
    check('prs', i, i >= R.need.min_prs);
    check('projects', projects, projects >= R.need.min_projects);
    check('minutes', pr.minute, pr.minute <= R.need.window_hours * 60);
    check('young', Math.round(young * 100) + '%', young >= R.need.min_young_share);
    const line = document.createElement('li');
    line.textContent = '@' + pr.author + ': “' + pr.title + '”';
    feed.prepend(line);
    while (feed.children.length > 3) feed.lastChild.remove();
    if (i === R.caught) { grid.classList.add('caught'); caught.hidden = false; }
    if (i === R.prs.length) { clearInterval(knocks); button.textContent = 'Play again'; }
  };
  knock();
  if (still) { while (i < R.prs.length) knock(); return; }
  knocks = setInterval(knock, 240);
}
button.addEventListener('click', attack);
whenSeen(grid, attack);
})();
"""

# A picture story: ink drawings on white, amber for the parcel of code, green and red only for answers.
CSS = """
:root{color-scheme:light;--bg:#fff;--surface:#fff;--ink:#16213a;--muted:#55617a;--line:#d9dee8;--accent:#16213a;--accept:#14794f;--amber:#946200;--red:#c02f27;--soft:#f2f4f8;--navy:#16213a;--sun:#f5b301}
body{background:#fff;color:var(--ink);font-family:"Segoe UI",system-ui,-apple-system,sans-serif}
header{background:#fff;border:0;border-bottom:2px solid var(--ink)}.brand,.brand span,header nav a{color:var(--ink)!important}.brand .brand-mark{background:var(--sun)}header nav a:hover{background:var(--soft)}
#front{max-width:760px;margin:auto}
#front h1{font-size:clamp(36px,6vw,56px);line-height:1.08;letter-spacing:-1.5px;margin:10px 0 16px}
#front h2{font-size:clamp(25px,4vw,32px);margin:0 0 4px}#front h3{font-size:17px;margin:0}
#front p{font-size:17px;line-height:1.6}#front a{color:var(--ink);text-decoration:underline}
.accept{color:var(--accept)}.provisional{color:var(--amber)}.hold{color:var(--red)}
.hero{padding:26px 0 0}#front .hero p{font-size:19px;max-width:640px}#front .hero .tag{font-size:14px;color:var(--muted)}
.block{margin-top:72px}#front .sub{color:var(--muted);margin-top:0}.sr{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
#front button{font:600 15px/1 inherit;font-family:inherit;padding:11px 16px;border:2px solid var(--ink);border-radius:99px;background:#fff;color:var(--ink);cursor:pointer}
#front button:focus-visible{outline:3px solid var(--sun);outline-offset:2px}
.tabs{display:flex;flex-wrap:wrap;gap:8px;margin:14px 0}.tab[aria-pressed=true]{background:var(--ink)!important;color:#fff!important}#front #run{margin-left:auto;background:var(--sun)}
.stage{border:2px solid var(--ink);border-radius:18px;padding:12px 14px 16px}
.scene{display:block;width:100%;max-height:none;fill:none;stroke:var(--ink);stroke-width:4;stroke-linecap:round;stroke-linejoin:round}
.scene .paper{fill:#fff}.scene text{fill:var(--ink);stroke:none;font:600 17px "Segoe UI",system-ui,sans-serif;text-anchor:middle}.scene .who{font-weight:400}
.scene .parcel{fill:var(--sun)}.scene .doorway{fill:var(--sun)}.scene .door{fill:#fff;transform-origin:370px 0}.scene .knob{fill:var(--ink);stroke:none}
.scene .visitor,.scene .door,.scene .knob,.scene .chain,.scene .say,.scene .stamp,.scene .ask,.scene .own,.scene .friend{transition:transform .9s cubic-bezier(.4,0,.2,1),opacity .5s,stroke-dashoffset .9s}
.reset .scene *{transition:none!important}
.scene .visitor{transform:translateX(-300px)}
.scene .ask{stroke:#8b96ad;stroke-width:3;stroke-dasharray:1;stroke-dashoffset:1;opacity:0}
.scene .say,.scene .stamp,.scene .own,.scene .chain{opacity:0}.scene .friend{opacity:.3}
.scene .say rect{fill:var(--soft);stroke:var(--ink);stroke-width:2.5}.scene .say.yes rect{fill:#dff3ea;stroke:var(--accept)}.scene .say.no rect,.scene .say.too rect{fill:#fbe4e2;stroke:var(--red)}
.scene .stamp rect{fill:#fff;stroke-width:6}.scene .stamp text{font-size:40px;font-weight:800}
.scene .stamp.accept rect{stroke:var(--accept)}.scene .stamp.accept text{fill:var(--accept)}.scene .stamp.hold rect{stroke:var(--red)}.scene .stamp.hold text{fill:var(--red)}.scene .stamp.provisional rect{stroke:var(--amber)}.scene .stamp.provisional text{fill:var(--amber)}
.scene .stamp{transform-origin:135px 290px;transform:scale(1.6)}
.scene .visitor>*{animation:none}
.example:not([data-step="0"]) .visitor{transform:none}
.example:is([data-step="2"],[data-step="3"],[data-step="4"]) :is(.ask,.friend){opacity:1;stroke-dashoffset:0}
.example:is([data-step="3"],[data-step="4"]) :is(.say,.own){opacity:1}
.example[data-step="4"] .stamp{opacity:1;transform:none}
.example[data-step="4"]:has(.stamp.accept) .door{transform:scaleX(.18)}.example[data-step="4"]:has(.stamp.accept) .knob{opacity:0}
.example[data-step="4"]:has(.stamp.accept) .visitor{transform:translateX(170px);opacity:0;transition-delay:.7s}
.example[data-step="4"]:has(.stamp.provisional) .door{transform:scaleX(.72)}.example[data-step="4"]:has(.stamp.provisional) .chain{opacity:1}
.example[data-step="4"]:has(.stamp.hold) .visitor{transform:translateX(-70px)}
#front .caption{min-height:3.2em;margin:8px 0 10px;text-align:center;font-size:20px;font-weight:600;line-height:1.5}
.dots{display:flex;justify-content:center;gap:10px}#front .dot{width:44px;height:10px;padding:0;border-width:1.5px;background:#fff}#front .dot[aria-current=true]{background:var(--ink)}
.how,.code{margin-top:12px;border:1px solid var(--line);border-radius:12px;padding:0 14px}.how>summary,.code>summary{padding:13px 0;cursor:pointer;font-weight:600}
#front pre{margin:0 0 14px;padding:12px 14px;background:var(--soft);border-radius:8px;font:12px/1.65 ui-monospace,Consolas,monospace;overflow:auto;white-space:pre-wrap;overflow-wrap:anywhere;max-height:420px}
.steps,.flow{list-style:none;padding:0;margin:0 0 14px}.step{padding:12px 0;border-top:1px solid var(--line)}
.step-head{display:flex;flex-wrap:wrap;align-items:center;gap:4px 10px}.step-head i{display:grid;place-items:center;width:24px;height:24px;border-radius:50%;background:var(--ink);color:#fff;font:700 13px/1 system-ui}.step-head code{width:100%;padding-left:34px;color:var(--muted);font-size:12px}
.log,.rules{list-style:none;margin:8px 0 0;padding:8px 12px;background:var(--soft);border-radius:8px;font:12px/1.7 ui-monospace,Consolas,monospace;overflow-wrap:anywhere}
.rules li{display:flex;justify-content:space-between;gap:10px;padding:2px 8px;border-radius:6px}.rules .skipped{color:#7a849a}.rules .fired{background:var(--ink);color:#fff}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(46px,1fr));gap:8px;margin-top:16px}
.grid i{aspect-ratio:1;background:#d9dee8;clip-path:polygon(50% 0,100% 40%,88% 40%,88% 100%,12% 100%,12% 40%,0 40%);transition:background .25s}
.grid i.hit{background:var(--sun);animation:knock .35s}.grid.caught i.hit{background:var(--red)}@keyframes knock{50%{transform:translateY(-7px)}}
.meter{display:flex;flex-wrap:wrap;align-items:center;gap:10px}.meter b{font-size:34px}#r-caught{padding:4px 14px;border-radius:99px;background:var(--red);color:#fff;font-weight:700}#front #r-play{margin-left:auto}
#checks{list-style:none;margin:0;padding:0;display:grid;grid-template-columns:repeat(4,1fr);gap:8px}#checks li{padding:10px;border:2px solid var(--line);border-radius:12px;text-align:center}#checks b{display:block;font-size:28px}#checks span{font-size:12px;color:var(--muted)}#checks li.ok{border-color:var(--ink);background:#fff4d1}
.feed{list-style:none;margin:10px 0 0;padding:0;min-height:66px;font-size:13px;color:var(--muted)}.feed li{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.compare{display:grid;grid-template-columns:1fr 110px 1fr;gap:10px;align-items:center;margin-bottom:10px}.compare article{padding:10px 12px;background:var(--soft);border-radius:10px;min-width:0}.compare b{font-size:13px}#front .compare p{font-size:12px;margin:4px 0 0;color:var(--muted)}
.score{text-align:center}.score b{display:block;font-size:28px}.score span{font-size:12px}.score.hot{color:var(--red)}
.crowd{display:block;width:100%;fill:#fff;stroke:var(--red);stroke-width:6;stroke-linecap:round}.shout{animation:shout .9s ease-in-out infinite alternate}@keyframes shout{to{transform:translateY(-12px)}}
.versus,.split{display:grid;grid-template-columns:1fr 1fr;gap:14px}.versus>div{border:2px solid var(--line);border-radius:14px;padding:16px;min-width:0}.versus>div+div{border-color:var(--ink)}#front .versus p{font-size:15px;margin:8px 0 0}
#front .word{font-size:30px;font-weight:800}
.flow{display:grid;grid-template-columns:repeat(4,1fr);gap:12px;margin:14px 0 24px}.flow li{text-align:center;min-width:0}.flow svg{width:62px;height:62px;fill:none;stroke:var(--ink);stroke-width:3;stroke-linejoin:round;stroke-linecap:round}.flow b{display:block;margin:6px 0 2px;font-size:15px}.flow span{font-size:13px;color:var(--muted)}
.split figure{margin:0;min-width:0}.split figcaption{font-size:13px;color:var(--muted);margin-bottom:6px}.comment{padding:4px 16px;border:2px solid var(--ink);border-radius:12px}#front .comment p{font-size:14px}#front .comment .word{font-size:20px}
#front .stack,#front .note{font-size:13px;color:var(--muted)}#front .note{margin-top:50px}
.full{margin-top:30px;border-top:1px solid var(--line);padding-top:18px}.full>summary{font-weight:700;font-size:17px;cursor:pointer}.full .proof{margin-top:24px}
.full :is(.pipeline li,.repo-controls,.repo-card,.campaign-card,.table-wrap,.repo-menu,.callout,.decision,.pr-record,.repo-trigger,.repo-count,.badge,input){border-width:1px!important;border-color:var(--line);box-shadow:none!important}
.full :is(.pipeline li,.repo-controls,.repo-trigger,.repo-count,.callout){background:var(--soft)!important}
.full h2{font-size:22px}.full h3,.full .repo-heading h3{font-size:17px}
@media(max-width:640px){.flow,#checks{grid-template-columns:1fr 1fr}.versus,.split,.compare{grid-template-columns:minmax(0,1fr)}#front #run{margin-left:0}.scene text{font-size:21px}.scene .say text{font-size:18px}#front .caption{font-size:17px}}
@media(prefers-reduced-motion:reduce){.scene *{transition:none!important}.shout,.grid i.hit{animation:none!important}}
"""
