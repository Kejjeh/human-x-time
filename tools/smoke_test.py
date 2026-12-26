"""
Load the built page in a real browser and assert it actually works.

    python tools/smoke_test.py                 # tests ./index.html
    python tools/smoke_test.py --url https://kejjeh.github.io/human-x-time/
    python tools/smoke_test.py --headed        # watch it

WHY THIS EXISTS
---------------
The sibling site lost an entire build to a silent boot failure: a legend swatch
read the wrong palette key, undefined reached a string method, and the TypeError
landed three lines above requestAnimationFrame(frame). The animation loop was
never started - not throttled, never started - and the page ran off a 1.3 Hz
watchdog for its whole development history without anyone noticing.

Nothing caught it because every check called the draw functions directly and read
back canvas pixels, which passes perfectly against a page that displays nothing.
The checks below ask the page from outside instead: did boot() report finishing,
is the app's own rAF loop live (as opposed to the worker fallback quietly
covering for it), is the thing under the middle of the stage really the canvas,
does dragging move the globe.

Requires playwright with chromium. Exits non-zero on any failure.
"""
import argparse, functools, http.server, json, os, socketserver, sys, threading

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)


class Report:
    def __init__(self):
        self.rows = []

    def check(self, name, passed, detail=""):
        self.rows.append((bool(passed), name, str(detail)))
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}" + (f"   {detail}" if detail else ""),
              flush=True)
        return bool(passed)

    @property
    def failures(self):
        return [r for r in self.rows if not r[0]]


# file:// is not good enough: a blob-URL Worker (the animation clock) is refused
# from an opaque file origin, so the heartbeat would silently not be under test.
def serve(directory):
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=directory)
    handler.log_message = lambda *a, **k: None
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd, f"http://127.0.0.1:{httpd.server_address[1]}/"


PROBE = "window.__ticks=0;(function t(){window.__ticks++;requestAnimationFrame(t)})();"

WRAP_RENDER = """
window.__renders = 0;
if (typeof window.render === 'function' && !window.__wrapped) {
  window.__wrapped = true;
  const inner = window.render;
  window.render = function (dt) { window.__renders++; return inner(dt); };
}
"""

CANVAS_STATS = """
(sel) => {
  const c = document.querySelector(sel);
  if (!c) return { err: 'no canvas' };
  const g = c.getContext('2d');
  const W = c.width, H = c.height;
  if (!W || !H) return { err: 'zero-sized backing store' };
  const seen = new Set();
  for (let i = 0; i < 40; i++) for (let j = 0; j < 40; j++) {
    const d = g.getImageData(Math.floor((i + .5) * W / 40), Math.floor((j + .5) * H / 40), 1, 1).data;
    seen.add((d[0] << 16) | (d[1] << 8) | d[2]);
  }
  return { w: W, h: H, colours: seen.size };
}
"""


def run(url, headed, report):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed)
        # has_touch so CDP can dispatch real multi-touch at the pinch handler.
        # Note what that costs, because it is not obvious: Chromium reports
        # `pointer: coarse` for any context with touch, so every check run
        # against this page takes the coarse-pointer branch of anything that
        # asks - the cluster cell floor among them. The fine-pointer branch gets
        # its own context at the end of the run; see fine_pointer().
        ctx = browser.new_context(viewport={"width": 1440, "height": 900},
                                  device_scale_factor=1, has_touch=True)
        page = ctx.new_page()
        page_errors, console_errors = [], []
        page.on("pageerror", lambda e: page_errors.append(str(e)))
        page.on("console", lambda m: console_errors.append(m.text) if m.type == "error" else None)
        page.add_init_script(PROBE)

        page.goto(url, wait_until="load", timeout=60000)
        page.wait_for_timeout(1500)

        boot_ok = page.evaluate("window.__BOOT_OK === true")
        boot_err = page.evaluate("window.__BOOT_ERR || null")
        report.check("boot() ran to completion", boot_ok, "" if boot_ok else "__BOOT_OK is not true")
        report.check("boot() threw nothing", boot_err is None, boot_err or "")
        report.check("no uncaught page errors", not page_errors, " | ".join(page_errors[:3]))
        report.check("no console errors", not console_errors, " | ".join(console_errors[:3]))

        t0 = page.evaluate("window.__ticks")
        page.evaluate(WRAP_RENDER)
        page.wait_for_timeout(600)
        ticks = page.evaluate("window.__ticks") - t0
        renders = page.evaluate("window.__renders")
        report.check("requestAnimationFrame is ticking", ticks >= 20, f"{ticks} ticks in 600ms")
        report.check("the render loop is painting", renders >= 20, f"{renders} renders in 600ms")
        # Deleting requestAnimationFrame(frame) outright still passes the check
        # above, because the worker heartbeat picks the work up at 61 Hz. That is
        # the fallback doing its job - and it is exactly the state the sibling
        # site was silently stuck in. Ask which clock is actually driving.
        report.check("the page's own rAF loop is live, not just the fallback clock",
                     page.evaluate("typeof rafIsLive === 'function' && rafIsLive()"),
                     f"lastRafAt was {page.evaluate('Math.round(performance.now() - lastRafAt)')}ms ago")
        report.check("the worker heartbeat exists as a fallback",
                     page.evaluate("typeof beat !== 'undefined' && beat !== null"))

        hit_id = page.evaluate("""() => {
          const st = document.getElementById('stage').getBoundingClientRect();
          const el = document.elementFromPoint(st.left + st.width / 2, st.top + st.height / 2);
          return el ? (el.id || el.tagName) : null;
        }""")
        report.check("stage centre hits the globe canvas", hit_id == "globe",
                     f"elementFromPoint -> {hit_id!r}")

        box = page.locator("#globe").bounding_box()
        report.check("globe canvas fills the stage",
                     box and box["width"] > 400 and box["height"] > 300,
                     f"{box['width']:.0f}x{box['height']:.0f}" if box else "no box")

        g = page.evaluate(CANVAS_STATS, "#globe")
        report.check("globe canvas has a real backing store", not g.get("err"), g.get("err", ""))
        if not g.get("err"):
            report.check("globe is drawn, not blank", g["colours"] >= 200,
                         f"{g['colours']} distinct colours in a 40x40 sample")
        c = page.evaluate(CANVAS_STATS, "#chroncv")
        if not c.get("err"):
            report.check("the record histogram is drawn", c["colours"] >= 8, f"{c['colours']} colours")
        r = page.evaluate(CANVAS_STATS, "#railcv")
        if not r.get("err"):
            report.check("the coverage rail is drawn", r["colours"] >= 5, f"{r['colours']} colours")

        # Read once and reuse. Escaped quotes inside an f-string expression are a
        # syntax error before Python 3.12, which turned this whole gate - the one
        # build.py runs as a build gate - into a SyntaxError on 3.10 and 3.11, and
        # build.py reports that as "the built page does not work".
        chips = page.evaluate("document.getElementById('themes').children.length")
        themes = page.evaluate("THEMES.length")
        report.check("theme chips rendered", chips == themes, f"{chips} chips")
        opts = page.evaluate("document.getElementById('lens').options.length")
        report.check("the language lens is populated", opts > 10, f"{opts} options")

        # The worker beat exists for the case rAF does not fire. While rAF is
        # healthy it used to keep posting at 60Hz anyway - 125 messages in two
        # seconds, every one a main-thread dispatch that reads a clock and
        # returns - and kept doing it past the two-minute idle cutoff meant to
        # stop it. It watches at 2Hz now and only runs the clock when it is one.
        if page.evaluate("beat !== null"):
            page.evaluate("window.__beats = 0; const p = beat.onmessage;"
                          " beat.onmessage = e => { window.__beats++; p(e); };")
            page.wait_for_timeout(1500)
            idle = page.evaluate("({beats: __beats, ms: beatMs, raf: rafIsLive()})")
            report.check("the beat stands down while rAF is healthy",
                         idle["raf"] and idle["ms"] > 100 and idle["beats"] < 20,
                         f"{idle['beats']} beats in 1.5s at {idle['ms']}ms")

            # ...and is still a real clock when rAF stops.
            page.evaluate("""() => {
              window.__realRaf = requestAnimationFrame;
              window.requestAnimationFrame = () => 0;
              lastInteraction = performance.now();
              S.spin.lam = 6; S.spin.phi = 0; needGlobe = true;
              window.__lam0 = S.rot.lam;
            }""")
            page.wait_for_timeout(1200)
            fb = page.evaluate("({ms: beatMs, raf: rafIsLive(),"
                               " moved: Math.abs(S.rot.lam - __lam0)})")
            page.evaluate("window.requestAnimationFrame = window.__realRaf;"
                          " S.spin.lam = 0; requestAnimationFrame(frame);")
            page.wait_for_timeout(300)
            report.check("the beat still drives animation when rAF stops",
                         not fb["raf"] and fb["ms"] <= 20 and fb["moved"] > 5,
                         f"{fb['moved']:.0f} degrees of spin at {fb['ms']}ms with rAF dead")

        # ------------------------------------------------------- the corpus
        counts = page.evaluate("""() => {
          const r = q();
          return { total: NEV, showing: (r.n !== undefined ? r.n : r.events.length),
                   langs: LANGS.length, cats: DATA.categories.length };
        }""")
        report.check("corpus loaded", counts["total"] > 5000, json.dumps(counts))
        report.check("something is on screen at the default view", counts["showing"] > 20,
                     f"{counts['showing']} events showing")
        report.check("language masks present", counts["langs"] >= 16, f"{counts['langs']} editions")
        # The mask is `1 << i` over LANGS, so a 33rd edition would alias bit 0
        # and the lens would answer for the wrong language rather than fail.
        report.check("the coverage mask still fits 32 bits", counts["langs"] <= 32,
                     f"{counts['langs']} editions")

        # Each century band is named after the century it covers. Asked of the
        # events: the year the panel prints for an event has to belong to the band
        # drawn under it. Edges alone once let the BCE arm define its own answer,
        # and it was a century out - the Battle of Cannae, printed as 216 BCE, sat
        # under a band reading "300s BCE". And asked of the edges, because an edge
        # with no event beside it can slip a year without moving any event.
        ribbon = page.evaluate("""() => {
          const first = -CENTURIES[0].b + PRESENT;
          const bad = []; let seen = 0, wrong = 0;
          for (const e of EV) {
            if (e.y < first) continue;
            seen++;
            const m = /^(\\d+) (BCE|CE)$/.exec(fmtYear(e.y));
            const h = Math.floor(+m[1] / 100);
            const want = (h ? `${h}00s` : '1st c.') + (m[2] === 'BCE' ? ' BCE' : '');
            const under = CENTURIES.filter(c => e.t <= c.b && e.t > c.e).map(c => c.n);
            if (under.length === 1 && under[0] === want) continue;
            wrong++;
            if (bad.length < 3) bad.push(`${e.n}, ${m[0]}, is under ${under.join(' and ') || 'nothing'}`);
          }
          // First and last year of every band: the bare number, and as the panel
          // would print it. The number is there so that fmtYear is not left to
          // vouch for itself.
          const edges = CENTURIES.map(c => {
            const y0 = PRESENT - c.b, y1 = PRESENT - c.e - 1;
            const say = y => Math.abs(y - Math.round(y)) < 1e-6
              ? `${Math.round(y)} (${fmtYear(Math.round(y))})` : `${y}`;
            return `${c.n}: ${say(y0)} to ${say(y1)}`;
          });
          return { bad, seen, wrong, edges };
        }""")
        # Written out from the rule, not from the page: 200s BCE is 299 to 200 BCE,
        # which the corpus numbers -298 to -199, because its year 0 is 1 BCE.
        want_edges = (
            [f"{h}00s BCE: {-(h * 100 + 98)} ({h}99 BCE) to {-(h * 100 - 1)} ({h}00 BCE)"
             for h in range(9, 0, -1)]
            + ["1st c. BCE: -98 (99 BCE) to 0 (1 BCE)", "1st c.: 1 (1 CE) to 99 (99 CE)"]
            + [f"{h}00s: {h}00 ({h}00 CE) to {h}99 ({h}99 CE)" for h in range(1, 21)])
        off = [f"got {g}, want {w}" for g, w in zip(ribbon["edges"], want_edges) if g != w]
        if len(ribbon["edges"]) != len(want_edges):
            off.append(f"{len(ribbon['edges'])} bands, want {len(want_edges)}")
        report.check("the century ribbon names the century it covers",
                     ribbon["seen"] > 5000 and not ribbon["wrong"] and not off,
                     f"{ribbon['wrong']} of {ribbon['seen']} events under the wrong name, "
                     f"{len(off)} band edges off"
                     + "".join(f"; {b}" for b in ribbon["bad"] + off[:3]))

        # The coverage axis is the whole second dimension: dropping the floor
        # must actually reveal the long tail rather than doing nothing.
        cov = page.evaluate("""() => {
          const k0 = S.kt;
          const at = v => { setCoverage(v); invalidate();
            const r = q(); return r.n !== undefined ? r.n : r.events.length; };
          const hi = at(80), lo = at(1);
          setCoverage(k0); invalidate();
          return { hi, lo };
        }""")
        report.check("lowering the coverage floor reveals the tail",
                     cov["lo"] > cov["hi"] * 2, f"{cov['hi']} at 80+ languages -> {cov['lo']} at 1+")

        # A language lens must actually partition the record - but only down in
        # the tail. At the default floor of 40 editions every single event has an
        # English article, so testing there measures the corpus, not the lens.
        lens = page.evaluate("""() => {
          const l0 = S.lens, k0 = S.kt, w0 = { ...S.win };
          S.kt = 1; S.win = { t0: 0, t1: T_MAX };
          const at = v => { S.lens = v; invalidate();
            const r = q(); return r.n !== undefined ? r.n : r.events.length; };
          const all = at(''), only = at('only:en'), not_ = at('not:en');
          S.lens = l0; S.kt = k0; S.win = w0; invalidate();
          return { all, only, not: not_ };
        }""")
        report.check("the language lens partitions the record",
                     lens["only"] > 0 and lens["not"] > 0 and lens["only"] < lens["all"],
                     f"whole corpus {lens['all']}, on English {lens['only']}, "
                     f"not on English {lens['not']}")

        # The category is a fourth axis of the SAME query, not a second
        # filtering path - that distinction is the one thing 30_query.js exists
        # to protect, so it is checked rather than asserted in a comment.
        cat = page.evaluate("""() => {
          const st = { cat: S.cat, kt: S.kt, w: { ...S.win }, th: new Set(S.themes) };
          S.kt = 1; S.win = { t0: 0, t1: T_MAX }; S.themes = new Set(THEMES);
          S.cat = ''; invalidate();
          const before = q().catCounts[CAT_IX.cathedral];
          S.cat = 'cathedral'; invalidate();
          const F = q();
          /* every other category must still report its own count: the tally has
             to sit above the category test, or pinning one zeroes all 61 others
             and the control can never be changed to a different one */
          let nonZero = 0;
          for (let i = 0; i < CATS.length; i++) if (F.catCounts[i] > 0) nonZero++;
          const pure = F.events.every(e => e.c === 'cathedral');
          /* pinning must survive its parent theme being off, or the globe empties
             with the cause two controls away */
          S.cat = ''; S.themes = new Set(THEMES.filter(t => t !== 'building'));
          invalidate();
          setCategory('cathedral');
          const withThemeOff = q().n;
          const themeOn = S.themes.has('building');
          S.cat = st.cat; S.kt = st.kt; S.win = st.w; S.themes = st.th; invalidate();
          return { before, n: F.n, counted: F.catCounts[CAT_IX.cathedral], pure,
                   nonZero, cats: CATS.length, withThemeOff, themeOn,
                   dropped: F.catDropped };
        }""")
        report.check("pinning a category is one axis of the one query",
                     cat["pure"] and cat["n"] == cat["before"] and cat["n"] > 0,
                     f"{cat['n']} events, all of them cathedrals, "
                     f"against {cat['before']} counted before the pin")
        report.check("a pinned category still counts the other 61",
                     cat["nonZero"] == cat["cats"],
                     f"{cat['nonZero']} of {cat['cats']} categories report a count")
        report.check("pinning a category opens the theme that carries it",
                     cat["themeOn"] and cat["withThemeOff"] == cat["n"],
                     f"{cat['withThemeOff']} events with the theme switched off first")

        # CATS is an Array, so an own-property test would accept "length" and
        # every index in it: #ct=3 would pin whatever category came fourth.
        cat_hostile = []
        for bad in ("length", "3", "0", "constructor", "__proto__", "toString", "%FF"):
            page.evaluate(f"location.hash = '#ct={bad}'")
            page.wait_for_timeout(90)
            cat_hostile.append((bad, page.evaluate("S.cat")))
        report.check("a hostile category in the URL pins nothing",
                     all(v == "" for _, v in cat_hostile),
                     ", ".join(f"{k}->{v!r}" for k, v in cat_hostile if v != "") or "all seven rejected")
        page.evaluate("location.hash = ''")
        page.wait_for_timeout(120)

        # A pinned category cannot be widened to admit a search result the way a
        # theme can, so choosing one outside it has to unpin it - otherwise the
        # result is selected, flown to, and has no marker anywhere.
        unpin = page.evaluate("""() => {
          S.cat = 'cathedral'; S.kt = 1; invalidate();
          const other = EV.findIndex(e => e.c !== 'cathedral');
          chooseEvent(other);
          const ok = S.cat === '' && q().events.some(e => e.q === S.selection);
          S.cat = ''; setSelection(null);
          return ok;
        }""")
        report.check("choosing a result outside the pinned category unpins it", unpin)

        # Each tally counts everything except its own axis. With a category
        # pinned the theme chips read 262 Conflict and 266 Politics beside a
        # globe showing 227 of anything, and clicking Politics did not give 266.
        axes = page.evaluate("""() => {
          const st = { cat: S.cat, kt: S.kt, w: { ...S.win }, th: new Set(S.themes) };
          S.kt = 40; S.win = { t0: 0, t1: 3200 }; S.themes = new Set(THEMES);
          S.cat = 'capital'; invalidate();
          let F = q();
          const promised = F.themeCounts.polity;
          /* what clicking that chip actually gives you */
          S.themes = new Set(['polity']); invalidate();
          const delivered = q().n;
          S.themes = new Set(THEMES); S.cat = st.cat; S.kt = st.kt; S.win = st.w;
          S.themes = st.th; invalidate();
          return { promised, delivered };
        }""")
        report.check("a theme count is what clicking that chip would give you",
                     axes["promised"] == axes["delivered"] and axes["delivered"] > 0,
                     f"the chip promised {axes['promised']}, clicking it gave {axes['delivered']}")

        # Under "Missing from en.wikipedia" every visible event already has no
        # English article, so the empty panel printed the same six names twice
        # under two different headings.
        dup = page.evaluate("""() => {
          S.kt = 1; S.lens = 'not:en'; S.cat = ''; S.themes = new Set(THEMES);
          S.win = { t0: 0, t1: 3200 }; setSelection(null); syncControls(); changed(); renderNow();
          const heads = [...document.querySelectorAll('#detail .empty strong')]
            .map(e => e.textContent.trim());
          const lists = [...document.querySelectorAll('#detail .empty ol')]
            .map(o => [...o.querySelectorAll('[data-q]')].map(b => b.dataset.q).join(','));
          S.lens = ''; syncControls(); changed(); renderNow();
          const after = [...document.querySelectorAll('#detail .empty ol')].length;
          return { heads, lists, after };
        }""")
        # Not string equality: the two lists are a top-6 and a top-5, so under
        # the lens they differ by exactly one row and still say nothing new. The
        # test is containment.
        sets = [set(l.split(",")) for l in dup["lists"] if l]
        redundant = len(sets) > 1 and any(
            a <= b or b <= a for a, b in zip(sets, sets[1:]))
        report.check("the empty panel never prints one list inside another",
                     not redundant and dup["after"] == 2,
                     f"{len(dup['lists'])} list(s) under the lens"
                     + (" and the second is a subset of the first" if redundant else "")
                     + f", {dup['after']} without it")

        # ------------------------------------- the panel, and who it announces to
        #
        # renderDetail reassigned innerHTML unconditionally from the needPanel
        # block, and needPanel is set by markAll() inside changed(), which every
        # one of setCoverage / setWindow / setSelection / a theme toggle calls.
        # So every pointermove of a rail drag destroyed and rebuilt the panel -
        # the exact gesture the README sells - and #detail was the aria-live
        # region while it happened.
        panel = page.evaluate("""() => {
          const el = document.getElementById('detail'), say = document.getElementById('say');
          const ih = Object.getOwnPropertyDescriptor(Element.prototype, 'innerHTML');
          const tc = Object.getOwnPropertyDescriptor(Node.prototype, 'textContent');
          let writes = 0, says = 0;
          Object.defineProperty(el, 'innerHTML', { configurable: true,
            set(v) { writes++; ih.set.call(this, v); }, get() { return ih.get.call(this); } });
          Object.defineProperty(say, 'textContent', { configurable: true,
            set(v) { says++; tc.set.call(this, v); }, get() { return tc.get.call(this); } });

          const st = { kt: S.kt, w: { ...S.win }, sel: S.selection };
          S.win = { t0: 0, t1: 3200 };
          setSelection(EV.find(x => x.sl > 120).q); renderNow();
          writes = 0; says = 0;
          let steps = 0;
          for (let n = 120; n >= 40; n--) { setCoverage(n); renderNow(); steps++; }
          const scrub = { steps, writes, says };

          /* focus has to survive a rebuild: the delegated handler fires on a
             button whose subtree is then replaced, and activeElement dropped to
             <body> on every hop */
          let focusKept = null;
          const b = el.querySelector('[data-q]');
          if (b) {
            b.focus();
            const want = b.getAttribute('data-q');
            setCoverage(1); renderNow();      // forces a real rewrite
            const now = document.activeElement;
            focusKept = { want, got: now && now.getAttribute && now.getAttribute('data-q'),
                          inside: el.contains(now) };
          }
          delete el.innerHTML; delete say.textContent;
          S.kt = st.kt; S.win = st.w; setSelection(st.sel); renderNow();
          return { scrub, focusKept,
                   detailLive: el.getAttribute('aria-live'),
                   detailTab: el.getAttribute('tabindex'),
                   sayLive: say.getAttribute('aria-live'),
                   sayRole: say.getAttribute('role'),
                   tipRole: document.getElementById('tip').getAttribute('role'),
                   tipHidden: document.getElementById('tip').getAttribute('aria-hidden') };
        }""")
        sc = panel["scrub"]
        report.check("scrubbing the coverage floor does not rebuild the panel each step",
                     sc["writes"] * 3 < sc["steps"],
                     f"{sc['writes']} rebuilds across {sc['steps']} steps")
        report.check("a scrub is not announced once per step",
                     sc["says"] <= 1,
                     f"{sc['says']} announcements across {sc['steps']} steps")
        report.check("the panel is no longer the live region",
                     panel["detailLive"] is None and panel["sayLive"] == "polite"
                     and panel["sayRole"] == "status" and panel["detailTab"] == "-1",
                     f"#detail aria-live={panel['detailLive']!r}, #say={panel['sayRole']!r}/"
                     f"{panel['sayLive']!r}")
        report.check("the tooltip is not a second live region",
                     panel["tipRole"] is None and panel["tipHidden"] == "true",
                     f"#tip role={panel['tipRole']!r} aria-hidden={panel['tipHidden']!r}")
        fk = panel["focusKept"]
        if fk:
            report.check("focus survives a panel rebuild",
                         fk["got"] == fk["want"] and fk["inside"],
                         f"focus was on {fk['want']!r}, landed on {fk['got']!r}")

        # A click on a name inside the panel was setSelection and nothing else -
        # forty lines of chooseEvent bypassed and the globe left pointing wherever
        # it happened to be, so the thing just chosen could be selected, named,
        # and on the far side of the planet.
        goto = page.evaluate("""() => {
          S.kt = 1; S.win = { t0: 0, t1: T_MAX }; setSelection(null); renderNow();
          const target = q().events.find(e => Math.abs(-e.lng - S.rot.lam) > 120 && e.sl > 5);
          if (!target) return null;
          /* hide it behind the coverage floor and its own theme, the two things
             a panel click used to walk straight past */
          S.kt = target.sl + 20;
          S.themes = new Set(THEMES.filter(t => t !== target.theme));
          invalidate();
          const hiddenBefore = !q().events.some(e => e.q === target.q);
          const lam0 = S.rot.lam;
          const el = document.getElementById('detail');
          el.innerHTML = `<button class="pick" data-q="${target.q}">x</button>`;
          el.querySelector('[data-q]').click();
          return { hiddenBefore, lam0, target: target.q, flying: !!TW,
                   sel: S.selection, kt: S.kt, themeOn: S.themes.has(target.theme),
                   visible: q().events.some(e => e.q === target.q) };
        }""")
        if goto:
            report.check("a click inside the panel opens whatever is hiding its target",
                         goto["sel"] == goto["target"] and goto["visible"]
                         and goto["hiddenBefore"] and goto["themeOn"],
                         f"hidden before={goto['hiddenBefore']}, visible after={goto['visible']}, "
                         f"theme reopened={goto['themeOn']}")
            report.check("a click inside the panel flies the globe to it",
                         goto["flying"],
                         "camera tween started" if goto["flying"] else "no camera tween was started")

        # The globe is role="application" tabindex="0" and advertised arrows,
        # plus/minus and Escape. All of those worked; between them they let a
        # keyboard user look at the globe and clear a selection, and gave no way
        # to MAKE one - the primary action of the site. Search reaches any mark
        # by NAME, which is not the same as reaching the one you can see.
        # TW and the spin have to go too: a camera tween left running by an
        # earlier check keeps rewriting S.rot after the keypress, so "the mark
        # nearest the centre" is measured against a globe that has moved on.
        page.evaluate("""() => { S.kt = 40; S.themes = new Set(THEMES); S.lens = '';
          S.win = { t0: 0, t1: 3200 }; S.rot.lam = -10; S.rot.phi = 25;
          S.cat = ''; TW = null; S.spin.lam = 0; S.spin.phi = 0;
          setSelection(null); changed(); renderNow(); }""")
        page.wait_for_timeout(300)
        page.focus("#globe")
        page.keyboard.press("Enter")
        page.wait_for_timeout(250)
        entry = page.evaluate("""() => ({
          sel: S.selection,
          tip: document.getElementById('tip').classList.contains('on'),
          group: !!S.group,
          /* the mark it landed on has to be the one nearest the middle of the
             disc, not merely some mark */
          nearest: (() => {
            const e = BY_Q[S.selection]; if (!e) return false;
            let best = -1, bd = Infinity;
            for (let k = 0; k < HN; k++) {
              const dx = HX[k] - GCX, dy = HY[k] - GCY, d = dx * dx + dy * dy;
              if (d < bd) { bd = d; best = k; }
            }
            return best >= 0 && HI[best] === e.i;
          })() })""")
        report.check("Enter makes a selection from the keyboard",
                     entry["sel"] is not None and entry["nearest"],
                     f"landed on {entry['sel']!r}, nearest to the centre={entry['nearest']}")
        report.check("a keyboard selection answers with the tooltip, like a tap",
                     entry["tip"], f"tip shown={entry['tip']}")

        walk = []
        for key in ("ArrowRight", "ArrowRight", "ArrowUp", "ArrowLeft", "ArrowDown"):
            page.keyboard.press("Shift+" + key)
            page.wait_for_timeout(160)
            walk.append(page.evaluate("""() => {
              const e = BY_Q[S.selection];
              for (let k = 0; k < HN; k++) if (HI[k] === e.i)
                return { q: e.q, x: Math.round(HX[k]), y: Math.round(HY[k]) };
              return { q: e.q, x: null, y: null };
            }"""))
        report.check("shift with an arrow moves to another mark",
                     len({w["q"] for w in walk}) >= 4,
                     " -> ".join(w["q"] for w in walk))
        # each step has to go the way it was asked: the cone test is what makes
        # this navigation rather than a cycle in draw order
        dirs = [(1, 0), (1, 0), (0, -1), (-1, 0), (0, 1)]
        prev = page.evaluate("""() => { const e = BY_Q[%r];
          for (let k = 0; k < HN; k++) if (HI[k] === e.i)
            return { x: Math.round(HX[k]), y: Math.round(HY[k]) };
          return null; }""" % entry["sel"])
        wrong = []
        if prev and all(w["x"] is not None for w in walk):
            pts = [prev] + walk
            for i, (dx, dy) in enumerate(dirs):
                ax, ay = pts[i + 1]["x"] - pts[i]["x"], pts[i + 1]["y"] - pts[i]["y"]
                along, across = ax * dx + ay * dy, abs(ax * dy - ay * dx)
                if along <= 0 or across > along:
                    wrong.append(f"step {i + 1}: {ax:+d},{ay:+d}")
        report.check("every keyboard step goes the way it was asked",
                     not wrong, "; ".join(wrong) or "five steps, all inside their cone")

        lam0 = page.evaluate("S.rot.lam")
        page.keyboard.press("ArrowRight")
        page.wait_for_timeout(150)
        report.check("an unmodified arrow still turns the globe",
                     abs(page.evaluate("S.rot.lam") - lam0) > 1,
                     f"longitude {lam0:.1f} -> {page.evaluate('S.rot.lam'):.1f}")
        page.keyboard.press("Escape")
        page.wait_for_timeout(150)
        report.check("Escape clears the selection and the tooltip with it",
                     page.evaluate("S.selection") is None and
                     not page.evaluate("document.getElementById('tip').classList.contains('on')"),
                     f"selection={page.evaluate('S.selection')!r}")
        report.check("the canvas label says how to make a selection",
                     "Enter" in page.evaluate("gcv.getAttribute('aria-label')") and
                     "shift" in page.evaluate("gcv.getAttribute('aria-label')").lower(),
                     page.evaluate("gcv.getAttribute('aria-label')")[:110])
        page.evaluate("""() => { S.kt = 40; S.themes = new Set(THEMES);
          S.win = { t0: 0, t1: 3200 }; TW = null; setSelection(null); renderNow(); }""")
        page.wait_for_timeout(120)
        # ------------------------------------------------------- the guided path
        #
        # Every step has to move a CONTROL. A tour that only narrates is a page
        # of prose over a globe, and the sibling site's fly-between-points shape
        # is the wrong one here: no single event out of 38,242 is the argument.
        page.evaluate("""() => { TW = null; S.spin.lam = 0; S.spin.phi = 0;
          setSelection(null); changed(); renderNow(); }""")
        page.click("#btn-tour")
        page.wait_for_timeout(300)
        steps = []
        for i in range(5):
            steps.append(page.evaluate("""() => ({
              n: document.getElementById('tour-n').textContent,
              text: document.getElementById('tour-text').innerText.replace(/\\s+/g, ' '),
              kt: S.kt, lens: S.lens, sel: S.selection, win: [S.win.t0, S.win.t1],
              lensCtl: document.getElementById('lens').value,
              shown: q().n, rot: [Math.round(S.rot.lam), Math.round(S.rot.phi)] })"""))
            if i < 4:
                page.click("#tour-next")
                page.wait_for_timeout(1300)
        moved = sum(1 for a, b in zip(steps, steps[1:])
                    if (a["shown"], a["rot"], a["win"]) != (b["shown"], b["rot"], b["win"]))
        report.check("every step of the guided path moves a control",
                     moved == 4,
                     f"{moved} of 4 transitions changed the view; "
                     + " -> ".join(str(s["shown"]) for s in steps))
        report.check("the guided path never selects anything",
                     all(s["sel"] is None for s in steps),
                     f"selections: {[s['sel'] for s in steps]}")
        # renderLens returns early forever once dataset.built is set, so setting
        # S.lens and calling changed() leaves the <select> reading "Every
        # edition" over a filtered globe. syncControls is what writes the value.
        lens_step = next((s for s in steps if s["lens"]), None)
        report.check("the lens step moves the dropdown, not just the query",
                     lens_step is not None and lens_step["lensCtl"] == lens_step["lens"],
                     f"S.lens={lens_step['lens']!r}, <select> reads "
                     f"{lens_step['lensCtl']!r}" if lens_step else "no step set a lens")
        # The corpus is regenerated from Wikidata, so a figure written into the
        # prose would be quietly wrong by the next run. Every number the steps
        # quote has to come out of the live query.
        import re as _re
        quoted, wrong = 0, []
        for s in steps:
            # Comma-grouped only: that is what toLocaleString produces, so it
            # picks out the counts and leaves the year labels ("1175 BCE") and
            # the floor alone - those are live too, and checked by the steps
            # above rather than here.
            for m in _re.findall(r"\b(\d{1,3}(?:,\d{3})+)\b", s["text"]):
                v = int(m.replace(",", ""))
                if v == 75000:                  # the axis constant, not a count
                    continue
                quoted += 1
                if v != s["shown"] and not any(v == t["shown"] for t in steps):
                    wrong.append(f"{m} in step {s['n']}")
        report.check("the numbers in the prose come out of the live query",
                     quoted >= 3 and not wrong,
                     f"{quoted} figures quoted, mismatched: {wrong or 'none'}")
        page.click("#tour-prev")
        page.wait_for_timeout(1300)
        back_n = page.evaluate("q().n")
        back_label = page.evaluate("document.getElementById('tour-n').textContent")
        page.click("#tour-end")
        page.wait_for_timeout(200)
        closed = page.evaluate("document.getElementById('tour').hidden")
        report.check("the guided path closes and leaves the view it built",
                     closed is True and page.evaluate("q().n") == steps[3]["shown"],
                     f"hidden={closed}, {page.evaluate('q().n')} events still shown")
        # Then all the way back, not one step. 5 to 4 is the one pair that shares a
        # window and a lens, so it agreed while 4 to 3 kept the 75,000-year window
        # and 3 to 2 kept the lens, each under prose quoting the other view.
        page.click("#btn-tour")
        page.wait_for_timeout(300)
        for _ in range(4):
            page.click("#tour-next")
            page.wait_for_timeout(300)
        stale = []
        for i in (3, 2, 1, 0):
            page.click("#tour-prev")
            page.wait_for_timeout(1300)
            got = page.evaluate("""() => ({
              n: document.getElementById('tour-n').textContent,
              kt: S.kt, lens: S.lens, win: [S.win.t0, S.win.t1],
              lensCtl: document.getElementById('lens').value, shown: q().n })""")
            want = {**{k: steps[i][k] for k in got}, "n": f"{i + 1} / 5"}
            off = [f"{k} {got[k]!r} not {want[k]!r}" for k in got if got[k] != want[k]]
            if off:
                stale.append(f"step {want['n']}: " + ", ".join(off))
        page.click("#tour-end")
        page.wait_for_timeout(200)
        report.check("Back returns the guided path to the previous view",
                     back_n == steps[3]["shown"] and back_label == "4 / 5" and not stale,
                     f"{back_n} events against {steps[3]['shown']}, at step {back_label}; "
                     + ("; ".join(stale) or "every step back matches the way out"))
        page.evaluate("""() => { S.kt = 40; S.lens = ''; S.cat = ''; S.themes = new Set(THEMES);
          S.win = { t0: 0, t1: 3200 }; S.rot.lam = -10; S.rot.phi = 25; TW = null;
          S.spin.lam = 0; S.spin.phi = 0; syncControls(); setSelection(null);
          changed(); renderNow(); }""")
        page.wait_for_timeout(200)

        # 43 codes under "Who remembers it" were inert spans on the one site whose
        # whole argument is which editions carry an article.
        page.evaluate("""() => { S.kt = 1; S.win = { t0: 0, t1: T_MAX };
          const e = EV.find(x => (x.m & LANG_BIT.en) && x.sl > 20);
          setSelection(e.q); renderNow(); }""")
        page.wait_for_timeout(200)
        chips = page.evaluate("""() => {
          const e = BY_Q[S.selection];
          const links = [...document.querySelectorAll('#detail .langs a')];
          const dead = [...document.querySelectorAll('#detail .langs span.miss')];
          let have = 0;
          for (const l of LANGS) if (e.m & LANG_BIT[l]) have++;
          return { links: links.length, have, dead: dead.length,
                   href: links.length ? links[0].getAttribute('href') : '',
                   text: links.length ? links[0].textContent.trim() : '',
                   blank: links.every(a => a.rel.includes('noopener')) };
        }""")
        report.check("a carried edition is a link and a missing one is not",
                     chips["links"] == chips["have"] and chips["links"] > 0 and chips["dead"] > 0,
                     f"{chips['links']} links for {chips['have']} carried, "
                     f"{chips['dead']} struck through")
        report.check("the edition link addresses a wiki, not a language code",
                     chips["href"] == ("https://www.wikidata.org/wiki/Special:GoToLinkedPage/"
                                       + chips["text"] + "wiki/" + page.evaluate("S.selection"))
                     and chips["blank"],
                     chips["href"])
        page.evaluate("setSelection(null)")
        page.wait_for_timeout(100)

        # ------------------------------------------------------- interaction
        lam0 = page.evaluate("S.rot.lam")
        r0 = page.evaluate("window.__renders")
        cx, cy = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
        page.mouse.move(cx, cy)
        page.mouse.down()
        for i in range(1, 13):
            page.mouse.move(cx + i * 16, cy)
            page.wait_for_timeout(8)
        page.mouse.up()
        page.wait_for_timeout(80)
        report.check("dragging rotates the globe", abs(page.evaluate("S.rot.lam") - lam0) > 5,
                     f"lam {lam0:.1f} -> {page.evaluate('S.rot.lam'):.1f}")
        report.check("dragging repaints", page.evaluate("window.__renders") - r0 >= 8,
                     f"{page.evaluate('window.__renders') - r0} renders during the drag")

        z0 = page.evaluate("ZOOMF")
        page.mouse.move(cx, cy)
        page.mouse.wheel(0, -240)
        page.wait_for_timeout(120)
        report.check("wheel zooms", abs(page.evaluate("ZOOMF") - z0) > 0.01,
                     f"ZOOMF {z0:.2f} -> {page.evaluate('ZOOMF'):.2f}")

        # --------------------------------------------------------- pinch zoom
        cdp = ctx.new_cdp_session(page)

        def touch(kind, points):
            cdp.send("Input.dispatchTouchEvent", {
                "type": kind,
                "touchPoints": [{"x": x, "y": y, "id": i} for i, (x, y) in enumerate(points)]})

        page.evaluate("setZoom(1.0); S.selection = null; invalidate();")
        page.wait_for_timeout(60)
        z0 = page.evaluate("ZOOMF")
        touch("touchStart", [(cx - 60, cy), (cx + 60, cy)])
        for d in (80, 110, 150, 190):
            touch("touchMove", [(cx - d, cy), (cx + d, cy)])
            page.wait_for_timeout(16)
        touch("touchEnd", [(cx + 190, cy)])
        touch("touchEnd", [])
        page.wait_for_timeout(120)
        z1 = page.evaluate("ZOOMF")
        report.check("two fingers zoom the globe", z1 > z0 * 1.5, f"ZOOMF {z0:.2f} -> {z1:.2f}")
        report.check("a pinch does not leave a stuck pointer",
                     page.evaluate("PTRS.size === 0 && pinch === null"),
                     f"PTRS.size={page.evaluate('PTRS.size')}")
        report.check("a pinch is not read as a click", page.evaluate("S.selection") is None,
                     f"selection={page.evaluate('S.selection')!r}")

        # A cancelled pinch must not strand the gesture. Android cancels a
        # stationary finger when long-press takes over; iOS cancels one on palm
        # rejection. pointercancel used to null the pinch and stop, leaving the
        # surviving finger with no drag origin and the grabbing cursor stuck on.
        touch("touchStart", [(cx - 60, cy), (cx + 60, cy)])
        touch("touchMove", [(cx - 120, cy), (cx + 120, cy)])
        page.wait_for_timeout(20)
        touch("touchCancel", [])
        page.wait_for_timeout(80)
        report.check("a cancelled pinch leaves no stranded state",
                     page.evaluate("PTRS.size === 0 && pinch === null && gDrag === null"),
                     f"PTRS.size={page.evaluate('PTRS.size')} "
                     f"gDrag={page.evaluate('gDrag !== null')}")
        report.check("a cancelled pinch releases the grabbing cursor",
                     not page.evaluate("document.getElementById('globe').classList.contains('dragging')"))

        # Back to a normal zoom, and pick the marker nearest the middle of the
        # canvas rather than whichever happened to be drawn first: the corner
        # overlays are real elements and a click landing on one never reaches
        # the globe at all.
        page.evaluate("setZoom(0.86); renderNow();")
        page.wait_for_timeout(150)
        picked = page.evaluate("""() => {
          let best = -1, bd = 1e18;
          for (let k = 0; k < HN; k++) {
            const dx = HX[k] - GW / 2, dy = HY[k] - GH / 2;
            const d = dx * dx + dy * dy;
            if (d < bd && HX[k] > 130 && HY[k] > 90 && HX[k] < GW - 130 && HY[k] < GH - 40) {
              bd = d; best = k;
            }
          }
          return best < 0 ? null : { id: EV[HI[best]].q, x: HX[best], y: HY[best] };
        }""")
        if report.check("markers have hit targets", picked is not None):
            page.mouse.click(box["x"] + picked["x"], box["y"] + picked["y"])
            page.wait_for_timeout(200)
            report.check("clicking a marker selects it", page.evaluate("S.selection") is not None,
                         f"selection={page.evaluate('S.selection')!r}")
            txt = page.evaluate("document.getElementById('detail').innerText || ''")
            report.check("the detail panel fills in", len(txt) > 40, f"{len(txt)} chars")

            # The tip is up to 250px wide and CSS centres it on the marker, so
            # writing the marker's x straight into `left` put half of it outside
            # .stage - which is overflow:hidden - for anything near an edge.
            # Drive it to the corners rather than trusting wherever the picked
            # marker happened to be - the marker above is deliberately chosen
            # near the middle, which is the one place this cannot fail.
            escaped = page.evaluate("""() => {
              const el = document.getElementById('tip');
              const stage = document.getElementById('stage');
              const out = [];
              for (const [x, y] of [[2, 2], [GW - 2, 2], [2, GH - 2], [GW - 2, GH - 2],
                                    [GW / 2, 4], [GW / 2, GH / 2]]) {
                showTip({ id: EV[0].q, x, y, n: 1 });
                const t = el.getBoundingClientRect(), s = stage.getBoundingClientRect();
                if (t.left < s.left - 1 || t.right > s.right + 1 ||
                    t.top < s.top - 1 || t.bottom > s.bottom + 1)
                  out.push(`${Math.round(x)},${Math.round(y)} -> ` +
                           `[${Math.round(t.left)},${Math.round(t.top)},` +
                           `${Math.round(t.right)},${Math.round(t.bottom)}]`);
              }
              el.classList.remove('on');
              return out;
            }""")
            report.check("the tooltip stays inside the stage at every edge",
                         not escaped, "; ".join(escaped[:3]) or "all six anchors fit")

            # A tap is the only thing a phone can do to a marker, and it produced
            # nothing: the tip is driven by hover, which a finger never fires,
            # and the detail panel is 156px below the fold on a narrow layout
            # and does not move when the selection changes.
            page.evaluate("S.selection = null; document.getElementById('tip').classList.remove('on'); invalidate(); renderNow();")
            page.wait_for_timeout(80)
            tx, ty = box["x"] + picked["x"], box["y"] + picked["y"]
            touch("touchStart", [(tx, ty)])
            touch("touchEnd", [])
            page.wait_for_timeout(200)
            report.check("a tap on a marker answers with the tooltip",
                         page.evaluate("document.getElementById('tip').classList.contains('on')")
                         and page.evaluate("S.selection") is not None,
                         f"selection={page.evaluate('S.selection')!r}")

        # Where markers overlap, the one you can see is the one painted last -
        # both draw paths run back to front. Taking the nearest centre instead
        # selected the marker underneath in 1,938 of 1,954 overlapping cases.
        front = page.evaluate("""() => {
          S.cluster = false; S.kt = 25; invalidate(); drawEvents();
          let tested = 0, ok = 0;
          for (let a = 0; a < HN && tested < 300; a++)
            for (let b = a + 1; b < Math.min(HN, a + 60); b++) {
              const d = Math.hypot(HX[a] - HX[b], HY[a] - HY[b]);
              if (!(d > 0.5 && d < Math.min(HR[a], HR[b]) * 0.6)) continue;
              const mx = (HX[a] + HX[b]) / 2, my = (HY[a] + HY[b]) / 2;
              let want = -1;
              for (let k = HN - 1; k >= 0; k--) {
                const r = HR[k], ax = HX[k] - mx, ay = HY[k] - my;
                if (ax * ax + ay * ay < r * r) { want = k; break; }
              }
              const got = hitTest(mx, my);
              tested++;
              if (want >= 0 && got && got.i === HI[want]) ok++;
              if (tested >= 300) break;
            }
          return { tested, ok };
        }""")
        if front["tested"]:
            report.check("a click takes the marker on top, not the nearest",
                         front["ok"] == front["tested"],
                         f"{front['ok']}/{front['tested']} overlapping pairs")

        # The tooltip says "+94 more here" and the click used to resolve to one
        # member and drop the rest. These check that the promise is now kept and
        # that it is kept ACCURATELY: the panel's total has to be the same number
        # the tooltip printed, and the members have to be the cell's own.
        #
        # The count is verified twice, on purpose. Once against GN, which is what
        # the tooltip reads. Once against a recount that compares the two cell
        # indices as a PAIR rather than through the packed `*4093 + y` key that
        # groupMembers uses - so a key collision between two distant cells, the
        # one failure mode the packing can have, shows up as a disagreement
        # instead of as two clusters quietly merged.
        # A known view, because the checks above leave the lens, the floor and
        # the window wherever they finished - and with those pinned somewhere
        # narrow there is no cluster on screen to open at all.
        page.evaluate("S.lens=''; S.kt=40; S.themes=new Set(THEMES); S.cluster=true;"
                      " S.win.t0=0; S.win.t1=3200; S.rot.lam=-10; S.rot.phi=25;"
                      " ZOOMF=0.86; applyZoom(); syncControls(); changed(); renderNow();")
        page.wait_for_timeout(250)
        big = page.evaluate("""() => {
          let k = -1, n = 0;
          for (let j = 0; j < NG; j++)
            if (GN[j] > n && GX[j] > 90 && GY[j] > 90 && GX[j] < GW - 90 && GY[j] < GH - 90)
              { n = GN[j]; k = j; }
          return k < 0 ? null : { k, n, x: GX[k], y: GY[k] };
        }""")
        if report.check("the globe has a cluster to open", bool(big) and big["n"] > 3,
                        f"largest on-screen cluster holds {big['n'] if big else 0}"):
            page.mouse.click(box["x"] + big["x"], box["y"] + big["y"])
            page.wait_for_timeout(250)
            grp = page.evaluate("""() => {
              if (!S.group) return null;
              const sel = BY_Q[S.selection];
              /* the clicked cell, addressed as a pair of indices rather than
                 through the packed key */
              let cx = 0, cy = 0, found = false;
              for (let j = 0; j < PM; j++) if (PI[j] === sel.i) {
                cx = Math.floor(PX[j] / CELL); cy = Math.floor(PY[j] / CELL); found = true; break;
              }
              let recount = 0;
              if (found) for (let j = 0; j < PM; j++)
                if (Math.floor(PX[j] / CELL) === cx && Math.floor(PY[j] / CELL) === cy) recount++;
              const at = new Map();
              for (let j = 0; j < PM; j++) at.set(PI[j], j);
              let tipN = 0, mx = 0, my = 0;
              for (let j = 0; j < NG; j++) if (GI[j] === sel.i) { tipN = GN[j]; mx = GX[j]; my = GY[j]; break; }
              /* how far each listed member actually is from the mark it is filed under */
              let worst = 0;
              for (const i of S.group.ids) {
                const j = at.get(i);
                if (j === undefined) { worst = 1e9; break; }
                worst = Math.max(worst, Math.abs(PX[j] - mx), Math.abs(PY[j] - my));
              }
              return { found, total: S.group.total, recount, tipN, worst, cell: CELL,
                       listed: document.querySelectorAll('#detail [data-here]').length,
                       ids: S.group.ids.length,
                       uniq: new Set(S.group.ids).size,
                       hasSelf: S.group.ids.includes(sel.i) };
            }""")
            if report.check("clicking a cluster recovers what is in it", grp is not None,
                            "S.group was not set"):
                report.check("the panel lists the cell the tooltip counted",
                             grp["total"] == grp["tipN"],
                             f"panel {grp['total']}, tooltip +{grp['tipN'] - 1} more")
                report.check("cluster membership survives the packed cell key",
                             grp["found"] and grp["total"] == grp["recount"],
                             f"{grp['total']} by key, {grp['recount']} by index pair")
                report.check("every listed member really is under that mark",
                             grp["worst"] <= grp["cell"],
                             f"furthest {grp['worst']:.1f}px, cell {grp['cell']:.1f}px")
                report.check("the list names each member once, and includes the mark itself",
                             grp["uniq"] == grp["ids"] and grp["hasSelf"],
                             f"{grp['uniq']} of {grp['ids']} distinct, self listed={grp['hasSelf']}")
                report.check("every member but the selected one is offered as a link",
                             grp["listed"] == grp["ids"] - 1,
                             f"{grp['listed']} links for {grp['ids']} members")
                # Screen-space membership describes ONE projection. Rotating
                # invalidates it, and rotation deliberately does not repaint the
                # panel - so the list has to be dropped rather than left standing
                # as a claim about a view that is no longer on screen.
                page.focus("#globe")
                page.keyboard.press("ArrowRight")
                page.wait_for_timeout(200)
                report.check("turning the globe drops the membership list",
                             page.evaluate("S.group") is None and
                             page.evaluate("document.querySelectorAll('#detail [data-here]').length") == 0,
                             f"S.group={page.evaluate('S.group')!r}")
            page.evaluate("setSelection(null)")
            page.wait_for_timeout(120)

        # pointerdown fires for every button, so a right-click used to be a
        # gesture: on the rail it set the coverage floor, measured jumping from
        # 40 to 3 while the context menu opened over the top.
        page.evaluate("setZoom(0.86); S.cluster = true; S.rot.lam = -10; S.spin.lam = 0; setCoverage(40); renderNow();")
        page.wait_for_timeout(80)
        lam0 = page.evaluate("S.rot.lam")
        kt0 = page.evaluate("S.kt")
        rb = page.evaluate("(() => { const r = document.getElementById('railcv')"
                           ".getBoundingClientRect(); return {x: r.left, y: r.top,"
                           " w: r.width, h: r.height}; })()")
        page.mouse.move(box["x"] + 200, box["y"] + 200)
        page.mouse.down(button="right")
        page.mouse.move(box["x"] + 320, box["y"] + 200, steps=5)
        page.mouse.up(button="right")
        page.mouse.move(rb["x"] + rb["w"] / 2, rb["y"] + rb["h"] * 0.8)
        page.mouse.down(button="right")
        page.mouse.up(button="right")
        page.wait_for_timeout(150)
        report.check("a secondary button drives nothing",
                     abs(page.evaluate("S.rot.lam") - lam0) < 1 and page.evaluate("S.kt") == kt0,
                     f"lam {lam0:.1f} -> {page.evaluate('S.rot.lam'):.1f}, "
                     f"floor {kt0} -> {page.evaluate('S.kt')}")
        # ...and the primary one still does.
        page.mouse.move(box["x"] + 200, box["y"] + 200)
        page.mouse.down()
        page.mouse.move(box["x"] + 320, box["y"] + 200, steps=5)
        page.mouse.up()
        page.wait_for_timeout(150)
        report.check("the primary button still drags", abs(page.evaluate("S.rot.lam") - lam0) > 1,
                     f"lam {lam0:.1f} -> {page.evaluate('S.rot.lam'):.1f}")

        # queryEvents reuses one index buffer and one events array across calls
        # instead of allocating 153 KB a query. Nothing may hold a result across
        # an invalidate(); this is the check that says so if something starts to.
        reuse = page.evaluate("""() => {
          const before = { kt: S.kt, t0: S.win.t0, t1: S.win.t1 };
          S.kt = 1; S.win.t0 = 0; S.win.t1 = T_MAX; invalidate();
          const a = q(), an = a.n, first = a.idx[0], ev0 = a.events[0];
          S.kt = 200; invalidate();
          const b = q();
          const shrank = b.n < an;
          S.kt = 1; invalidate();
          const c = q();
          const restored = c.n === an && c.idx[0] === first && c.events[0] === ev0;
          S.kt = before.kt; S.win.t0 = before.t0; S.win.t1 = before.t1; invalidate();
          return { shrank, restored, n: an };
        }""")
        report.check("re-querying the same state gives the same answer",
                     reuse["shrank"] and reuse["restored"],
                     f"{reuse['n']} events, unchanged across two intervening queries")

        # Four events in the corpus are carried by no Wikipedia edition anywhere,
        # and a floor of 1 excluded every one of them from every view the site
        # could produce - so the header advertised 38,242 events of which 38,238
        # were reachable. The floor goes to zero now, and "Show all" means all.
        allcov = page.evaluate("""() => {
          setWindow(0, T_MAX); S.themes = new Set(THEMES); S.lens = '';
          document.getElementById('btn-allcov').click();
          invalidate();
          const shown = q().n;
          let zero = 0;
          for (let i = 0; i < NEV; i++) if (EVSL[i] === 0) zero++;
          // and the survivor curve the rail draws has to agree with the query
          let disagree = 0;
          for (const k of [0, 1, 2, 3, 10, 40]) {
            setCoverage(k); invalidate();
            if (q().n !== survivorsAt(k)) disagree++;
          }
          setCoverage(0); invalidate();
          return { shown, total: NEV, zero, disagree, floor: S.kt };
        }""")
        report.check("\"Show all\" reaches every event in the corpus",
                     allcov["shown"] == allcov["total"] and allcov["floor"] == 0,
                     f"{allcov['shown']:,} of {allcov['total']:,}, "
                     f"{allcov['zero']} carried by no edition")
        report.check("the rail's survivor curve matches the query at every floor",
                     allcov["disagree"] == 0, f"{allcov['disagree']} floors disagree")

        # Choosing a search result opens whatever is hiding it. It could not open
        # a floor of 1 for an event with a coverage of 0: the result was selected,
        # flown to, and shown in the panel with nothing on the globe.
        reach = page.evaluate("""() => {
          setCoverage(40); invalidate();
          let i = -1;
          for (let k = 0; k < NEV; k++) if (EVSL[k] === 0) { i = k; break; }
          if (i < 0) return null;
          chooseEvent(i); TW = null; invalidate();
          return { name: EV[i].n, floor: S.kt, inQuery: q().events.includes(EV[i]),
                   selected: S.selection === EV[i].q };
        }""")
        if reach:
            report.check("choosing a result always opens what is hiding it",
                         reach["inQuery"] and reach["selected"],
                         f"{reach['name']!r} at floor {reach['floor']}")

        # The time axis is a focusable role="slider" and answered no key at all -
        # worse than not being focusable, because it advertises an affordance it
        # does not have. The rail beside it has handled six keys all along.
        kb = page.evaluate("""() => {
          const key = k => ccv.dispatchEvent(
            new KeyboardEvent('keydown', {key: k, bubbles: true, cancelable: true}));
          const span = () => S.win.t1 - S.win.t0;
          const out = {};
          setWindow(500, 3500); drawChron(); const t1 = S.win.t1;
          key('ArrowRight'); drawChron(); out.right = S.win.t1 < t1;
          setWindow(500, 3500); drawChron(); const t1b = S.win.t1;
          key('ArrowLeft'); drawChron(); out.left = S.win.t1 > t1b;
          setWindow(0, 3200); drawChron(); const s0 = span();
          key('ArrowUp'); drawChron(); out.zoomIn = span() < s0;
          setWindow(0, 3200); drawChron(); const s1 = span();
          key('ArrowDown'); drawChron(); out.zoomOut = span() > s1;
          setWindow(0, 3200); key('Home'); out.home = S.win.t1 >= T_MAX * 0.99;
          setWindow(0, 3200); key('End'); out.end = S.win.t1 < 200;
          setWindow(0, 3200); drawChron();
          return out;
        }""")
        report.check("the time axis answers the keyboard",
                     all(kb.values()),
                     ", ".join(k for k, v in kb.items() if not v) or
                     "pan, zoom, Home and End all respond")

        # aria-valuenow alone is a bare number in a unit nothing on screen uses.
        vt = page.evaluate("""() => {
          setCoverage(40); setWindow(0, 3200); invalidate(); renderNow();
          return { rail: rcv.getAttribute('aria-valuetext'),
                   chron: ccv.getAttribute('aria-valuetext') };
        }""")
        report.check("both sliders announce their value in words",
                     bool(vt["rail"]) and bool(vt["chron"]) and
                     any(c.isalpha() for c in vt["rail"] or "") and
                     any(c.isalpha() for c in vt["chron"] or ""),
                     f"rail {vt['rail']!r}, axis {vt['chron']!r}")

        # The label placer avoids other labels and the canvas edges. It knew
        # nothing about the two panels drawn on top of the globe, so it put names
        # under them - 28 across 36 rotations at the default view, "Saint
        # Petersburg" and "Great Wall of China" among them.
        lab = page.evaluate("""() => {
          const real = gx.fillText.bind(gx);
          const seen = [];
          gx.fillText = function (t, x, y) { seen.push({t: String(t), x, y, f: gx.font}); return real(t, x, y); };
          const base = gcv.getBoundingClientRect();
          const rects = ['.stage-tl', '.stage-tr'].map(sel => {
            const el = document.querySelector(sel); if (!el) return null;
            const r = el.getBoundingClientRect();
            return {l: r.left - base.left, t: r.top - base.top,
                    r: r.right - base.left, b: r.bottom - base.top};
          }).filter(Boolean);
          setCoverage(40); setWindow(0, 3200); S.cluster = true;
          let over = 0, drawn = 0, first = null;
          for (let lam = -180; lam < 180; lam += 45) for (const phi of [-40, 0, 40]) {
            S.rot.lam = lam; S.rot.phi = phi; invalidate(); needGlobe = true;
            seen.length = 0; renderNow();
            for (const s of seen) {
              if (!/xt-cond/.test(s.f) || /600 9px/.test(s.f)) continue;
              drawn++;
              const w = gx.measureText(s.t).width;
              const box = {l: s.x - 2, t: s.y - 10, r: s.x + w + 2, b: s.y + 3};
              for (const o of rects)
                if (box.l < o.r && box.r > o.l && box.t < o.b && box.b > o.t) {
                  over++; if (!first) first = s.t;
                }
            }
          }
          gx.fillText = real;
          S.rot.lam = -10; S.rot.phi = 25; invalidate(); needGlobe = true; renderNow();
          return {over, drawn, first};
        }""")
        # `drawn` guards the assertion: zero overlaps because nothing was drawn
        # is not a pass, and that is exactly what a throw inside drawEvents looks
        # like from out here.
        report.check("no globe label is drawn under the stage overlays",
                     lab["over"] == 0 and lab["drawn"] > 100,
                     f"{lab['drawn']} labels drawn, {lab['over']} under an overlay"
                     + (f" (e.g. {lab['first']!r})" if lab["first"] else ""))

        # The tick ladder is 1, 2, 5 times a power of ten - right for a window
        # spanning orders of magnitude, and empty for a narrow one containing
        # none of its rungs. [74,000, 75,000] and [11,990, 12,010] each drew a
        # time axis with no labels at all. And once labelled, one decimal was
        # not enough to tell 12,000 from 12,005: two ticks, one text.
        ticks = page.evaluate("""() => {
          const real = cx2.fillText.bind(cx2);
          const seen = [];
          cx2.fillText = function (t, x, y) { seen.push({t: String(t), f: cx2.font}); return real(t, x, y); };
          const blank = [], dup = [];
          for (const [a, b] of [[0, 20], [0, 130], [0, 3200], [0, 12000], [0, T_MAX],
                                [74000, 75000], [11990, 12010], [500, 560],
                                [30000, 31000], [2000, 2400], [6000, 6020]]) {
            setWindow(a, b); invalidate(); seen.length = 0; drawChron();
            const lab = seen.filter(s => /xt-mono/.test(s.f) && /9[.]5px/.test(s.f)).map(s => s.t);
            if (!lab.length) blank.push(`${a}-${b}`);
            if (new Set(lab).size !== lab.length) dup.push(`${a}-${b}: ${lab.join(' ')}`);
          }
          cx2.fillText = real;
          setWindow(0, 3200); invalidate();
          return {blank, dup};
        }""")
        report.check("every window labels its time axis",
                     not ticks["blank"],
                     ("blank at " + ", ".join(ticks["blank"])) if ticks["blank"] else "all labelled")
        report.check("no two ticks carry the same label",
                     not ticks["dup"], "; ".join(ticks["dup"][:2]) or "all distinct")

        # The bar and the number above it measure different things: e.sl counts
        # every Wikipedia edition, the bar and the codes are over the top 32. The
        # Pyramid of Menkaure read "45 language editions" over a bar at 100%.
        bar = page.evaluate("""() => {
          setCoverage(0); setWindow(0, T_MAX); invalidate();
          let best = 0;
          for (let i = 0; i < NEV; i++) if (EVSL[i] > EVSL[best]) best = i;
          S.selection = EV[best].q; renderDetail();
          const note = document.querySelector('#detail .barnote');
          const num = document.querySelector('#detail .sect .num');
          const one = (() => { for (let i = 0; i < NEV; i++) if (EVSL[i] === 1) return i; return -1; })();
          let singular = null;
          if (one >= 0) {
            S.selection = EV[one].q; renderDetail();
            singular = (document.querySelector('#detail .sect .num') || {}).textContent;
          }
          S.selection = null; renderDetail();
          return { note: note && note.textContent.trim(),
                   num: num && num.textContent.trim(), singular: singular && singular.trim() };
        }""")
        report.check("the coverage bar says what it is a fraction of",
                     bool(bar["note"]) and "of the" in (bar["note"] or ""),
                     f"{bar['num']!r} over {bar['note']!r}")
        if bar["singular"]:
            report.check("a single edition is not \"1 language editions\"",
                         "1 language editions" not in bar["singular"], repr(bar["singular"]))

        # pointermove fires per pixel. The tip rebuilt its innerHTML and
        # re-measured its width on every one - a DOM parse and a forced layout
        # sixty times a second for a tip whose text never changed - and the drag
        # branch read the canvas box it never uses.
        churn = page.evaluate("""() => {
          let rects = 0, writes = 0, measures = 0;
          const realRect = Element.prototype.getBoundingClientRect;
          Element.prototype.getBoundingClientRect = function () { rects++; return realRect.call(this); };
          const tip = document.getElementById('tip');
          const ih = Object.getOwnPropertyDescriptor(Element.prototype, 'innerHTML');
          Object.defineProperty(tip, 'innerHTML', {
            set(v) { writes++; ih.set.call(this, v); }, get() { return ih.get.call(this); },
            configurable: true });
          const ow = Object.getOwnPropertyDescriptor(HTMLElement.prototype, 'offsetWidth');
          Object.defineProperty(tip, 'offsetWidth',
            { get() { measures++; return ow.get.call(this); }, configurable: true });

          /* The first target with a big enough radius is not good enough: hit
             targets are appended in DRAW order, so index 0 is at the back, and
             anything painted over it wins the frontmost test. Jittering a pixel
             inside it then lands on a different marker and the tip rebuilds -
             correctly. Pick one that hitTest agrees is the marker on top at its
             own centre, so this measures churn and not overlap. */
          let k = -1;
          for (let i = HN - 1; i >= 0; i--) {
            if (HR[i] <= 10) continue;
            const h = hitTest(HX[i], HY[i]);
            if (!h || h.i !== HI[i] || h.n !== HC[i]) continue;
            let clear = true;
            for (const [dx, dy] of [[-1, -1], [1, 1], [1, -1], [-1, 1]]) {
              const j = hitTest(HX[i] + dx, HY[i] + dy);
              if (!j || j.i !== HI[i]) { clear = false; break; }
            }
            if (clear) { k = i; break; }
          }
          const out = { found: k >= 0 };
          if (k >= 0) {
            const box = realRect.call(gcv);
            writes = 0; measures = 0;
            for (let i = 0; i < 30; i++)
              gcv.dispatchEvent(new PointerEvent('pointermove', {
                clientX: box.left + HX[k] + (i % 3) - 1, clientY: box.top + HY[k] + ((i >> 1) % 3) - 1,
                bubbles: true, pointerId: 1, pointerType: 'mouse' }));
            out.hoverWrites = writes; out.hoverMeasures = measures;
          }
          rects = 0;
          gcv.dispatchEvent(new PointerEvent('pointerdown', {clientX: 600, clientY: 400,
            bubbles: true, pointerId: 2, pointerType: 'mouse', isPrimary: true, button: 0}));
          for (let i = 0; i < 30; i++)
            gcv.dispatchEvent(new PointerEvent('pointermove',
              {clientX: 600 + i, clientY: 400, bubbles: true, pointerId: 2, pointerType: 'mouse'}));
          gcv.dispatchEvent(new PointerEvent('pointerup', {clientX: 630, clientY: 400,
            bubbles: true, pointerId: 2, pointerType: 'mouse'}));
          out.dragRects = rects;
          Element.prototype.getBoundingClientRect = realRect;
          delete tip.innerHTML; delete tip.offsetWidth;
          S.spin.lam = 0; S.spin.phi = 0;
          return out;
        }""")
        if churn.get("found"):
            report.check("holding still over one marker does not rebuild the tip",
                         churn["hoverWrites"] <= 2 and churn["hoverMeasures"] <= 2,
                         f"{churn['hoverWrites']} rebuilds and "
                         f"{churn['hoverMeasures']} measures across 30 moves")
        report.check("dragging forces no layout it does not use",
                     churn["dragRects"] == 0,
                     f"{churn['dragRects']} getBoundingClientRect across 30 drag moves")

        # ------------------------------------------------------------ search
        if page.evaluate("!!document.getElementById('search')"):
            page.fill("#search", "Pompeii")
            page.wait_for_timeout(260)
            n = page.evaluate("document.getElementById('results').children.length")
            report.check("search returns results", n > 0, f"{n} hits for 'Pompeii'")
            if n:
                page.evaluate("document.getElementById('results').children[0].click()")
                page.wait_for_timeout(700)
                report.check("choosing a result selects it",
                             page.evaluate("S.selection") is not None,
                             f"selection={page.evaluate('S.selection')!r}")

        # Zoom-to-cursor holds until the requested span drops under the 20-year
        # floor. setWindow then rebuilt the window as [t0, t0 + 20] - keeping
        # the left edge and letting the right one run - so every further scroll
        # panned instead of doing nothing: 68 years of drift over 52 steps.
        floor = page.evaluate("""() => {
          setWindow(0, 3200); drawChron();
          const ax = CW * 0.5, wins = [];
          for (let i = 0; i < 80; i++) {
            const s = SCALE || chronScale(), tp = Math.max(0, s.t(ax));
            const k = Math.max((S.win.t1 - S.win.t0) / 46, 1e-9);
            const up = Math.asinh(tp / k), u0 = Math.asinh(S.win.t0 / k),
                  u1 = Math.asinh(S.win.t1 / k);
            setWindow(Math.max(0, k * Math.sinh(up + (u0 - up) * 0.862)),
                      Math.min(T_MAX, k * Math.sinh(up + (u1 - up) * 0.862)));
            drawChron();
            wins.push([S.win.t0, S.win.t1]);
          }
          const at = wins.filter(w => Math.abs(w[1] - w[0] - MIN_SPAN) < 1e-6);
          return { n: at.length,
                   slide: at.length < 2 ? 0 : Math.abs(at[at.length - 1][0] - at[0][0]) };
        }""")
        report.check("zooming past the floor does not pan the window",
                     floor["n"] > 5 and floor["slide"] < 8,
                     f"{floor['slide']:.1f} years over {floor['n']} steps at the floor")
        page.evaluate("setWindow(0, 3200);")

        # One walk keeps the top ten and counts every match; the total has to be
        # the real one, not an estimate, because the UI prints it.
        srch = page.evaluate("""() => {
          const out = {};
          for (const s of ['an', 'the', 'york']) {
            const hits = searchEvents(s, 10);
            let brute = 0;
            for (let i = 0; i < NEV; i++) if (NAME_LC[i].indexOf(s) >= 0) brute++;
            out[s] = { total: SEARCH_TOTAL, brute, top: hits.length ? EV[hits[0].i].n : null,
                       ordered: hits.every((h, k) => k === 0 ||
                         hits[k - 1].rank > h.rank ||
                         (hits[k - 1].rank === h.rank && hits[k - 1].sl >= h.sl)) };
          }
          return out;
        }""")
        report.check("search counts every match exactly",
                     all(v["total"] == v["brute"] for v in srch.values()),
                     ", ".join(f"{k} {v['total']}/{v['brute']}" for k, v in srch.items()))
        report.check("search ranks prefix over word-start over coverage",
                     all(v["ordered"] for v in srch.values()) and srch["york"]["top"] == "York",
                     f"top hit for 'york' is {srch['york']['top']!r}")

        # Language codes and theme keys come from the corpus, which comes from
        # Wikidata, and they used to go into innerHTML raw. A dbname is [a-z0-9_]
        # in practice, so this was never exploitable - but it is a third party's
        # data in a file where every other interpolation is escaped, and a code
        # of `x"><img ...>` put a live element into the lens and the panel.
        inject = page.evaluate("""() => {
          const PAY = 'x"><img src=x onerror="window.__XSS=1">';
          const out = {};
          const l0 = LANGS[0]; LANGS[0] = PAY; LANG_BIT[PAY] = LANG_BIT[l0];
          const sel = document.getElementById('lens');
          sel.dataset.built = ''; renderLens();
          const keep = S.selection;
          S.selection = EV[0].q; renderDetail();
          out.lang = !!document.querySelector('#lens img, #detail img');
          LANGS[0] = l0; delete LANG_BIT[PAY]; sel.dataset.built = ''; renderLens();
          const t0 = THEMES[0]; THEMES[0] = PAY; S.themes.add(PAY); CSSV[PAY] = '#fff';
          renderThemes();
          out.theme = !!document.querySelector('#themes img');
          THEMES[0] = t0; S.themes.delete(PAY); renderThemes();
          const n0 = EV[0].n; EV[0].n = PAY; S.selection = EV[0].q; renderDetail();
          out.name = !!document.querySelector('#detail img');
          EV[0].n = n0; S.selection = keep; invalidate(); renderDetail();
          out.flag = !!window.__XSS;
          return out;
        }""")
        report.check("corpus strings cannot inject markup",
                     not any(inject.values()),
                     ", ".join(f"{k} leaked" for k, v in inject.items() if v) or
                     "lens, themes, names and the panel all escape")

        # A render that throws is caught so the loop survives it, and the canvas
        # keeps its last good frame - so from out here nothing changes. Injecting
        # a failure into drawEvents mid-session escaped nothing to window.onerror,
        # left __BOOT_OK true, and left 1,997 distinct colours on the globe. The
        # page counts render failures now; this is the check that reads the count.
        live = page.evaluate("""() => {
          let seed = 999;
          const rnd = () => (seed = (seed * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff;
          const pick = a => a[(rnd() * a.length) | 0];
          const colours = () => {
            const c = document.createElement('canvas'); c.width = 80; c.height = 80;
            const x = c.getContext('2d', {willReadFrequently: true});
            x.drawImage(gcv, 0, 0, gcv.width, gcv.height, 0, 0, 80, 80);
            const d = x.getImageData(0, 0, 80, 80).data, s = new Set();
            for (let i = 0; i < d.length; i += 4) s.add((d[i] << 16) | (d[i+1] << 8) | d[i+2]);
            return s.size;
          };
          const before = window.__RENDER_ERRS;
          const acts = [
            () => { S.rot.lam += rnd() * 120 - 60; needGlobe = true; },
            () => setZoom(ZMIN + rnd() * (ZMAX - ZMIN)),
            () => setCoverage((rnd() * 300) | 0),
            () => setWindow(0, 20 + rnd() * (T_MAX - 20)),
            () => { S.cluster = !S.cluster; needGlobe = true; },
            () => { S.basemap = S.basemap === 'chart' ? 'satellite' : 'chart';
                    SURF.key = ''; needGlobe = true; },
            () => { S.showPlates = !S.showPlates; needGlobe = true; },
            () => { S.lens = pick(['', 'not:en', 'only:zh']); },
          ];
          let minCol = Infinity;
          for (let i = 0; i < 120; i++) {
            pick(acts)(); invalidate(); needGlobe = true; renderNow();
            if (i % 10 === 0) minCol = Math.min(minCol, colours());
          }
          S.basemap = 'satellite'; setZoom(0.86); setCoverage(40);
          setWindow(0, 3200); S.lens = ''; S.cluster = true; S.showPlates = false;
          invalidate(); needGlobe = true; renderNow();
          return { errs: window.__RENDER_ERRS - before, minCol,
                   first: window.__RENDER_ERR };
        }""")
        report.check("120 view states render without a caught failure",
                     live["errs"] == 0,
                     f"{live['errs']} render failures"
                     + (f": {str(live['first'])[:70]}" if live["first"] else ""))
        report.check("the globe stays drawn across every view state",
                     live["minCol"] > 40, f"fewest colours seen: {live['minCol']}")

        # The hidden count under the time axis used to blame one number on
        # "coverage, theme or lens". The query counts each gate; the readout
        # must print them, and they must partition the headline exactly.
        parts = page.evaluate("""() => {
          location.hash = '#c=40&l=not:en&th=conflict.disaster&ct=cathedral';
          readHash(); renderLens(); syncControls(); applyZoom(); changed(); renderNow();
          const F = q();
          const el = document.getElementById('rd-drop');
          // one gate prints "N hidden, all <gate>"; several print each with a count
          const gb = [...el.querySelectorAll('.gate b')];
          const nums = gb.length ? gb.map(b => +b.textContent.replace(/,/g, ''))
                     : (el.querySelector('.gate') ? [F.inWindow - F.n] : []);
          const head = +(el.querySelector('b') || {}).textContent.replace(/,/g, '');
          const out = { head, nums, text: el.innerText, hidden: F.inWindow - F.n,
            gates: [F.belowCoverage, F.lensDropped, F.themeDropped, F.catDropped] };
          location.hash = ''; readHash(); renderLens(); syncControls(); applyZoom(); changed(); renderNow();
          return out;
        }""")
        report.check("the four drop gates partition the hidden count",
                     sum(parts["gates"]) == parts["hidden"] and parts["head"] == parts["hidden"],
                     json.dumps(parts["gates"]) + f" = {parts['hidden']}")
        # Only the gates that removed something are named - at a floor of 40
        # with en.wikipedia excluded, nothing in Conflict or Disaster survives
        # to be theme-dropped, so "switched off" must NOT appear there.
        labels = ["editions", "en.wikipedia", "switched off", "athedral"]
        named = [l for l, g in zip(labels, parts["gates"]) if g > 0]
        silent = [l for l, g in zip(labels, parts["gates"]) if g == 0]
        report.check("the readout names every gate that hid something, with its count",
                     parts["nums"] == [g for g in parts["gates"] if g > 0]
                     and all(l in parts["text"] for l in named)
                     and not any(l in parts["text"] for l in silent),
                     parts["text"][:140])

        # Text drawn over the stage must not follow the theme's ink: the stage
        # gradient is near-black in both themes, and in light mode --chalk-dim
        # measured 2.53:1 against it, on the line explaining the coverage axis.
        contrast = page.evaluate("""() => {
          const root = document.documentElement;
          const had = root.getAttribute('data-theme');
          root.setAttribute('data-theme', 'light');
          const px = c => c.match(/[\\d.]+/g).slice(0, 3).map(Number);
          const lum = v => { const a = v.map(x => { x /= 255;
            return x <= 0.03928 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4); });
            return 0.2126 * a[0] + 0.7152 * a[1] + 0.0722 * a[2]; };
          const bg = [10, 18, 32];                       // the stage gradient's light end
          const out = {};
          for (const sel of ['#hd-sub', '.stage-tl .headline']) {
            const el = document.querySelector(sel);
            if (!el) continue;
            const L1 = lum(px(getComputedStyle(el).color)), L2 = lum(bg);
            out[sel] = +(((Math.max(L1, L2) + 0.05) / (Math.min(L1, L2) + 0.05))).toFixed(2);
          }
          if (had) root.setAttribute('data-theme', had); else root.removeAttribute('data-theme');
          readPalette(); SURF.key = ''; markAll(); renderNow();
          return out;
        }""")
        worst = min(contrast.values()) if contrast else 0
        report.check("stage overlay text clears AA in light mode", worst >= 4.5,
                     ", ".join(f"{k} {v}:1" for k, v in contrast.items()))

        # :focus-visible paints outside the border box, #globe fills .stage and
        # .stage is overflow:hidden - so the ring was clipped away entirely, on a
        # role="application" element that takes arrow keys.
        # :focus-visible only matches keyboard-initiated focus, so the resolved
        # style of a scripted focus() says nothing. Read the rule itself.
        ring = page.evaluate("""() => {
          let offset = null;
          for (const sheet of document.styleSheets) {
            let rules; try { rules = sheet.cssRules; } catch (_) { continue; }
            for (const r of rules)
              if (r.selectorText && /#globe:focus-visible/.test(r.selectorText))
                offset = r.style.outlineOffset;
          }
          return {offset, clipped:
            getComputedStyle(document.getElementById('stage')).overflow === 'hidden' &&
            gcv.clientWidth >= document.getElementById('stage').clientWidth};
        }""")
        report.check("the globe's focus ring is drawn inside the canvas",
                     not ring["clipped"] or
                     (ring["offset"] and parseable_negative(ring["offset"])),
                     f"#globe:focus-visible outline-offset {ring['offset']!r}"
                     f" in an overflow:hidden stage")

        # The stage overlays must not sit on top of each other.
        #
        # There is already a check that no globe LABEL is drawn under these two
        # panels. Nothing checked the panels against each other, and they
        # collided: .stage-tr is shrink-to-fit anchored right, .stage-tl is
        # anchored left and asks for 62% of the stage, so below about 690px of
        # stage the headline sits behind the button row. At 390px it was
        # completely hidden. Twenty waves of checks missed it; a screenshot did
        # not, which is why the sweep is over widths rather than one viewport.
        overlays = page.evaluate("""() => {
          const box = el => { const q = el.getBoundingClientRect();
            return {l: q.left, t: q.top, r: q.right, b: q.bottom}; };
          const tl = box(document.querySelector('.stage-tl'));
          const tr = box(document.querySelector('.stage-tr'));
          const st = box(document.getElementById('stage'));
          const rh = document.querySelector('.rail-head .lbl');
          return {overlap: tl.l < tr.r && tl.r > tr.l && tl.t < tr.b && tl.b > tr.t,
                  inside: tl.l >= st.l - 1 && tl.r <= st.r + 1 &&
                          tl.t >= st.t - 1 && tl.b <= st.b + 1,
                  headingClipped: rh.scrollWidth > rh.clientWidth + 1,
                  headingW: rh.scrollWidth, boxW: rh.clientWidth,
                  stageW: Math.round(st.r - st.l)};
        }""")
        widths = [(390, 844), (700, 900), (1000, 900), (1100, 900), (1440, 900)]
        bad, clipped, unreachable = [], [], []
        for w, h in widths:
            page.set_viewport_size({"width": w, "height": h})
            page.wait_for_timeout(320)
            o = page.evaluate("""() => {
              const box = el => { const q = el.getBoundingClientRect();
                return {l: q.left, t: q.top, r: q.right, b: q.bottom}; };
              const tl = box(document.querySelector('.stage-tl'));
              const tr = box(document.querySelector('.stage-tr'));
              const st = box(document.getElementById('stage'));
              const rh = document.querySelector('.rail-head .lbl');
              return {overlap: tl.l < tr.r && tl.r > tr.l && tl.t < tr.b && tl.b > tr.t,
                      inside: tl.l >= st.l - 1 && tl.r <= st.r + 1 &&
                              tl.t >= st.t - 1 && tl.b <= st.b + 1,
                      clipped: rh.scrollWidth > rh.clientWidth + 1,
                      hw: rh.scrollWidth, bw: rh.clientWidth,
                      /* A shrink-to-fit row anchored right does not clip when it
                         runs out of room - it runs off the LEFT edge, inside
                         .stage's overflow:hidden, where nothing can reach it.
                         Five buttons need 365px and a 390px stage has 274. */
                      offLeft: [...document.querySelectorAll('.stage-tr .iconbtn')]
                        .filter(b => b.getBoundingClientRect().left < st.l - 1)
                        .map(b => b.textContent.trim()),
                      scrolls: (() => { const r = document.querySelector('.stage-tr');
                        return r.scrollWidth > r.clientWidth + 1; })(),
                      stageW: Math.round(st.r - st.l)};
            }""")
            if o["overlap"] or not o["inside"]:
                bad.append(f"{w}px (stage {o['stageW']})")
            if o["clipped"]:
                clipped.append(f"{w}px: {o['hw']}/{o['bw']}px")
            if o["offLeft"]:
                unreachable.append(f"{w}px: {', '.join(o['offLeft'])}")
        page.set_viewport_size({"width": 1280, "height": 800})
        page.wait_for_timeout(400)
        report.check("the stage overlays never sit on top of each other",
                     not bad,
                     "collide at " + ", ".join(bad) if bad
                     else f"clear at {len(widths)} widths, stage 298 to 988px")
        report.check("no stage button runs off the edge it cannot be scrolled to",
                     not unreachable,
                     "; ".join(unreachable) or
                     "five buttons, all reachable from 390 to 1440px")
        report.check("the rail heading is never clipped mid-word",
                     not clipped,
                     "; ".join(clipped) or "fits at every rail width")

        # ------------------------------------------------------- the fuzz
        # A deterministic random walk over every control there is, checking the
        # invariants after every 25 steps. This is what found the unguarded
        # setPointerCapture on the rail and the time axis: it throws for a
        # pointer that is not active, the call sat above the assignment, and the
        # handler died before rDrag or cDrag was ever set - so the gesture did
        # not happen and an uncaught error landed on the page. Seeded, so a
        # failure is reproducible.
        page_errors.clear()
        fuzz = page.evaluate("""() => {
          let seed = 12345;
          const rnd = () => (seed = (seed * 1103515245 + 12345) & 0x7fffffff) / 0x7fffffff;
          const pick = a => a[(rnd() * a.length) | 0];
          const box = gcv.getBoundingClientRect();
          const rb = rcv.getBoundingClientRect(), cb = ccv.getBoundingClientRect();
          const ptr = (el, kind, x, y, id) => el.dispatchEvent(new PointerEvent(kind,
            {clientX: x, clientY: y, bubbles: true, pointerId: id, pointerType: 'mouse',
             isPrimary: true, button: 0}));
          const key = (el, k) => el.dispatchEvent(
            new KeyboardEvent('keydown', {key: k, bubbles: true, cancelable: true}));
          const bad = [];
          const check = what => {
            const p = [];
            for (const v of [S.kt, S.win.t0, S.win.t1, S.rot.lam, S.rot.phi, ZOOMF, GR, GW, GH])
              if (!isFinite(v)) p.push('non-finite');
            if (!(S.kt >= 0 && S.kt <= MAX_SL)) p.push('kt ' + S.kt);
            if (!(S.win.t0 >= 0 && S.win.t1 <= T_MAX && S.win.t1 > S.win.t0))
              p.push('window ' + S.win.t0 + '..' + S.win.t1);
            if (!(ZOOMF >= ZMIN && ZOOMF <= ZMAX)) p.push('zoom ' + ZOOMF);
            if (!(S.rot.phi >= -89 && S.rot.phi <= 89)) p.push('phi ' + S.rot.phi);
            if (!S.themes.size) p.push('no themes');
            if (S.selection !== null &&
                !Object.prototype.hasOwnProperty.call(BY_Q, S.selection)) p.push('bad selection');
            if (PTRS.size > 3) p.push('leaked pointers ' + PTRS.size);
            const F = q();
            if (F.idx.length !== F.n || F.events.length !== F.n) p.push('query inconsistent');
            if (p.length) bad.push(what + ': ' + p.join(', '));
          };
          const acts = [
            () => { const x = box.left + rnd() * box.width, y = box.top + rnd() * box.height;
                    ptr(gcv, 'pointerdown', x, y, 1);
                    for (let i = 0; i < 3; i++) ptr(gcv, 'pointermove', x + rnd() * 60 - 30, y, 1);
                    ptr(gcv, 'pointerup', x, y, 1); },
            () => ptr(gcv, 'pointermove', box.left + rnd() * box.width, box.top + rnd() * box.height, 9),
            () => gcv.dispatchEvent(new WheelEvent('wheel',
                    {deltaY: rnd() > 0.5 ? 120 : -120, bubbles: true, cancelable: true})),
            () => { const y = rb.top + rnd() * rb.height;
                    ptr(rcv, 'pointerdown', rb.left + 10, y, 2);
                    ptr(rcv, 'pointermove', rb.left + 10, y + rnd() * 40 - 20, 2);
                    ptr(rcv, 'pointerup', rb.left + 10, y, 2); },
            () => { const x = cb.left + rnd() * cb.width;
                    ptr(ccv, 'pointerdown', x, cb.top + 10, 3);
                    ptr(ccv, 'pointermove', x + rnd() * 120 - 60, cb.top + 10, 3);
                    ptr(ccv, 'pointerup', x, cb.top + 10, 3); },
            () => ccv.dispatchEvent(new WheelEvent('wheel',
                    {deltaY: rnd() > 0.5 ? 120 : -120, bubbles: true, cancelable: true})),
            () => key(ccv, pick(['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'Home', 'End'])),
            () => key(rcv, pick(['ArrowUp', 'ArrowDown', 'Home', 'End'])),
            () => key(gcv, pick(['ArrowLeft', 'ArrowRight', '+', '-', 'Escape'])),
            () => pick(['btn-cluster', 'btn-basemap', 'btn-plates', 'btn-allcov'])
                    && document.getElementById(pick(['btn-cluster', 'btn-basemap',
                         'btn-plates', 'btn-allcov'])).click(),
            () => pick([...document.querySelectorAll('#presets button')]).click(),
            () => { const c = pick([...document.querySelectorAll('#themes .theme')]); if (c) c.click(); },
            () => { const sel = document.getElementById('lens');
                    sel.value = pick([...sel.options]).value;
                    sel.dispatchEvent(new Event('change', {bubbles: true})); },
            () => chooseEvent((rnd() * NEV) | 0),
            () => setSelection(rnd() > 0.5 ? EV[(rnd() * NEV) | 0].q : null),
          ];
          for (let i = 0; i < 600; i++) {
            try { pick(acts)(); } catch (e) { bad.push('step ' + i + ' threw: ' + e); }
            if (i % 25 === 0) {
              try { renderNow(); } catch (e) { bad.push('render threw: ' + e); }
              check('step ' + i);
            }
          }
          renderNow(); check('final');
          return {steps: 600, bad: bad.slice(0, 4), count: bad.length};
        }""")
        report.check("600 random interactions break no invariant",
                     fuzz["count"] == 0, "; ".join(fuzz["bad"]) or "state stayed valid throughout")
        report.check("600 random interactions raise no uncaught error",
                     not page_errors, " | ".join(page_errors[:2]))

        # reset to something sane for the checks that follow
        page.evaluate("location.hash = ''; readHash(); syncControls(); applyZoom(); changed(); renderNow();")
        page.wait_for_timeout(200)
        page_errors.clear()

        # A finger's first instinct on a narrow layout is to swipe up and read on.
        # All three canvases took touch-action:none, so a 250px upward swipe took
        # the latitude from 12 to -89 with scrollY still 0 - the top of the first
        # screen refused to scroll and rewrote the view instead. Two halves: the
        # stylesheet hands vertical gestures back to the browser under a coarse
        # pointer, and the handler stays out of the way while a gesture still
        # looks vertical, because the moves before the browser decides still
        # arrive here. The gesture is driven as synthetic PointerEvents rather
        # than through the touchscreen, so it reaches the handler with exactly
        # the pointerType it keys on and without the browser consuming it first.
        rule = page.evaluate("""() => {
          for (const sheet of document.styleSheets) {
            let rules; try { rules = sheet.cssRules; } catch (_) { continue; }
            for (const r of rules) {
              if (r.media && /coarse/.test(r.conditionText || r.media.mediaText))
                for (const inner of r.cssRules || [])
                  if (/#globe/.test(inner.selectorText || ''))
                    return {sel: inner.selectorText, touchAction: inner.style.touchAction};
            }
          }
          return null;
        }""")
        report.check("a coarse pointer gets the page's vertical gestures back",
                     bool(rule) and rule["touchAction"] == "pan-y",
                     f"{rule['sel']} -> touch-action: {rule['touchAction']}" if rule
                     else "no coarse-pointer rule for #globe")

        drag = page.evaluate("""() => {
          const box = gcv.getBoundingClientRect();
          const go = (path, type) => {
            S.rot.phi = 12; S.rot.lam = -10; S.spin.lam = 0; S.spin.phi = 0;
            gcv.dispatchEvent(new PointerEvent('pointerdown', {clientX: box.left + path[0][0],
              clientY: box.top + path[0][1], bubbles: true, pointerId: 40,
              pointerType: type, isPrimary: true, button: 0}));
            for (const [x, y] of path.slice(1))
              gcv.dispatchEvent(new PointerEvent('pointermove', {clientX: box.left + x,
                clientY: box.top + y, bubbles: true, pointerId: 40, pointerType: type}));
            gcv.dispatchEvent(new PointerEvent('pointerup', {clientX: box.left + path[path.length-1][0],
              clientY: box.top + path[path.length-1][1], bubbles: true, pointerId: 40,
              pointerType: type}));
            S.spin.lam = 0; S.spin.phi = 0;
            return {phi: S.rot.phi, lam: S.rot.lam};
          };
          const down = [[200,120],[200,150],[200,180],[200,210],[200,240],[200,270]];
          const across = [[120,200],[160,200],[200,200],[240,200],[280,200],[320,200]];
          return {touchVertical: go(down, 'touch'), touchHorizontal: go(across, 'touch'),
                  mouseVertical: go(down, 'mouse')};
        }""")
        tv, th, mv = drag["touchVertical"], drag["touchHorizontal"], drag["mouseVertical"]
        report.check("a vertical swipe leaves the globe where it was",
                     abs(tv["phi"] - 12) < 0.5 and abs(tv["lam"] + 10) < 0.5,
                     f"latitude 12 -> {tv['phi']:.1f}, longitude -10 -> {tv['lam']:.1f}")
        report.check("a horizontal drag still turns the globe",
                     abs(th["lam"] + 10) > 3,
                     f"longitude -10 -> {th['lam']:.1f}")
        report.check("a mouse drag is unaffected by the touch guard",
                     abs(mv["phi"] - 12) > 3,
                     f"latitude 12 -> {mv['phi']:.1f}")

        # Flying to a search result while the stage is scrolled out of view
        # animates the camera where nobody can see it.
        page.set_viewport_size({"width": 390, "height": 844})
        page.wait_for_timeout(500)
        page.evaluate("window.scrollTo(0, 500);")
        page.wait_for_timeout(200)
        scrolled = page.evaluate("Math.round(document.getElementById('stage').getBoundingClientRect().top)")
        page.evaluate("chooseEvent(0)")
        page.wait_for_timeout(900)
        back = page.evaluate("({top: Math.round(document.getElementById('stage')"
                             ".getBoundingClientRect().top), sel: S.selection})")
        report.check("choosing a result brings the globe into view first",
                     scrolled < -50 and back["top"] > -8 and back["sel"] is not None,
                     f"stage top {scrolled}px before, {back['top']}px after")

        page.set_viewport_size({"width": 1280, "height": 800})
        page.wait_for_timeout(400)
        page.evaluate("location.hash=''; readHash(); syncControls(); applyZoom(); changed(); renderNow();")
        page.wait_for_timeout(200)
        page_errors.clear()

        # -------------------------------------------------------- URL state
        if page.evaluate("typeof writeHash === 'function'"):
            page.evaluate("setCoverage(12); S.rot.lam = 123; S.rot.phi = -33; writeHash(true);")
            page.wait_for_timeout(120)
            h = page.evaluate("location.hash")
            report.check("URL hash carries the view", len(h) > 8, h[:90])
            # about:blank first, deliberately. Navigating to a URL that differs
            # only in its hash is a SAME-DOCUMENT navigation: the browser fires
            # hashchange and never reloads, so the page under test would be the
            # one already running and the check would pass without proving
            # anything. This is the flow a stranger opening a shared link gets.
            page.goto("about:blank")
            page.goto(url.split("#")[0] + h, wait_until="load", timeout=60000)
            page.wait_for_timeout(1500)
            back = page.evaluate("({kt: S.kt, lam: Math.round(S.rot.lam), phi: Math.round(S.rot.phi)})")
            report.check("a shared URL restores the view",
                         back["kt"] == 12 and abs(back["lam"] - 123) <= 1 and abs(back["phi"] + 33) <= 1,
                         json.dumps(back))
            report.check("no errors after restoring from a URL", not page_errors,
                         " | ".join(page_errors[:2]))


        # Object.prototype keys are truthy in a plain-object map, so #s=constructor
        # put a function into S.selection and #l=only:constructor emptied the globe
        # while the lens dropdown still read "Every edition".
        page.goto("about:blank")
        page.goto(url.split("#")[0] + "#s=constructor&l=only:constructor&th=toString",
                  wait_until="load", timeout=60000)
        page.wait_for_timeout(1200)
        report.check("a hostile hash cannot poison the view",
                     page.evaluate("S.selection") is None and page.evaluate("S.lens") == ""
                     and page.evaluate("S.themes.size") == 6
                     and page.evaluate("window.__BOOT_OK") is True,
                     f"selection={page.evaluate('S.selection')!r} lens={page.evaluate('S.lens')!r}")
        report.check("a hostile hash raises no errors", not page_errors, " | ".join(page_errors[:2]))

        # The coverage refresh recomputes the top-32 vocabulary from frequency,
        # so a shared #l=only:xx link is only durable if the lens resolves the
        # CODE rather than a bit position. It does - LANG_BIT is keyed by name -
        # but the refresh that moved `ja` from index 13 to 12 is exactly when
        # you want that checked rather than assumed.
        page.goto("about:blank")
        page.goto(url.split("#")[0] + "#c=1&t=0_75000&l=only:ja",
                  wait_until="load", timeout=60000)
        page.wait_for_timeout(1200)
        lens = page.evaluate("""() => {
          const at = LANGS.indexOf('ja');
          const bit = 1 << at;
          const F = q();
          let wrong = 0;
          for (const e of F.events) if (!(e.m & bit)) wrong++;
          return { lens: S.lens, at, n: F.n, wrong,
                   ctl: document.getElementById('lens').value,
                   byName: LANG_BIT.ja === bit };
        }""")
        report.check("a shared language lens resolves by edition code, not bit position",
                     lens["lens"] == "only:ja" and lens["byName"] and lens["wrong"] == 0
                     and lens["n"] > 0 and lens["ctl"] == "only:ja",
                     f"ja is bit {lens['at']} today; {lens['n']:,} events shown, "
                     f"{lens['wrong']} of them without it")

        browser.close()


def fine_pointer(url, headed, report):
    """The mouse. The main run asks for touch so the pinch handler can be driven,
    and Chromium answers `pointer: coarse` to everything for the whole session -
    so without this the fine-pointer branch of the cluster cell floor would never
    execute in the gate at all.

    Same viewport as a phone on purpose: that is where the two floors differ.
    GR is 128 there, so GR * 0.055 is 7 and the floor is the only thing deciding
    the cell."""
    from playwright.sync_api import sync_playwright

    amb = """() => {
      let ambiguous = 0;
      for (let k = 0; k < HN; k++) {
        let hits = 0;
        for (let j = 0; j < HN; j++) {
          const dx = HX[j] - HX[k], dy = HY[j] - HY[k];
          if (dx * dx + dy * dy < HR[j] * HR[j]) hits++;
        }
        if (hits > 1) ambiguous++;
      }
      return { coarse: COARSE.matches, cell: CELL, ambiguous, targets: HN };
    }"""
    out = {}
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=not headed)
        for name, touch in (("fine", False), ("coarse", True)):
            ctx = browser.new_context(viewport={"width": 390, "height": 844},
                                      device_scale_factor=2, has_touch=touch)
            page = ctx.new_page()
            page.goto(url, wait_until="load", timeout=60000)
            page.wait_for_function("window.__BOOT_OK === true", timeout=30000)
            page.wait_for_timeout(500)
            out[name] = page.evaluate(amb)
            if touch:
                # A tap on a marker: the whole detail panel is the third grid row
                # under a 46vh stage, measured at y=1011 on an 844px viewport, and
                # it does not move when the selection changes. The one thing a
                # phone visitor can do to a marker had its answer off-screen.
                pos = page.evaluate("""() => {
                  const r = gcv.getBoundingClientRect();
                  for (let i = HN - 1; i >= 0; i--)
                    if (HX[i] > 60 && HY[i] > 60 && HX[i] < GW - 60 && HY[i] < GH - 60)
                      return { x: r.left + HX[i], y: r.top + HY[i] };
                  return null;
                }""")
                before = page.evaluate(
                    "Math.round(document.getElementById('detail').getBoundingClientRect().top)")
                if pos:
                    page.touchscreen.tap(pos["x"], pos["y"])
                    page.wait_for_timeout(900)
                after = page.evaluate("""() => ({
                  sel: S.selection,
                  top: Math.round(document.getElementById('detail').getBoundingClientRect().top),
                  vh: window.innerHeight })""")
                report.check("a tap on a marker brings the answer into view",
                             bool(pos) and after["sel"] is not None
                             and after["top"] < after["vh"] * 0.75 < before,
                             f"the panel was at y={before}, and after the tap at "
                             f"y={after['top']} in a {after['vh']}px viewport")
                # ...and clearing a selection must not scroll: missing a marker
                # should not be punished with a jump to "Nothing selected".
                page.evaluate("window.scrollTo(0, 0)")
                page.wait_for_timeout(300)
                page.evaluate("setSelection(null)")
                page.wait_for_timeout(500)
                report.check("clearing a selection does not scroll the page",
                             page.evaluate("Math.round(window.scrollY)") == 0,
                             f"scrollY={page.evaluate('Math.round(window.scrollY)')}")

                # ------------------------ every control under a finger is 24px
                # WCAG 2.5.8: a target is at least 24x24 CSS px unless it is
                # inline in a sentence or has that much clear space around it.
                # The theme chips were 23px tall and stacked with no gap, the
                # category tag on a selected event 20px, and the language codes
                # - 32 of them, 3px apart, each a link to an edition - 16px.
                # Measured, not assumed: the boxes the phone actually lays out.
                page.evaluate("setSelection(EV[0].q)")
                page.wait_for_timeout(300)
                small = page.evaluate("""() => {
                  const sel = '#themes .theme, .dt-head button.tag, .langs a, .langs span.miss, .nearby button, #btn-unpin';
                  const bad = [];
                  for (const el of document.querySelectorAll(sel)) {
                    const r = el.getBoundingClientRect();
                    if (r.width > 0 && r.height > 0 && (r.width < 24 || r.height < 24))
                      bad.push((el.id || el.className || el.tagName) + ' ' + Math.round(r.width) + 'x' + Math.round(r.height));
                  }
                  return bad;
                }""")
                report.check("every chip, tag and language code is a 24px target under a finger",
                             small == [], (", ".join(small[:6]) + (" ..." if len(small) > 6 else "")) or "all at least 24x24")
                page.evaluate("setSelection(null)")
            ctx.close()
        browser.close()

    f, c = out["fine"], out["coarse"]
    report.check("the cluster cell floor follows the pointer",
                 f["coarse"] is False and c["coarse"] is True
                 and f["cell"] == 15 and c["cell"] > f["cell"],
                 f"mouse {f['cell']}px, finger {c['cell']}px, on the same 390px globe")
    # A 15px cell under a 44px finger means most taps sit inside more than one
    # hit circle at once, and a bigger hit radius grows the same ambiguity it is
    # meant to fix - so the cell is what moves.
    fr = f["ambiguous"] / max(1, f["targets"])
    cr = c["ambiguous"] / max(1, c["targets"])
    report.check("a finger-sized cell leaves fewer marks a tap cannot tell apart",
                 cr < fr * 0.75,
                 f"{f['ambiguous']}/{f['targets']} of the mouse's marks are ambiguous "
                 f"({fr:.0%}), against {c['ambiguous']}/{c['targets']} of the finger's ({cr:.0%})")


# The artifact variant, wrapped the way a host wraps it.
#
# build.py emits two documents and this gate only ever loaded one. artifact.html
# is the body-only form - the one that actually gets published - and it differs
# from index.html in exactly the place a boot failure hides: build.py strips the
# meta tags out of its head with a regex, and nothing checked what was left. The
# note in the README about the sibling site losing a whole build to a boot
# failure nothing detected is about precisely this shape of gap, and it was open
# on one of the two outputs.
#
# The wrapper is written beside the built files rather than into them, and it is
# gitignored; --artifact builds it and tests that instead of index.html.
ARTIFACT_WRAPPER = "artifact-wrapped.html"


def wrap_artifact():
    src = os.path.join(ROOT, "artifact.html")
    if not os.path.exists(src):
        sys.exit("FATAL: artifact.html not found - run tools/build.py first")
    with open(src, encoding="utf-8") as f:
        body = f.read()
    out = os.path.join(ROOT, ARTIFACT_WRAPPER)
    with open(out, "w", encoding="utf-8") as f:
        f.write('<!doctype html>\n<html lang="en">\n<head>\n'
                '<meta charset="utf-8" />\n'
                '<meta name="viewport" content="width=device-width, initial-scale=1" />\n'
                '</head>\n<body>\n' + body + '\n</body>\n</html>\n')
    return ARTIFACT_WRAPPER


def parseable_negative(css_len):
    """True when a CSS length string is a negative number of pixels."""
    try:
        return float(str(css_len).replace("px", "").strip()) < 0
    except ValueError:
        return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default=None)
    ap.add_argument("--headed", action="store_true")
    ap.add_argument("--artifact", action="store_true",
                    help="test artifact.html wrapped in a host document, not index.html")
    a = ap.parse_args()

    httpd = None
    if a.url:
        url = a.url
    elif a.artifact:
        page = wrap_artifact()
        httpd, base = serve(ROOT)
        url = base + page
    else:
        if not os.path.exists(os.path.join(ROOT, "index.html")):
            sys.exit("FATAL: index.html not found - run tools/build.py first")
        httpd, base = serve(ROOT)
        url = base + "index.html"

    print(f"smoke test: {url}")
    report = Report()
    try:
        run(url, a.headed, report)
        fine_pointer(url, a.headed, report)
    finally:
        if httpd:
            httpd.shutdown()

    bad = report.failures
    print(f"\n{len(report.rows) - len(bad)}/{len(report.rows)} checks passed")
    if bad:
        print("\nFAILED:")
        for _, name, detail in bad:
            print(f"  {name}   {detail}")
        sys.exit(1)


if __name__ == "__main__":
    main()
