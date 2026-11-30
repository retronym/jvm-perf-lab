// A benchmark fork's timeline: its iterations (coloured by variant when variants alternate within the fork) and, on the
// same wall-clock axis, what the machine did meanwhile. Reads a cell's files as written by the fork and `perflab ab`:
//   iterations.tsv  every iteration as it finishes: index, kind, variant, start_ms, end_ms, score, ops, gc_ms, pid, unit, alloc_bytes;
//                   all forks of a run append to it; kind "startup" (JVM start to the first iteration) and "exit"
//                   (the last iteration to JVM exit) give each fork's lifetime
//   timeline.tsv    per 50 ms: cycles and instructions of the benchmark thread, JIT, GC, other threads of the fork and
//                   other processes (from xctrace, so only once the fork has finished)
//   gc.log          -Xlog:gc,gc+heap with wall-clock `time` decorations: pauses (a run's forks' logs concatenated); the
//                   gc+heap region lines carry no "Pause" and are skipped
//   load.tsv        the load gate's samples of other processes' CPU, in cores (each over its window: 5 s unless it says)
//   profile.txt     the run's profile (e.g. xctrace:ipc), to name the gaps a profiler leaves between iterations
//   jvm-events.tsv  the JDK's events (jvmevents.py): kind (vmop, c1, c2, deopt), start_ms, end_ms, what; from an async
//                   run's .jfr, else from the safepoint log and JitProfiler's jit-events-<pid>.tsv
//   os.jsonl        osprobe's samples of the fork, every 0.5 s: cumulative CPU ns per thread group, runnable time (osprobe.py)
// Used by timeline.py (a page per cell) and index.py (a live panel in index.html).
const BenchTimeline = (() => {
  const NS = 'http://www.w3.org/2000/svg';
  const BIN_MS = 50;

  function tsv(text) {
    if (!text) return [];
    const lines = text.split('\n').filter(l => l.trim());
    if (!lines.length) return [];
    const head = lines[0].split('\t');
    return lines.slice(1).map(l => Object.fromEntries(l.split('\t').map((v, i) => [head[i], v])));
  }

  function parse(f) {
    const iters = tsv(f.iterations).map(r => ({i: +r.index, kind: r.kind, variant: r.variant, s: +r.start_ms, e: +r.end_ms,
      score: +r.score, gc: r.gc_ms === '' || r.gc_ms == null ? null : +r.gc_ms, pid: r.pid || '', unit: r.unit || 'ms/op'}));
    // forks in the order they ran, numbered from 1
    const pids = [...new Set(iters.slice().sort((a, b) => a.s - b.s).map(i => i.pid))];
    for (const it of iters) it.fork = pids.indexOf(it.pid) + 1;
    const series = tsv(f.timeline).map(b => ({t: +b.bin_ms, bench_c: +b.bench_cycles, bench_i: +b.bench_inst, jit_c: +b.jit_cycles,
      gc_c: +b.gc_cycles, other_c: +b.other_cycles, processes_c: +b.processes_cycles}));
    const pauses = [];
    for (const line of (f.gc || '').split('\n')) {
      const m = line.match(/^\[([^\]]+)\]\[[^\]]+\].*?(Pause[^(]*(?:\([^)]*\))*).*?([\d.]+)ms\s*$/);
      if (!m) continue;
      const end = Date.parse(m[1].replace(/([+-]\d\d)(\d\d)$/, '$1:$2'));
      if (!isNaN(end)) pauses.push({s: end - +m[3], e: end, what: m[2].trim()});
    }
    const load = (f.load || '').split('\n').map(l => l.split('\t')).filter(p => p.length >= 2 && p[0])
      .map(p => ({t: +p[0] * 1000, cores: +p[1], top: p[2] || '', w: (+p[3] || 5) * 1000}));
    const jvm = tsv(f.jvm).map(r => ({kind: r.kind, s: +r.start_ms, e: +r.end_ms, what: r.what}));
    return {iters, series, pauses, load, jvm, os: osSamples(f.os), profile: (f.profile || '').trim()};
  }

  // os.jsonl's cumulative samples as rates over each interval between two of the same fork: {s, e, g: {group: cores},
  // cpu, wait} in cores; the kernel's runnable time includes time on a core, so the wait for one is what is left
  function osSamples(text) {
    const ss = [];
    for (const l of (text || '').split('\n')) { try { const s = JSON.parse(l); if (s.ru) ss.push(s); } catch (e) {} }
    const out = [];
    for (let i = 1; i < ss.length; i++) {
      const a = ss[i - 1], b = ss[i], dt = (b.t - a.t) * 1e9;
      if (a.pid !== b.pid || dt <= 0) continue;
      const cpu = (b.ru.user_time + b.ru.system_time - a.ru.user_time - a.ru.system_time) / dt;
      const g = {};
      for (const k of Object.keys(b.th || {})) g[k] = Math.max(0, (b.th[k][0] - ((a.th || {})[k] || [0])[0]) / dt);
      out.push({s: a.t * 1000, e: b.t * 1000, g, cpu, wait: Math.max(0, (b.ru.runnable_time - a.ru.runnable_time) / dt - cpu)});
    }
    return out;
  }

  async function fetchCell(base) {
    const get = async n => { try { const r = await fetch(base + n, {headers: {'X-Perflab-Optional': '1'}, cache: 'no-store'}); return r.ok ? await r.text() : ''; } catch (e) { return ''; } };
    // gc.log is the running fork's; the JVM moved the earlier forks' aside as gc.log.0, .1, ... (perflab.timeline.GC_LOGS)
    const [iterations, timeline, load, profile, jvm, os, ...gc] = await Promise.all(
      ['iterations.tsv', 'timeline.tsv', 'load.tsv', 'profile.txt', 'jvm-events.tsv', 'os.jsonl', 'gc.log', ...Array.from({length: 10}, (_, i) => 'gc.log.' + i)].map(get));
    return parse({iterations, timeline, gc: gc.join(''), load, profile, jvm, os});
  }

  function mount(svg, legend, tip) {
    let D = {iters: [], series: [], pauses: [], load: [], jvm: [], os: [], profile: ''}, t0 = 0, t1 = 1, x0 = 0, x1 = 1, zoomed = false;
    // stuck to now: a zoomed view whose right edge is at the newest data moves with it as data arrives (the "now" button,
    // or panning or zooming to the end); panning back from the end unsticks it
    let stuck = false;
    const wrap = document.createElement('div'), fab = document.createElement('div');
    wrap.className = 'tl-wrap'; fab.className = 'tl-fab';
    fab.innerHTML = '<button type="button" class="btn" data-go="start" title="Scroll to the fork\'s start">⇤ start</button>'
      + '<button type="button" class="btn" data-go="now" title="Scroll to now, and follow what comes in">now ⇥</button>';
    svg.parentNode.insertBefore(wrap, svg); wrap.append(svg, fab);
    fab.addEventListener('click', e => {
      const b = e.target.closest('button[data-go]');
      if (!b) return;
      const w = x1 - x0;
      if (b.dataset.go === 'start') { x0 = t0; x1 = Math.min(t1, t0 + w); }
      else { x1 = t1; x0 = Math.max(t0, t1 - w); }
      moved();
    });
    // after the reader moved the view: zoomed unless it shows everything, stuck when its right edge is at the end
    function moved() {
      zoomed = x0 > t0 || x1 < t1;
      stuck = zoomed && t1 - x1 <= 0.01 * (x1 - x0);
      draw();
    }
    function fabs() {
      svg.classList.toggle('pannable', zoomed);
      fab.querySelector('[data-go=start]').hidden = !zoomed || x0 <= t0;
      const now = fab.querySelector('[data-go=now]');
      now.hidden = !zoomed;
      now.classList.toggle('on', stuck);
      now.title = stuck ? 'Following now: the newest iterations, as they come (pan back to stop)' : 'Scroll to now, and follow what comes in';
    }
    // each button at its own edge of the plot (by its shadow), halfway down
    function placeFabs(W) {
      const top = Math.max(8, (height - 22) / 2 - 12) + 'px';
      const [s, n] = fab.querySelectorAll('button');
      Object.assign(s.style, {left: L + 8 + 'px', top});
      Object.assign(n.style, {right: R + 8 + 'px', top});
    }
    let L = 150, R = 16;
    // the score lane: every iteration's score at its time, and at the right, each variant's measurements as a cloud
    const scoreRow = {name: 'score', h: 96, scores: true}, CLOUD = 96;
    const counterRows = [
      {name: 'iterations', h: 46},
      {name: 'benchmark thread', h: 80, key: 'bench_c', unit: 'G cycles/s'},
      {name: 'IPC (benchmark)', h: 56, ipc: true},
      {name: 'GC threads', h: 70, key: 'gc_c', unit: 'G cycles/s', pauses: true},
      {name: 'JIT threads', h: 56, key: 'jit_c', unit: 'G cycles/s'},
      {name: 'other in fork', h: 46, key: 'other_c', unit: 'G cycles/s'},
      {name: 'other processes', h: 86, key: 'processes_c', unit: 'G cycles/s', load: true},
    ];
    // without counters (no xctrace): iterations and GC pauses only, plus the load gate's samples when there are any
    const plainRows = [{name: 'iterations', h: 46}, {name: 'GC pauses', h: 34, pauses: true}];
    // from the JDK's events in an async-profiler recording: one track per kind
    const JVM = {vmop: {name: 'VM op', color: 'var(--v3)'}, c1: {name: 'C1', color: 'var(--v5)'}, c2: {name: 'C2', color: 'var(--v1)'},
                 deopt: {name: 'deopt', color: 'var(--fg)'}};
    const jvmRows = [{name: 'VM operations', h: 26, jvm: ['vmop']}, {name: 'JIT compiles', h: 50, jvm: ['c1', 'c2', 'deopt']}];
    // osprobe: the fork's CPU by thread group, and its threads' wait for a core, as the OS saw them
    const OS = {bench: {name: 'benchmark', color: 'var(--v0)'}, jit: {name: 'JIT', color: 'var(--v1)'}, gc: {name: 'GC', color: 'var(--v3)'},
                other: {name: 'other', color: 'var(--life)'}};
    const osRow = {name: 'fork CPU (OS)', h: 80, os: true, unit: 'cores'};
    let rows = counterRows, height = 0;
    const layout = () => {
      rows = D.series.length ? counterRows : plainRows.concat(D.load.length ? [{name: 'other processes', h: 60, load: true}] : []);
      if (D.iters.some(i => i.kind === 'measure' || i.kind === 'warmup')) rows = [rows[0], scoreRow, ...rows.slice(1)];
      if (D.os.length) rows = rows.concat([osRow]);
      if (D.jvm.length) rows = rows.concat(jvmRows);
      height = rows.reduce((a, r) => a + r.h + 8, 8) + 24;
    };
    let variants = [];
    const color = v => v ? `var(--v${variants.indexOf(v) % 6})` : 'var(--v0)';
    const unitOf = u => (u || '').replace('us/', 'µs/');
    const fmt = x => Math.abs(x) >= 1000 ? Math.round(x).toLocaleString('en-US') : x.toPrecision(4);
    const xctrace = () => D.profile.startsWith('xctrace');
    // time between a fork's iterations that is in none of them: the profiler attaching (xctrace records only measurement)
    function gaps() {
      const out = [];
      const byFork = {};
      for (const it of D.iters) (byFork[it.fork] = byFork[it.fork] || []).push(it);
      for (const its of Object.values(byFork)) {
        its.sort((a, b) => a.s - b.s);
        for (let i = 1; i < its.length; i++) {
          const g = its[i].s - its[i - 1].e;
          if (g > 250 && g > 0.2 * (its[i].e - its[i].s)) out.push({s: its[i - 1].e, e: its[i].s,
            what: xctrace() && its[i - 1].kind === 'warmup' && its[i].kind === 'measure' ? 'xctrace attaching' : 'between iterations'});
        }
      }
      return out;
    }
    function defs() {
      const d = el('defs', {});
      const p = el('pattern', {id: 'tl-hatch', width: 6, height: 6, patternUnits: 'userSpaceOnUse', patternTransform: 'rotate(45)'}, d);
      el('rect', {width: 6, height: 6, fill: 'var(--life)', opacity: 0.35}, p);
      el('line', {x1: 0, y1: 0, x2: 0, y2: 6, stroke: 'var(--life)', 'stroke-width': 3}, p);
      // the edge shadows of a view with more beyond it (as a scrolled table's, ui.py's .scroll)
      for (const [id, x2] of [['tl-shade-l', 1], ['tl-shade-r', 0]]) {
        const g = el('linearGradient', {id, x1: 1 - x2, x2, y1: 0, y2: 0}, d);
        el('stop', {offset: 0, 'stop-color': '#000', 'stop-opacity': 0.2}, g);
        el('stop', {offset: 1, 'stop-color': '#000', 'stop-opacity': 0}, g);
      }
    }
    function el(tag, attrs, parent) { const e = document.createElementNS(NS, tag); for (const k in attrs) e.setAttribute(k, attrs[k]); (parent || svg).appendChild(e); return e; }

    function draw() {
      fabs();
      svg.innerHTML = '';
      const W = svg.clientWidth || 900;
      L = W < 600 ? 106 : 150;
      layout();
      R = rows.includes(scoreRow) ? 16 + Math.min(CLOUD, W / 6) : 16;
      const X = t => L + (t - x0) / (x1 - x0) * (W - L - R);
      defs();
      if (!D.iters.length && !D.series.length) {
        svg.setAttribute('height', 40);
        el('text', {x: 12, y: 24, class: 'lab'}).textContent = 'No iterations yet.';
        return;
      }
      svg.setAttribute('height', height);
      placeFabs(W);
      let y = 8;
      const ticks = W < 600 ? 6 : 12;
      const span = x1 - x0, step = [100, 200, 500, 1000, 2000, 5000, 10000, 20000, 60000].find(s => span / s < ticks) || 120000;
      for (let t = Math.ceil((x0 - t0) / step) * step; t0 + t <= x1; t += step) {
        el('line', {x1: X(t0 + t), x2: X(t0 + t), y1: 0, y2: height - 22, class: 'grid'});
        el('text', {x: X(t0 + t) + 2, y: height - 8, class: 'lab'}).textContent = (t / 1000).toFixed(step < 1000 ? 1 : 0) + ' s';
      }
      for (const r of rows) {
        el('text', {x: 6, y: y + 14}).textContent = r.name;
        const u = r.name === 'iterations' ? unitOf((D.iters.find(i => i.kind === 'measure' || i.kind === 'warmup') || {}).unit) : r.unit;
        if (u) el('text', {x: 6, y: y + 28, class: 'lab'}).textContent = u;
        el('line', {x1: L, x2: W - R, y1: y + r.h, y2: y + r.h, class: 'grid'});
        if (r.name === 'iterations') {
          const forks = Math.max(0, ...D.iters.map(i => i.fork));
          const label = (a, b, texts, cls) => {
            // the longest text that fits the bar
            const t = texts.find(t => t.length * 6.2 + 8 < b - a);
            if (t) el('text', {x: a + 4, y: y + r.h / 2 + 4, class: cls || ''}).textContent = t;
          };
          for (const g of gaps()) {
            if (g.e < x0 || g.s > x1) continue;
            const a = Math.max(X(g.s), L), b = Math.min(X(g.e), W - R);
            const rect = el('rect', {x: a + 1, y: y + 10, width: Math.max(1, b - a - 2), height: r.h - 20, rx: 2, fill: 'none',
              stroke: 'var(--life)', 'stroke-dasharray': '3 3'});
            rect.dataset.tip = `${g.what}: ${((g.e - g.s) / 1000).toFixed(2)} s, in no iteration`;
            label(a, b, [g.what, xctrace() ? 'attach' : 'gap'], 'lab');
          }
          for (const it of D.iters) {
            if (it.e < x0 || it.s > x1) continue;
            const a = Math.max(X(it.s), L), b = Math.min(X(it.e), W - R);
            const life = it.kind === 'startup' || it.kind === 'exit';
            const fork = forks > 1 ? `fork ${it.fork}: ` : '';
            const secs = ((it.e - it.s) / 1000).toFixed(2) + ' s';
            const rect = el('rect', {x: a, y: y + (life ? 12 : 6), width: Math.max(1, b - a - 1), height: life ? r.h - 24 : r.h - 12, rx: 2,
              fill: life ? 'url(#tl-hatch)' : it.kind === 'warmup' ? 'var(--grey)' : color(it.variant)});
            const exitWhat = xctrace() ? 'last iteration to JVM exit, and xctrace saving its trace' : 'last iteration to JVM exit';
            rect.dataset.tip = life
              ? `${fork}${it.kind === 'startup' ? 'JVM start to first iteration (JVM boot, benchmark setup)' : exitWhat}: ${secs}`
              : `${fork}#${it.i} ${it.kind} ${it.variant || ''}: ${fmt(it.score)} ${unitOf(it.unit)}` + (it.gc != null ? `, GC pauses ${it.gc} ms` : '');
            if (life) label(a, b, it.kind === 'startup' ? ['JVM start ' + secs, 'start']
                                                        : [(xctrace() ? 'JVM exit + xctrace saving trace ' : 'JVM exit ') + secs, 'JVM exit', 'exit'], 'lab halo');
            else label(a, b, [`${fmt(it.score)} ${unitOf(it.unit)}`, fmt(it.score)], it.kind === 'warmup' ? '' : 'on');
          }
          // each fork's start, labelled when there are several
          if (forks > 1) for (let f = 1; f <= forks; f++) {
            const s = Math.min(...D.iters.filter(i => i.fork === f).map(i => i.s));
            if (s < x0 || s > x1) continue;
            el('line', {x1: X(s), x2: X(s), y1: 0, y2: height - 22, stroke: 'var(--fg)', 'stroke-width': 1, opacity: 0.35});
            el('text', {x: X(s) + 2, y: y + r.h + 1, class: 'lab'}).textContent = `fork ${f}`;
          }
        } else if (r.scores) {
          drawScores(r, y, W, X);
        } else if (r.jvm) {
          const th = (r.h - 4) / r.jvm.length;
          r.jvm.forEach((kind, k) => {
            const ty = y + 2 + k * th;
            // the track's name beside it, or inside the plot when the label column is too narrow (as the counter lanes' scales)
            const sx = L < 150 ? {x: L + 3, 'text-anchor': 'start', class: 'lab halo'} : {x: L - 4, 'text-anchor': 'end', class: 'lab'};
            if (r.jvm.length > 1) el('text', {...sx, y: ty + th / 2 + 4}).textContent = JVM[kind].name;
            // bars closer than a pixel merge into one, its tip counting them: a fork compiles thousands of methods
            const groups = [];
            for (const ev of D.jvm) {
              if (ev.kind !== kind || ev.e < x0 || ev.s > x1) continue;
              const a = Math.max(X(ev.s), L), b = Math.min(X(ev.e), W - R), g = groups[groups.length - 1];
              if (g && a <= g.b + 1) { g.b = Math.max(g.b, b); g.n++; g.ms += ev.e - ev.s; }
              else groups.push({a, b, n: 1, ms: ev.e - ev.s, first: ev});
            }
            for (const g of groups) {
              const m = el('rect', {x: g.a, y: ty + 1, width: Math.max(kind === 'deopt' ? 1.5 : 2, g.b - g.a), height: th - 2,
                fill: JVM[kind].color, opacity: kind === 'deopt' ? 0.8 : 0.6});
              m.dataset.tip = g.n === 1 ? `${JVM[kind].name}: ${g.first.what}` + (kind === 'deopt' ? '' : `: ${g.ms.toFixed(1)} ms`)
                : `${g.n} × ${JVM[kind].name}` + (kind === 'deopt' ? '' : `, ${g.ms.toFixed(1)} ms in all`) + `; the first, ${g.first.what}`;
            }
          });
          if (!D.jvm.some(ev => r.jvm.includes(ev.kind) && ev.e >= x0 && ev.s <= x1))
            el('text', {x: L + 6, y: y + r.h / 2 + 4, class: 'lab'}).textContent = D.profile.startsWith('async')
              ? 'none in view (the recording covers the last fork\'s measurement)' : 'none in view';
        } else if (r.os) {
          drawOs(r, y, W, X);
        } else if (!r.key && !r.ipc) {
          // pauses / load only
        } else {
          const pts = r.ipc ? D.series.map(s => ({t: s.t, v: s.bench_c ? s.bench_i / s.bench_c : null}))
                            : D.series.map(s => ({t: s.t, v: s[r.key] / (BIN_MS / 1000) / 1e9}));
          const vis = pts.filter(p => p.t >= x0 - BIN_MS && p.t <= x1 && p.v != null);
          const max = r.ipc ? Math.max(4, ...vis.map(p => p.v)) : Math.max(0.5, ...vis.map(p => p.v));
          const Y = v => y + r.h - 4 - v / max * (r.h - 10);
          // a baseline, a mid line, and the lane's own scale at both
          el('line', {x1: L, x2: W - R, y1: Y(0), y2: Y(0), class: 'axis'});
          el('line', {x1: L, x2: W - R, y1: Y(max / 2), y2: Y(max / 2), class: 'grid', 'stroke-dasharray': '2 4'});
          // on a narrow chart the scale goes inside the plot, the label column being too narrow for it
          const sx = L < 150 ? {x: L + 3, 'text-anchor': 'start', class: 'lab halo'} : {x: L - 4, 'text-anchor': 'end', class: 'lab'};
          el('text', {...sx, y: Y(max) + 8}).textContent = max.toFixed(1);
          el('text', {...sx, y: Y(max / 2) + 4}).textContent = (max / 2).toFixed(max / 2 < 1 ? 2 : 1);
          if (!vis.length) el('text', {x: L + 6, y: y + r.h / 2 + 4, class: 'lab'}).textContent = 'no samples in view';
          let d = '', prev = null;
          // a new segment after a gap (between forks, or between xctrace's recordings)
          for (const p of vis) { d += (prev == null || p.t - prev > 2 * BIN_MS ? 'M' : 'L') + X(p.t + BIN_MS / 2).toFixed(1) + ',' + Y(p.v).toFixed(1); prev = p.t; }
          if (d) el('path', {d, fill: 'none', stroke: r.ipc ? 'var(--v2)' : 'var(--v0)', 'stroke-width': 1.2});
        }
        if (r.pauses && !r.key && !D.pauses.some(p => p.e >= x0 && p.s <= x1))
          el('text', {x: L + 6, y: y + r.h / 2 + 4, class: 'lab'}).textContent = D.pauses.length ? 'none in view' : 'none';
        if (r.pauses) for (const p of D.pauses) {
          if (p.e < x0 || p.s > x1) continue;
          const m = el('rect', {x: X(p.s), y: y + 2, width: Math.max(2, X(p.e) - X(p.s)), height: r.h - 4, fill: 'var(--pause)', opacity: 0.55});
          m.dataset.tip = `${p.what}: ${(p.e - p.s).toFixed(1)} ms`;
        }
        if (r.load && D.load.length) {
          const lmax = Math.max(2, ...D.load.map(l => l.cores));
          const LY = v => y + r.h - 4 - v / lmax * (r.h - 10);
          // its scale in cores: beside the lane when it is the lane's only plot, else at the right (the counter's is at the left)
          const sx = r.key ? {x: W - R - 2, 'text-anchor': 'end', class: 'lab halo'}
                           : L < 150 ? {x: L + 3, 'text-anchor': 'start', class: 'lab halo'} : {x: L - 4, 'text-anchor': 'end', class: 'lab'};
          if (!r.key) {
            el('line', {x1: L, x2: W - R, y1: LY(0), y2: LY(0), class: 'axis'});
            el('line', {x1: L, x2: W - R, y1: LY(lmax / 2), y2: LY(lmax / 2), class: 'grid', 'stroke-dasharray': '2 4'});
          }
          el('text', {...sx, y: LY(lmax) + 8}).textContent = `${lmax.toFixed(1)} cores`;
          el('text', {...sx, y: LY(lmax / 2) + 4}).textContent = (lmax / 2).toFixed(1);
          const clamp = x => Math.min(Math.max(x, L), W - R);
          const hms = t => new Date(t).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit', second: '2-digit'});
          let ld = '';
          for (const l of D.load) {
            if (l.t < x0 - l.w || l.t > x1 + l.w) continue;
            const a = clamp(X(l.t - l.w)), b = clamp(X(l.t)), yy = LY(l.cores);
            ld += (ld ? 'L' : 'M') + a.toFixed(1) + ',' + yy.toFixed(1) + 'L' + b.toFixed(1) + ',' + yy.toFixed(1);
            // the sample's window, for its tip: the load and the processes behind it
            if (b > a) el('rect', {x: a, y, width: b - a, height: r.h, fill: 'transparent'}).dataset.tip =
              `other processes, ${hms(l.t - l.w)}–${hms(l.t)}: ${l.cores.toFixed(2)} cores` + (l.top ? ` (${l.top})` : '');
          }
          if (ld) el('path', {d: ld, fill: 'none', stroke: 'var(--v1)', 'stroke-width': 1.2, 'stroke-dasharray': '4 3', 'pointer-events': 'none'});
        }
        y += r.h + 8;
      }
      // shadows at the plot's edges while the view hides data beyond them
      if (x0 > t0) el('rect', {x: L, y: 0, width: 12, height: height - 22, fill: 'url(#tl-shade-l)', 'pointer-events': 'none'});
      if (x1 < t1) el('rect', {x: W - R - 12, y: 0, width: 12, height: height - 22, fill: 'url(#tl-shade-r)', 'pointer-events': 'none'});
    }

    // a line per thread group (and the wait for a core, dashed) over osprobe's intervals; a tip per interval
    function drawOs(r, y, W, X) {
      const vis = D.os.filter(p => p.e >= x0 && p.s <= x1);
      const groups = Object.keys(OS).filter(k => D.os.some(p => p.g[k] > 0));
      const max = Math.max(1, ...vis.flatMap(p => [...groups.map(k => p.g[k] || 0), p.wait]));
      const Y = v => y + r.h - 4 - v / max * (r.h - 10);
      el('line', {x1: L, x2: W - R, y1: Y(0), y2: Y(0), class: 'axis'});
      el('line', {x1: L, x2: W - R, y1: Y(max / 2), y2: Y(max / 2), class: 'grid', 'stroke-dasharray': '2 4'});
      const sx = L < 150 ? {x: L + 3, 'text-anchor': 'start', class: 'lab halo'} : {x: L - 4, 'text-anchor': 'end', class: 'lab'};
      el('text', {...sx, y: Y(max) + 8}).textContent = max.toFixed(1);
      el('text', {...sx, y: Y(max / 2) + 4}).textContent = (max / 2).toFixed(max / 2 < 1 ? 2 : 1);
      if (!vis.length) { el('text', {x: L + 6, y: y + r.h / 2 + 4, class: 'lab'}).textContent = 'no samples in view'; return; }
      const clamp = x => Math.min(Math.max(x, L), W - R);
      const line = (get, attrs) => {
        let d = '', prev = null;
        // a new segment after a gap (between forks)
        for (const p of vis) { d += (prev == null || p.s - prev > 1 ? 'M' : 'L') + clamp(X((p.s + p.e) / 2)).toFixed(1) + ',' + Y(get(p)).toFixed(1); prev = p.e; }
        el('path', {d, fill: 'none', 'stroke-width': 1.2, 'pointer-events': 'none', ...attrs});
      };
      for (const k of groups) line(p => p.g[k] || 0, {stroke: OS[k].color});
      line(p => p.wait, {stroke: 'var(--pause)', 'stroke-dasharray': '4 3'});
      for (const p of vis) {
        const a = clamp(X(p.s)), b = clamp(X(p.e));
        if (b > a) el('rect', {x: a, y, width: b - a, height: r.h, fill: 'transparent'}).dataset.tip =
          `${((p.e - p.s) / 1000).toFixed(2)} s, in cores: ` + groups.map(k => `${OS[k].name} ${(p.g[k] || 0).toFixed(2)}`).join(', ')
          + `; all ${p.cpu.toFixed(2)}, waiting for a core ${p.wait.toFixed(2)}`;
      }
    }

    // Student's t at 99.9% (two-sided), the confidence JMH reports its score error at, by degrees of freedom
    const T999 = [636.62, 31.6, 12.92, 8.61, 6.87, 5.96, 5.41, 5.04, 4.78, 4.59, 4.44, 4.32, 4.22, 4.14, 4.07, 4.01, 3.97, 3.92,
                  3.88, 3.85, 3.82, 3.79, 3.77, 3.75, 3.73, 3.71, 3.69, 3.67, 3.66, 3.65];
    const t999 = df => df <= 30 ? T999[df - 1] : 3.291 + 0.36 * 30 / df;
    // a stable jitter in [-1, 1] for the i-th point, so the cloud does not move as iterations arrive
    const jitter = i => { const x = Math.sin(i * 12.9898 + 78.233) * 43758.5453; return 2 * (x - Math.floor(x)) - 1; };
    function drawScores(r, y, W, X) {
      const its = D.iters.filter(i => i.kind === 'measure' || i.kind === 'warmup');
      const meas = its.filter(i => i.kind === 'measure');
      // the scale fits the measurements (warmups, often far off, are clipped to the edge as hollow marks)
      const fit = (meas.length ? meas : its).map(i => i.score);
      let lo = Math.min(...fit), hi = Math.max(...fit);
      const pad = (hi - lo) * 0.12 || Math.abs(hi) * 0.02 || 1;
      lo -= pad; hi += pad;
      const Y = v => y + r.h - 6 - (Math.min(Math.max(v, lo), hi) - lo) / (hi - lo) * (r.h - 12);
      const sx = L < 150 ? {x: L + 3, 'text-anchor': 'start', class: 'lab halo'} : {x: L - 4, 'text-anchor': 'end', class: 'lab'};
      el('text', {...sx, y: Y(hi) + 8}).textContent = fmt(hi);
      el('text', {...sx, y: Y(lo)}).textContent = fmt(lo);
      el('line', {x1: L, x2: W - R, y1: Y((lo + hi) / 2), y2: Y((lo + hi) / 2), class: 'grid', 'stroke-dasharray': '2 4'});
      const off = v => v < lo || v > hi;
      const dot = (cx, it, rr) => {
        const warm = it.kind === 'warmup', out = off(it.score);
        const c = el('circle', {cx, cy: Y(it.score), r: rr, fill: warm || out ? 'none' : color(it.variant),
          stroke: warm ? 'var(--life)' : color(it.variant), 'stroke-width': warm || out ? 1.2 : 0, opacity: warm ? 0.8 : 0.85});
        c.dataset.tip = `#${it.i} ${it.kind} ${it.variant || ''}: ${fmt(it.score)} ${unitOf(it.unit)}` + (out ? ' (off the scale)' : '');
      };
      // over time: each iteration at its midpoint
      for (const it of its) {
        const t = (it.s + it.e) / 2;
        if (t < x0 || t > x1) continue;
        dot(X(t), it, 2.6);
      }
      // the distribution: a column per variant, measurements jittered across it, the median as a tick
      const a = W - R + 10, w = R - 16 - 10;
      el('line', {x1: a - 5, x2: a - 5, y1: y + 2, y2: y + r.h - 2, class: 'grid'});
      const vs = variants.length ? variants : [''];
      const cw = w / vs.length;
      vs.forEach((v, k) => {
        const xs = meas.filter(i => (i.variant || '') === v), mid = a + cw * (k + 0.5);
        // the 99.9% confidence interval of the mean, as a box behind the points (clipped to the scale)
        if (xs.length > 1) {
          const n = xs.length, mean = xs.reduce((p, i) => p + i.score, 0) / n;
          const sd = Math.sqrt(xs.reduce((p, i) => p + (i.score - mean) ** 2, 0) / (n - 1)), ci = t999(n - 1) * sd / Math.sqrt(n);
          const top = Y(mean + ci), bot = Y(mean - ci);
          const box = el('rect', {x: mid - cw * 0.4, y: top, width: cw * 0.8, height: Math.max(1, bot - top), rx: 2,
            fill: color(v), 'fill-opacity': 0.12, stroke: color(v), 'stroke-width': 1});
          box.dataset.tip = `${v || 'measurement'}: mean ${fmt(mean)} ± ${fmt(ci)} ${unitOf(xs[0].unit)} (99.9% CI, n = ${n})`
            + (mean + ci > hi || mean - ci < lo ? ', clipped to the scale' : '');
          el('line', {x1: mid - cw * 0.4, x2: mid + cw * 0.4, y1: Y(mean), y2: Y(mean), stroke: color(v), 'stroke-width': 1, 'stroke-dasharray': '3 2'});
          // a box that runs off the scale says so at that edge: the interval is wider than the measurements' range
          if (mean + ci > hi) el('text', {x: mid, y: top + 9, 'text-anchor': 'middle', class: 'lab', fill: color(v)}).textContent = '▲';
          if (mean - ci < lo) el('text', {x: mid, y: bot - 2, 'text-anchor': 'middle', class: 'lab', fill: color(v)}).textContent = '▼';
        }
        xs.forEach((it, j) => dot(mid + jitter(j + 7 * k) * cw * 0.32, it, 2.2));
        if (xs.length) {
          const sorted = xs.map(i => i.score).sort((p, q) => p - q), n = sorted.length;
          const med = n % 2 ? sorted[(n - 1) / 2] : (sorted[n / 2 - 1] + sorted[n / 2]) / 2;
          const m = el('line', {x1: mid - cw * 0.42, x2: mid + cw * 0.42, y1: Y(med), y2: Y(med), stroke: 'var(--fg)', 'stroke-width': 1.5});
          m.dataset.tip = `${v || 'measurement'}: median ${fmt(med)} ${unitOf(xs[0].unit)} of ${n}, range ${fmt(sorted[0])}–${fmt(sorted[n - 1])}`;
        }
        if (vs.length > 1) el('text', {x: mid, y: y + r.h + 1, 'text-anchor': 'middle', class: 'lab'}).textContent = (n => v.length > n ? v.slice(0, n - 1) + '…' : v)(Math.max(3, Math.floor(cw / 6.2)));
      });
    }

    function set(data) {
      D = data;
      variants = [...new Set(D.iters.map(i => i.variant).filter(v => v))];
      const ts = [...D.iters.flatMap(i => [i.s, i.e]), ...D.series.map(s => s.t), ...D.series.map(s => s.t + BIN_MS)];
      const n0 = ts.length ? Math.min(...ts) : 0, n1 = ts.length ? Math.max(...ts) : 1;
      // keep a zoomed view where it is as data arrives, or at the end when stuck to now; otherwise follow the whole range
      if (!zoomed) { x0 = n0; x1 = Math.max(n1, n0 + 1); }
      else if (stuck) { const w = x1 - x0; x1 = Math.max(n1, n0 + 1); x0 = Math.max(n0, x1 - w); }
      t0 = n0; t1 = Math.max(n1, n0 + 1);
      const sw = (bg, text, extra) => `<span><i style="background:${bg}${extra || ''}"></i>${text}</span>`;
      if (legend) legend.innerHTML = sw('var(--grey)', 'warmup')
        + (variants.length ? variants.map(v => sw(color(v), v)).join('') : sw('var(--v0)', 'measurement'))
        + (D.iters.some(i => i.kind === 'startup') ? sw('repeating-linear-gradient(45deg,var(--life) 0 2px,transparent 2px 4px)', 'JVM start / exit', ';outline:1px solid var(--life)') : '')
        + (gaps().length ? sw('transparent', xctrace() ? 'xctrace attaching' : 'between iterations', ';outline:1px dashed var(--life)') : '')
        + (D.pauses.length ? sw('var(--pause)', 'GC pause') : '')
        + (D.os.length ? Object.keys(OS).filter(k => D.os.some(p => p.g[k] > 0)).map(k => sw(OS[k].color, OS[k].name + ' threads', ';height:2px;vertical-align:3px')).join('')
          + sw('transparent', 'waiting for a core', ';height:0;border-top:2px dashed var(--pause);vertical-align:3px') : '')
        + Object.keys(JVM).filter(k => D.jvm.some(ev => ev.kind === k)).map(k => sw(JVM[k].color, k === 'vmop' ? 'VM operation at a safepoint' : JVM[k].name)).join('');
      draw();
    }

    svg.addEventListener('wheel', e => {
      // only over the plot: over the row labels (or the right margin) the wheel scrolls the page
      const W = svg.clientWidth, px = e.clientX - svg.getBoundingClientRect().left;
      if (px < L || px > W - R) return;
      e.preventDefault(); const f = Math.exp(e.deltaY * 0.002);
      // a sideways swipe (a trackpad's two fingers, a tilted wheel) pans; vertical scrolling and pinching zoom
      if (Math.abs(e.deltaX) > Math.abs(e.deltaY)) {
        const w = x1 - x0, dt = e.deltaX / (W - L - R) * w;
        x0 = Math.min(Math.max(t0, x0 + dt), t1 - w); x1 = x0 + w; return moved();
      }
      const at = x0 + (px - L) / (W - L - R) * (x1 - x0); x0 = Math.max(t0, at - (at - x0) * f); x1 = Math.min(t1, at + (x1 - at) * f); moved(); }, {passive: false});
    let drag = null;
    svg.addEventListener('pointerdown', e => { drag = {x: e.clientX, x0, x1}; svg.setPointerCapture(e.pointerId); svg.classList.add('dragging'); });
    svg.addEventListener('pointermove', e => {
      const t = e.target.dataset && e.target.dataset.tip;
      if (tip && t && !drag) { tip.textContent = t; tip.style.display = 'block'; tip.style.left = (e.clientX + 12) + 'px'; tip.style.top = (e.clientY + 12) + 'px'; }
      else if (tip && !drag) tip.style.display = 'none';
      if (!drag) return;
      const W = svg.clientWidth, dt = (e.clientX - drag.x) / (W - L - R) * (drag.x1 - drag.x0), w = drag.x1 - drag.x0;
      x0 = Math.min(Math.max(t0, drag.x0 - dt), t1 - w); x1 = x0 + w; moved();
    });
    svg.addEventListener('pointerup', () => { drag = null; svg.classList.remove('dragging'); });
    svg.addEventListener('dblclick', () => { zoomed = stuck = false; x0 = t0; x1 = t1; draw(); });
    window.addEventListener('resize', draw);
    return {set, reset() { zoomed = stuck = false; }};
  }

  // where a project's live files are, under its <campaigns> (`base`, ending in /): this machine's, and each remote
  // worker's mirror (perflab.mirror) whose heartbeat came in the last minute; [{who, base, remote}]
  async function sources(base, here) {
    let idx = {};
    try { const r = await fetch(base + '.live/index.json', {headers: {'X-Perflab-Optional': '1'}, cache: 'no-store'}); idx = r.ok ? await r.json() : {}; } catch (e) {}
    const now = Date.now() / 1000;
    return [{who: here, base, remote: false}].concat(Object.entries(idx || {}).filter(([, e]) => e && now - e.at < 60).sort()
      .map(([w, e]) => ({who: w, base: base + '.live/' + encodeURIComponent(w) + '/', remote: true, job: e.job})));
  }

  return {parse, fetchCell, mount, sources};
})();
