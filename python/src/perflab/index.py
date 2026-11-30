"""<campaigns>/index.html: every campaign and every run of `perflab run` (<runs>), newest first, and a live timeline of
the running fork. A campaign shows a summary and its cells (score, cycles, instructions, flags), links to each cell's
flame graphs (dashed until rendered) and timeline, its differential flame graphs, notes (<campaign>/NOTES.md) and
findings (<campaigns>/FINDINGS.md); a run its benchmark, parameters, JVM, status, scores, and links to its timeline,
logs and flame graphs. Graphs and timelines open in a lightbox over the page (ui.py). `perflab ab` rebuilds it around
each cell, `perflab run` at its start and end, and the page refreshes itself.

  perflab index [<campaigns-dir> [<runs-dir>]]
"""
import collections, glob, hashlib, html, json, math, os, re, subprocess, sys, time

from . import ab, branchview, config, jmh, kperf, loadgate, metrics, regraph, runinfo, specs, testbed, timeline, ui

root = None  # the directory of the page being built: its links are relative to it
CAMPAIGNS = None
HOME = None  # the page being built, for the pages it renders to link back to
esc = html.escape
rel = lambda f: esc(os.path.relpath(f, root))


def link(path, label, lb=None, title=None):
    """A small button linking `path`; with `lb` (`<group>|<label>`, or a label alone) it opens in the lightbox, among
    the other such links of its `[data-lb-group]`. Dashed until the file exists."""
    if not os.path.exists(path):
        return f'<span class="btn pending" title="not written yet (flame graphs: perflab regraph)">{esc(label)}</span>'
    attrs = (f' data-lb="{esc(lb)}"' if lb else "") + (f' title="{esc(title)}"' if title else "")
    return f'<a class="btn" href="{rel(path)}"{attrs}>{esc(label)}</a>'


def table(heads, rows, cls="t"):
    """heads: [(html, numeric)]; rows: [(tr attributes, [cell html])], or with a third element, html for a full-width
    row beneath (a cell's graphs). Columns empty in every row are left out."""
    keep = [i for i in range(len(heads)) if any(r[1][i] for r in rows)]
    n = lambda i: ' class="n"' if heads[i][1] else ""
    def tr(attrs, cells, detail=""):
        main = f"<tr{attrs}{' class=\"has-sub\"' if detail else ''}>" + "".join(f"<td{n(i)}>{cells[i]}</td>" for i in keep) + "</tr>"
        return main + (f'<tr class="sub"{attrs}><td colspan="{len(keep)}">{detail}</td></tr>' if detail else "")
    return (f'<div class="scroll"><table class="{cls}"><tr>' + "".join(f"<th{n(i)}>{heads[i][0]}</th>" for i in keep) + "</tr>"
            + "".join(tr(*r) for r in rows) + "</table></div>")


unit, num, si, size = ui.unit, ui.num, ui.si, ui.size


def flame_graphs(cell):
    """Buttons for an async-profiler cell's or run's flame graphs, a row per event, a button per kind (dashed until rendered)."""
    if not (os.path.exists(os.path.join(cell, "profile.txt")) and open(os.path.join(cell, "profile.txt")).read().startswith("async")):
        return ""
    jfr = (glob.glob(os.path.join(cell, "**", "*.jfr"), recursive=True) or [None])[0]
    events = regraph.events_of(cell)
    if not jfr and events:
        # a published copy leaves the recording out: find it by its first event's bench graph, <jfr stem>-<label>.html
        g = (glob.glob(os.path.join(cell, "**", f"*-{events[0][0]}.html"), recursive=True) or [None])[0]
        jfr = g and g[:-len(f"-{events[0][0]}.html")] + ".jfr"
    if not jfr:
        return ""
    rows = []
    for label, _ in events:
        ev = label.removeprefix("hw-")
        ks = "".join(graph_link(regraph.graph_path(jfr, label, k), k, ev) for k in regraph.kinds())
        rows.append(f'<span class="ev" title="{esc(regraph.EVENT_HELP.get(ev, ev))}">{esc(ev)}</span><span class="btns">{ks}</span>')
    return f'<div class="graphs">{"".join(rows)}</div>'


def graph_link(path, kind, event):
    """A flame graph's button, with its total (samples, or event counts for PMU events) once it is rendered."""
    n = runinfo.graph_samples(path) if os.path.exists(path) else None
    if n is None:
        return link(path, regraph.kind_label(kind), f"{event}|{kind}", regraph.KIND_HELP.get(kind))
    title = f"{regraph.KIND_HELP.get(kind, kind)} Total: {n:,} (samples, or event counts for PMU events)."
    return (f'<a class="btn{" empty" if n == 0 else ""}" href="{rel(path)}" data-lb="{esc(event)}|{esc(kind)}" title="{esc(title)}">'
            f'{esc(regraph.kind_label(kind))} <span class="k">{si(n) if n else 0}</span></a>')


def timeline_link(d):
    return link(os.path.join(d, "timeline.html"), "timeline", "timeline", "Each fork from JVM start to exit: iterations, GC pauses, counters")


def o11y_links(d):
    """Buttons for what every cell records besides its timeline (doc/observability.md), those it has: plain files, so
    outside the lightbox."""
    files = [("safepoint.log", "safepoints", "-Xlog:safepoint: each safepoint, how long threads took to reach it and how long it held them"),
             *[(os.path.basename(f), "JIT events", "JitProfiler: every compilation and deoptimization of the fork (epoch ms, kind, tier, OSR, compile ms, method)")
               for f in sorted(glob.glob(os.path.join(d, "jit-events-*.tsv")))],
             ("os.json", "os", "osprobe over the measured iterations: CPU by core tier and thread group, wait for a core, clock, energy"),
             ("os.jsonl", "os samples", "osprobe's raw samples of the fork, every half second")]
    return "".join(link(os.path.join(d, n), label, None, title) for n, label, title in files if os.path.exists(os.path.join(d, n)))


CELL_HEADS = [("{corpus}", False), ("variant", False), ("{unit}", True), ("cycles/op", True), ("instructions/op", True),
              ("alloc/op", True), ("flags", False), ("finished", False)]


def cell_row(spec, corpus, variant, cell):
    """((tr attributes, cells), when, corpus, data) of a campaign cell, or None before it has started; data is None while
    it runs, else (variant, score, cycles, instructions, spec version, alloc, secondary metrics, unit, result, cell)."""
    res_f = os.path.join(cell, "result.json")
    if not os.path.exists(res_f):
        return None
    n = os.path.basename(cell)
    # a paired cell is one fork alternating the variants
    name = f"fork {esc(n)}" if variant == "paired" else f"{esc(variant)} #{esc(n)}"
    attrs = f' data-corpus="{esc(corpus)}" data-lb-group="{esc(f"{spec} · {corpus} · {variant} #{n}")}"'
    other = testbed.foreign(cell)
    if other:  # another machine's: listed, never counted
        badge = (f'<span class="badge interrupted" title="It ran on testbed {esc(other)}, not the campaign\'s '
                 f'({esc(testbed.of_campaign(testbed.campaign_of_cell(cell)))}): it counts for nothing, and `perflab ab run` '
                 f'runs it again">testbed {esc(other)}</span>')
        return ((f'{attrs} data-profiled="0"', [esc(corpus), name, badge] + [""] * 5, ""), os.path.getmtime(res_f), corpus, None)
    try:
        r = json.load(open(res_f))[0]
        p = r["primaryMetric"]
    except (OSError, ValueError, IndexError, KeyError):
        # JMH writes result.json when the fork ends, so an empty or partial one is the running cell's, or an interrupted run's
        running = ab.is_running(cell) or remote_is_running(cell)
        left = running and (remote_left(cell) if remote_is_running(cell) else running_left(cell, _corpus_args(cell)))
        badge = (f'<span class="badge running">running{f" · {eta_text(left)} left" if left else ""}</span>' if running else
                 '<span class="badge interrupted" title="Its run stopped before JMH wrote a result: `perflab ab run` runs it again">interrupted</span>')
        when = time.time() if running else max(os.path.getmtime(os.path.join(cell, f)) for f in os.listdir(cell))
        mark = ' data-running="1"' if running else ""
        return ((f'{mark}{attrs} data-profiled="0"', [esc(corpus), name, badge]
                 + [""] * 5, f'<div class="cellg"><span class="btns">{timeline_link(cell)}</span></div>' if os.path.exists(os.path.join(cell, "timeline.html")) else ""),
                when, corpus, None)
    m = r.get("secondaryMetrics", {})
    cyc = m.get("xctrace.CORE_ACTIVE_CYCLE", {}).get("score")
    ins = m.get("xctrace.INST_ALL", {}).get("score")
    alloc = m.get("gc.alloc.rate.norm", {}).get("score")
    # a paired cell's -prof gc mixes its variants, so show each variant's own
    paired_alloc = [(k.removeprefix("paired.alloc."), x["score"]) for k, x in m.items()
                    if k.startswith("paired.alloc.") and ".delta%" not in k]
    alloc_html = ("".join(f'<span class="pv">{esc(v)} <b>{size(x) or 0}</b></span>' for v, x in paired_alloc) if paired_alloc else size(alloc))
    scalac = r.get("params", {}).get("scalacOptions", "")
    pattern = re.compile(config.get().get("index", "flags"))
    flags = " ".join([a for a in r["jvmArgs"] if pattern.search(a) and not a.startswith("-Dperflab.")] + ([scalac] if scalac else []))
    graphs = flame_graphs(cell)
    tl = timeline_link(cell) if os.path.exists(os.path.join(cell, "timeline.html")) else ""
    tl += o11y_links(cell)
    if os.path.exists(os.path.join(cell, "asm", "index.json")):  # an asm capture's cell: its printed compilations
        from . import asm
        try:
            pg = asm.ensure_cell_page(cell)
            tl += link(pg, "asm", "asm", "The machine code this fork compiled for the capture's methods, by source line")
        except Exception as e:  # a page that cannot be written is no reason to drop the cell
            print(f"[index] {cell}: no asm page: {e}", file=sys.stderr)
    when = os.path.getmtime(res_f)
    version = specs.of_cell(cell)
    ver_html = f' <span class="when ver" title="spec version">spec {esc(version)}</span>' if version else ""
    cells = [esc(corpus), f"{name}{ver_html}", num(p['score']) + (f" ± {num(p['scoreError'], p['score'])}" if isinstance(p.get("scoreError"), (int, float)) else ""),  # JMH writes "NaN" for too few iterations
             si(cyc) if cyc else "", si(ins) if ins else "", alloc_html,
             f"<code>{esc(flags)}</code>" if flags else "", f'<span class="when">{stamp(when)}</span>']
    detail = (f'<div class="cellg">{f"<span class={chr(34)}btns{chr(34)}>{tl}</span>" if tl else ""}{graphs}</div>') if tl or graphs else ""
    return ((f'{attrs} data-profiled="{1 if graphs else 0}"', cells, detail), when, corpus,
            (variant, p["score"], cyc, ins, version, alloc, m, p.get("scoreUnit", ""), r, cell))


def cell_rec(row, corpus, variant, cell):
    """`cell_row`'s cell as `card_summary` takes it."""
    (attrs, tds, detail), when, _, data = row
    ver = specs.of_cell(cell)
    n = int(os.path.basename(cell))
    state = "done" if data else "running" if 'class="badge running"' in tds[2] else "interrupted"
    return {"c": corpus, "v": variant, "round": n, "state": state, "data": data, "cell": cell, "when": when,
            "attrs": attrs.replace(' data-running="1"', ""), "detail": detail,
            "name": f'#{n}' + (f' <span class="when ver" title="spec version">spec {esc(ver)}</span>' if ver else "")
                    + f' <span class="when">{stamp(when)}</span>',
            "flags": (tds[6] if len(tds) > 6 else "")}


def score_head(units, suffix=""):
    """The score column's name: its unit (µs/op), else "score"."""
    return (esc(unit(next(iter(units)))) if len(units) == 1 and next(iter(units)) else "score") + suffix


def summary(name, cells):
    """Per corpus and variant: the means over forks of the cells' `metrics` (score, the benchmark threads' cycles,
    instructions and IPC, allocation, every PMU counter recorded, the thread groups' share of cycles), each against the
    first variant (a branch campaign's base, in branch.json's order; else the spec's order, else alphabetical); per unit of work with the spec's
    "perUnit", toggled with per op on the card. The table shows the main metrics, the pivot and chart all of them. For a paired campaign, each variant's
    own metrics and the paired differences within forks (`paired_summary`)."""
    spec_f = os.path.join(CAMPAIGNS, name, "spec.json")
    spec = json.load(open(spec_f)) if os.path.exists(spec_f) else {}
    if spec.get("paired"):
        return paired_summary(list(spec["paired"]), cells)
    order, per_unit = branchview.variant_order(os.path.join(CAMPAIGNS, name), spec), spec.get("perUnit")
    if not per_unit:
        return metric_summary(cells, order, None)
    # per unit and per op, the page showing the one picked on the card's toggle (`norm_toggle`)
    return metric_summary(cells, order, per_unit, "unit") + metric_summary(cells, order, None, "op")


def metric_summary(cells, order, per_unit, norm=None):
    """The summary of `summary`, per op or per unit of `per_unit`; `norm` (unit, op) names it for the toggle."""
    rows, cols = [], {}
    for corpus in sorted(cells):
        vs = cells[corpus]
        names = [v for v in order if v in vs] + sorted(v for v in vs if v not in order)
        cs, st = metrics.summarise({v: [(c[8], metrics.cached_hw_events(c[9]), metrics.cached_os(c[9])) for c in vs[v]] for v in names}, per_unit)
        for c in cs:
            cols.setdefault(c[0], c)
        rows.append((corpus, vs, names, st))
    cols = list(cols.values())
    main = [c for c in cols if c[3]]
    out, data = [], []
    for corpus, vs, names, st in rows:
        for v in names:
            tds = [f"{esc(corpus)}{mixed(vs) if v == names[0] else ''}", esc(v), str(len(vs[v]))]
            ms = []
            for k, label, kind, is_main in cols:
                if k not in st[v]:
                    ms.append(None)
                    if is_main:
                        tds.append("")
                    continue
                mean, ci, d, half, ok, *_ = st[v][k]
                shown, up = metrics.fmt(kind, mean), metrics.higher_is_better(k, label)
                ms.append(view_metric(shown, mean, ci, d, half, ok, up))
                if is_main:
                    tds.append(with_delta(f"{shown}{rel_ci(ci, mean)}", "" if d is None else delta(d, half, ok, up)))
            out.append(("", tds)); data.append({"c": corpus, "v": v, "n": len(vs[v]), "m": ms})
    units = {c[7] for vs in cells.values() for cs in vs.values() for c in cs}
    head = lambda k, label: (esc(unit(label)) if per_unit else score_head(units)) if k == "score" else esc(label)
    heads = [(esc(config.get().corpus_param), False), ("variant", False), ("rounds", False)] + [(head(k, label), False) for k, label, _, _ in main]
    return views(heads, out, [(k, head(k, label), metrics.higher_is_better(k, label)) for k, label, _, _ in cols], data, norm)


def iteration_log(cell, u=1.0):
    """The cell's warmup scores and which measured iterations other load disturbed, per fork, from iterations.tsv and
    the load gate's load.json: ([[warmup score, ...] per fork], [[measured iteration disturbed?, ...] per fork])."""
    tsv = os.path.join(cell, "iterations.tsv")
    try:
        rows = open(tsv).read().splitlines()
    except OSError:
        return [], []
    try:
        disturbed = set(json.load(open(os.path.join(cell, ab.LOAD_CHECK))).get("disturbed") or [])
    except (OSError, ValueError):
        disturbed = set()
    head = rows[0].split("\t") if rows else []
    if not {"kind", "pid", "score", "index"} <= set(head):
        return [], []
    col = {h: i for i, h in enumerate(head)}
    warm, dist = {}, {}
    for row in rows[1:]:
        x = row.split("\t")
        if len(x) < len(head):
            continue
        pid = x[col["pid"]]
        if x[col["kind"]] == "warmup":
            try:
                warm.setdefault(pid, []).append(float(x[col["score"]]) / u)
            except ValueError:
                pass
        elif x[col["kind"]] == "measure":
            try:
                dist.setdefault(pid, []).append(int(x[col["index"]]) in disturbed)
            except ValueError:
                pass
    pids = list(dict.fromkeys(list(warm) + list(dist)))
    return [warm.get(p, []) for p in pids], [dist.get(p, []) for p in pids]


NO_RAW_TITLE = "no per-iteration samples: its value is the mean over forks"
JMH_TITLE = ("What JMH reports for these forks as one run: every measured iteration pooled (Cnt = forks × iterations), their mean "
             "± t(Cnt − 1) × sd / √Cnt at 99.9%; no ± with Cnt ≤ 2, as in JMH. It takes the iterations as independent, but those of one "
             "fork share JIT decisions, code layout and GC state, so it is usually far narrower than the figure over forks beside it. "
             "Better and worse go by this interval, so a Δ can be coloured here and not over forks: then it has a ⚠. A value has a ⚠ when forks differ far more than "
             "their iterations or the iterations drift, as then this ± can't be taken at its word.")
FORK_TITLE = ("The fork as the sample: the mean of each fork's mean, ± t(df) × sd / √n over the n forks at 99.9%. Forks differ in what "
              "their iterations share (JIT decisions, code layout, GC state), so this is usually far wider than JMH's figure beside it, "
              "and very wide with few forks: t(1) = 637, t(2) = 32. With fewer than 4 forks the sd may be the fork-to-fork relative sd "
              "pooled over the corpus's variants, marked †. Δ is Welch's t on the forks' means, coloured when its interval excludes zero; "
              "the verdict goes by JMH's figure beside it, and a ⚠ there marks where the two disagree.")
STAT_TITLE = {"mean": "JMH's figure: the mean of every measured iteration, the forks pooled, ± its error; beside it the mean over forks' means, ± its 99.9% CI; "
                      "better and worse by JMH's interval",
              "median": "the median of every measured iteration, the forks pooled; Δ ± the 99.9% CI of a bootstrap over forks and iterations",
              "min": "the fastest measured iteration, the forks pooled; Δ ± the 99.9% CI of a bootstrap over forks and iterations"}


def card_summary(recs, order, planned, per_unit=None, norm=None, running=None, left=None, timing=True):
    """A campaign's summary and cells as one table: a row per corpus and variant, its cells as rows beneath (hidden
    until it is expanded), every value as mean, median and min (the card's statistic switch picks one). `recs` are
    the cells (dicts from `cell_rec`), `planned` the (corpus, variant, round)s of the spec, `running` the one being run
    (running.json), shown so before it has a result, with `left` seconds it has to go. Without `timing` (an asm
    capture, whose forks printed code) no Δ against the first variant. The page's data: per row
    its values per statistic, per cell its iterations per fork per metric, for the hover panel and the chart."""
    by = {}
    for r in recs:
        by.setdefault(r["c"], {}).setdefault(r["v"], []).append(r)
    for c, v, rnd in planned:
        if not any(r["round"] == rnd for r in by.get(c, {}).get(v, [])):
            by.setdefault(c, {}).setdefault(v, []).append({"c": c, "v": v, "round": rnd, "data": None,
                                                           "state": "running" if (c, v, rnd) == running else "pending"})
    cols = {}
    for c in by:
        for v in by[c]:
            for r in by[c][v]:
                if r["data"]:
                    hw = r["hw"] = metrics.cached_hw_events(r["cell"])
                    r["os"] = metrics.cached_os(r["cell"])
                    r["of"] = metrics.of(r["data"][8], per_unit, hw, r["os"])
                    u = metrics.units_per_op(r["data"][8], per_unit) if per_unit else 1.0
                    r["raw"] = {k: f for k, *_ in r["of"] if (f := [x for x in branchview.raw_of(r["data"][8], k, u) if x])}
                    r["warm"], r["dist"] = iteration_log(r["cell"], u or 1.0)
                    for k, label, kind, main, _ in r["of"]:
                        cols.setdefault(k, (k, label, kind, main))
    cols = list(cols.values())
    main = [x for x in cols if x[3]]
    rows, data_rows, data_cells = [], [], []
    for corpus in sorted(by):
        vs = by[corpus]
        names = [v for v in order if v in vs] + sorted(v for v in vs if v not in order)
        done = {v: sorted((r for r in vs[v] if r["data"]), key=lambda r: r["round"]) for v in names}
        _, st = metrics.summarise({v: [(r["data"][8], r["hw"], r["os"]) for r in done[v]] for v in names if done[v]}, per_unit)
        base = next((v for v in names if done[v]), None)
        forks = lambda v, k: [f for r in done.get(v, []) for f in r["raw"].get(k, [])]
        for v in names:
            i = len(data_rows)
            vals, ms, row_warn = [], {s: [] for s in metrics.STATS}, {}
            for k, label, kind, is_main in cols:
                cell_html, up = {}, metrics.higher_is_better(k, label)
                fork_html, no_raw, warned = "", False, []
                for stat in metrics.STATS:
                    if stat == "mean":
                        if k not in st.get(v, {}):
                            ms[stat].append(None); cell_html[stat] = ""; continue
                        s_ = st[v][k]
                        mean, ci, d, half, ok = s_[:5]
                        if not timing:
                            d = None
                        shown = metrics.fmt(kind, mean)
                        j, jd = s_.jmh, s_.jmh_d if timing else None
                        # the pivot and chart: the verdict's figures, JMH's where it has them
                        if j and d is not None and jd:
                            ms[stat].append(view_metric(metrics.fmt(kind, j.score), j.score, j.error, jd[0], jd[1], ok, up))
                        else:
                            ms[stat].append(view_metric(metrics.fmt(kind, j.score) if j else shown, j.score if j else mean, j.error if j else ci, d, None if j else half, ok, up))
                        warned = warned or s_.warnings
                        fork_html = with_delta(f'{shown}{rel_ci(ci, mean, s_.n, s_.df, s_.pooled)}', "" if d is None else delta(d, half, ok, up))
                        no_raw = s_.jmh is None
                        cell_html[stat] = with_delta((jmh_text(kind, s_.jmh) if s_.jmh else shown) + warn_mark(s_.warnings), "" if d is None else primary_delta(s_.jmh_d, d, half, ok, up))
                    else:
                        x, d, half, ok = metrics.pooled_delta(forks(base, k) if v != base and timing else None, forks(v, k), stat, kind, per_unit)
                        if x is None:
                            ms[stat].append(None); cell_html[stat] = '<span class="k" title="no per-iteration samples">–</span>' if k in st.get(v, {}) else ""; continue
                        shown = metrics.fmt(kind, x)
                        ms[stat].append(view_metric(shown, x, None, d, half, ok, up))
                        cell_html[stat] = with_delta(shown, "" if d is None else delta(d, half, ok, up))
                if warned:
                    row_warn[k] = [w.text for w in warned]
                if is_main:
                    vals.append(f'<td class="n" data-k="{esc(k)}" data-row="{i}"{f" title={chr(34)}{NO_RAW_TITLE}{chr(34)}" if no_raw else ""}>' + "".join(
                        f'<span class="st st-{stat}">{cell_html[stat]}</span>' for stat in metrics.STATS) + "</td>"
                        + f'<td class="n fk" title="{esc(FORK_TITLE)}">{fork_html}</td>')
            cells = sorted(vs[v], key=lambda r: r["round"])
            n = len(done[v])
            states = collections.Counter(r["state"] for r in cells if r["state"] != "done")
            eta = f" · {eta_text(left)} left" if left else ""
            pend = " ".join(f'<span class="badge {s}">{m} {s}{eta if s == "running" else ""}</span>' for s, m in states.items())
            rows.append(f'<tr class="sr{" live" if "running" in states else ""}" data-row="{i}" data-key="{esc(corpus)}|{esc(v)}" data-corpus="{esc(corpus)}"><td><button class="exp" aria-expanded="false" title="Its cells (+ / − expand or collapse all)">▸</button>'
                        f'{esc(corpus)}{mixed({w: [r["data"] for r in rs if r["data"]] for w, rs in vs.items()}) if v == names[0] else ""}</td><td>{esc(v)}</td><td class="n">{n}{" " + pend if pend else ""}</td>{"".join(vals)}</tr>')
            cell_ids = []
            for r in cells:
                j = len(data_cells)
                cell_ids.append(j)
                data_cells.append({"c": corpus, "v": v, "r": r["round"], "state": r["state"], "raw": r.get("raw", {}),
                                   "warm": r.get("warm", []), "dist": r.get("dist", [])})
                tds = []
                for k, label, kind, is_main in main:
                    if not r["data"]:
                        tds.append("<td></td><td></td>"); continue
                    own = dict((kk, x) for kk, _, _, _, x in r["of"])
                    if k not in own:
                        tds.append("<td></td><td></td>"); continue
                    own_j = metrics.of_jmh(k, r["raw"].get(k, []))
                    parts = {"mean": jmh_text(kind, own_j) if own_j else metrics.fmt(kind, own[k])}
                    for stat in ("median", "min"):
                        x = metrics.pooled(r["raw"].get(k, []), stat)
                        parts[stat] = metrics.fmt(kind, x) if x is not None else '<span class="k">–</span>'
                    tds.append(f'<td class="n" data-k="{esc(k)}" data-cell="{j}">' + "".join(f'<span class="st st-{s}">{parts[s]}</span>' for s in metrics.STATS) + "</td><td></td>")
                badge = "" if r["state"] == "done" else f' <span class="badge {r["state"]}">{r["state"]}{eta if r["state"] == "running" else ""}</span>'
                name = r.get("name") or f"#{r['round']}"
                attrs = r.get("attrs") or f' data-corpus="{esc(corpus)}"'
                rows.append(f'<tr class="sub" data-of="{i}"{attrs} hidden><td></td><td>{name}{badge}</td><td></td>{"".join(tds)}</tr>')
                extra = r.get("detail") or ""
                if r.get("flags"):
                    extra += f'<details class="flags"><summary>flags</summary>{r["flags"]}</details>'
                if extra:
                    # the cell's links: the lightbox offers the graphs of the closest [data-lb-group], this cell's
                    group = re.search(r' data-lb-group="[^"]*"', r.get("attrs") or "")
                    rows.append(f'<tr class="sub sd" data-of="{i}" data-corpus="{esc(corpus)}"{group.group(0) if group else ""} hidden><td></td><td colspan="{2 + 2 * len(main)}">{extra}</td></tr>')
            data_rows.append({"c": corpus, "v": v, "n": n, "base": base, "cells": cell_ids, "m": ms, "w": row_warn})
    units = {r["data"][7] for c in by.values() for rs in c.values() for r in rs if r["data"]}
    head = lambda k, label: (esc(unit(label)) if per_unit else score_head(units)) if k == "score" else esc(label)
    heads = ([f"<th>{esc(config.get().corpus_param)}</th>", "<th>variant</th>", "<th class=n>rounds</th>"]
             + [f'<th class="n ex" title="{esc(JMH_TITLE)}">{head(k, label)}</th><th class="n ex fk" title="{esc(FORK_TITLE)}">over forks</th>' for k, label, _, _ in main])
    table = f'<div class="scroll"><table class="t summary card-t"><tr>{"".join(heads)}</tr>{"".join(rows)}</table></div>'
    blob = json.dumps({"metrics": [{"k": k, "h": head(k, label), "kind": kind, "up": metrics.higher_is_better(k, label)} for k, label, kind, _ in cols],
                       "rows": data_rows, "cells": data_cells, "jmhNote": JMH_TITLE}, separators=(",", ":")).replace("</", "<\\/")
    return (f'<div class="summ card-s" data-stat="mean"{f" data-norm={chr(34)}{norm}{chr(34)}" if norm else ""}><div class="sv-table">{table}</div><div class="sv-alt"></div>'
            f'<script type="application/json">{blob}</script></div>')


verdict = metrics.verdict


def delta(d, half=None, ok=True, up=False):
    """A percent change ± the half-width of its 99.9% CI as html, coloured by its `verdict`; a dash when the base is
    about zero."""
    if d is None:
        return ""
    cls = verdict(d, half, ok, up)
    if cls == "na":
        return '<span class="d na" title="the values are about zero: no percent change">–</span>'
    title = ("inconclusive: not significant at 99.9%" if half is not None else "no spread: one fork and nothing to pool, or one sample") if cls == "flat" \
        else f'{"higher" if d > 0 else "lower"}, significant at 99.9%'
    return (f'<span class="d {cls}" title="{title}{"; ± the 99.9% CI of Δ" if half is not None else ""}">{d:+.2f}%' + (f' <span class="pm">± {half:.2f}</span>' if half is not None else "")
            + "</span>")


def primary_delta(jd, d, half, ok, up):
    """The Δ under JMH's figure: JMH's scores' Δ ± its 99.9% CI over the pooled iterations, coloured by that interval
    (`metrics.jmh_delta`), with the test over forks (Δ `d` ± `half`) in the tooltip, and said when it disagrees. Without
    per-iteration samples, `d`, coloured by the test over forks."""
    fork = verdict(d, half, ok, up)
    if fork == "na":
        return '<span class="d na" title="the values are about zero: no percent change">–</span>'
    over = f"over forks {d:+.2f}%" + (f" ± {half:.2f}" if half is not None else ", no spread")
    if jd is None:
        return f'<span class="d {fork}" title="no per-iteration samples: {over}">{d:+.2f}%</span>'
    pct, jhalf, cls = jd
    title = (f'{"higher" if pct > 0 else "lower"}, significant at 99.9% over the pooled iterations' if cls in ("better", "worse")
             else "inconclusive: not significant at 99.9% over the pooled iterations" if jhalf is not None else "no spread: too few iterations")
    mark = ""
    if cls != fork:
        title += f'; the test over forks {"does not find it significant" if fork == "flat" else "calls it " + fork}'
        mark = " ⚠" if cls in ("better", "worse") else ""
    return (f'<span class="d {cls}" title="{title} ({over})">{pct:+.2f}%'
            + (f' <span class="pm">± {jhalf:.2f}</span>' if jhalf is not None else "") + f'</span>{f"<span class={chr(34)}warn{chr(34)}>{mark}</span>" if mark else ""}')


def warn_mark(warnings):
    """A ⚠ with `metrics.jmh_warnings`' reasons, by a JMH figure."""
    return f' <span class="warn" title="{esc("; ".join(w.text for w in warnings))}">⚠</span>' if warnings else ""


def jmh_text(kind, j):
    """A `metrics.Jmh` as JMH prints it, score ± error in the score's unit, the error left out when it has none."""
    return metrics.fmt(kind, j.score) + ("" if j.error is None else f' <span class="pm">± {branchview.ci_shown(kind, j.error, j.score)}</span>')


def rel_ci(ci, mean, n=None, df=None, pooled=False):
    """A mean's 99.9% CI over forks, relative to it, as a summary cell shows it; with `n` forks and `df`, its t in the
    tooltip, † for a borrowed sd."""
    if ci is None or not mean:
        return ""
    how = "the 99.9% CI over forks" if n is None or df is None else (
        f"the 99.9% CI over {n} fork{'s' if n != 1 else ''}: t({df:.3g}) = {metrics.t999(df):.3g}" + (", the sd pooled over the corpus's variants" if pooled else ""))
    return f' <span class="pm" title="{how}">± {100 * ci / abs(mean):.1f}%{"†" if pooled else ""}</span>'


def with_delta(value, d):
    """A summary cell: the value, and its Δ beneath."""
    return f"{value}<br>{d}" if d else value


def view_metric(text, mean, ci, d, half, ok, up=False):
    """One metric of a summary row for the page's pivot and chart: [shown value, mean, half-width of its 99.9% CI, Δ%,
    half-width of Δ's 99.9% CI, verdict]; numbers JSON can't carry become null."""
    fin = lambda x: x if x is not None and math.isfinite(x) else None
    d = fin(d)
    return [text, fin(mean), fin(ci), d, fin(half), "" if d is None else verdict(d, half, ok, up)]


# the summary's views, as icons: a row per corpus and variant; corpora as columns; a chart
HISTORY_VIEW = ("history", "History: a row per commit, the base first, a column per corpus",
                '<path d="M4.5 2v12"/><circle cx="4.5" cy="4.5" r="1.6" fill="currentColor"/><circle cx="4.5" cy="11.5" r="1.6" fill="currentColor"/>'
                '<path d="M8 4.5h5.5M8 11.5h5.5M8 8h3.5"/>')
VIEWS = (("table", "Table: a row per corpus and variant, its cells beneath (▸)",
          '<rect x="2.5" y="3" width="11" height="10" rx="1.5"/><path d="M2.5 6.5h11M2.5 9.75h11"/>'),
         ("chart", "Chart: Δ against the first variant with its 99.9% CI, or each variant's distribution",
          '<path d="M8 2v12"/><rect x="8" y="3.5" width="5.5" height="2.4" fill="currentColor" stroke="none"/>'
          '<rect x="3" y="6.8" width="5" height="2.4" fill="currentColor" stroke="none"/><rect x="8" y="10.1" width="3" height="2.4" fill="currentColor" stroke="none"/>'))
def view_toggle(views):
    return ('<span class="sv-tg" role="group" aria-label="summary view">'
            + "".join(f'<button data-sv="{k}" title="{t}" aria-label="{t}" aria-pressed="false"><svg viewBox="0 0 16 16">{i}</svg></button>'
                      for k, t, i in views) + "</span>")


VIEW_TOGGLE = view_toggle(VIEWS)
BRANCH_TOGGLE = view_toggle((HISTORY_VIEW, *VIEWS))  # a branch campaign's: its history first


def views(heads, rows, metrics, data, norm=None):
    """The summary: the table, and its data for the page to draw as a pivot or a chart (SUMMARY_JS). `metrics` are
    (key, heading, higher is better) of each metric in the data's rows: the table's columns after corpus, variant and rounds, and any
    more; the keys are the same across campaigns, for the metric chips to remember. `norm` (unit, op) is its side
    of the per-unit toggle."""
    if not rows:
        return ""
    blob = json.dumps({"metrics": [{"k": k, "h": h, "up": up} for k, h, up in metrics], "rows": data}).replace("</", "<\\/")
    return (f'<div class="summ"{f" data-norm={chr(34)}{norm}{chr(34)}" if norm else ""}><div class="sv-table">{table(heads, rows, "t summary")}</div><div class="sv-alt"></div>'
            f'<script type="application/json">{blob}</script></div>')


STAT_TOGGLE = ('<span class="sv-tg sv-stat" role="group" aria-label="statistic">'
               + "".join(f'<button data-ss="{x}" title="{STAT_TITLE[x]}" aria-pressed="{str(x == "mean").lower()}">{x}</button>' for x in metrics.STATS)
               + "</span>")


def norm_toggle(per_unit):
    """For a spec with "perUnit": per unit or per op, a toggle beside the view's."""
    return ('<span class="sv-tg sv-norm" role="group" aria-label="per unit or per op">'
            f'<button data-sn="unit" title="divided by the {esc(per_unit)} counter per op" aria-pressed="false">per {esc(metrics.unit_name(per_unit))}</button>'
            '<button data-sn="op" title="per op, as JMH measured" aria-pressed="false">per op</button></span>')


def kperf_note(spec_dir):
    """A warning when a cell's kperf recording took far more samples of an event than a profdiff needs."""
    ws = kperf.campaign_warnings(spec_dir)
    return (f'<div class="kwarn" title="a large recording slows every graph and diff of it, and its collapsed stacks can fill the disk">'
            f'⚠ more kperf samples than needed: {"; ".join(esc(w) for w in ws)}</div>') if ws else ""


def mixed(variants):
    """A warning when a corpus's cells ran under different spec versions."""
    versions = {c[4] for cs in variants.values() for c in cs}
    return (f' <span class="mixed" title="the cells of this corpus ran under different spec versions">⚠ mixed spec versions: '
            f'{esc(", ".join(sorted(v or "unversioned" for v in versions)))}</span>') if len(versions) > 1 else ""


def paired_summary(names, cells):
    """A paired campaign's variants alternate within each fork (cell), so its JMH score mixes them: per corpus and
    variant, the variant's own metrics (`ab.PAIRED_METRICS`) as means over forks, and the paired difference against
    the first variant, as the mean over forks of each fork's difference ± its 99.9% CI."""
    out, data = [], []
    units = {c[7] for vs in cells.values() for cs in vs.values() for c in cs}
    for corpus in sorted(cells):
        forks = [c[6] for cs in cells[corpus].values() for c in cs]
        for v in names:
            tds, ms = [f"{esc(corpus)}{mixed(cells[corpus]) if v == names[0] else ''}", esc(v), str(len(forks))], []
            for label, key, scale, fmt in ab.PAIRED_METRICS:
                kind, up = ui.kind_of(label), label.startswith("score") and len(units) == 1 and metrics.higher_is_better("score", next(iter(units)) or "")
                m, ds, _ = ab.paired_metric(forks, key.format(v))
                b, _, _ = ab.paired_metric(forks, key.format(names[0]))
                show = size if kind == "alloc" else si if kind == "count" else num
                d = half = None
                if ds:
                    d, half = metrics.ci999(ds)
                ok = ui.delta_ok(b, kind) and ui.delta_ok(m, kind)
                tds.append(with_delta((show(m) or "0") if m is not None else "", delta(d, half, ok, up)))
                ms.append(None if m is None else view_metric(show(m) or "0", m, None, d, half, ok, up))
            out.append(("", tds)); data.append({"c": corpus, "v": v, "n": len(forks), "m": ms})
    heads = [(esc(config.get().corpus_param), False), ("variant", False), ("forks", False)]
    heads += [h for label, *_ in ab.PAIRED_METRICS
              for h in ((score_head(units, label[5:]) if label.startswith("score") else esc(label), False),)]
    up = len(units) == 1 and metrics.higher_is_better("score", next(iter(units)) or "")
    return views(heads, out, [(label, h, up and label.startswith("score")) for (label, *_), (h, _) in zip(ab.PAIRED_METRICS, heads[3:])], data)


def spec_history(spec_dir, counts, sid):
    """The campaign's spec versions, each with the cells that ran under it and what changed from the previous version."""
    hist = specs.history(spec_dir)
    if not hist and not counts.get(None):
        return ""
    items = []
    for v, _, changes in hist:
        when = time.strftime("%a %d %b %H:%M:%S", time.strptime(v[:15], "%Y%m%d-%H%M%S"))
        body = ("<ul>" + "".join(f"<li><code>{esc(c)}</code></li>" for c in changes) + "</ul>") if changes else ""
        items.append(f'<li><b>{esc(v)}</b> <span class="when">{when} · {counts.get(v, 0)} cells</span>{body}</li>')
    if counts.get(None):
        items.append(f'<li><i>unversioned</i> <span class="when">{counts[None]} cells (before spec versions were recorded)</span></li>')
    if len(items) == 1 and hist:
        v = hist[0][0]
        return f'<p class="specs k" title="spec version {esc(v)}">spec of {time.strftime("%a %d %b %H:%M", time.strptime(v[:15], "%Y%m%d-%H%M%S"))}</p>'
    return (f'<details class="specs" id="{sid}-specs"><summary>Spec versions <span class="k">({len(items)})</span></summary>'
            f'<ul>{"".join(items)}</ul></details>')


# JMH options that take no value; every other option in a run's jmh.args is followed by one
JMH_FLAGS = {"-h", "-l", "-lp", "-lprof", "-lrf"}
RUN_STATE = "run.json"
RUN_NAMES = set()  # every run's name, for runs to link their siblings
STALE_SECS = 600  # a run without run.json (an older perflab) counts as running while its logs grow


def corpus_keys(v):
    """A corpus parameter's filter keys: a run may name several corpora (comma-separated), and as paths; each by its last
    segment, as campaigns name theirs."""
    return [os.path.basename(c.strip().rstrip("/")) or c.strip() for c in str(v).split(",") if c.strip()]


def hashed(section):
    """A card with its content's hash (data-h): the page's refresh keeps the cards whose hash is unchanged."""
    return section.replace("<section ", f'<section data-h="{hashlib.sha1(section.encode()).hexdigest()[:12]}" ', 1)


def planned_iters(spec_json):
    """Per corpus, [forks, measurement iterations per fork] of a cell, from the spec's JMH arguments (-f, -i): the page
    tells a running cell's provisional value from how far it has got."""
    out = {}
    for c, a in (spec_json.get("corpora") or {}).items() if isinstance(spec_json.get("corpora"), dict) else ():
        m = {k: re.search(rf"(?:^|\s){k}\s+(\d+)", a or "") for k in ("-f", "-i")}
        if m["-i"]:
            out[c] = [int(m["-f"].group(1)) if m["-f"] else 1, int(m["-i"].group(1))]
    return out


def run_args(run):
    """A run's jmh.args as (benchmarks, {param: value}, [(option, value)], JVM, JVM arguments)."""
    try:
        args = open(os.path.join(run, "jmh.args")).read().splitlines()
    except OSError:
        return [], {}, [], None, []
    benches, params, opts, jvm, jvm_args = [], {}, [], None, []
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("-") and a not in JMH_FLAGS and i + 1 < len(args):
            v = args[i + 1]
            if a == "-p":
                k, _, pv = v.partition("=")
                params[k] = pv
            elif a == "-jvm":
                jvm = v
            elif a in ("-jvmArgs", "-jvmArgsAppend", "-jvmArgsPrepend"):
                jvm_args += v.split()
            elif a not in ("-o", "-rf", "-rff", "-prof"):
                opts.append((a, v))
            i += 2
        else:
            if not a.startswith("-"):
                benches.append(a)
            i += 1
    return benches, params, opts, jvm, jvm_args


def run_status(run):
    """(status, detail, results) of a run: running, finished, failed or interrupted; results are result.json's entries."""
    try:
        results = json.load(open(os.path.join(run, "result.json")))
    except (OSError, ValueError):
        results = None
    try:
        st = json.load(open(os.path.join(run, RUN_STATE)))
    except (OSError, ValueError):
        st = None
    if st:
        if st.get("status") == "running":
            alive = True
            try:
                os.kill(st["pid"], 0)
            except (OSError, KeyError, TypeError):
                alive = False
            return ("running", "", results) if alive else ("interrupted", "perflab exited without finishing the run", results)
        if st.get("status") == "failed":
            return "failed", f"build exited with {st.get('rc')}", results
        if st.get("status") == "interrupted":
            return "interrupted", "", results
        return ("finished", "", results) if results else ("failed", "no results", results)
    if results:
        return "finished", "", results
    logs = [f for f in (os.path.join(run, n) for n in ("jmh.log", "build.log", "iterations.tsv", "result.json")) if os.path.exists(f)]
    if logs and time.time() - max(os.path.getmtime(f) for f in logs) < STALE_SECS:
        return "running", "", None
    return "failed", "no results", None


def iterations(run):
    """'forks · warmup · measurement · last score' from a run's iterations.tsv, for a run in progress."""
    try:
        rows = [l.split("\t") for l in open(os.path.join(run, "iterations.tsv")).read().splitlines()[1:]]
    except OSError:
        return ""
    rows = [r for r in rows if len(r) >= 10]
    if not rows:
        return ""
    count = lambda k: sum(1 for r in rows if r[1] == k)
    last = next((r for r in reversed(rows) if r[5]), None)
    forks = len({r[8] for r in rows})
    return (f"{forks} fork{'s' if forks > 1 else ''} · {count('warmup')} warmup, {count('measure')} measurement iterations"
            + (f" · last {float(last[5]):.1f} {unit(last[9])}" if last else ""))


def short_jvm(jvm):
    home = os.path.expanduser("~")
    jvm = jvm.removesuffix("/bin/java")
    return "~" + jvm[len(home):] if jvm.startswith(home + "/") else jvm


def summary_block(about, summ, history, norm="", stat=False):
    """A campaign's Summary: its views (table, pivot, chart), and for a branch campaign its history (perflab.branchview)
    as the first of them; each view's note in the heading."""
    norm = (STAT_TOGGLE if stat else "") + norm
    if not history:
        return sub("Summary", about, VIEW_TOGGLE + norm) + summ if summ else ""
    note, help_, body = history
    if not summ:
        return f'<h3 class="sub">History <span class="k">{note}</span> {help_}</h3>{body}'
    return (f'<h3 class="sub">Summary <span class="k sv-n" data-for="history">{note} {help_}</span>'
            f'<span class="k sv-n" data-for="summary">{about}</span>{BRANCH_TOGGLE}{norm}</h3><div class="sv-hist">{body}</div>{summ}')


def sub(title, note, extra=""):
    return f'<h3 class="sub">{title} <span class="k">{note}</span>{extra}</h3>'


def testbed_badge(spec_dir):
    """The campaign's testbed, on every card: numbers of two testbeds are never to be compared."""
    t = testbed.of_campaign(spec_dir)
    return (f' <span class="badge" title="The machine its cells run on: only its cells count, and its numbers compare only '
            f'with other campaigns of testbed {esc(t)}">testbed {esc(t)}</span>')


def card_head(kind, name, badge, when, buttons=""):
    return (f'<div class="card-h"><span class="kind">{kind}</span><h2>{esc(name)}</h2>{badge}<span class="when">{when}</span>'
            + (f'<span class="btns">{buttons}</span>' if buttons else "") + "</div>")


def run_section(run):
    """A run of `perflab run`: its benchmark, parameters, JVM, status, scores and links. (mtime, html) or None."""
    if not any(os.path.exists(os.path.join(run, f)) for f in ("jmh.args", "result.json", "jmh.log")):
        return None
    name = os.path.basename(run.rstrip("/"))
    benches, params, opts, jvm, jvm_args = run_args(run)
    status, detail, results = run_status(run)
    corpus_param = config.get().get("benchmark", "corpus")
    corpus = params.get(corpus_param, "")
    try:
        profile = open(os.path.join(run, "profile.txt")).read().strip()
    except OSError:
        profile = ""
    pattern = re.compile(config.get().get("index", "flags"))
    flags = [a for a in jvm_args if pattern.search(a) and not a.startswith("-Dperflab.")]
    facts = [f"<b>{esc(' '.join(benches) or '(default benchmark)')}</b>"]
    facts += [f"<code>-p {esc(k)}={esc(v)}</code>" for k, v in params.items()]
    if opts:
        facts.append(f"<code>{esc(' '.join(f'{o} {v}' for o, v in opts))}</code>")
    if profile and profile != "none":
        facts.append(f"profile <code>{esc(profile)}</code>")
    if jvm:
        facts.append(f'JVM <code title="{esc(jvm)}">{esc(short_jvm(jvm))}</code>')
    if flags:
        facts.append(f"flags <code>{esc(' '.join(flags))}</code>")
    graphs = flame_graphs(run)
    # pages over the run's text outputs open in the lightbox; logs open as they are
    pages = []
    if os.path.exists(os.path.join(run, "report.md")):
        pages.append((runinfo.md_page(os.path.join(run, "report.md"), os.path.join(run, "report.html"), f"{name}: audit report", profile, HOME), "audit report"))
    pages += [(runinfo.text_page(f, f"{name}: hot methods by counter", HOME), "hot methods")
              for f in sorted(glob.glob(os.path.join(run, "**", "*.methods.txt"), recursive=True))]
    pages += [(runinfo.text_page(f, f"{name}: threads", HOME), "threads") for f in sorted(glob.glob(os.path.join(run, "**", "*.threads.txt"), recursive=True))]
    links = ([timeline_link(run)] + [link(p, label, label) for p, label in pages]
             + [link(os.path.join(run, f), f) for f in ("jmh.log", "build.log") if os.path.exists(os.path.join(run, f))])
    rows = ""
    if results:
        varying = [k for k in results[0].get("params", {}) if len({str(r.get("params", {}).get(k)) for r in results}) > 1]
        units = {r["primaryMetric"].get("scoreUnit", "") for r in results}
        one_unit = len(units) == 1
        out = []
        for r in results:
            p = r["primaryMetric"]
            m = r.get("secondaryMetrics", {})
            cyc = m.get("xctrace.CORE_ACTIVE_CYCLE", {}).get("score")
            ins = m.get("xctrace.INST_ALL", {}).get("score")
            alloc = m.get("gc.alloc.rate.norm", {}).get("score")
            rp = r.get("params", {})
            err = f" ± {num(p['scoreError'], p['score'])}" if isinstance(p.get("scoreError"), (int, float)) else ""
            ps = " ".join(f"{k}={rp.get(k)}" for k in varying)
            out.append((f' data-corpus="{esc(" ".join(corpus_keys(rp.get(corpus_param, corpus))))}" data-profiled="{1 if graphs else 0}"',
                        [esc(r["benchmark"].rsplit(".", 1)[-1]) + (f" <code>{esc(ps)}</code>" if ps else ""),
                         f"{num(p['score'])}{err}" + ("" if one_unit else f" {esc(unit(p.get('scoreUnit', '')))}"),
                         si(cyc) if cyc else "", si(ins) if ins else "", size(alloc)]))
        heads = [("benchmark", False), (esc(unit(units.pop())) if one_unit else "score", True), ("cycles/op", True),
                 ("instructions/op", True), ("alloc/op", True)]
        rows = table(heads, out) + runinfo.metrics_details(results)
    progress = iterations(run) if status == "running" else ""
    # the run's own files: pages rendered from it later (timeline, report) don't move its end
    mtimes = [os.path.getmtime(os.path.join(run, f)) for f in os.listdir(run)
              if not f.endswith(".html") and os.path.isfile(os.path.join(run, f))] or [os.path.getmtime(run)]
    args_f = os.path.join(run, "jmh.args")
    started = os.path.getmtime(args_f) if os.path.exists(args_f) else min(mtimes)
    last = time.time() if status == "running" else max(mtimes)
    when = span(started, max(mtimes)) if status != "running" else f"since {stamp(started)}"
    badge = f'<span class="badge {status}"{f" title={chr(34)}{esc(detail)}{chr(34)}" if detail else ""}>{status}</span>'
    bench, tool = runinfo.facets(run)
    return last, (f'<section class="card run" id="{esc(name)}" data-last="{last:.0f}" data-notes="0" data-lb-group="{esc(name)}" '
                  f'data-benchmark="{esc(bench)}" data-tool="{esc(tool)}" data-corpus="{esc(" ".join(corpus_keys(corpus)))}" data-profiled="{1 if graphs else 0}">'
                  f'{card_head("run", name, badge, when, "".join(links))}'
                  f'<p class="facts">{" · ".join(facts)}{f"<br>{esc(progress)}" if progress else ""}</p>'
                  f'{runinfo.about(name, profile, RUN_NAMES)}{rows}{graphs}</section>')


def stamp(t):
    return time.strftime("%a %d %b %H:%M", time.localtime(t))


def span(a, b):
    """'Tue 20 Oct 15:57 – 15:58', with the day once when both ends share it."""
    sa, sb = stamp(a), stamp(b)
    if sa == sb:
        return sa
    return f"{sa} – {sb[11:]}" if sa[:10] == sb[:10] else f"{sa} – {sb}"


def md(text):
    """Just enough Markdown for notes: paragraphs, `- ` bullets, **bold**, `code` and [text](url) links."""
    import re as _re
    def inline(t):
        # code spans first, so that `**` or `[x](y)` inside one stays literal
        parts = _re.split(r"(`[^`]+`)", t)
        return "".join(f"<code>{esc(p[1:-1])}</code>" if i % 2 else rest(p) for i, p in enumerate(parts))
    def rest(t):
        t = esc(t)
        t = _re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r'<a href="\2">\1</a>', t)
        return _re.sub(r"\*\*([^*]+)\*\*", r"<b>\1</b>", t)
    out, items = [], []
    for block in filter(None, text.strip().split("\n\n")):
        lines = block.splitlines()
        if lines[0].startswith("### "):
            out.append(f"<h3>{inline(lines[0][4:])}</h3>")
            lines = lines[1:]
        if lines and all(l.lstrip().startswith("- ") for l in lines):
            out.append("<ul>" + "".join(f"<li>{inline(l.lstrip()[2:])}</li>" for l in lines) + "</ul>")
        elif lines:
            out.append(f"<p>{inline(' '.join(lines))}</p>")
    return "".join(out)


def md_text(v):
    """A spec's Markdown: a string, or a list of lines (JSON has no multi-line strings)."""
    return "\n".join(v) if isinstance(v, list) else (v or "")


def variants_panel(spec_dir, s=None):
    """The campaign's "description" and, per variant, its "variantDescriptions" entry beside what the variant is: the
    checkout (`perflab trees`), JVM flags, JMH arguments or paired options. Nothing when the spec has neither. From
    `s`, a spec not yet run, instead of the campaign's spec.json."""
    if s is None:
        try:
            s = json.load(open(os.path.join(spec_dir, "spec.json")))
        except (OSError, ValueError):
            return ""
    descs = s.get("variantDescriptions") or {}
    capture = (f'<p class="k"><b>asm capture, not for timing</b>: its forks print the machine code of '
               f'{", ".join(f"<code>{esc(m)}</code>" for m in s["asm"])} (perflab asm), which slows them'
               + (f'; it explains <a href="#c-{esc(s["asmOf"])}">{esc(s["asmOf"])}</a>' if s.get("asmOf") else "") + ".</p>") if s.get("asm") else ""
    if not s.get("description") and not descs and not capture:
        return ""
    trees, jmh_args = s.get("trees") or {}, s.get("variantJmhArgs") or {}
    names = list(s.get("paired") or s.get("variants") or {})
    rows = []
    for v in names + [v for v in descs if v not in names]:
        what = ([f"checkout <code>{esc(trees[v])}</code>"] if v in trees else []) \
            + ([f"options <code>{esc(s['paired'][v]) or '(none)'}</code>"] if s.get("paired") and v in s["paired"]
               else [f"JVM flags <code>{esc(s['variants'][v])}</code>"] if (s.get("variants") or {}).get(v) else []) \
            + ([f"JMH <code>{esc(jmh_args[v])}</code>"] if v in jmh_args else [])
        rows.append(f'<tr><th>{esc(v)}</th><td>{md(md_text(descs.get(v)))}</td><td class="k">{"<br>".join(what)}</td></tr>')
    return (f'<div class="about">{capture}{md(md_text(s.get("description")))}'
            + (f'<table class="variants">{"".join(rows)}</table>' if rows else "") + "</div>")


def jdk_label(java):
    """A short name for a `java`: its JDK home's directory (an SDKMAN candidate such as `21.0.12+1.1-tem`), or, where
    that names no version (a JDK build's `images/jdk`, a bundle's `Contents/Home`), its `release` file's version."""
    home = os.path.dirname(os.path.dirname(java))
    name = os.path.basename(home)
    if any(c.isdigit() for c in name):
        return name
    try:
        with open(os.path.join(home, "release")) as f:
            for line in f:
                k, _, v = line.strip().partition("=")
                if k == "JAVA_RUNTIME_VERSION":
                    return v.strip().strip('"') or name
    except OSError:
        pass
    return name


def queued_card(spec_file):
    """The body of the card of a campaign on the server's queue that has no cells yet (the index draws it from the
    queue): what its spec says it will run, so a reader need not open the spec. "" if the spec cannot be read."""
    try:
        s = json.load(open(spec_file))
    except (OSError, ValueError):
        return ""
    base = os.path.dirname(os.path.abspath(spec_file))
    names = list(s.get("paired") or s.get("variants") or s.get("builds") or {})
    corpora, rounds = s.get("corpora") or {}, int(s.get("rounds") or 1)
    jvm = s.get("jvm")
    facts = [f"testbed {esc(s['testbed'])}" if s.get("testbed") else "",
             f"{len(names)} variant{'s' if len(names) != 1 else ''} × {len(corpora)} corp{'ora' if len(corpora) != 1 else 'us'}"
             f" × {rounds} round{'s' if rounds != 1 else ''} = {len(names) * len(corpora) * rounds} cells",
             f"profile {esc(s.get('profile') or 'none')}" + (" (paired)" if s.get("paired") else ""),
             f'JDK <span title="{esc(jvm)}">{esc(jdk_label(jvm))}</span>' if jvm else "",
             f"load gate {s['loadgate'].get('maxCores')} cores" if isinstance(s.get("loadgate"), dict) else ""]
    builds = []
    for v, b in (s.get("builds") or {}).items():
        co = os.path.join(base, b.get("checkout") or "") if isinstance(b, dict) and b.get("checkout") else None
        sha = None
        if co and os.path.isdir(co):
            try:
                sha = subprocess.run(["git", "-C", co, "rev-parse", "--short=10", "HEAD"], capture_output=True, text=True, timeout=5).stdout.strip()
            except (OSError, subprocess.TimeoutExpired):
                pass
        builds.append(f'<tr><th>{esc(v)}</th><td><code title="{esc(co or "")}">{esc(os.path.basename(os.path.normpath(co)) if co else "?")}</code>'
                      f'{f" @ <code>{esc(sha)}</code>" if sha else ""}</td></tr>')
    rows = "".join(f'<tr><th>{esc(c)}</th><td><code>{esc(a)}</code></td></tr>' for c, a in corpora.items())
    return (f'<p class="facts">{" · ".join(f for f in facts if f)}</p>' + variants_panel(None, s)
            + (f'<table class="variants"><tr><td colspan="2" class="k">builds</td></tr>{"".join(builds)}</table>' if builds else "")
            + (f'<table class="variants"><tr><td colspan="2" class="k">corpora (JMH arguments)</td></tr>{rows}</table>' if rows else "")
            + (f'<details><summary class="k">JVM arguments</summary><code>{esc(s["jvmArgs"])}</code></details>' if s.get("jvmArgs") else ""))


def notes(path):
    return f'<div class="notes">{md(open(path).read())}</div>' if os.path.exists(path) else ""


def _iter_times(cell):
  """(start_ms of the first row, end_ms of the last, rows) of a cell's iterations.tsv; None without any."""
  try:
    rows = [l.split("\t") for l in open(os.path.join(cell, "iterations.tsv")).read().splitlines()[1:]]
    rows = [r for r in rows if len(r) >= 10 and r[3] and r[4]]
    return int(rows[0][3]), int(rows[-1][4]), rows
  except (OSError, ValueError, IndexError):
    return None


def cell_secs(cell):
  """How long a finished cell took, from its iterations; None without them."""
  t = _iter_times(cell)
  return (t[1] - t[0]) / 1000 if t else None


def running_left(cell, corpus_args):
  """Seconds the running cell has left: the iterations it still has to do (-f, -wi, -i of its corpus's JMH arguments) at
  the mean of those it has done; None before its first iteration or when the arguments don't say."""
  t = _iter_times(cell)
  m = {k: re.search(rf"(?:^|\s){k}\s+(\d+)", corpus_args or "") for k in ("-f", "-wi", "-i")}
  if not t or not (m["-wi"] and m["-i"]):
    return None
  total = int(m["-f"].group(1) if m["-f"] else 1) * (int(m["-wi"].group(1)) + int(m["-i"].group(1)))
  done = [r for r in t[2] if r[1] in ("warmup", "measure")]
  if not done:
    return None
  mean = sum(int(r[4]) - int(r[3]) for r in done) / len(done) / 1000
  return max(0.0, (total - len(done)) * mean - (time.time() - t[1] / 1000)) if len(done) < total else 0.0


def _corpus_args(cell):
  """The JMH arguments of a cell's corpus in its campaign's spec.json."""
  cell = os.path.abspath(cell)
  try:
    return json.load(open(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(cell))), "spec.json")))["corpora"].get(os.path.basename(os.path.dirname(os.path.dirname(cell))))
  except (OSError, ValueError, KeyError, AttributeError):
    return None


def eta_text(secs):
  """'~12 min', '~2 h 10 min': a duration, to the minute."""
  m = max(1, round(secs / 60))
  return f"~{m} min" if m < 60 else f"~{m // 60} h {m % 60:02d} min"


def progress(spec_dir):
  """(cells with results, cells planned, seconds left or None) from the campaign's spec.json; None without one. The
  time left is the running cell's, and for each cell still to run the mean of its corpus's finished cells (any
  corpus's, if that has none)."""
  try:
    s = json.load(open(os.path.join(spec_dir, "spec.json")))
    variants = 1 if s.get("paired") else len(s["variants"])
    planned = s.get("rounds", 2) * len(s["corpora"]) * variants
  except (OSError, ValueError, KeyError, TypeError):
    return None
  done = [os.path.dirname(f) for f in glob.glob(os.path.join(spec_dir, "*", "*", "*", "result.json"))
          if os.path.getsize(f) > 0 and not testbed.foreign(os.path.dirname(f))]
  left, name = None, os.path.basename(os.path.normpath(spec_dir))
  run = running_cell(name)
  building = campaign_active(name)
  if run is not None or building:  # between cells (building the next), the cells still to run are all there is
    secs = {}
    for c in done:
      d = cell_secs(c)
      if d:
        secs.setdefault(os.path.basename(os.path.dirname(os.path.dirname(c))), []).append(d)
    every = [d for v in secs.values() for d in v]
    live = remote_live(name)
    if live and live.get("left") is not None and run == tuple(live["cell"]):  # a remote worker's, as it reported it
      cur = max(0.0, live["left"] - (time.time() - live["at"]))
    else:
      cur = running_left(os.path.join(spec_dir, run[0], run[1], str(run[2])), s["corpora"].get(run[0])) if run else 0.0
      if cur is None:  # before its first iteration
        cur = typical_left(name, run)
    if every and cur is not None:
      mean = lambda c: sum(secs.get(c) or every) / len(secs.get(c) or every)
      for c in s["corpora"]:
        have = len(secs.get(c, [])) + (1 if run and c == run[0] else 0)
        left = (left or 0) + max(0, planned // len(s["corpora"]) - have) * mean(c)
      left = (left or 0) + cur
  return len(done), planned, left


LIVE_SECS = 120  # a remote job's report (live.json, from the coordinator's heartbeats) is current for this long


def remote_live(name):
  """The cell a remote worker is running for campaign `name`, as its last heartbeat reported it ({cell, left, at}); None
  without a current one."""
  try:
    r = json.load(open(os.path.join(CAMPAIGNS, name, "live.json")))
    return r if time.time() - r["at"] < LIVE_SECS else None
  except (OSError, ValueError, KeyError, TypeError):
    return None


def running_cell(name):
  """(corpus, variant, round) of campaign `name`'s cell being run (running.json, or a remote worker's report), or None."""
  try:
    r = json.load(open(os.path.join(CAMPAIGNS, ab.RUNNING_NAME)))
    camp, corpus, variant, rnd = (r.get("cell") or "").split("/")[-4:]
    if camp == name and r.get("campaign") == name:
      return (corpus, variant, int(rnd))
  except (OSError, ValueError, TypeError):
    pass
  live = remote_live(name)
  return tuple(live["cell"]) if live else None


def _remote_cell(cell):
  """The remote worker's report on campaign `cell` belongs to, when it names this cell."""
  cell = os.path.abspath(cell)
  corpus, variant, rnd = cell.split(os.sep)[-3:]
  live = remote_live(cell.split(os.sep)[-4])
  return live if live and live["cell"] == [corpus, variant, int(rnd) if rnd.isdigit() else rnd] else None


def remote_is_running(cell):
  return _remote_cell(cell) is not None


def remote_left(cell):
  live = _remote_cell(cell)
  return None if not live or live.get("left") is None else max(0.0, live["left"] - (time.time() - live["at"]))


def typical_left(name, run):
  """Before a running cell's first iteration: the mean of its campaign's finished cells of its corpus (any corpus's, else)
  less the time since it started (running.json); None without a finished cell."""
  d = os.path.join(CAMPAIGNS, name)
  secs = {}
  for f in glob.glob(os.path.join(d, "*", "*", "*", "result.json")):
    c = os.path.dirname(f)
    if os.path.getsize(f) > 0 and not testbed.foreign(c) and (t := cell_secs(c)):
      secs.setdefault(c.split(os.sep)[-3], []).append(t)
  have = secs.get(run[0]) or [t for v in secs.values() for t in v]
  if not have:
    return None
  try:
    started = json.load(open(os.path.join(CAMPAIGNS, ab.RUNNING_NAME))).get("started") or time.time()
  except (OSError, ValueError):
    started = (remote_live(name) or {}).get("started") or time.time()
  return max(0.0, sum(have) / len(have) - (time.time() - started))


def running_eta(name, run):
  """Seconds the running cell `run` of campaign `name` has left, by its worker's report or its own iterations; None."""
  if not run:
    return None
  cell = os.path.join(CAMPAIGNS, name, run[0], run[1], str(run[2]))
  left = remote_left(cell) if remote_is_running(cell) else running_left(cell, _corpus_args(cell))
  return typical_left(name, run) if left is None else left


def campaign_active(name):
  """Whether a job of this machine (running.json) or a remote worker (its reports, current) is running campaign `name`."""
  try:
    if json.load(open(os.path.join(CAMPAIGNS, ab.RUNNING_NAME))).get("campaign") == name:
      return True
  except (OSError, ValueError):
    pass
  return remote_live(name) is not None


def progress_badge(prog, name):
  if not prog:
    return ""
  done, planned, left = prog
  live = campaign_active(name) and remote_live(name)
  on = f" on {live['worker']}" if live and live.get("worker") else ""
  running = f" · running{on}" if campaign_active(name) else ""
  if running and left is not None:
    running += f" · {eta_text(left)} left"
  cls = "done" if done >= planned else "running" if running else "partial"
  return f'<span class="badge {cls}">{done} of {planned} cells{running}</span>'


CSS = """
.sv-table .scroll{max-height:calc(100vh - var(--nav-h, 110px) - 12px);overflow:auto}
.sv-table table.t tr:first-child th{position:sticky;top:0;z-index:2;background:var(--panel);box-shadow:inset 0 -1px var(--line)}
.sv-table .scroll.sy table.t tr:first-child th::after{content:'';position:absolute;left:0;right:0;top:100%;height:10px;background:linear-gradient(rgba(0,0,0,.16),transparent);pointer-events:none}
#share-dlg{position:fixed;inset:0;z-index:95;background:rgba(10,14,20,.45);display:flex;align-items:flex-start;justify-content:center;padding:10vh 16px}
#share-dlg[hidden],#share-dlg [hidden]{display:none} #share-dlg .box{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px 18px;
  max-width:560px;width:100%;box-shadow:0 10px 40px rgba(0,0,0,.35)} #share-dlg label.opt{display:block;margin:4px 0}
#share-dlg .btn.go{background:var(--link);border-color:var(--link);color:var(--panel)} #share-dlg .btn.bad{color:var(--bad)}
#share-dlg button.btn{font:inherit;font-size:12px;cursor:pointer} #share-dlg button.btn:disabled{opacity:.5;cursor:default}
main{max-width:1400px;margin:0 auto;padding:16px 20px 40px}
.tabsrow .in{max-width:1400px}
.tabsrow details.help>summary{border-color:var(--ink-line);color:var(--ink-muted)}
.filterbar{background:var(--panel);border-bottom:1px solid var(--line);box-shadow:var(--shadow)}
.filterbar .in{max-width:1400px;margin:0 auto;padding:7px 20px;display:flex;flex-wrap:wrap;gap:6px 18px;align-items:center}
.fg{display:inline-flex;flex-wrap:wrap;gap:4px;align-items:center} .fl{color:var(--muted);font-size:12px;margin-right:2px}
#q{border:1px solid var(--line);background:var(--bg);color:var(--fg);border-radius:6px;padding:4px 8px;font:inherit;width:220px;margin-left:auto}
h2.sec{font-size:18px;margin:28px 0 10px;display:flex;align-items:baseline;gap:8px;scroll-margin-top:100px} h2.sec .k{font-weight:normal}
h2.sec:first-child{margin-top:8px}
.about{margin:8px 0 12px} .about>p:first-child{margin-top:0} .about table.variants{border-collapse:collapse;width:100%} .about table.variants th{text-align:left;white-space:nowrap;padding:4px 12px 4px 0;vertical-align:top} .about table.variants td{padding:4px 12px 4px 0;vertical-align:top} .about table.variants td p{margin:0 0 4px} .about table.variants tr+tr{border-top:1px solid var(--line)}\n.card .notes{border-left:3px solid var(--link);padding:0 12px;margin:8px 0 12px} .notes h3{margin:6px 0;font-size:13px}
#findings{background:var(--panel);border:1px solid var(--line);border-left:3px solid var(--brand);border-radius:10px;padding:4px 16px;margin:0 0 14px}
.mixed{color:var(--warn);font-size:11px} .kwarn{color:var(--warn);font-size:12px;margin:4px 0 8px} details.specs{margin:2px 0 6px;font-size:12px} details.specs summary{cursor:pointer;color:var(--muted)}
details.specs ul{margin:2px 0 6px;padding-left:20px}
.diffs{display:flex;flex-wrap:wrap;gap:4px 8px;align-items:center;margin:4px 0 8px}
table.summary td:nth-child(n+3),table.summary th:nth-child(n+3){text-align:right}
.warn{color:var(--warn)} table.card-t th.ex{text-decoration:underline dotted;text-underline-offset:3px;cursor:help} table.card-t .fk{color:var(--muted);font-size:12px;padding-left:4px} table.card-t th.fk{font-weight:normal}
tr.flash td{animation:rowflash 2s ease-out} @keyframes rowflash{from{background:var(--warn-bg)}}
tr[data-running] td{color:var(--muted)} tr.sr.live td:first-child{box-shadow:inset 3px 0 var(--warn)} .single-ver .ver{display:none} p.specs{margin:0 0 4px}
details.cells{margin:10px 0 0} details.cells>summary,details.metrics>summary{cursor:pointer;font-size:12.5px} .pv{display:block;white-space:nowrap} .pv b{font-weight:normal}
details.metrics{margin:2px 0 6px} details.metrics>summary{color:var(--muted)} table.m th{font-weight:normal;color:var(--fg);border:0;padding:2px 14px 2px 0} table.m td{border:0;padding:2px 10px}
.summ.sv-off{display:none} .d{white-space:nowrap;font-size:12px} .pm{font-size:11px;color:var(--muted)} .d.better{color:var(--ok)} .d.worse{color:var(--bad)} .d.flat,.d.na{color:var(--muted)}
table.t td{white-space:nowrap} p.about{color:var(--muted);margin:0 0 6px}
table.t tr.has-sub td{border-bottom:0} table.t tr.sub td{padding-top:0} .cellg{display:flex;flex-wrap:wrap;gap:4px 16px;align-items:baseline}
.cellg .graphs{margin:0} h3.sub{font-size:12.5px;margin:12px 0 0;font-weight:600} .btn .k{font-size:11px} .btn.empty{color:var(--muted)}
.hidden{display:none!important} section.card{scroll-margin-top:100px}
section.card.campaign.running-now{border-color:color-mix(in srgb,var(--warn) 55%,var(--line));box-shadow:inset 4px 0 var(--warn),var(--shadow)}
section.card.campaign.running-now>.card-h{background:color-mix(in srgb,var(--warn-bg) 70%,var(--panel));margin:-12px -16px 8px;padding:10px 16px 8px;border-radius:10px 10px 0 0}
section.card.campaign.running-now>.card-h h2::before{content:'';display:inline-block;width:9px;height:9px;border-radius:50%;background:var(--warn);margin-right:7px;vertical-align:1px;animation:runpulse 1.6s ease-in-out infinite}
@keyframes runpulse{50%{opacity:.25}} @media (prefers-reduced-motion:reduce){section.card.campaign.running-now>.card-h h2::before{animation:none}}
.prov{display:block;font-style:italic;font-weight:normal;color:var(--warn);font-size:11.5px;white-space:nowrap;text-align:right} .prov .k{font-style:normal} .prov .pd{font-style:normal;color:var(--muted)}
html.cardmax{overflow:hidden} html.cardmax body::before{content:'';position:fixed;inset:0;z-index:89;background:rgba(10,14,20,.55)} button.max-btn{font:inherit;font-size:13px;line-height:1;cursor:pointer}
section.card.max{position:fixed;inset:16px;z-index:90;margin:0;overflow:auto;overscroll-behavior:contain;box-shadow:0 10px 40px rgba(0,0,0,.35)}
section.card.max>.card-h{position:sticky;top:-12px;z-index:5;background:var(--panel);margin:-12px -16px 8px;padding:12px 16px 8px;border-bottom:1px solid var(--line2)}
@media (max-width:600px){section.card.max{inset:0;border-radius:0}} #counters-card .k{margin:0 0 4px}
#tl .card-h{gap:6px 12px} #tl select{font:inherit;max-width:100%;padding:2px 4px;border:1px solid var(--line);border-radius:6px;background:var(--panel);color:var(--fg)}
#tl label{white-space:nowrap} #tl .help{margin-left:auto} #tl[hidden]{display:none}
#bd[hidden]{display:none} #bd .card-h{gap:6px 12px} #bd .help{margin-left:auto} #bd-cmd{margin:2px 0 6px;word-break:break-all}
.card-h .jobs{display:inline-flex;flex-wrap:wrap;gap:4px} section.card.queued{border-style:dashed}
#bd pre{margin:0;max-height:16em;overflow:auto;font-size:12px;line-height:1.4;background:var(--line2);padding:6px 8px;border-radius:4px;white-space:pre-wrap;word-break:break-all}
#lg[hidden]{display:none} #lg .card-h{gap:6px 12px} #lg .help{margin-left:auto} #lg-top{margin:2px 0 6px}
#lg svg{display:block;width:100%;height:90px;overflow:visible} #lg .area{fill:var(--warn-bg)} #lg .ln{fill:none;stroke:var(--warn);stroke-width:1.5}
#lg .lim{stroke:var(--bad);stroke-dasharray:4 3} #lg .q{fill:var(--ok-bg)} #lg text{fill:var(--muted);font-size:11px}
#lg .bar{height:6px;border-radius:3px;background:var(--line);overflow:hidden;max-width:240px} #lg .bar>i{display:block;height:100%;background:var(--ok)}
footer{max-width:1400px;margin:0 auto;padding:0 20px 30px;color:var(--muted);font-size:12px}
.sv-tg{display:inline-flex;vertical-align:middle;margin-left:8px;border:1px solid var(--line);border-radius:6px;overflow:hidden}
.sv-tg button{border:0;background:var(--panel);color:var(--muted);padding:2px 6px;cursor:pointer;display:grid;place-items:center}
.sv-tg button+button{border-left:1px solid var(--line)} .sv-tg button:hover{color:var(--fg)}
.sv-tg button[aria-pressed=true]{background:var(--link-bg);color:var(--link)}
.sv-tg svg{width:16px;height:16px;fill:none;stroke:currentColor;stroke-width:1.3} .sv-norm button{font:12px/16px inherit}
.sv-ctl{display:flex;flex-wrap:wrap;gap:4px 18px;margin:8px 0 4px}
.card-s .st{display:none} .card-s[data-stat=mean] .st-mean,.card-s[data-stat=median] .st-median,.card-s[data-stat=min] .st-min{display:inline}
.sv-stat button{font:12px/16px inherit}
table.card-t tr.sr td{border-top:1px solid var(--line2)} table.card-t .exp{border:0;background:none;color:var(--muted);cursor:pointer;padding:0 4px 0 0;font-size:11px;width:14px}
table.card-t .exp:hover{color:var(--fg)} table.card-t tr.sub td{border-bottom:0;background:var(--panel2,transparent);font-size:12.5px}
table.card-t tr.sub td:nth-child(2){padding-left:18px;white-space:nowrap} table.card-t tr.sd td{padding-top:0;text-align:left!important}
table.card-t tr.sd .flags{display:inline-block;vertical-align:top;margin-left:8px;font-size:12px} table.card-t tr.sd .flags summary{cursor:pointer;color:var(--muted)}
table.card-t tr.sd .flags code{display:block;font-size:11px;color:var(--muted);white-space:normal;overflow-wrap:anywhere;max-width:900px} table.card-t tr.sd .cellg{display:inline}
table.card-t td[data-k]{cursor:default} table.card-t td[data-k]:hover{background:var(--link-bg)} table.card-t td .badge{margin-left:4px}
.sv-dist{display:grid;grid-template-columns:1fr;gap:6px}
svg.sv-c .med{stroke:var(--fg);stroke-width:1.6} svg.sv-c .mean{fill:var(--link)} svg.sv-c .it{fill:var(--muted);opacity:.6}
.sv-tip{position:fixed;z-index:95;width:380px;max-width:calc(100vw - 16px);background:var(--panel);border:1px solid var(--line);border-radius:8px;
  box-shadow:0 6px 24px rgba(0,0,0,.25);padding:8px 10px;font-size:12px;pointer-events:none}
.sv-tip svg{width:100%;height:auto;display:block;margin:4px 0;overflow:visible} .sv-tip svg text{font-size:10px;fill:var(--muted)}
.sv-tip .tmed{stroke:var(--fg);stroke-width:.8;opacity:.5} .sv-tip .tbase{stroke:var(--muted);stroke-width:.8;stroke-dasharray:3 3}
.sv-tip .box{fill:var(--muted);opacity:.4} .sv-tip .med{stroke:var(--fg);stroke-width:1.6} .sv-tip .mean{fill:var(--link)} .sv-tip .wh{stroke:var(--fg);opacity:.6}
.sv-tip .it{fill:var(--muted);opacity:.7} .sv-tip .nums{font:11px ui-monospace,monospace;margin-top:2px;overflow-wrap:anywhere}
.sv-charts{display:grid;grid-template-columns:repeat(auto-fill,minmax(380px,1fr));gap:10px 28px;margin:6px 0 8px}
.sv-charts figure{margin:0} .sv-charts figcaption{font-size:12px;font-weight:600;margin:0 0 2px} .sv-charts figcaption .k{font-weight:normal}
.sv-abs{display:grid;grid-template-columns:repeat(auto-fill,minmax(180px,1fr));gap:4px 16px}
svg.sv-c{width:100%;height:auto;display:block;overflow:visible} svg.sv-c text{font-size:11px;fill:var(--muted)} svg.sv-c text.lab{fill:var(--fg)}
svg.sv-c text.grp{fill:var(--fg);font-weight:600} svg.sv-c .ax{stroke:var(--line)} svg.sv-c .zero{stroke:var(--muted)}
svg.sv-c rect.better{fill:var(--ok)} svg.sv-c rect.worse{fill:var(--bad)} svg.sv-c rect.flat,svg.sv-c rect.na,svg.sv-c rect.base{fill:var(--muted);opacity:.45}
svg.sv-c .wh{stroke:var(--fg);stroke-width:1.2;opacity:.7}
.ftoggle{display:none}
@media (max-width:700px){.ftoggle{display:inline-block} .filterbar:not(.open) .fg{display:none} main{padding:12px 12px 24px} .filterbar .in,.tabsrow .in{padding-left:12px;padding-right:12px} #q{width:100%;margin-left:0}
  .nav{position:static} .card{padding:10px 12px}}
"""

# draws each campaign's summary (`views`) as the reader picked: the table as built, a pivot with the corpora as columns
# and a row per variant and metric, or a chart per metric of Δ against the first variant with its 99.9% CI as whiskers
# (or of the values, a panel per corpus). The view, metrics and scale are remembered in this browser; `apply` redraws.
SUMMARY_JS = r"""
const SV = (() => { try { return JSON.parse(localStorage.getItem('perflab.summary')) || {}; } catch (e) { return {}; } })();
SV.view = SV.view === 'pivot' ? 'table' : SV.view || 'table'; SV.bview = SV.bview === 'pivot' ? 'table' : SV.bview || 'history';
SV.metrics = SV.metrics || ['score']; SV.scale = SV.scale || 'delta'; SV.norm = SV.norm || 'unit'; SV.stat = SV.stat || 'mean';
const svOpen = new Set();  // the card rows expanded to their cells: section id|corpus|variant
const svOff = {};  // per campaign: the variants switched off
let svCorpora = new Set();
const svEsc = s => String(s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'})[c]);
const svPct = (d, sp) => `${d >= 0 ? '+' : ''}${d.toFixed(2)}%` + (sp != null ? ` <span class="pm">± ${sp.toFixed(2)}</span>` : '');
const svDelta = x => x[5] === 'na' ? '<span class="d na" title="the values are about zero: no percent change">–</span>'
  : `<span class="d ${x[5]}">${svPct(x[3], x[4])}</span>`;
const svPm = x => x[2] != null && x[1] ? ` <span class="pm">± ${(100 * x[2] / x[1]).toFixed(1)}%</span>` : '';
const chip = (attr, v, on, label, title) => `<button class="chip" ${attr}="${svEsc(v)}" aria-pressed="${on}"${title ? ` title="${title}"` : ''}>${label}</button>`;
// a branch campaign's views (its history first) are picked apart from the other campaigns'
const svBranch = el => !!(el.closest('section') && el.closest('section').querySelector('.sv-hist'));
const svView = el => svBranch(el) ? SV.bview : SV.view === 'history' ? 'table' : SV.view;
function drawSummaries(corpora) {
  if (corpora) svCorpora = corpora;
  document.querySelectorAll('.sv-tg button[data-sv]').forEach(b => b.setAttribute('aria-pressed', b.dataset.sv === svView(b)));
  for (const h of document.querySelectorAll('.sv-hist')) {
    const on = SV.bview === 'history', sec = h.closest('section');
    h.hidden = !on;
    sec.querySelectorAll('.sv-n').forEach(n => n.hidden = (n.dataset.for === 'history') !== on);
    sec.querySelectorAll('.summ').forEach(s => s.classList.toggle('sv-off', on));
  }
  // a campaign with a "perUnit" has its summary per unit and per op: the one picked shows
  document.querySelectorAll('.sv-tg button[data-sn]').forEach(b => b.setAttribute('aria-pressed', b.dataset.sn === SV.norm));
  for (const el of document.querySelectorAll('.summ[data-norm]')) el.hidden = el.dataset.norm !== SV.norm;
  document.querySelectorAll('.sv-tg button[data-ss]').forEach(b => b.setAttribute('aria-pressed', b.dataset.ss === SV.stat));
  for (const el of document.querySelectorAll('.card-s')) el.dataset.stat = SV.stat;
  for (const tr of document.querySelectorAll('.card-t tr.sr')) svExpand(tr, svOpen.has(svKey(tr)));
  for (const el of document.querySelectorAll('.summ:not([hidden])')) drawSummary(el);
}
const svKey = tr => tr.closest('section').id + '|' + tr.dataset.key;
function svExpand(tr, on) {
  const b = tr.querySelector('.exp');
  if (b) { b.setAttribute('aria-expanded', on); b.textContent = on ? '▾' : '▸'; }
  for (const sub of tr.closest('table').querySelectorAll(`tr.sub[data-of="${tr.dataset.row}"]`)) sub.hidden = !on;
  if (on) svOpen.add(svKey(tr)); else svOpen.delete(svKey(tr));
}
function svModel(el) {
  const data = el._d || (el._d = JSON.parse(el.querySelector('script').textContent));
  const off = svOff[el.closest('section').id] = svOff[el.closest('section').id] || new Set();
  const statOf = r => Array.isArray(r.m) ? r.m : r.m[SV.stat] || r.m.mean || [];
  const ms = data.metrics.map((m, i) => ({...m, i})).filter(m => data.rows.some(r => statOf(r)[m.i] || (r.m.mean || [])[m.i]));
  let sel = ms.filter(m => SV.metrics.includes(m.k)); if (!sel.length) sel = ms.slice(0, 1);
  const variants = [...new Set(data.rows.map(r => r.v))];
  const corpora = [...new Set(data.rows.map(r => r.c))].filter(c => !svCorpora.size || svCorpora.has(c));
  const rowOf = (c, v) => data.rows.find(r => r.c === c && r.v === v);
  const cell = (c, v) => { const r = rowOf(c, v); return r ? statOf(r) : []; };
  // a row's iterations of a metric, per fork, its cells' together
  const forks = (c, v, k) => { const r = rowOf(c, v); return !r || !data.cells ? [] : r.cells.flatMap(j => (data.cells[j].raw || {})[k] || []); };
  return {ms, sel, variants, base: variants[0], vs: variants.filter(v => !off.has(v)), off, corpora, cell, forks, raw: !!data.cells};
}
function drawSummary(el) {
  const view = svView(el);
  el.querySelector('.sv-table').hidden = view !== 'table';
  const alt = el.querySelector('.sv-alt');
  if (view === 'table' || view === 'history') { alt.innerHTML = ''; return; }
  const m = svModel(el);
  let ctl = `<span class="fg"><span class="fl">metric</span>${m.ms.map(x => chip('data-sm', x.k, m.sel.includes(x), x.h)).join('')}</span>`;
  if (m.variants.length > 2)
    ctl += `<span class="fg"><span class="fl">variant</span>${m.variants.map(v => chip('data-svv', v, !m.off.has(v), svEsc(v))).join('')}</span>`;
  const other = m.raw ? ['dist', 'distribution', "each variant's iterations: box from p25 to p75, whiskers min to max, the median a line, the mean a dot"]
                      : ['abs', 'abs', 'the values, from zero'];
  const scale = SV.scale === 'delta' ? 'delta' : other[0];
  if (view === 'chart')
    ctl += `<span class="fg"><span class="fl">scale</span>${chip('data-sc', 'delta', scale === 'delta', 'Δ %', 'against ' + svEsc(m.base) + ', the ' + SV.stat + "'s")}${chip('data-sc', other[0], scale !== 'delta', other[1], other[2])}</span>`;
  alt.innerHTML = `<div class="sv-ctl">${ctl}</div>` + (!m.corpora.length ? '<p class="k">No corpus matches the filter.</p>'
    : `<div class="sv-charts">${m.sel.map(x => scale === 'dist' ? svDist(m, x) : scale === 'abs' ? svAbs(m, x) : svBars(m, x)).join('')}</div>`);
}
const svStep = span => { const p = Math.pow(10, Math.floor(Math.log10(span / 4))), r = span / 4 / p; return p * (r >= 5 ? 5 : r >= 2 ? 2 : 1); };
// Δ% against the first variant per corpus and variant, whiskers its 99.9% CI; coloured only when that excludes zero
function svBars({vs, base, corpora, cell}, m) {
  const others = vs.filter(v => v !== base);
  const cap = `<figcaption>${m.h} <span class="k">Δ against ${svEsc(base)}, ${m.up ? 'higher' : 'lower'} is better</span></figcaption>`;
  if (!others.length) return `<figure>${cap}<p class="k">Only the baseline is shown.</p></figure>`;
  const xs = corpora.flatMap(c => others.map(v => cell(c, v)[m.i]).filter(x => x && x[3] != null && x[5] !== 'na'));
  // the axis spans the data and zero, so one-sided changes use the whole width
  let lo = Math.min(0, ...xs.map(x => x[3] - (x[4] || 0))), hi = Math.max(0, ...xs.map(x => x[3] + (x[4] || 0)));
  if (hi - lo < 2) { const c = (hi + lo) / 2; lo = Math.min(0, c - 1); hi = Math.max(0, c + 1); }
  const pad = (hi - lo) * 0.05; lo -= lo < 0 ? pad : 0; hi += hi > 0 ? pad : 0;
  const step = svStep(hi - lo);
  const W = 440, L = 110, R = 52, G = lo < 0 ? 44 : 4, RH = 17, GH = 16, k = (W - L - G - R) / (hi - lo), X = d => L + G + (d - lo) * k, mid = X(0);
  let y = 4, bars = '';
  for (const c of corpora) {
    bars += `<text class="grp" x="0" y="${y + 11}">${svEsc(c)}</text>`; y += GH;
    for (const v of others) {
      const x = cell(c, v)[m.i];
      bars += `<text class="lab" x="${L - 8}" y="${y + 11}" text-anchor="end">${svEsc(v)}</text>`;
      if (x && x[3] != null && x[5] !== 'na') {
        const d = x[3], sp = x[4], x0 = Math.min(X(0), X(d)), lo = d - (sp || 0), hi = d + (sp || 0);
        bars += `<rect class="${x[5]}" x="${x0}" y="${y + 3}" width="${Math.max(1, Math.abs(X(d) - X(0)))}" height="${RH - 6}" rx="1.5"><title>${svEsc(c)} · ${svEsc(v)}: ${d.toFixed(2)}%${sp != null ? ' ± ' + sp.toFixed(2) : ''}</title></rect>`;
        if (sp != null) bars += `<path class="wh" d="M${X(lo)} ${y + RH / 2}H${X(hi)}M${X(lo)} ${y + 5}v${RH - 10}M${X(hi)} ${y + 5}v${RH - 10}"/>`;
        const out = d < 0 ? Math.min(X(lo), X(d)) - 4 : Math.max(X(hi), X(d)) + 4;
        bars += `<text x="${out}" y="${y + 11}" text-anchor="${d < 0 ? 'end' : 'start'}">${d >= 0 ? '+' : ''}${d.toFixed(1)}%</text>`;
      } else bars += `<text x="${mid + 4}" y="${y + 11}">${x ? '–' : 'no data'}</text>`;
      y += RH;
    }
    y += 4;
  }
  let grid = '';
  for (let t = Math.ceil(lo / step) * step; t <= hi + 1e-9; t += step) {
    const z = Math.abs(t) < 1e-9;
    grid += `<line class="${z ? 'zero' : 'ax'}" x1="${X(t)}" x2="${X(t)}" y1="0" y2="${y}"${z ? '' : ' stroke-dasharray="2 3"'}/>`
      + `<text x="${X(t)}" y="${y + 12}" text-anchor="middle">${z ? '0' : (t > 0 ? '+' : '') + +t.toFixed(2) + '%'}</text>`;
  }
  return `<figure>${cap}<svg class="sv-c" viewBox="0 0 ${W} ${y + 16}">${grid}${bars}</svg></figure>`;
}
// the values from zero, a panel per corpus (their scales differ), whiskers ± their 99.9% CI over forks
function svAbs({vs, base, corpora, cell}, m) {
  const W = 220, L = 64, R = 58, RH = 17;
  const panels = corpora.map(c => {
    const xs = vs.map(v => cell(c, v)[m.i]), mx = Math.max(...xs.map(x => x && x[1] != null ? x[1] + (x[2] || 0) : 0)) || 1;
    const X = n => L + n / mx * (W - L - R);
    let s = `<text class="grp" x="0" y="11">${svEsc(c)}</text>`, y = 16;
    vs.forEach((v, i) => {
      const x = xs[i];
      s += `<text class="lab" x="${L - 6}" y="${y + 11}" text-anchor="end">${svEsc(v)}</text>`;
      if (x && x[1] != null) {
        s += `<rect class="${v === base ? 'base' : x[5]}" x="${L}" y="${y + 3}" width="${Math.max(1, X(x[1]) - L)}" height="${RH - 6}" rx="1.5"><title>${svEsc(c)} · ${svEsc(v)}: ${svEsc(x[0])}</title></rect>`;
        if (x[2]) s += `<path class="wh" d="M${X(x[1] - x[2])} ${y + RH / 2}H${X(x[1] + x[2])}M${X(x[1] - x[2])} ${y + 5}v${RH - 10}M${X(x[1] + x[2])} ${y + 5}v${RH - 10}"/>`;
        s += `<text x="${X(x[1] + (x[2] || 0)) + 4}" y="${y + 11}">${svEsc(x[0].replace(/<[^>]*>/g, ''))}</text>`;
      }
      y += RH;
    });
    return `<svg class="sv-c" viewBox="0 0 ${W} ${y + 4}"><line class="ax" x1="${L}" x2="${L}" y1="16" y2="${y}"/>${s}</svg>`;
  });
  return `<figure><figcaption>${m.h} <span class="k">from zero; coloured by Δ against ${svEsc(base)}</span></figcaption><div class="sv-abs">${panels.join('')}</div></figure>`;
}
// each variant's iterations of metric `m`, a panel per corpus (their scales differ): box p25-p75, whiskers min-max,
// the median a line, the mean a dot, every iteration a faint dot beneath
function svDist({vs, base, corpora, forks}, m) {
  const W = 440, L = 90, R = 16, RH = 22;
  const panels = corpora.map(c => {
    const xs = vs.map(v => forks(c, v, m.k).flat()), all = xs.flat();
    if (!all.length) return `<p class="k">${svEsc(c)}: no per-iteration samples</p>`;
    let lo = Math.min(...all), hi = Math.max(...all); if (hi === lo) { lo *= 0.99; hi *= 1.01; }
    const X = x => L + (x - lo) / (hi - lo) * (W - L - R);
    let s = `<text class="grp" x="0" y="11">${svEsc(c)}</text>`, y = 16;
    vs.forEach((v, i) => {
      const d = svDescribe(xs[i]);
      s += `<text class="lab" x="${L - 6}" y="${y + 12}" text-anchor="end">${svEsc(v)}</text>`;
      if (d) {
        const cls = v === base ? 'base' : 'flat';
        s += `<path class="wh" d="M${X(d.min)} ${y + 9}H${X(d.max)}"/>`
          + `<rect class="${cls}" x="${X(d.p25)}" y="${y + 3}" width="${Math.max(1, X(d.p75) - X(d.p25))}" height="12" rx="1.5" opacity="0.55"><title>${svEsc(c)} · ${svEsc(v)}: ${svStats(d, m.kind)}</title></rect>`
          + `<path class="med" d="M${X(d.median)} ${y + 1}v16"/><circle class="mean" cx="${X(d.mean)}" cy="${y + 9}" r="2.4"/>`
          + xs[i].map((x, j) => `<circle class="it" cx="${X(x).toFixed(1)}" cy="${y + 18 + (j % 3)}" r="0.9"/>`).join('');
      }
      y += RH;
    });
    const ticks = [lo, (lo + hi) / 2, hi].map(t => `<text x="${X(t)}" y="${y + 10}" text-anchor="middle">${svFmt(t, m.kind)}</text>`).join('');
    return `<svg class="sv-c" viewBox="0 0 ${W} ${y + 14}">${s}${ticks}</svg>`;
  });
  return `<figure><figcaption>${m.h} <span class="k">every measured iteration; box p25–p75, whiskers min–max, line the median, dot the mean</span></figcaption><div class="sv-dist">${panels.join('')}</div></figure>`;
}
function svDescribe(xs) {
  if (!xs || !xs.length) return null;
  const a = [...xs].sort((x, y) => x - y), q = p => a[Math.min(a.length - 1, Math.max(0, Math.round(p * (a.length - 1))))];
  const mean = a.reduce((s, x) => s + x, 0) / a.length;
  const sd = a.length > 1 ? Math.sqrt(a.reduce((s, x) => s + (x - mean) ** 2, 0) / (a.length - 1)) : 0;
  const median = a.length % 2 ? a[(a.length - 1) / 2] : (a[a.length / 2 - 1] + a[a.length / 2]) / 2;
  return {n: a.length, min: a[0], p25: q(0.25), median, mean, p75: q(0.75), max: a[a.length - 1], cv: mean ? sd / mean : null};
}
function svFmt(x, kind) {
  const a = Math.abs(x);
  if (kind === 'alloc') return a >= 1e9 ? (x / 1e9).toFixed(2) + 'GB' : a >= 1e6 ? (x / 1e6).toFixed(1) + 'MB' : a >= 1e3 ? (x / 1e3).toFixed(1) + 'kB' : x.toFixed(0) + 'B';
  if (kind === 'count' || kind === 'total') return a >= 1e9 ? (x / 1e9).toPrecision(3) + 'G' : a >= 1e6 ? (x / 1e6).toPrecision(3) + 'M' : a >= 1e3 ? (x / 1e3).toPrecision(3) + 'k' : x.toPrecision(3);
  if (kind === 'pct') return x.toFixed(1) + '%';
  return a >= 100 ? Math.round(x).toLocaleString() : x.toPrecision(4);
}
const svStats = (d, kind) => `n ${d.n} · min ${svFmt(d.min, kind)} · p25 ${svFmt(d.p25, kind)} · median ${svFmt(d.median, kind)} · mean ${svFmt(d.mean, kind)} · p75 ${svFmt(d.p75, kind)} · max ${svFmt(d.max, kind)}` + (d.cv != null ? ` · cv ${(100 * d.cv).toFixed(1)}%` : '');
// the hover panel of a value in a card's table: its iterations in run order (a colour per fork, warmup faint,
// iterations other load disturbed marked), against the baseline's on one axis, and their numbers
const svTip = document.createElement('div'); svTip.className = 'sv-tip'; svTip.hidden = true;
if (document.body) document.body.appendChild(svTip); else document.addEventListener('DOMContentLoaded', () => document.body.appendChild(svTip));
function svPanel(td) {
  const el = td.closest('.card-s'), data = el._d || (el._d = JSON.parse(el.querySelector('script').textContent));
  const k = td.dataset.k, mi = data.metrics.findIndex(x => x.k === k), metric = data.metrics[mi] || {h: k, kind: 'score'};
  let cells, title, row;
  if (td.dataset.cell != null) { const c = data.cells[+td.dataset.cell]; cells = [c]; row = data.rows.find(r => r.cells.includes(+td.dataset.cell)); title = `${c.c} · ${c.v} #${c.r}`; }
  else { row = data.rows[+td.dataset.row]; cells = row.cells.map(j => data.cells[j]); title = `${row.c} · ${row.v}`; }
  const forks = cells.flatMap(c => (c.raw[k] || []).map((f, i) => ({xs: f, warm: k === 'score' ? (c.warm[i] || []) : [], dist: c.dist[i] || []})));
  if (!forks.length) return null;
  const baseRow = row && row.base !== row.v ? data.rows.find(r => r.c === row.c && r.v === row.base) : null;
  const baseXs = baseRow ? baseRow.cells.flatMap(j => (data.cells[j].raw[k] || []).flat()) : [];
  const xs = forks.flatMap(f => f.xs), d = svDescribe(xs), bd = svDescribe(baseXs);
  const W = 360, H = 70, all = forks.flatMap(f => [...f.warm, ...f.xs]), n = all.length;
  // the scale spans the measured iterations, this row's and the baseline's: warmup beyond them is drawn as a triangle at the edge it passed
  let lo = Math.min(...xs, ...baseXs), hi = Math.max(...xs, ...baseXs); if (hi === lo) { lo *= 0.99; hi *= 1.01; }
  const Y = x => 6 + (1 - (Math.min(hi, Math.max(lo, x)) - lo) / (hi - lo)) * (H - 12), X = i => 4 + i / Math.max(1, n - 1) * (W - 8);
  const COL = ['#4f8ef7', '#e8590c', '#2f9e44', '#ae3ec9', '#f08c00', '#1098ad'];
  let i = 0, run = '';
  forks.forEach((f, fi) => {
    const col = COL[fi % COL.length];
    f.warm.forEach(x => {
      const cx = X(i).toFixed(1), cy = Y(x).toFixed(1), t = x > hi ? 1 : x < lo ? -1 : 0;
      run += t ? `<path d="M${cx} ${cy}m-2.2 ${2.2 * t}h4.4l-2.2 ${-4 * t}z" fill="${col}" opacity="0.35"><title>warmup ${svFmt(x, metric.kind)}, beyond the axis</title></path>`
        : `<circle cx="${cx}" cy="${cy}" r="1.3" fill="${col}" opacity="0.25"/>`; i++; });
    f.xs.forEach((x, j) => { run += `<circle cx="${X(i).toFixed(1)}" cy="${Y(x).toFixed(1)}" r="1.8" fill="${col}"/>`;
      if (f.dist[j]) run += `<circle cx="${X(i).toFixed(1)}" cy="${Y(x).toFixed(1)}" r="3.2" fill="none" stroke="#e03131"><title>disturbed by other load</title></circle>`; i++; });
  });
  const hl = (x, cls) => `<line class="${cls}" x1="0" x2="${W}" y1="${Y(x).toFixed(1)}" y2="${Y(x).toFixed(1)}"/>`;
  run = hl(d.median, 'tmed') + (bd ? hl(bd.median, 'tbase') : '') + run;
  // against the baseline, on one axis
  const SX = x => 60 + (x - lo) / (hi - lo) * (W - 70);
  const strip = (ds, xs, y, label) => !ds ? '' : `<text x="56" y="${y + 4}" text-anchor="end">${svEsc(label)}</text>`
    + `<path class="wh" d="M${SX(ds.min)} ${y}H${SX(ds.max)}"/><rect x="${SX(ds.p25)}" y="${y - 5}" width="${Math.max(1, SX(ds.p75) - SX(ds.p25))}" height="10" class="box"/>`
    + `<path class="med" d="M${SX(ds.median)} ${y - 7}v14"/><circle class="mean" cx="${SX(ds.mean)}" cy="${y}" r="2.4"/>`
    + xs.map((x, j) => `<circle class="it" cx="${SX(x).toFixed(1)}" cy="${y + 9 + (j % 3)}" r="0.9"/>`).join('');
  const cmp = `<svg viewBox="0 0 ${W} ${bd ? 58 : 30}">${strip(d, xs, 10, row ? row.v : '')}${bd ? strip(bd, baseXs, 38, row.base) : ''}</svg>`;
  return `<b>${svEsc(title)}</b> <span class="k">${metric.h}</span>`
    + `<svg viewBox="0 0 ${W} ${H}" class="run">${run}</svg><div class="k">run order: a colour per fork${forks.some(f => f.warm.length) ? ', warmup faint (a triangle: beyond the axis)' : ''}; `
    + `line: its median${bd ? ', dashed: ' + svEsc(row.base) + "'s" : ''}</div>${cmp}<div class="nums">${svStats(d, metric.kind)}</div>`
    + (bd ? `<div class="nums k">${svEsc(row.base)}: ${svStats(bd, metric.kind)}</div>` : '')
    + (td.dataset.row != null && row.w && row.w[k] ? row.w[k].map(w => `<div class="warn" style="margin-top:6px">⚠ ${svEsc(w)}</div>`).join('') : '')
    + (td.dataset.row != null && SV.stat === 'mean' ? `<div class="k" style="margin-top:6px">${svEsc(data.jmhNote)}</div>` : '');
}
document.addEventListener('mouseover', e => {
  const td = e.target.closest && e.target.closest('.card-s td[data-k]');
  if (!td) { if (!e.target.closest || !e.target.closest('.sv-tip')) svTip.hidden = true; return; }
  if (svTip._td === td && !svTip.hidden) return;
  const h = svPanel(td);
  if (!h) { svTip.hidden = true; return; }
  svTip.innerHTML = h; svTip._td = td; svTip.hidden = false;
  const r = td.getBoundingClientRect(), w = svTip.offsetWidth, ht = svTip.offsetHeight;
  svTip.style.left = Math.max(8, Math.min(innerWidth - w - 8, r.right - w)) + 'px';
  svTip.style.top = (r.bottom + ht + 8 > innerHeight ? Math.max(8, r.top - ht - 6) : r.bottom + 6) + 'px';
});
addEventListener('scroll', () => { svTip.hidden = true; }, {passive: true});
// + and − expand or collapse every row of the card under the pointer (else every card)
let svHover = null;
document.addEventListener('mouseover', e => { svHover = e.target.closest && e.target.closest('section.card'); });
document.addEventListener('keydown', e => {
  if (e.ctrlKey || e.metaKey || e.altKey || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)) return;
  if (e.key !== '+' && e.key !== '=' && e.key !== '-') return;
  for (const tr of (svHover || document).querySelectorAll('.card-t tr.sr')) svExpand(tr, e.key !== '-');
});
document.addEventListener('click', e => {
  const x = e.target.closest('.card-t .exp');
  if (x) { const tr = x.closest('tr'); svExpand(tr, x.getAttribute('aria-expanded') !== 'true'); return; }
  const b = e.target.closest('[data-sv],[data-sm],[data-svv],[data-sc],[data-sn],[data-ss]');
  if (!b) return;
  const el = b.closest('section') && b.closest('section').querySelector('.summ:not([hidden])');
  if (b.dataset.sv && svBranch(b)) SV.bview = b.dataset.sv;
  else if (b.dataset.sv) SV.view = b.dataset.sv;
  else if (b.dataset.sn) SV.norm = b.dataset.sn;
  else if (b.dataset.ss) SV.stat = b.dataset.ss;
  else if (b.dataset.sc) SV.scale = b.dataset.sc;
  else if (b.dataset.sm) {
    // this campaign's metrics after the click (never none), kept beside those of campaigns with other metrics
    const m = svModel(el), now = new Set(m.sel.map(x => x.k)), k = b.dataset.sm;
    if (now.has(k)) { if (now.size > 1) now.delete(k); } else now.add(k);
    SV.metrics = [...SV.metrics.filter(x => !m.ms.some(y => y.k === x)), ...m.ms.map(y => y.k).filter(x => now.has(x))];
  } else {
    const m = svModel(el), v = b.dataset.svv;
    if (m.off.has(v)) m.off.delete(v); else if (m.vs.length > 1) m.off.add(v);
  }
  try { localStorage.setItem('perflab.summary', JSON.stringify(SV)); } catch (e) {}
  drawSummaries();
  // drawn at its width once shown, and in the statistic picked
  if ((b.dataset.ss || b.dataset.sv && svBranch(b)) && typeof BH !== 'undefined') BH.draw(svCorpora);
});
"""

# what the page's intro may use: a lead paragraph, idea cards, numbered steps and a glossary (see examples/sample/site-intro.html)
INTRO_CSS = """
.intro{margin:4px 0 8px} .intro .lead{font-size:16px;line-height:1.6;max-width:860px;margin:0 0 16px}
.intro h3{font-size:13px;margin:18px 0 8px;color:var(--muted);text-transform:uppercase;letter-spacing:.06em}
.ideas{display:grid;grid-template-columns:repeat(5,1fr);gap:12px} @media (max-width:1150px){.ideas{grid-template-columns:repeat(3,1fr)}} @media (max-width:700px){.ideas{grid-template-columns:1fr}}
.idea{background:var(--panel);border:1px solid var(--line);border-top:3px solid var(--brand);border-radius:10px;padding:12px 14px}
.idea b{display:block;margin-bottom:4px;font-size:13.5px} .idea p{margin:0;color:var(--muted);font-size:12.5px;line-height:1.55}
.intro .cols{display:grid;grid-template-columns:3fr 2fr;gap:20px} @media (max-width:860px){.intro .cols{grid-template-columns:1fr}}
ol.steps{counter-reset:s;display:grid;gap:8px;padding:0;margin:0;list-style:none}
ol.steps li{counter-increment:s;position:relative;padding:10px 14px 10px 50px;background:var(--panel);border:1px solid var(--line);border-radius:10px;line-height:1.55}
ol.steps li::before{content:counter(s);position:absolute;left:14px;top:10px;width:24px;height:24px;border-radius:50%;background:var(--brand);color:#fff;font-weight:700;font-size:12px;display:grid;place-items:center}
dl.terms{margin:0;display:grid;gap:8px} dl.terms>div{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:8px 12px}
dl.terms dt{font-weight:600} dl.terms dd{margin:2px 0 0;color:var(--muted);font-size:12.5px;line-height:1.5}
.intro .note{color:var(--muted);font-size:12.5px;margin:14px 0 0}
"""


def title_of():
    """The project's title for the page: [index] title in perflab.toml, else the project directory's name."""
    c = config.get()
    return c.get("index", "title") or os.path.basename(os.path.normpath(c.root))


def build(campaigns, runs=None, out=None, title=None, intro="", footer="", live=True):
  """See _build. The live index keeps the summaries' bootstraps between builds (<campaigns>/.cache/boot.json)."""
  if live:
      metrics.boot_cache(os.path.join(campaigns, ".cache", "boot.json"))
  try:
      return _build(campaigns, runs, out, title, intro, footer, live)
  finally:
      metrics.boot_cache_save()


def _build(campaigns, runs=None, out=None, title=None, intro="", footer="", live=True):
  """One page over the project's campaigns (<campaigns>) and runs of `perflab run` (<runs>, default [paths] runs): an
  intro when one is given, the campaigns, the runs' PMU counters side by side, and the runs. `perflab serve` and the
  campaigns' tools write it to <campaigns>/index.html (`out` by default); `perflab site` and `perflab share` to the site's
  root, not `live` (a published copy: nothing runs there, so it polls for nothing)."""
  global root, CAMPAIGNS, HOME
  CAMPAIGNS = campaigns
  runs = runs or config.get().runs
  out = out or os.path.join(campaigns, "index.html")
  root = os.path.dirname(os.path.abspath(out))
  HOME = os.path.abspath(out)
  os.makedirs(campaigns, exist_ok=True)
  title = title or title_of()
  camp_sections, run_sections = [], []
  facet = {"benchmark": set(), "tool": set(), "corpus": set()}
  timeline_cells = []  # (mtime, value, label, group) of cells with an iterations.tsv, for the timeline panel
  for spec_dir in glob.glob(os.path.join(campaigns, "*/")):
      name = os.path.basename(spec_dir.rstrip("/"))
      rows, whens, corpora, cells, counts, benches, tools, recs = [], [], set(), {}, {}, set(), set(), []
      for corpus_dir in sorted(glob.glob(os.path.join(spec_dir, "*/"))):
          corpus = os.path.basename(corpus_dir.rstrip("/"))
          if corpus.startswith("diff-"):
              continue
          for variant_dir in sorted(glob.glob(os.path.join(corpus_dir, "*/"))):
              variant = os.path.basename(variant_dir.rstrip("/"))
              for cell in sorted(glob.glob(os.path.join(variant_dir, "*"))):
                  if os.path.isdir(cell) and os.path.basename(cell).isdigit():
                      ver = specs.of_cell(cell)
                      counts[ver] = counts.get(ver, 0) + 1
                      b, t = runinfo.facets(cell)
                      benches |= set(b.split()); tools.add(t)
                      if os.path.exists(os.path.join(cell, "iterations.tsv")):
                          timeline_cells.append((os.path.getmtime(os.path.join(cell, "iterations.tsv")), os.path.relpath(cell, root) + "/",
                                                 f"{name} · {corpus} · {variant} #{os.path.basename(cell)}", "campaign cells"))
                      row = cell_row(name, corpus, variant, cell)
                      if row:
                          rows.append(row[0]); whens.append(row[1]); corpora.add(row[2])
                          recs.append(cell_rec(row, corpus, variant, cell))
                          if row[3]:
                              cells.setdefault(corpus, {}).setdefault(row[3][0], []).append(row[3])
      # a profdiff output directory: its compare page (each event's graphs as tabs), else its graphs
      diffs = sorted(f for d in glob.glob(os.path.join(spec_dir, "diff-*/"))
                     for f in ([os.path.join(d, "compare.html")] if os.path.exists(os.path.join(d, "compare.html"))
                               else glob.glob(os.path.join(d, "*.html"))))
      # perflab inlinetree pages: the cells' compilation units compared, one per event
      trees_ = sorted(glob.glob(os.path.join(spec_dir, "inlinetree*.html")))
      # perflab asm diff pages: two variants' machine code of a method
      asm_pages = sorted(glob.glob(os.path.join(spec_dir, "asm-diff-*.html")))
      prog = progress(spec_dir)
      history = branchview.parts(spec_dir, root, config.get().corpus_param)
      if not rows and not diffs and not trees_ and not asm_pages and not prog and not history:
          continue
      sid = "c-" + esc(name)
      diff_html = (f'<div class="diffs" data-lb-group="{esc(name)} · differential flame graphs"><span class="k">Differential flame graphs (a → b)</span>'
                   + "".join(link(d, os.path.basename(os.path.dirname(d)).removeprefix("diff-"), "diff|" + os.path.basename(os.path.dirname(d)).removeprefix("diff-"))
                             for d in diffs) + "</div>") if diffs else ""
      ev_of = lambda f: os.path.basename(f)[:-5].removeprefix("inlinetree").lstrip("-") or "inline tree"
      diff_html += (f'<div class="diffs" data-lb-group="{esc(name)} · inline trees"><span class="k">Inline trees (perflab inlinetree)</span>'
                    + "".join(link(f, ev_of(f), "inlinetree|" + ev_of(f), "What the JIT inlined where, per build, against a baseline")
                              for f in trees_) + "</div>") if trees_ else ""
      asm_of = lambda f: os.path.basename(f)[:-5].removeprefix("asm-diff-")
      diff_html += (f'<div class="diffs" data-lb-group="{esc(name)} · machine code"><span class="k">Machine code (perflab asm diff)</span>'
                    + "".join(link(f, asm_of(f), "asm|" + asm_of(f), "Two variants' machine code of a method, by source line")
                              for f in asm_pages) + "</div>") if asm_pages else ""
      last = max(whens) if whens else os.path.getmtime(spec_dir)
      when = span(min(whens), last) if whens else stamp(last)
      has_notes = os.path.exists(os.path.join(spec_dir, "NOTES.md"))
      report = os.path.join(spec_dir, "report.md")
      buttons = ('<button type="button" class="btn max-btn" title="Maximize (its link, #c-…, opens it so)">⤢</button>'
                 + (link(runinfo.md_page(report, os.path.join(spec_dir, "report.html"), f"{name}: report", home=HOME), "report", "report",
                         "The campaign's report (perflab ab report)") if os.path.exists(report) else ""))
      try:  # shared (perflab share): its site, as last published
        sh = json.load(open(os.path.join(spec_dir, "share.json")))
        buttons += (f'<a class="btn" href="{esc(sh["url"])}" target="_blank" rel="noopener" title="Shared {esc(sh.get("at", ""))}'
                    f'{" with " + ", ".join(sh.get("depth") or []) if sh.get("depth") else ", results only"}">shared ↗</a>')
      except (OSError, ValueError, KeyError, TypeError):
        pass
      units = {c[7] for vs in cells.values() for cs in vs.values() for c in cs}
      heads = [(esc(unit(units.pop())) if len(units) == 1 else "score", n) if h == "{unit}" else (esc(config.get().corpus_param), n) if h == "{corpus}" else (h, n)
               for h, n in CELL_HEADS]
      try:
          spec_json = json.load(open(os.path.join(spec_dir, "spec.json")))
      except (OSError, ValueError):
          spec_json = {}
      paired, per_unit = list(spec_json.get("paired") or []), spec_json.get("perUnit")
      if paired:
          summ = summary(name, cells)
      else:
          order = branchview.variant_order(spec_dir, spec_json)
          try:
              planned = [(c, v, r) for c in spec_json["corpora"] for v in order for r in range(1, spec_json.get("rounds", 2) + 1)]
          except (KeyError, TypeError):
              planned = []
          run_at = running_cell(name)
          run_left = running_eta(name, run_at)
          summ = (card_summary(recs, order, planned, per_unit, "unit", run_at, run_left) + card_summary(recs, order, planned, None, "op", run_at, run_left) if per_unit
                  else card_summary(recs, order, planned, running=run_at, left=run_left, timing=not spec_json.get("asm"))) if recs or planned else ""
      about = ("an asm capture: its forks printed machine code, so its scores are not timings and have no Δ; ▸ shows a row's cells and their <b>asm</b> pages"
               if spec_json.get("asm") else
               f"means over forks, each alternating {esc(', '.join(paired))}; Δ against {esc(paired[0])} within each fork" if paired
               else "Δ against the first variant; counters of the benchmark threads; ▸ shows a row's cells, a value's hover its distribution"
               + (f"; per {esc(metrics.unit_name(per_unit))}: counts, allocation and the score divided by the <code>{esc(per_unit)}</code> counter per op"
                  if per_unit and not paired else ""))
      # the cells: open while they are what there is to see (no summary yet, a cell running) or carry flame graphs
      cells_open = not summ or any(' data-running="1"' in r[0] or ' data-profiled="1"' in r[0] for r in rows)
      cells_html = "" if not paired else (f'<details class="cells" id="{sid}-cells"{" open" if cells_open else ""}><summary><b>Cells</b> <span class="k">{len(rows)}: '
                    f'{"forks of the paired run" if paired else "one per variant and round"}; timelines and flame graphs</span></summary>'
                    f'{table(heads, rows)}</details>') if rows else ""
      single = " single-ver" if len(counts) <= 1 else ""
      facet["benchmark"] |= benches; facet["tool"] |= tools; facet["corpus"] |= corpora
      profiled = any(' data-profiled="1"' in r[0] for r in rows)
      now_running = " running-now" if campaign_active(name) else ""
      camp_sections.append((last, f'<section class="card campaign{single}{now_running}" id="{sid}" data-last="{last:.0f}" data-notes="{1 if has_notes else 0}" '
                                  f"data-iters='{esc(json.dumps(planned_iters(spec_json), separators=(',', ':')))}' "
                                  f'data-benchmark="{esc(" ".join(sorted(benches)))}" data-tool="{esc(" ".join(sorted(tools)))}" '
                                  f'data-corpus="{esc(" ".join(sorted(corpora)))}" data-profiled="{1 if profiled else 0}">'
                                  f'{card_head("campaign", name, progress_badge(prog, name) + testbed_badge(spec_dir), when, buttons)}'
                                  f'{variants_panel(spec_dir)}{notes(os.path.join(spec_dir, "NOTES.md"))}{kperf_note(spec_dir)}{diff_html}{spec_history(spec_dir, counts, sid)}'
                                  f'{summary_block(about, summ, history, norm_toggle(per_unit) if per_unit and not paired else "", not paired)}{cells_html}</section>'))
  run_dirs = sorted(glob.glob(os.path.join(runs, "*/"))) if runs and os.path.isdir(runs) else []
  RUN_NAMES.clear(); RUN_NAMES.update(os.path.basename(r.rstrip("/")) for r in run_dirs)
  for run in run_dirs:
      sec = run_section(run)
      if sec:
          run_sections.append(sec)
          b, t = runinfo.facets(run)
          facet["benchmark"] |= set(b.split()); facet["tool"].add(t)
          corpus = run_args(run)[1].get(config.get().get("benchmark", "corpus"), "")
          facet["corpus"].update(corpus_keys(corpus))
          tsv = os.path.join(run, "iterations.tsv")
          if os.path.exists(tsv):
              timeline_cells.append((os.path.getmtime(tsv), os.path.relpath(run, root).rstrip("/") + "/",
                                     os.path.basename(run.rstrip('/')), "runs"))
  newest = lambda secs: "".join(hashed(h) for _, h in sorted(secs, key=lambda x: -x[0]))
  n_counters, counters_html = runinfo.counters(run_dirs)
  options = "".join(f'<optgroup label="{g}">' + "".join(f'<option value="{esc(v)}">{esc(l)}</option>'
                                                        for _, v, l, gg in sorted(timeline_cells, reverse=True) if gg == g) + "</optgroup>"
                    for g in ("runs", "campaign cells") if any(c[3] == g for c in timeline_cells))
  groups = "".join(f'<span class="fg"><span class="fl">{esc(config.get().corpus_param) if f == "corpus" else f}</span>' + "".join(f'<button class="chip" data-f="{f}" data-v="{esc(v)}">{esc(v)}</button>'
                                                                           for v in sorted(vs, key=lambda v: [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", v)])) + "</span>"
                   for f, vs in facet.items() if len(vs) > 1)
  kinds = "".join(f"<li><b>{esc(k)}</b>: {esc(regraph.KIND_HELP[k])}</li>" for k in regraph.kinds() if k in regraph.KIND_HELP)
  help_html = ui.help_popover(
      "<p style='margin-top:0'>Newest first in each section. A <b>campaign</b> compares variants over rounds; a <b>run</b> is one "
      "<code>perflab run</code>. The chips filter campaigns, runs and counters together.</p>"
      "<p>Timelines, flame graphs and reports open over this page: chips switch between the graphs of the same run or cell, "
      "<b>[</b> and <b>]</b> step, <b>↗</b> opens one in a new tab, Esc closes. Dashed buttons are not rendered yet; "
      f"they turn into links when <code>perflab regraph</code> finishes.</p><p style='margin-bottom:0'>Graph kinds:</p><ul style='margin:2px 0;padding-left:18px'>{kinds}</ul>", right=True)
  tl_help = ui.help_popover("Each fork from JVM start to exit. Iterations appear as they finish; counter lanes (xctrace) once the fork has "
                            "finished. Wheel or pinch to zoom, drag or swipe sideways to pan, double-click to reset; <b>now ⇥</b> follows the newest iterations (as does panning to the end), <b>⇤ start</b> goes to the beginning.", right=True)
  # the perflab server's tabs (queue, storage, its projects), drawn when the server serves this index (under /p/<project>/)
  tabs = ('<span id="srv-tabs" hidden></span>'
          + (f'<a href="#overview" data-sec="overview">Overview</a>' if intro else "")
          + f'<a href="#campaigns" data-sec="campaigns">Campaigns<span class="n" id="n-campaigns">{len(camp_sections)}</span></a>'
          + (f'<a href="#counters" data-sec="counters">Counters<span class="n">{n_counters}</span></a>' if n_counters else "")
          + (f'<a href="#runs" data-sec="runs">Runs<span class="n" id="n-runs">{len(run_sections)}</span></a>' if live or run_sections else ""))
  running_json = os.path.relpath(os.path.join(campaigns, ab.RUNNING_NAME), root)
  loadgate_json = os.path.relpath(os.path.join(campaigns, loadgate.STATE_NAME), root)
  build_json = os.path.relpath(os.path.join(campaigns, jmh.BUILD_STATE), root)
  bd_help = ui.help_popover("A run or campaign in launch mode builds once (per build of a campaign with <code>builds</code>) before its "
                            "first cell: the build's command, how long it has run and the last lines of its log, as it writes them.", right=True)
  lg_help = ui.help_popover("A campaign with a <code>loadgate</code> waits before each cell until the load of other processes stays under "
                            "its limit, and the machine's thermal state under serious, for its quiet period. Other load in cores, sampled "
                            "every 5 s; the dashed line is the limit, the green band the quiet time so far. Below the chart: the top processes "
                            "of the last sample and the machine's state (thermal, power, memory).", right=True)
  counters_sec = (f'<h2 class="sec" id="counters">PMU counters <span class="k">by run, benchmark thread only (xctrace)</span></h2>'
                  + hashed(f'<section class="card" id="counters-card"><p class="k">Misses per 1,000 instructions; top-down shares of issue slots when a run used the '
                           f'CPU Counters template. Each run name links to its card.</p>{counters_html}</section>')) if counters_html else ""

  live_html = f"""  <h2 class="sec" id="campaigns">Campaigns <span class="k">variants compared over rounds, newest first</span></h2>
  {notes(os.path.join(campaigns, "FINDINGS.md")).replace('class="notes"', 'class="notes" id="findings"', 1)}
  {newest(camp_sections) or '<p class="k">No campaigns yet: <code>perflab ab run &lt;spec&gt;</code>.</p>'}
  {counters_sec}
  {'' if not live and not run_sections else f'<h2 class="sec" id="runs">Runs <span class="k">one benchmark under one profile, newest first</span></h2>'}
  {newest(run_sections) or ('<p class="k">No runs yet: <code>perflab run</code>.</p>' if live else '')}
"""
  # the page's refresh fetches this small file and the page only when it changes (a page of many campaigns runs to tens of MB)
  stamp_name = os.path.splitext(os.path.basename(out))[0] + ".stamp"
  gen = hashlib.sha1((live_html + options).encode()).hexdigest()[:16]

  page = f"""{ui.HEAD}<meta name="perflab-gen" content="{gen}"><meta name="perflab-code" content="{code_version()}"><title>{esc(title)} · {ui.NAME}</title>
  {ui.style(ui.BASE, ui.LIGHTBOX_CSS, ui.NAV_CSS, CSS, INTRO_CSS, timeline.CSS, branchview.CSS)}
  {ui.masthead(title)}
  <div class="nav"><div class="tabsrow"><div class="in"><nav class="tabs">{tabs}</nav>{help_html}</div></div>
  <div class="filterbar"><div class="in"><button class="chip ftoggle" onclick="this.closest('.filterbar').classList.toggle('open')">Filter ▾</button>{groups}
  <span class="fg"><span class="fl">show</span><button class="chip" data-f="show" data-v="profiled">profiled</button><button class="chip" data-f="show" data-v="notes">with notes</button></span>
  <span class="fg"><span class="fl">updated</span><button class="chip" data-f="age" data-v="10800">last 3 h</button><button class="chip" data-f="age" data-v="86400">last 24 h</button></span>
  <input id="q" type="search" placeholder="filter: name, flags, notes…"></div></div></div>
  <main>
  {f'<section class="intro" id="overview">{intro}</section>' if intro else ''}
  <section class="card" id="tl" hidden><div class="card-h"><h2>Fork timeline</h2><select id="tl-cell">{options}</select><a href="#" class="btn" id="tl-camp" hidden title="Its campaign's card, maximized, at this cell's row">campaign ⤢</a>
  <label class="k"><input type="checkbox" id="tl-follow" checked> follow the running fork</label><span id="tl-status"></span>{tl_help}</div>
  <div class="tl-legend" id="tl-legend"></div><svg class="timeline" id="tl-chart"></svg></section>
  <div class="tl-tip" id="tl-tip"></div>
  <section class="card" id="bd" hidden><div class="card-h"><h2>Building <span id="bd-label"></span></h2><span class="badge" id="bd-on">on {esc(testbed.name())}</span><span id="bd-status"></span>{bd_help}</div>
  <p class="k" id="bd-cmd"></p><pre id="bd-tail"></pre></section>
  <section class="card" id="lg" hidden><div class="card-h"><h2>Waiting for a quiet machine</h2><span class="badge" id="lg-on">on {esc(testbed.name())}</span><span id="lg-status"></span>{lg_help}</div>
  <p class="k" id="lg-top"></p><div class="bar" id="lg-bar"><i></i></div><svg id="lg-chart"></svg></section>
  <div id="live">
  {live_html}
  </div></main>{f'<footer>{footer}</footer>' if footer else ''}<div id="srv-foot" hidden>{ui.footer()}</div>
  <script>{timeline.script()}</script>{ui.lightbox_script()}{ui.hold_view_script()}{ui.shortcuts('card', 'lightbox', 'void', 'timeline')}
  <script>{SUMMARY_JS}</script>
  <script>{branchview.JS}</script>
  <script>
  const STAMP = {json.dumps(stamp_name)}, TESTBED = {json.dumps(testbed.name())}, RUNNING = {json.dumps(running_json)}, LOADGATE = {json.dumps(loadgate_json)}, BUILD = {json.dumps(build_json)};
  // the sticky nav's height, for the tables whose headers stay put (a scroller of the window's height less the nav's)
  {{ const nav = document.querySelector('.nav'), set = () => document.documentElement.style.setProperty('--nav-h', (nav ? nav.offsetHeight : 0) + 'px');
     set(); if (nav && window.ResizeObserver) new ResizeObserver(set).observe(nav); }}
  // a campaign's card maximized over the page: by its ⤢ button, or by its link (#c-<name>, as the queue and the API give it)
  let maxPushed = false;
  function maxFromHash() {{
    let id = null;
    try {{ id = decodeURIComponent(location.hash.slice(1)); }} catch (e) {{}}
    const card = id && id.startsWith('c-') ? document.getElementById(id) : null;
    document.querySelectorAll('section.card.max').forEach(c => {{ if (c !== card) c.classList.remove('max'); }});
    document.documentElement.classList.toggle('cardmax', !!card);
    if (card && !card.classList.contains('max')) {{ card.classList.add('max'); card.scrollTop = 0; }}
    document.querySelectorAll('.max-btn').forEach(b => {{ const on = b.closest('section.card') === card; b.textContent = on ? '✕' : '⤢'; b.title = on ? 'Back to the page (Esc)' : 'Maximize (its link, #c-…, opens it so)'; }});
  }}
  function maxClose() {{
    if (maxPushed) {{ maxPushed = false; history.back(); return; }}
    history.replaceState(history.state, '', location.pathname + location.search);
    maxFromHash();
  }}
  addEventListener('hashchange', () => {{ maxPushed = false; maxFromHash(); }});
  document.addEventListener('click', e => {{
    // the backdrop is body's ::before: a click on it is a click on body
    if (e.target === document.body && document.documentElement.classList.contains('cardmax')) return maxClose();
    const b = e.target.closest('.max-btn');
    if (!b) return;
    const card = b.closest('section.card');
    if (card.classList.contains('max')) return maxClose();
    history.pushState(history.state, '', '#' + encodeURIComponent(card.id)); maxPushed = true; maxFromHash();
  }});
  // Esc closes it unless an overlay above it is open (that overlay's own Esc goes first)
  addEventListener('keydown', e => {{
    if (e.key !== 'Escape' || !document.documentElement.classList.contains('cardmax')) return;
    const open = s => {{ const d = document.querySelector(s); return d && !d.hidden; }};
    if (open('#lb') || open('#keys') || open('#share-dlg') || document.querySelector('#bh-pop:not([hidden])')) return;
    maxClose();
  }}, true);
  // a scroller with a sticky header, scrolled down: the header casts the top edge's shadow
  document.addEventListener('scroll', e => {{ const t = e.target; if (t.classList && t.classList.contains('scroll')) t.classList.toggle('sy', t.scrollTop > 0); }}, {{capture: true, passive: true}});
  const chips = [...document.querySelectorAll('.filterbar .chip')];
  chips.forEach(c => c.onclick = () => {{ c.classList.toggle('on'); apply(); }});
  document.getElementById('q').oninput = apply;
  function on(f) {{ return new Set(chips.filter(c => c.classList.contains('on') && c.dataset.f === f).map(c => c.dataset.v)); }}
  // chips within a group are alternatives; groups, show, age and the text combine
  function apply() {{
    const sel = {{benchmark: on('benchmark'), tool: on('tool'), corpus: on('corpus')}}, show = on('show'), ages = [...on('age')].map(Number);
    const q = document.getElementById('q').value.toLowerCase(), now = Date.now() / 1000;
    const match = el => Object.entries(sel).every(([f, vs]) => !vs.size || (el.dataset[f] || '').split(' ').some(v => vs.has(v)));
    for (const card of document.querySelectorAll('#live section.card[data-last]')) {{
      let ok = match(card);
      if (show.has('profiled')) ok = ok && card.dataset.profiled === '1';
      if (show.has('notes')) ok = ok && card.dataset.notes === '1';
      if (ages.length) ok = ok && now - Number(card.dataset.last) < Math.max(...ages);
      if (q) ok = ok && card.textContent.toLowerCase().includes(q);
      card.classList.toggle('hidden', !ok);
      for (const tr of card.querySelectorAll('tr[data-corpus]')) tr.classList.toggle('hidden', sel.corpus.size > 0 && !tr.dataset.corpus.split(' ').some(c => sel.corpus.has(c)));
    }}
    for (const tr of document.querySelectorAll('#counters-card tr[data-tool]')) tr.classList.toggle('hidden', !match(tr));
    drawSummaries(sel.corpus); BH.draw(sel.corpus);
    const n = s => document.querySelectorAll(`#live section.card.${{s}}:not(.hidden)`).length;
    for (const [id, s] of [['n-campaigns', 'campaign'], ['n-runs', 'run']]) {{ const e = document.getElementById(id); if (e) e.textContent = n(s); }}
  }}
  // the tab of the section in view
  if (location.protocol.startsWith('http') && location.pathname.startsWith('/p/'))
    document.getElementById('srv-foot').hidden = false;
  const tabs = [...document.querySelectorAll('nav.tabs a[data-sec]')];
  function spy() {{
    let cur = tabs[0];
    for (const t of tabs) {{ const h = document.getElementById(t.dataset.sec); if (h && h.getBoundingClientRect().top < 140) cur = t; }}
    tabs.forEach(t => t.classList.toggle('on', t === cur));
  }}
  addEventListener('scroll', spy, {{passive: true}}); spy();
  // live: the timeline panel shows while a fork runs (running.json, written by `perflab ab` and `perflab run`) and
  // polls its files; the sections are refetched from this page, which they rebuild around every cell. A remote worker's
  // job is drawn the same way, from its live mirror (<campaigns>/.live/<worker>/, perflab.mirror)
  const panel = document.getElementById('tl');
  const tl = BenchTimeline.mount(document.getElementById('tl-chart'), document.getElementById('tl-legend'), document.getElementById('tl-tip'));
  const sel = document.getElementById('tl-cell'), follow = document.getElementById('tl-follow'), status = document.getElementById('tl-status');
  let shown = null, running = null, runs = [], picked = false, srcs = [];
  sel.onchange = () => {{ follow.checked = false; picked = true; tick(); }};
  follow.onchange = tick;
  const base = RUNNING.replace(/[^/]*$/, '');
  const dir = (c, s) => (s ? s.base : base) + c.replace(/\\/?$/, '/');
  const escT = s => String(s).replace(/[&<>"]/g, c => ({{'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}})[c]);
  // the first of this machine's and the workers' live files `name` that `fresh` accepts: [source, its JSON]
  async function firstLive(name, fresh) {{
    for (const s of srcs) {{
      let j = null;
      try {{ const r = await fetch(s.base + name, {{headers: {{'X-Perflab-Optional': '1'}}, cache: 'no-store'}}); j = r.status === 200 ? await r.json() : null; }} catch (e) {{}}
      if (j && fresh(j)) return [s, j];
    }}
    return [null, null];
  }}
  const onWho = (id, s) => {{ const e = document.getElementById(id); e.textContent = 'on ' + s.who;
    e.title = s.remote ? `the remote worker ${{s.who}}, as its heartbeat (every 10 s) brings it` : 'this machine'; }};
  // a cell's name as the picker shows it: a run's name, or campaign · corpus · variant #round
  const nameOf = r => r.run || (p => p.length >= 4 ? `${{p[0]}} · ${{p[1]}} · ${{p[2]}} #${{p[3]}}` : r.cell)(r.cell.replace(/\\/$/, '').split('/'));
  status.onclick = e => {{
    const a = e.target.closest('a[data-dir]');
    if (!a) return;
    e.preventDefault();
    const r = runs.find(x => x.dir === a.dataset.dir);
    if (r && r === runs[0]) follow.checked = true;
    else if (r) {{ follow.checked = false; picked = true; if (![...sel.options].some(o => o.value === r.dir)) sel.add(new Option(r.name, r.dir), 0); sel.value = r.dir; }}
    tick();
  }};
  // loadgate.json, written by `perflab loadgate` while a campaign waits for other load to settle before a cell
  const lg = document.getElementById('lg');
  async function gate() {{
    // a killed wait leaves its file behind: samples come every 5 s, so an old last one means nobody is waiting (a remote
    // one's come with its heartbeat, every 10 s)
    const [src, g] = await firstLive(LOADGATE.replace(/^.*\\//, ''), g => g.samples && g.samples.length && Date.now() / 1000 - g.samples[g.samples.length - 1][0] < 45);
    lg.hidden = !g;
    if (lg.hidden) return;
    onWho('lg-on', src);
    const xs = g.samples, last = xs[xs.length - 1], now = last[0], esc = s => String(s).replace(/[&<>]/g, c => ({{'&': '&amp;', '<': '&lt;', '>': '&gt;'}})[c]);
    const mins = s => s >= 60 ? `${{Math.floor(s / 60)}} min ${{Math.round(s % 60)}} s` : `${{Math.round(s)}} s`;
    const q = g.quietSince ? now - g.quietSince : 0;
    document.getElementById('lg-status').innerHTML = `<span class="badge ${{g.quietSince ? 'finished' : 'running'}}">${{last[1].toFixed(1)}} cores, limit ${{g.limit}}</span>`
      + ` <span class="k">waiting ${{mins(now - g.started)}}${{g.quietSince ? `, quiet for ${{mins(q)}} of ${{mins(g.quiet)}}` : ''}}</span>`;
    document.getElementById('lg-top').textContent = [last[2] ? `Other load: ${{last[2]}}` : '', last[3] || ''].filter(Boolean).join(' · ');
    document.getElementById('lg-bar').firstChild.style.width = `${{Math.min(100, 100 * q / g.quiet)}}%`;
    const svg = document.getElementById('lg-chart'), W = svg.clientWidth || 600, H = 90, pad = 18;
    const t0 = g.started, t1 = Math.max(now, t0 + 60), top = Math.max(g.limit * 1.5, ...xs.map(s => s[1]));
    const x = t => pad + (W - 2 * pad) * (t - t0) / (t1 - t0), y = v => H - 14 - (H - 24) * v / top;
    const pts = xs.map(s => `${{x(s[0]).toFixed(1)}},${{y(s[1]).toFixed(1)}}`);
    svg.setAttribute('viewBox', `0 0 ${{W}} ${{H}}`);
    svg.innerHTML = (g.quietSince ? `<rect class="q" x="${{x(g.quietSince)}}" y="${{y(top)}}" width="${{x(now) - x(g.quietSince)}}" height="${{y(0) - y(top)}}"/>` : '')
      + `<path class="area" d="M${{x(xs[0][0])}},${{y(0)}} L${{pts.join(' L')}} L${{x(now)}},${{y(0)}} Z"/><path class="ln" d="M${{pts.join(' L')}}"/>`
      + `<line class="lim" x1="${{pad}}" x2="${{W - pad}}" y1="${{y(g.limit)}}" y2="${{y(g.limit)}}"/>`
      + `<text x="${{pad + 2}}" y="${{y(g.limit) - 3}}">limit ${{g.limit}} cores</text>`
      + `<text x="${{pad}}" y="${{H - 2}}">${{esc(new Date(t0 * 1000).toLocaleTimeString([], {{hour: '2-digit', minute: '2-digit'}}))}}</text>`
      + `<text x="${{W - pad}}" y="${{H - 2}}" text-anchor="end">now</text>`;
  }}
  // build.json, written while a launch-mode build step runs; its heartbeat (every 5 s) tells a killed build from a quiet one
  const bd = document.getElementById('bd');
  async function building() {{
    const [src, b] = await firstLive(BUILD.replace(/^.*\\//, ''), b => Date.now() / 1000 - b.updated < 45);
    bd.hidden = !b;
    // the campaign's card says it is building, before it has a cell running
    document.querySelectorAll('.card-h .bld').forEach(e => e.remove());
    const card = !bd.hidden && b.campaign && document.getElementById('c-' + b.campaign);
    if (card) card.querySelector('.card-h h2').insertAdjacentHTML('afterend', `<a class="badge running bld" href="#bd" title="${{String(b.label).replace(/[&<>"]/g, '')}}">building ${{String(b.label.split(': ').slice(1).join(': ') || 'its build').replace(/[&<>]/g, '').replace(/ \\(.*\\)$/, '')}}</a>`);
    if (bd.hidden) return;
    const esc = s => String(s).replace(/[&<>]/g, c => ({{'&': '&amp;', '<': '&lt;', '>': '&gt;'}})[c]), s = b.updated - b.started;
    onWho('bd-on', src);
    // a remote build's full log stays on its worker (the mirror has its last lines)
    const log = src.remote ? '' : BUILD.replace(/[^/]*$/, '') + b.log;
    document.getElementById('bd-label').textContent = b.label;
    document.getElementById('bd-status').innerHTML = `<span class="badge running">${{s >= 60 ? `${{Math.floor(s / 60)}} min ${{Math.round(s % 60)}} s` : `${{Math.round(s)}} s`}}</span>`
      + ` <span class="k">${{b.lines}} lines${{log ? ` · <a href="${{esc(log)}}">full log</a>` : ''}}</span>`;
    document.getElementById('bd-cmd').innerHTML = `<code>${{esc(b.cmd)}}</code>`;
    const pre = document.getElementById('bd-tail'), end = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 4;
    pre.textContent = b.tail.join('\\n');
    if (end) pre.scrollTop = pre.scrollHeight;
  }}
  // the cell the timeline shows, as [campaign, corpus, variant] when it is a campaign's: its path is <campaign>/<corpus>/<variant>/<round>/,
  // under a worker's live mirror (.live/<worker>/) when it runs there
  const cellOf = dir => {{
    const p = String(dir || '').replace(/^(\\.\\/)?\\.live\\/[^/]+\\//, '').replace(/\\/$/, '').split('/');
    return p.length >= 4 && document.getElementById('c-' + p[p.length - 4]) ? p.slice(-4, -1) : null;
  }};
  const campLink = document.getElementById('tl-camp');
  function showCampLink() {{
    const c = cellOf(sel.value);
    campLink.hidden = !c;
    if (c) campLink.href = '#c-' + encodeURIComponent(c[0]);
  }}
  // a campaign's card maximized, scrolled to a row of its corpus and variant: the branch history's or the summary's, whichever shows
  function openAtRow(name, corpus, variant) {{
    const card = document.getElementById('c-' + name);
    if (!card) return;
    if (!card.classList.contains('max')) {{ history.pushState(history.state, '', '#' + encodeURIComponent(card.id)); maxPushed = true; maxFromHash(); }}
    const shown = t => t.offsetParent !== null;
    const row = [...card.querySelectorAll('.bh-table tr[data-v]')].find(t => t.dataset.v === variant && shown(t))
      || [...card.querySelectorAll('tr.sr')].find(t => t.dataset.key === corpus + '|' + variant && shown(t));
    if (!row) return;
    row.scrollIntoView({{block: 'center'}});
    row.classList.remove('flash'); void row.offsetWidth; row.classList.add('flash');
  }}
  campLink.onclick = e => {{ const c = cellOf(sel.value); if (!c) return; e.preventDefault(); openAtRow(...c); }};
  async function tick() {{
    srcs = await BenchTimeline.sources(base, TESTBED);
    gate(); building();
    // the running forks: this machine's first, then each remote worker's
    runs = (await Promise.all(srcs.map(async s => {{
      try {{ const r = await fetch(s.base + 'running.json', {{headers: {{'X-Perflab-Optional': '1'}}, cache: 'no-store'}}); const j = r.status === 200 ? await r.json() : null;
            return j && j.cell ? {{src: s, run: j, dir: dir(j.cell, s), name: nameOf(j) + (s.remote ? ` (${{s.who}})` : '')}} : null; }}
      catch (e) {{ return null; }}
    }}))).filter(Boolean);
    running = runs.length ? runs[0].run : null;
    liveCells();
    panel.hidden = !running && !picked;
    if (panel.hidden) return;
    if (follow.checked && running) {{
      const v = runs[0].dir;
      if (![...sel.options].some(o => o.value === v)) sel.add(new Option(runs[0].name, v), 0);
      sel.value = v;
    }}
    const since = r => new Date(r.run.started * 1000).toLocaleTimeString([], {{hour: '2-digit', minute: '2-digit', second: '2-digit'}});
    const where = r => r.src.remote ? `the remote worker ${{r.src.who}}; its files come with its heartbeat, every 10 s` : 'this machine';
    status.innerHTML = !runs.length ? '<span class="k">nothing running</span>' : runs.map(r => r.dir === sel.value
        ? `<span class="badge running" title="${{escT(where(r))}}">running on ${{escT(r.src.who)}} since ${{since(r)}}</span>`
        : `<a href="#" class="badge running" data-dir="${{escT(r.dir)}}" title="Show it (${{escT(where(r))}})">${{escT(r.name)}} running</a>`).join(' ');
    showCampLink();
    if (!sel.value) return;
    if (sel.value !== shown) {{ tl.reset(); shown = sel.value; }}
    tl.set(await BenchTimeline.fetchCell(sel.value));
  }}
  // the page is rebuilt around every cell; its .stamp names the build. Only a new one fetches the page (tens of MB with many
  // campaigns), and only the cards whose hash (data-h) changed are swapped in: the rest keep their DOM, open rows and scroll
  let GEN = (document.querySelector('meta[name=perflab-gen]') || {{}}).content, busy = false;
  // provisional results: each running cell's measurement iterations so far (its iterations.tsv, this machine's or a
  // worker's live mirror), as a mean in its campaign's tables, until the cell ends and the index has its result
  let LIVE = new Map();
  const nf = new Intl.NumberFormat(undefined, {{maximumSignificantDigits: 4}});
  async function liveCells() {{
    const next = new Map();
    await Promise.all(runs.map(async r => {{
      const parts = String(r.run.cell || '').replace(/\\/$/, '').split('/'), [c, v, rnd] = parts.slice(-3);
      const name = r.run.campaign || parts[parts.length - 4];
      if (!name || !c) return;
      let txt = '';
      try {{ const x = await fetch(r.dir + 'iterations.tsv', {{headers: {{'X-Perflab-Optional': '1'}}, cache: 'no-store'}}); txt = x.ok ? await x.text() : ''; }} catch (e) {{}}
      const [head, ...lines] = txt.trim().split('\\n'), hd = (head || '').split('\\t'), col = k => hd.indexOf(k);
      const rows = lines.map(l => l.split('\\t'));
      const ms = rows.filter(f => f[col('kind')] === 'measure' && f[col('score')] !== '' && isFinite(+f[col('score')]));
      next.set(name, {{c, v, r: rnd, who: r.src.who, remote: r.src.remote, n: ms.length, warm: rows.filter(f => f[col('kind')] === 'warmup').length,
                      mean: ms.length ? ms.reduce((a, f) => a + +f[col('score')], 0) / ms.length : null, unit: ms.length ? ms[0][col('unit')] : ''}});
    }}));
    LIVE = next; liveDecorate();
  }}
  function liveDecorate() {{
    document.querySelectorAll('#live .prov').forEach(e => e.remove());
    // running: a cell of it is (LIVE), or, served by the server, a job of it is, between cells too (building, waiting for quiet);
    // a page of `perflab serve` keeps what its build said between cells
    if (SRV) {{
      const act = new Set([...LIVE.keys(), ...JOBS.filter(j => j.state === 'running').map(j => j.campaign)]);
      document.querySelectorAll('#live section.card.campaign:not(.queued)').forEach(c => c.classList.toggle('running-now', act.has(c.id.slice(2))));
    }}
    for (const [name, x] of LIVE) {{
      const card = document.getElementById('c-' + name);
      if (!card || card.classList.contains('queued')) continue;
      card.classList.add('running-now');
      let plan = null;
      try {{ plan = JSON.parse(card.dataset.iters || '{{}}')[x.c]; }} catch (e) {{}}
      const total = plan ? plan[0] * plan[1] : null, of = `${{x.n}}${{total ? ' of ' + total : ''}} measured`;
      // a Δ, untested, against the summary's means: the variant before it (a branch campaign's previous commit) or the base
      let prev = null, base = null;
      try {{
        const j = JSON.parse(card.querySelector('.card-s script[type="application/json"]').textContent);
        const mi = j.metrics.findIndex(m => m.k === 'score'), mean = r => r.m && r.m.mean && r.m.mean[mi] && r.m.mean[mi][1];
        const rs = j.rows.filter(r => r.c === x.c), at = rs.findIndex(r => r.v === x.v);
        base = (rs.find(r => r.v !== x.v && mean(r) != null) || {{}});
        base = mean(base) != null ? mean(base) : null;
        for (let i = (at < 0 ? rs.length : at) - 1; i >= 0 && prev == null; i--) prev = mean(rs[i]) != null ? mean(rs[i]) : null;
      }} catch (e) {{}}
      const dl = (ref, what) => x.n && ref ? ` <span class="pd" title="against ${{what}}'s mean; untested, on ${{x.n}} iteration${{x.n > 1 ? 's' : ''}}">${{(x.mean / ref - 1) * 100 >= 0 ? '+' : ''}}${{((x.mean / ref - 1) * 100).toFixed(1)}}%</span>` : '';
      const prov = d => `<span class="prov" title="Provisional: round #${{escT(x.r)}} running on ${{escT(x.who)}}, the mean of its measurement iterations so far (${{of}}); its result replaces it when the cell ends">`
        + (x.n ? `~${{nf.format(x.mean)}} <span class="k">${{escT(x.unit)}}</span>${{d}} <span class="k">· ${{of}}</span>` : `<span class="k">${{x.warm ? 'warming up (' + x.warm + ')' : 'starting'}}</span>`) + '</span>';
      const key = `${{x.c}}|${{x.v}}`;
      // the summary's row of the corpus and variant, and the branch history's cell of the commit (its first column, the score)
      const sr = [...card.querySelectorAll('tr.sr')].find(t => t.dataset.key === key);
      const sc = sr && sr.querySelector('td[data-k="score"]');
      if (sc) sc.insertAdjacentHTML('beforeend', prov(dl(base, 'the first variant')));
      // (a worker's cell is "pending" there, not "running": the build knows only this machine's running cells)
      const bt = card.querySelector('.bh-table table');
      const tr = bt && [...bt.querySelectorAll('tr[data-v]')].find(t => t.dataset.v === x.v);
      if (tr) {{
        const groups = [...bt.querySelectorAll('tr:first-child th.cg')].map(t => t.textContent.trim());
        const td = tr.querySelectorAll('td.gs')[Math.max(0, groups.indexOf(x.c))];
        if (td) {{ td.querySelectorAll(':scope > .bh-pend').forEach(e => e.hidden = true); td.insertAdjacentHTML('beforeend', prov(dl(prev, 'the commit before it'))); }}
      }}
    }}
  }}
  window.afterBhDraw = el => {{ if (LIVE.size && el.closest('section.card.running-now')) liveDecorate(); }};
  async function refresh() {{
    if (busy || document.hidden) return;
    busy = true;
    try {{
      const st = await fetch(STAMP, {{cache: 'no-store'}});
      const gen = st.ok ? (await st.text()).trim() : null;
      if (gen && gen === GEN) return;
      const r = await fetch(location.pathname.endsWith('/') ? 'index.html' : location.pathname, {{cache: 'no-store'}});
      if (!r.ok) return;
      const doc = new DOMParser().parseFromString(await r.text(), 'text/html');
      // re-rendered by a newer perflab: its scripts and styles may have changed too
      const code = d => (d.querySelector('meta[name=perflab-code]') || {{}}).content;
      if (code(doc) && code(doc) !== code(document)) {{ location.reload(); return; }}
      GEN = (doc.querySelector('meta[name=perflab-gen]') || {{}}).content;
      const live = document.getElementById('live');
      const old = new Map([...live.children].filter(e => e.dataset.h).map(e => [e.id, e]));
      const kids = [...doc.getElementById('live').children].map(n => {{
        const o = n.id && old.get(n.id);
        return o && o.dataset.h === n.dataset.h ? o : document.adoptNode(n);
      }});
      // in the cards swapped in, keep what the reader opened and where a wide table was scrolled to
      const fresh = kids.filter(n => !old.has(n.id) || old.get(n.id) !== n);
      const was = new Map(fresh.map(n => [n.id, old.get(n.id)]).filter(([, o]) => o));
      const scrolled = o => [...o.querySelectorAll('*')].filter(e => e.scrollLeft || e.scrollTop);
      const path = (root, e) => {{ const p = []; for (; e !== root; e = e.parentElement) p.unshift([...e.parentElement.children].indexOf(e)); return p; }};
      const at = (root, p) => p.reduce((e, i) => e && e.children[i], root);
      const keep = [...was].map(([id, o]) => [id, [...o.querySelectorAll('details[id]')].map(d => [d.id, d.open]),
                                               scrolled(o).map(e => [path(o, e), e.scrollLeft, e.scrollTop])]);
      live.replaceChildren(...kids);
      for (const [id, open, scr] of keep) {{
        const n = document.getElementById(id);
        for (const [d, o] of open) {{ const e = document.getElementById(d); if (e) e.open = o; }}
        for (const [p, x, y] of scr) {{ const e = at(n, p); if (e) {{ e.scrollLeft = x; e.scrollTop = y; }} }}
      }}
      const cur = sel.value;
      sel.innerHTML = doc.getElementById('tl-cell').innerHTML;
      if (cur && ![...sel.options].some(o => o.value === cur)) sel.add(new Option((runs.find(r => r.dir === cur) || {{name: cur}}).name, cur), 0);
      sel.value = cur;
      apply(); jobsOnCards(); shareButtons(); liveDecorate(); holdView(); maxFromHash();
    }} catch (e) {{}}
    finally {{ busy = false; }}
  }}
  document.addEventListener('visibilitychange', () => {{ if (!document.hidden) refresh(); }});
  // served by `perflab server` (under /p/<project>/): its tabs before this page's, and each campaign's jobs, #<id> linking
  // to the job on the queue page; a campaign queued but not yet started has a card of its own until its first cell
  const SRV = location.protocol.startsWith('http') && /^\\/p\\/([^/]+)\\//.exec(location.pathname);
  let JOBS = [];
  const escH = s => String(s).replace(/[&<>"]/g, c => ({{'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}})[c]);
  async function server() {{
    let st, jobs, projects;
    try {{ [st, jobs, projects] = await Promise.all(['/api/status', '/api/jobs', '/api/projects'].map(u => fetch(u, {{cache: 'no-store'}}).then(r => r.ok ? r.json() : null))); }}
    catch (e) {{ return; }}
    if (!st || !Array.isArray(jobs) || !Array.isArray(projects)) return;
    const nav = document.getElementById('srv-tabs');
    nav.innerHTML = `<a href="/" title="the perflab server's queue">Queue<span class="n">${{st.running ? '<span class="run" title="a job is running">▶</span> ' : ''}}${{st.queued}}</span></a>`
      + '<a href="/admin">Storage</a><span class="sep"></span>'
      + projects.map(p => `<a href="${{escH(p.index)}}" title="${{escH(p.root)}}"${{p.id === SRV[1] ? ' class="cur"' : ''}}>${{escH(p.label || p.name)}}</a>`).join('')
      + '<span class="sep"></span>';
    nav.hidden = false;
    JOBS = jobs.filter(j => j.project === SRV[1] && j.campaign).sort((a, b) => b.id - a.id);
    WORKERS = Array.isArray(st.workers) ? st.workers : [];
    jobsOnCards(); shareButtons(); liveDecorate(); maxFromHash();
  }}
  const CARDS = new Map();  // job id -> its spec's card body (/api/jobs/<id>/card)
  let WORKERS = [];  // /api/status's workers: where a remote job runs, and its cell
  function jobState(j) {{
    // a remote job's cells reach this machine as each one ends (perflab.worker uploads it at the boundary after it)
    if (j.state === 'queued') return "On the perflab server's queue: its cells show here once it starts.";
    const w = j.worker && WORKERS.find(w => w.name === j.worker);
    const cell = w && w.live && Array.isArray(w.live.cell) ? ` measuring <code>${{escH(w.live.cell.join('/'))}}</code>` : '';
    const where = j.worker ? ` on ${{escH(j.worker)}}` + (j.testbed ? ` (testbed ${{escH(j.testbed)}})` : '') : '';
    return `${{j.state === 'paused' ? 'Paused' : 'Running'}}${{where}}${{cell}}: its cells show here as each one ends.`;
  }}
  function jobsOnCards() {{
    // a placeholder card is updated in place, not replaced: it may be the maximized one
    const stale = new Map([...document.querySelectorAll('section.card.queued')].map(c => [c.id, c]));
    document.querySelectorAll('.card-h .jobs').forEach(e => e.remove());
    const by = new Map();
    for (const j of JOBS) {{ if (!by.has(j.campaign)) by.set(j.campaign, []); by.get(j.campaign).push(j); }}
    for (const [name, js] of [...by].reverse()) {{
      const links = '<span class="jobs">' + js.slice(0, 3).map(j => `<a class="btn" href="/#job-${{j.id}}" title="${{escH(j.state + ': perflab ' + j.argv.join(' '))}}">#${{j.id}} ${{escH(j.state)}}</a>`).join('')
        + (js.slice(0, 1).filter(j => j.sessionUrl).map(j => `<a class="btn" href="${{escH(j.sessionUrl)}}" title="the agent session that submitted job #${{j.id}}">Open in Claude</a>`).join('')) + '</span>';
      const id = 'c-' + name;
      let card = document.querySelector('#' + CSS.escape(id) + ':not(.queued)');
      const act = js.find(j => j.state === 'queued' || j.state === 'running' || j.state === 'paused');
      if (!card && act) {{
        card = stale.get(id);
        stale.delete(id);
        if (!card) {{
          card = document.createElement('section');
          card.className = 'card campaign queued'; card.id = id;
          document.getElementById('campaigns').after(card);
        }}
        // what its spec says it will run, from the server (once per job)
        if (!CARDS.has(act.id)) {{ CARDS.set(act.id, ''); fetch(`/api/jobs/${{act.id}}/card`).then(r => r.ok ? r.json() : null).then(c => {{ if (c && c.html) {{ CARDS.set(act.id, c.html); jobsOnCards(); maxFromHash(); }} }}).catch(() => {{}}); }}
        const body = `<div class="card-h"><span class="kind">campaign</span><h2>${{escH(name)}}</h2><span class="btns"><button type="button" class="btn max-btn">⤢</button></span></div>`
          + `<p class="k">${{jobState(act)}}</p>` + CARDS.get(act.id);
        if (card.dataset.body !== body) {{ card.innerHTML = body; card.dataset.body = body; }}
      }}
      const h = card && card.querySelector('.card-h h2');
      if (h) h.insertAdjacentHTML('afterend', links);
    }}
    stale.forEach(c => c.remove());
  }}
  // served by the server: a Share button on each campaign's card (perflab share, POST /api/share), its dialog choosing
  // how much goes, a dry run's size, then publishing; nothing leaves the machine before Publish
  const TOKEN = (document.querySelector('meta[name="perflab-token"]') || {{}}).content;
  function shareButtons() {{
    if (!TOKEN) return;
    document.querySelectorAll('section.card.campaign[id^="c-"]:not(.queued)').forEach(card => {{
      if (card.querySelector('.share-btn')) return;
      const h = card.querySelector('.card-h');
      let b = h.querySelector('.btns');
      if (!b) {{ b = document.createElement('span'); b.className = 'btns'; h.appendChild(b); }}
      b.insertAdjacentHTML('beforeend', `<button type="button" class="btn share-btn" title="Publish its results as a microsite (perflab share)">share</button>`);
    }});
  }}
  document.addEventListener('click', e => {{ const b = e.target.closest('.share-btn'); if (b) shareDialog(b.closest('section.card').id.slice(2)); }});
  async function shareCall(body) {{
    const r = await fetch('/api/share', {{method: 'POST', headers: {{'Content-Type': 'application/json', 'X-Perflab-Token': TOKEN}},
                                         body: JSON.stringify({{project: SRV[1], ...body}})}});
    const j = await r.json().catch(() => ({{error: r.statusText}}));
    if (!r.ok) throw new Error(j.error || r.statusText);
    return j;
  }}
  function shareDialog(name) {{
    let d = document.getElementById('share-dlg');
    if (!d) {{
      d = document.createElement('div'); d.id = 'share-dlg'; document.body.appendChild(d);
      document.addEventListener('keydown', e => {{ if (e.key === 'Escape' && !d.hidden) d.hidden = true; }});
    }}
    d.hidden = false;
    d.innerHTML = `<div class="box"><div class="card-h"><h2>Share ${{escH(name)}}</h2></div>`
      + '<p class="k">A microsite of the campaign, public to anyone with its link (not indexed). Its results always go; raw recordings never.</p>'
      + '<p>' + [['profiles', 'flame graphs and profile diffs'], ['asm', 'machine code pages'], ['logs', 'build and JMH logs (they name paths and hosts)']]
          .map(([k, t]) => `<label class="opt"><input type="checkbox" data-d="${{k}}"> <b>${{k}}</b>: ${{t}}</label>`).join('') + '</p>'
      + '<p id="share-what" class="k">…</p><p class="btns"><button type="button" class="btn go" id="share-go" disabled>Publish</button>'
      + '<button type="button" class="btn bad" id="share-rm" hidden>Unshare</button><button type="button" class="btn" id="share-close">Close</button></p></div>';
    const what = d.querySelector('#share-what'), go = d.querySelector('#share-go'), rm = d.querySelector('#share-rm');
    const depth = () => Object.fromEntries([...d.querySelectorAll('input[data-d]')].map(c => [c.dataset.d, c.checked]));
    const link = u => `<a href="${{escH(u)}}" target="_blank" rel="noopener">${{escH(u)}}</a>`;
    let seq = 0;
    async function dry() {{
      const n = ++seq;
      go.disabled = true; what.textContent = 'building the site to see what goes…';
      try {{
        const r = await shareCall({{campaign: name, dryRun: true, ...depth()}});
        if (n !== seq) return;
        what.innerHTML = `${{r.files}} files, ${{(r.bytes / 1e6).toFixed(1)}} MB` + (r.campaigns.length > 1 ? ` (with ${{r.campaigns.slice(1).map(escH).join(', ')}})` : '')
          + (r.url ? `; it replaces ${{link(r.url)}}` : '');
        go.textContent = r.url ? 'Update' : 'Publish'; go.disabled = false; rm.hidden = !r.url;
      }} catch (e) {{ if (n === seq) what.textContent = 'Cannot share: ' + e.message; }}
    }}
    d.querySelectorAll('input[data-d]').forEach(c => c.onchange = dry);
    d.querySelector('#share-close').onclick = () => {{ d.hidden = true; }};
    go.onclick = async () => {{
      go.disabled = true; what.textContent = 'publishing…';
      try {{ const r = await shareCall({{campaign: name, dryRun: false, ...depth()}}); what.innerHTML = `Published: ${{link(r.url)}}`; rm.hidden = false; }}
      catch (e) {{ what.textContent = 'Publishing failed: ' + e.message; go.disabled = false; }}
    }};
    rm.onclick = async () => {{
      if (!confirm(`Take down the shared site of ${{name}}?`)) return;
      rm.disabled = true;
      try {{ await shareCall({{campaign: name, rm: true}}); what.textContent = 'Taken down.'; rm.hidden = true; go.textContent = 'Publish'; go.disabled = false; }}
      catch (e) {{ what.textContent = 'Unsharing failed: ' + e.message; }}
      rm.disabled = false;
    }};
    dry();
  }}
  if (SRV) {{ server(); setInterval(server, 10000); }}
  apply(); tick(); maxFromHash();
  // served (not from a file, nor a published copy): follow what runs
  if (location.protocol.startsWith('http') && {json.dumps(live)}) {{ setInterval(tick, 5000); setInterval(refresh, 3000); }}
  </script>"""
  with open(out, "w") as f:
      f.write(page)
  if live:
      with open(os.path.join(root, stamp_name), "w") as f:
          f.write(gen)
  return out


def code_version():
    """A hash of perflab's own code (what renders this page): an open page reloads itself when it changes."""
    import hashlib
    h, here = hashlib.sha1(), os.path.dirname(os.path.abspath(__file__))
    for dp, _, fs in sorted(os.walk(here)):
        for f in sorted(fs):
            if f.endswith((".py", ".js", ".css")):
                with open(os.path.join(dp, f), "rb") as fh:
                    h.update(fh.read())
    return h.hexdigest()[:12]


def rebuild(campaigns):
    """build(campaigns) in a new process, so a long campaign renders the index with perflab's code as it is now, not as
    it was when the campaign started: the UI can change while one runs. In this process if that fails."""
    import subprocess, sys
    r = subprocess.run([sys.executable, "-m", "perflab", "index", campaigns], cwd=config.get().root,
                       capture_output=True, text=True)
    if r.returncode:
        build(campaigns)


def main(argv):
    print(build(os.path.abspath(argv[0]) if argv else config.get().campaigns, os.path.abspath(argv[1]) if len(argv) > 1 else None))
    return 0
