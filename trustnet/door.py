"""The front of the report: a border desk. A visitor arrives, the trust map lights up, a stamp lands.

Every verdict here is computed by trust.evaluate_pr for every viewer; the page only displays them.
"""
import json
from datetime import timedelta
from html import escape

from .campaigns import campaign_policy, detect
from .models import Network, Project, Denounce, Vouch, parse_time
from .trust import evaluate_pr, naive_score, project_trust

STAMPS = {'ACCEPT': 'LET IN', 'PROVISIONAL': 'WAIT', 'HOLD': 'STOP'}
FAKES = 30  # the most fake accounts the "attack it" slider can send
MEANS = {'LET IN': 'Their work can go ahead.', 'WAIT': 'A person checks their work first.',
         'STOP': 'Their work is held back for now.'}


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


def _why(decision, viewer, vouchers, denouncers, ignored_accusers):
    if decision.decision == 'HOLD':
        if decision.in_campaign:
            return 'They are part of a flood of look-alike work sent to many projects at once.'
        return 'Projects you trust have reported this person.'
    if decision.decision == 'ACCEPT':
        text = ('You vouched for this person yourself.' if viewer in vouchers
                else 'Projects you trust speak up for this person.')
        if ignored_accusers:
            text += f' {ignored_accusers} you do not listen to speak against them. That changes nothing.'
        return text
    if vouchers or denouncers:
        return 'Someone you trust knows them a little, but not enough yet. A person takes a look.'
    return 'Nobody you trust knows them yet. That is not a bad thing: a person takes a look.'


def _cases(net, viewer, campaigns):
    """One story per kind that exists in this network, chosen from the default viewer's decisions."""
    cases, used = [], set()
    decided = [(pr, evaluate_pr(net, viewer, pr, campaigns)) for pr in net.prs]
    for icon, label, matches in _STORIES:
        for pr, decision in decided:
            if pr.author not in used and matches(net, pr, decision):
                used.add(pr.author)
                cases.append((icon, label, pr))
                break
    return cases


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


def data(net, viewer, campaigns):
    ids = sorted(net.projects)
    cases = _cases(net, viewer, campaigns)
    trust = {v: {p: project_trust(net, v, p) for p in ids} for v in ids}
    verdicts = []
    for _, _, pr in cases:
        vouching = [p for p in ids if any(x.handle == pr.author for x in net.projects[p].vouches)]
        denouncing = [p for p in ids if any(x.handle == pr.author for x in net.projects[p].denounces)]
        per_viewer = {}
        score = int(naive_score(net, pr.author))
        # Attack in whichever direction would change the answer: praise a blocked author, accuse the rest.
        praise = evaluate_pr(net, viewer, pr, campaigns).decision == 'HOLD'
        attacked = _flooded(net, pr.author, praise)
        for v in ids:
            decision = evaluate_pr(net, v, pr, campaigns)
            heard = [p for p in vouching + denouncing if trust[v][p][0] > 0]
            per_viewer[v] = {
                'stamp': STAMPS[decision.decision], 'means': MEANS[STAMPS[decision.decision]], 'kind': decision.decision.lower(),
                'why': _why(decision, v, [p for p in vouching if p in heard], [p for p in denouncing if p in heard],
                            (lambda n: f'{n} project' if n == 1 else f'{n} projects')(
                                sum(p not in heard for p in denouncing)) if any(p not in heard for p in denouncing) else ''),
                'paths': [trust[v][p][1] for p in heard if len(trust[v][p][1]) > 1],
                'good': [p for p in vouching if p in heard],
                'bad': [p for p in denouncing if p in heard],
                'unheard': [p for p in vouching + denouncing if p not in heard],
                'reasons': decision.reasons + decision.ignored + decision.next_steps,
                'under': STAMPS[evaluate_pr(attacked, v, pr, campaigns).decision],
                'score': score, 'praise': praise,
            }
        verdicts.append(per_viewer)
    return {
        'start': viewer if viewer in net.projects else (ids[0] if ids else ''),
        'names': {p: net.projects[p].name for p in ids},
        # hops from the viewer: 0 itself, 1-3 trusted, 4 not trusted
        'rings': {v: {p: 0 if p == v else (len(trust[v][p][1]) - 1 if trust[v][p][0] > 0 else 4) for p in ids}
                  for v in ids},
        'replay': replay(net, campaigns),
        'cases': [{'icon': icon, 'label': label, 'author': pr.author, 'title': pr.title, 'pr': pr.id,
                   'by': per_viewer} for (icon, label, pr), per_viewer in zip(cases, verdicts)],
    }


def section(net, viewer, campaigns):
    """HTML for the desk, or '' when the network has nothing to show."""
    desk = data(net, viewer, campaigns)
    if not desk['cases']:
        return ''
    # "</" would end the script tag early if a PR title contained it.
    payload = json.dumps(desk).replace('<', '\\u003c')
    cases = ''.join(f'<button type="button" class="case" aria-pressed="{str(i == 0).lower()}" data-case="{i}">'
                    f'<span aria-hidden="true">{c["icon"]}</span>{escape(c["label"])}</button>'
                    for i, c in enumerate(desk['cases']))
    viewers = ''.join(f'<option value="{escape(p)}"{" selected" if p == desk["start"] else ""}>'
                      f'{escape(name)} ({escape(p)})</option>' for p, name in desk['names'].items())
    return f'''<section id="door" aria-labelledby="door-title">
<div class="door-head"><h1 id="door-title">Who's at the door?</h1>
<p>Someone sends your project some work. Should you let them in?</p></div>
<p class="step"><b>1</b> Pick a visitor</p>
<div class="cases" role="group" aria-label="Pick a visitor">{cases}</div>
<div class="desk">
<figure class="map"><p id="map-say" aria-live="polite"></p>
<svg id="map" viewBox="-18 -18 676 676" role="img" aria-labelledby="map-note"></svg>
<figcaption id="map-note"><span class="key you">your project</span><span class="key good">speaks for them</span><span class="key bad">speaks against</span><span class="key unheard">you don't listen to them</span><span>Every dot is a project. Tap one to be it.</span></figcaption></figure>
<div class="passport">
<label class="as"><span class="step"><b>2</b> Pick your project</span>You are the maintainer of <select id="viewer">{viewers}</select></label>
<p class="who"><strong id="v-author"></strong> <span id="v-title"></span></p>
<p id="v-stamp" class="stamp" aria-live="polite"></p>
<p id="v-means" class="means"></p>
<p id="v-why" class="why"></p>
<details><summary>Show the exact reasons</summary><ul id="v-reasons"></ul></details>
<p id="v-change" class="tip" aria-live="polite">Now change the project above. The same person can get a different stamp, because every project decides for itself.</p>
</div></div>
<div class="attack"><p class="step"><b>3</b> Play the villain</p><h2>Try to cheat it</h2>
<p id="a-text">Make fake accounts and have them all gang up on this visitor.</p>
<label for="fakes">Fake accounts: <output id="a-count">0</output></label><input id="fakes" type="range" min="0" max="{FAKES}" value="0">
<button type="button" id="a-send" class="case">Send all {FAKES} fakes</button>
<div id="a-bots" class="bots" aria-hidden="true">{'<i>&#x1F916;</i>' * FAKES}</div>
<div class="versus"><div><h3>A simple vote counter says</h3><small>Counts every account the same.</small><p id="a-naive" class="mini"></p></div>
<div><h3>TrustNet says</h3><small>Only listens to projects you trust.</small><p id="a-trust" class="mini"></p></div></div>
<p id="a-verdict" class="why" aria-live="polite"></p></div>
{_REPLAY if desk['replay'] else ''}
<script type="application/json" id="door-data">{payload}</script>
<script>{_JS}</script></section>'''


_REPLAY = '''<div class="replay"><p class="step"><b>4</b> Watch</p><h2>Watch a spam attack get caught</h2>
<p>Each box is one project. Alone, a project sees only one or two normal-looking requests. Together they show the pattern.</p>
<button type="button" id="r-play" class="case">Play the attack</button>
<p class="meter"><strong id="r-count">0</strong> requests in <strong id="r-mins">0</strong> minutes <span id="r-caught" class="stamp hold" hidden>CAUGHT</span></p>
<p id="r-last" class="last" aria-live="polite">Press Play. A box turns yellow when a request arrives, and red once the attack is caught.</p>
<div id="r-grid" class="grid"></div></div>'''

_JS = r'''
(() => {
const D = JSON.parse(document.getElementById('door-data').textContent);
const svg = document.getElementById('map'), viewer = document.getElementById('viewer');
const NS = 'http://www.w3.org/2000/svg', C = 320, RADIUS = [0, 92, 158, 222, 292];
const make = (tag, attrs, parent) => {
  const node = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) node.setAttribute(k, v);
  parent.appendChild(node);
  return node;
};
RADIUS.slice(1, 4).forEach((r, i) => {
  make('circle', {cx: C, cy: C, r, class: 'ring'}, svg);
  make('text', {x: C, y: C - r - 6, class: 'ring-label'}, svg).textContent = ['you trust', 'friend of a friend', 'three steps away'][i];
});
const links = make('g', {}, svg), nodes = {};
for (const id of Object.keys(D.names)) {
  const g = make('g', {class: 'node'}, svg);
  make('circle', {r: 13}, g);
  make('text', {y: 4}, g).textContent = id.replace(/^proj-/, '').replace(/^fake-(.).*?-/, '$1');
  make('text', {class: 'name'}, g);
  make('title', {}, g).textContent = D.names[id] + ' (' + id + ')';
  g.addEventListener('click', () => { viewer.value = id; switched(); });
  nodes[id] = g;
}
let current = 0;
function positions(v) {
  const byRing = [[], [], [], [], []], at = {};
  for (const [id, ring] of Object.entries(D.rings[v])) byRing[ring].push(id);
  byRing.forEach((ids, ring) => ids.forEach((id, i) => {
    const angle = (i / ids.length) * 2 * Math.PI - Math.PI / 2 + ring * 0.4;
    at[id] = [C + RADIUS[ring] * Math.cos(angle), C + RADIUS[ring] * Math.sin(angle)];
  }));
  return at;
}
function show() {
  const v = viewer.value, story = D.cases[current], r = story.by[v], at = positions(v);
  for (const [id, g] of Object.entries(nodes)) {
    g.style.transform = `translate(${at[id][0]}px, ${at[id][1]}px)`;
    const tone = id === v ? 'you' : r.good.includes(id) ? 'good' : r.bad.includes(id) ? 'bad' : r.unheard.includes(id) ? 'unheard' : '';
    g.setAttribute('class', 'node ' + tone);
    const name = g.querySelector('.name');
    name.textContent = id === v ? 'YOU' : D.names[id];
    name.setAttribute('y', id === v ? 42 : 34);
  }
  document.getElementById('map-say').textContent = say(r, v);
  links.replaceChildren();
  for (const path of r.paths) {
    const tone = r.bad.includes(path[path.length - 1]) ? 'bad' : 'good';
    make('polyline', {class: 'trail ' + tone, pathLength: 1, points: path.map(id => at[id].join(',')).join(' ')}, links);
  }
  document.getElementById('v-author').textContent = story.author;
  document.getElementById('v-title').textContent = 'sends \u201c' + story.title + '\u201d (' + story.pr + ')';
  const stamp = document.getElementById('v-stamp');
  stamp.className = 'stamp';
  void stamp.offsetWidth;  // restart the stamp animation
  stamp.className = 'stamp land ' + r.kind;
  stamp.textContent = r.stamp;
  shown = r.stamp;
  document.getElementById('v-means').textContent = r.means;
  document.getElementById('v-why').textContent = r.why;
  document.getElementById('v-reasons').replaceChildren(...r.reasons.map(text => {
    const li = document.createElement('li');
    li.textContent = text;
    return li;
  }));
  attack();
}
function say(r, v) {
  const n = k => k === 1 ? '1 project' : k + ' projects';
  const good = r.good.filter(id => id !== v).length, bad = r.bad.filter(id => id !== v).length, out = [];
  if (r.good.includes(v)) out.push('You already said they are good.');
  if (r.bad.includes(v)) out.push('You already reported them.');
  if (good) out.push('Green: ' + n(good) + ' you trust said good things.');
  if (bad) out.push('Red: ' + n(bad) + ' you trust reported them.');
  if (r.unheard.length) out.push('Dashed: ' + n(r.unheard.length) + ' spoke, but you do not know them, so it does not count.');
  return out.join(' ') || 'No project has said anything about them.';
}
let shown = '';
function switched() {
  const before = shown;
  show();
  document.getElementById('v-change').textContent = 'You are now ' + D.names[viewer.value] + '. '
    + (before === shown ? 'Same stamp: ' + shown + '.' : 'The stamp changed from ' + before + ' to ' + shown + '!');
}
const fakes = document.getElementById('fakes'), send = document.getElementById('a-send');
send.addEventListener('click', () => { fakes.value = +fakes.value === +fakes.max ? 0 : fakes.max; attack(); });
function mini(id, word) {
  const el = document.getElementById(id);
  el.textContent = word;
  el.className = 'mini ' + {'LET IN': 'accept', WAIT: 'provisional', STOP: 'hold'}[word];
}
function attack() {
  const r = D.cases[current].by[viewer.value], k = +fakes.value;
  const score = r.score + (r.praise ? k : -k);
  const naive = score > 0 ? 'LET IN' : score < 0 ? 'STOP' : 'WAIT';
  const ours = k ? r.under : r.stamp;
  document.getElementById('a-count').textContent = k;
  send.textContent = k === +fakes.max ? 'Take the fakes away' : 'Send all ' + fakes.max + ' fakes';
  document.querySelectorAll('#a-bots i').forEach((bot, i) => bot.classList.toggle('on', i < k));
  document.getElementById('a-text').textContent = r.praise
    ? 'Make fake accounts and have them all praise this visitor, to sneak them in.'
    : 'Make fake accounts and have them all accuse this visitor, to get them blocked.';
  mini('a-naive', naive);
  mini('a-trust', ours);
  document.getElementById('a-verdict').textContent = !k ? 'Drag the slider and watch both answers.'
    : ours !== r.stamp ? 'The fakes changed TrustNet\u2019s answer.'
    : naive !== r.stamp ? 'The vote counter was fooled. TrustNet did not move: nobody you trust listens to these accounts.'
    : 'TrustNet ignores the fakes. Add more and see when the vote counter gives in.';
  svg.querySelectorAll('.ghost').forEach(node => node.remove());
  for (let i = 0; i < k; i++) {
    const angle = i * 2.39996, radius = 316 + (i % 3) * 7;
    make('circle', {cx: C + radius * Math.cos(angle), cy: C + radius * Math.sin(angle), r: 6, class: 'ghost'}, svg);
  }
}
fakes.addEventListener('input', attack);
document.querySelectorAll('.case[data-case]').forEach(button => button.addEventListener('click', () => {
  current = +button.dataset.case;
  document.getElementById('v-change').textContent = 'Now change the project above. The same person can get a different stamp, because every project decides for itself.';
  document.querySelectorAll('.case[data-case]').forEach(b => b.setAttribute('aria-pressed', String(b === button)));
  show();
}));
viewer.addEventListener('change', switched);
show();
if (D.replay) {
  const R = D.replay, grid = document.getElementById('r-grid'), play = document.getElementById('r-play');
  const tiles = {};
  for (const id of [...new Set(R.prs.map(p => p.project))].sort()) {
    const tile = document.createElement('div');
    tile.textContent = D.names[id] || id;
    tile.appendChild(document.createElement('b'));
    grid.appendChild(tile);
    tiles[id] = tile;
  }
  let timer = null;
  const reset = () => {
    clearInterval(timer);
    grid.classList.remove('caught');
    for (const tile of Object.values(tiles)) { tile.className = ''; tile.lastChild.textContent = ''; }
    document.getElementById('r-caught').hidden = true;
  };
  play.addEventListener('click', () => {
    reset();
    play.textContent = 'Start over';
    let i = 0;
    const step = () => {
      const pr = R.prs[i++], tile = tiles[pr.project];
      tile.className = 'hit';
      tile.lastChild.textContent = +tile.lastChild.textContent + 1;
      document.getElementById('r-count').textContent = i;
      document.getElementById('r-mins').textContent = pr.minute;
      document.getElementById('r-last').textContent = i < R.caught ? pr.author + ': \u201c' + pr.title + '\u201d'
        : 'Caught! The same work kept arriving from brand-new accounts.';
      if (i === R.caught) {
        grid.classList.add('caught');
        const stamp = document.getElementById('r-caught');
        stamp.hidden = false;
        stamp.classList.add('land');
      }
      if (i === R.prs.length) {
        clearInterval(timer);
        play.textContent = 'Play it again';
        document.getElementById('r-last').textContent = 'Caught at request ' + R.caught + ' of ' + R.prs.length
          + '. Every project that trusts the finder can now stop these accounts.';
      }
    };
    step();
    timer = setInterval(step, 170);
  });
}
})();
'''

CSS = '''
#door{margin-top:0}.door-head h1{font-size:clamp(38px,6vw,68px);line-height:1;letter-spacing:-2px;font-weight:900}
.door-head p{font-size:19px;margin:6px 0 10px}
.step{display:flex;align-items:center;gap:8px;margin:0 0 8px;font-weight:850;font-size:15px}.step b{display:grid;place-items:center;width:26px;height:26px;border-radius:50%;background:var(--red);color:#fff}
.cases{display:flex;flex-wrap:wrap;gap:10px;margin-bottom:18px}
.case{display:flex;align-items:center;gap:8px;padding:12px 18px;border:3px solid var(--ink);border-radius:999px;background:var(--surface);color:var(--ink);font-weight:750;font-size:15px;cursor:pointer;box-shadow:4px 4px 0 var(--ink)}
.case span{font-size:22px}.case[aria-pressed=true]{background:var(--ink);color:#fff;box-shadow:none;transform:translate(4px,4px)}
.desk{display:grid;grid-template-columns:minmax(0,1.25fr) minmax(0,1fr);gap:20px;align-items:start}
.map{margin:0;background:#10233f;border:3px solid var(--ink);border-radius:20px;padding:10px;box-shadow:8px 8px 0 var(--ink)}
#map{width:100%;height:clamp(400px,100vh - 490px,640px);max-height:none;display:block}
#map-say{min-height:3em;margin:4px 8px;color:#fff;font-weight:700;font-size:15px}
#map .node text.name{display:none;font-size:17px;paint-order:stroke;stroke:#10233f;stroke-width:4px}#map .node.you text.name,#map .node.good text.name,#map .node.bad text.name{display:block;fill:#fff}
#map .ring{fill:none;stroke:#ffffff26;stroke-width:1.5;stroke-dasharray:3 7}
#map .ring-label{fill:#b9cbea;font:15px system-ui,sans-serif}
#map .node{cursor:pointer;transition:transform .8s cubic-bezier(.34,1.4,.5,1)}
#map .node circle{fill:#2b4468;stroke:#7b93bb;stroke-width:1.5;transition:fill .3s,r .3s}
#map .node text{fill:#fff;font:700 11px system-ui,sans-serif;pointer-events:none}
#map .node.you circle{fill:#ffd23f;stroke:#fff;stroke-width:3;r:24px}#map .node.you text{fill:#111;font-size:15px}
#map .node.good circle{fill:#19b36b;stroke:#fff;r:17px}#map .node.bad circle{fill:#e5383b;stroke:#fff;r:17px}
#map .node.unheard circle{fill:#4a1c2e;stroke:#ff8a8d;stroke-width:2.5;stroke-dasharray:3 3;r:16px}
#map .trail{fill:none;stroke-width:5;stroke-linecap:round;stroke-linejoin:round;stroke-dasharray:1;animation:draw .9s .45s ease-out both}
#map .trail.good{stroke:#3ee89a}#map .trail.bad{stroke:#ff6b6e}
@keyframes draw{from{stroke-dashoffset:1;opacity:0}5%{opacity:1}to{stroke-dashoffset:0;opacity:1}}
.map figcaption{display:flex;flex-wrap:wrap;gap:14px;padding:6px 8px;color:#dce6f7;font-size:12px}
.key::before{content:'';display:inline-block;width:11px;height:11px;border-radius:50%;margin-right:5px;vertical-align:-1px}
.key.you::before{background:#ffd23f}.key.good::before{background:#19b36b}.key.bad::before{background:#e5383b}.key.unheard::before{border:1.5px dashed #ff8a8d;width:8px;height:8px}
.passport{background:var(--surface);border:3px solid var(--ink);border-radius:20px;padding:22px;box-shadow:8px 8px 0 var(--ink)}
.as{display:block;font-weight:700}.as select{display:block;width:100%;margin-top:6px;padding:11px;border:2px solid var(--ink);border-radius:10px;background:#fff;color:var(--ink)}
.as .step{margin-bottom:10px}.means{margin:0;text-align:center;font-size:15px;color:var(--muted)}.why{margin:10px 0}
.who{margin:14px 0 4px;font-size:14px;overflow-wrap:anywhere}.who strong{display:block;font-size:24px}
.stamp{width:max-content;max-width:100%;margin:12px auto;padding:6px 28px;border:7px double currentColor;border-radius:14px;font:900 clamp(40px,6vw,60px)/1.15 system-ui,sans-serif;letter-spacing:3px;transform:rotate(-7deg)}
.stamp.accept{color:var(--accept)}.stamp.provisional{color:var(--amber)}.stamp.hold{color:var(--red)}
.stamp.land{animation:stamp .45s cubic-bezier(.2,1.6,.4,1) both}
@keyframes stamp{from{opacity:0;transform:scale(2.6) rotate(9deg)}to{opacity:1;transform:scale(1) rotate(-7deg)}}
.why{font-size:18px;font-weight:650;text-align:center}
.passport details{border-top:2px dashed var(--line);padding-top:10px;font-size:12px}.passport summary{cursor:pointer;font-weight:700}.passport ul{padding-left:18px;overflow-wrap:anywhere}
.tip{margin-bottom:0;font-size:13px;color:var(--muted)}
.attack,.replay{margin-top:36px;border:3px solid var(--ink);border-radius:20px;padding:22px;box-shadow:8px 8px 0 var(--ink)}
.attack{background:var(--surface)}.replay{background:#10233f;color:#fff}
.attack h2,.replay h2{font-size:clamp(26px,4vw,40px);font-weight:900;letter-spacing:-1px}
.attack>p,.replay>p{font-size:16px}
.attack label{font-weight:750}#fakes{display:block;width:100%;height:38px;accent-color:var(--red)}
.versus{display:grid;grid-template-columns:1fr 1fr;gap:14px;margin-top:10px;text-align:center}
.versus>div{border:2px dashed var(--line);border-radius:14px;padding:12px}
.mini{font-weight:900;font-size:clamp(28px,5vw,48px);margin:6px 0}
.mini.accept{color:var(--accept)}.mini.provisional{color:var(--amber)}.mini.hold{color:var(--red)}
.bots{display:grid;grid-template-columns:repeat(15,1fr);gap:2px;margin-top:12px;text-align:center;font-style:normal;font-size:clamp(13px,2.4vw,24px)}.bots i{font-style:normal;opacity:.15;filter:grayscale(1)}.bots i.on{opacity:1;filter:none;animation:pop .35s ease-out}
.versus small{color:var(--muted)}
.replay :focus-visible,.map :focus-visible{outline-color:#ffd23f}
#map .ghost{fill:#ff6b6e;animation:ghost .5s ease-out both;transform-box:fill-box;transform-origin:center}
@keyframes ghost{from{opacity:0;transform:scale(4)}to{opacity:.85;transform:scale(1)}}
.replay .case{color:var(--ink);box-shadow:4px 4px 0 #ffd23f}
.meter{display:flex;align-items:center;flex-wrap:wrap;gap:6px;min-height:74px}.meter strong{font-size:30px}
.meter .stamp{margin:0 0 0 18px;font-size:34px;background:#fff}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(112px,1fr));gap:8px}
.grid div{display:flex;justify-content:space-between;align-items:center;gap:4px;padding:10px;border:1.5px solid #3c5580;border-radius:10px;font-size:11px;overflow:hidden;white-space:nowrap;transition:background .25s}
.grid b{font-size:16px}
.grid .hit{background:#ffd23f;color:#111;border-color:#ffd23f;animation:pop .35s ease-out}
.grid.caught .hit{background:#e5383b;border-color:#fff;color:#fff}
@keyframes pop{50%{transform:scale(1.12)}}
.last{min-height:3em;margin-top:0;color:#fff;font-size:16px;font-weight:650;overflow-wrap:anywhere}
.proof{margin-top:60px;border-top:3px solid var(--ink);padding-top:26px}
@media(max-width:900px){.desk{grid-template-columns:1fr}.passport{order:-1}#map{height:auto}}
@media(max-width:560px){.versus{grid-template-columns:1fr}.attack,.replay{padding:14px}.cases{display:grid;grid-template-columns:1fr 1fr}.cases .case{padding:10px;font-size:13px}.cases .case:last-child:nth-child(odd){grid-column:span 2;justify-content:center}.grid{grid-template-columns:repeat(auto-fill,minmax(88px,1fr));gap:5px}.grid div{padding:6px;font-size:10px}#map .node text{font-size:15px}#map .node.you text{font-size:18px}#map .node text.name{font-size:23px}#map .ring-label{font-size:21px}}
@media(prefers-reduced-motion:reduce){#map .node{transition:none}#map .trail,.stamp.land,#map .ghost,.grid .hit,.bots i.on{animation:none}}
'''
