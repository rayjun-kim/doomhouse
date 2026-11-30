#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""DoomHouse v0.1 vs v0.2 benchmark — headless clients that drive the SAME SQL programs the web page uses, with scripted input.

The v0.1 client reproduces the page's v0.1 loops (frame requests in flight capped at 35 fps, the player tick every N tics with
tick_move when quiet, the combat tick, state polling). The v0.2 client reproduces the page's v0.2 engine (event-driven rolling
prediction windows with generations, refills, the event fast path, batched or tiled multi-frame rendering, display by simulation
time). Nothing is estimated: every number comes from timing the queries and from system.query_log.

usage:
  tools/bench_v02.py --host 127.0.0.1:9090 run --engine v02 --scenario zigzag --seconds 20 [--window 35] [--fps 60] [--res 320x200]
                     [--mode batched|tiled] [--workers 0] [--evfast 8] [--sessions 1] [--map 1]
  tools/bench_v02.py --host 127.0.0.1:9090 matrix OUT.json      (the full comparison used for bench/RESULTS.md)
scenarios: idle (no input) · hold (same keys held) · walk (a one-key change every 0.8 s) · zigzag (direction change every 0.3 s) · combat (fire held, strafing
           direction every 0.7 s, monsters woken by the gunfire) · extreme (a random key combination every 50 ms)
"""
import argparse, http.client, json, random, statistics, struct, sys, threading, time, urllib.parse, uuid

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument('--host', default='127.0.0.1:9090')
ap.add_argument('cmd'); ap.add_argument('out', nargs='?')
ap.add_argument('--engine', default='v02'); ap.add_argument('--scenario', default='hold'); ap.add_argument('--seconds', type=float, default=20)
ap.add_argument('--window', type=int, default=35); ap.add_argument('--fps', type=int, default=60); ap.add_argument('--res', default='320x200')
ap.add_argument('--mode', default='batched'); ap.add_argument('--workers', type=int, default=0); ap.add_argument('--evfast', type=int, default=8)
ap.add_argument('--spec', type=int, default=0); ap.add_argument('--persist', type=int, default=1); ap.add_argument('--sessions', type=int, default=1); ap.add_argument('--map', type=int, default=1); ap.add_argument('--kb', type=int, default=0)
A = ap.parse_args()
HOST, PORT = A.host.split(':')[0], int(A.host.split(':')[1])
RUN = uuid.uuid4().hex[:8]
import os
TRACE = os.environ.get('TRACE') == '1'


def conn():
    return http.client.HTTPConnection(HOST, PORT, timeout=600)


def q(c, sql, params=None, settings=None):
    qs = {'database': 'doom'}; qs.update(settings or {})
    qs.update({'param_' + k: str(v) for k, v in (params or {}).items()})
    c.request('POST', '/?' + urllib.parse.urlencode(qs), body=sql.encode()); r = c.getresponse(); d = r.read()
    if r.status != 200: raise RuntimeError(d.decode(errors='replace')[:600])
    return d


def rows(c, sql):
    return [json.loads(l) for l in q(c, sql + ' FORMAT JSONEachRow').decode().splitlines() if l]


C0 = conn()
P = {r['name']: r['sql'] for r in rows(C0, "SELECT name, sql FROM doom.programs")}
CORES = int(rows(C0, "SELECT toUInt32(getSetting('max_threads')) c")[0]['c'])
q(C0, P['warmup'])
pct = lambda a, p: (sorted(a)[min(len(a) - 1, int(len(a) * p))] if a else 0)


def keys_at(scn, t, rnd):
    """the keys held at time t (s) of a scenario"""
    if scn == 'idle': return 0
    if scn == 'hold': return 1 | 8
    if scn == 'walk': return [1, 1 | 8, 1, 1 | 4, 0, 1][int(t / 0.8) % 6]
    if scn == 'zigzag': return 1 | (4 if int(t / 0.3) % 2 else 8)
    if scn == 'combat': return 256 | (16 if int(t / 0.7) % 2 else 32)
    if scn == 'extreme': rnd.seed(int(t / 0.05)); return rnd.choice([1, 2, 4, 8, 16, 32, 1 | 4, 1 | 8, 2 | 4, 256, 256 | 1, 1 | 64 | 8])
    raise ValueError(scn)


def tag(prog): return {'log_comment': f'bench_{RUN}_{prog}'}


class Client:
    def __init__(self, idx, cfg):
        self.cfg, self.idx = cfg, idx
        self.sess = random.randint(1 << 40, 1 << 47)
        self.c = conn(); self.rnd = random.Random(idx)
        self.stop = False; self.lock = threading.Lock()
        self.m = dict(frames_made=0, frames_shown=0, frames_wasted=0, ticks_pred=0, ticks_invalid=0, events=0, refills=0, stall_ms=0.,
                      i2d=[], first=[], exact=[], spec_hit=0, spec_miss=0, spec_runs=0, pred_lat=[], render_lat=[], tick_lat=[], combat_lat=[], game_ticks=0, err=0, queries=0)
        c = self.c
        q(c, P['new_game'], dict(sess=self.sess, map=cfg['map'], skill=3), {'async_insert': 0}); q(c, P['mon_init'], dict(sess=self.sess), {'async_insert': 0})

    def keys(self, t): return keys_at(self.cfg['scenario'], t, self.rnd)


# ── v0.1: the page's v0.1 loops ──
class V1(Client):
    def run(self, secs):
        cfg, W, H = self.cfg, self.cfg['W'], self.cfg['H']
        c = conn(); ts = []
        for _ in range(3):   # calibrate() of the page: frame query latency → requests in flight (≤ cores-1, ≤ 6)
            t0 = time.perf_counter(); q(c, P['render'] + '\nFORMAT Null', dict(sess=self.sess, W=W, H=H)); ts.append((time.perf_counter() - t0) * 1000)
        lat = statistics.median(ts)
        self.inflight = max(1, min(6, max(1, CORES - 1), int(-(-35 * lat / 1000 * 1.25 // 1))))
        self.tick_every = 2 if CORES >= 8 else 3 if CORES >= 4 else 4
        self.t0 = time.perf_counter(); self.applied = []   # (keys, time the tick that stored them completed)
        self.key_changes = []; self.last_keys = None; self.frame_seq = 0; self.last_drawn = 0; self.issue = []
        ths = [threading.Thread(target=self.render_worker, args=(i,)) for i in range(self.inflight)] + \
              [threading.Thread(target=self.tick_loop), threading.Thread(target=self.combat_loop), threading.Thread(target=self.input_loop),
               threading.Thread(target=self.state_loop)]
        [t.start() for t in ths]; time.sleep(secs); self.stop = True; [t.join() for t in ths]
        self.elapsed = time.perf_counter() - self.t0

    def input_loop(self):
        while not self.stop:
            now = time.perf_counter(); k = self.keys(now - self.t0)
            if k != self.last_keys:
                with self.lock: self.last_keys = k; self.key_changes.append([k, now, None]); self.m['events'] += 1
            time.sleep(0.002)

    def render_worker(self, i):
        c = conn(); nxt = time.perf_counter()
        while not self.stop:
            with self.lock: self.frame_seq += 1; seq = self.frame_seq
            t0 = time.perf_counter()
            try: q(c, P['render'] + '\nFORMAT RowBinary', dict(sess=self.sess, W=self.cfg['W'], H=self.cfg['H']), tag('render'))
            except Exception: self.m['err'] += 1; continue
            t1 = time.perf_counter()
            with self.lock:
                self.m['frames_made'] += 1; self.m['queries'] += 1; self.m['render_lat'].append((t1 - t0) * 1000)
                if seq > self.last_drawn:
                    self.last_drawn = seq; self.m['frames_shown'] += 1
                    # input → display: the first frame drawn whose request started after the tick that stored the new keys
                    for kc in self.key_changes:
                        if kc[2] is None and kc[0] in [a[0] for a in self.applied if a[1] >= kc[1] and a[2] <= t0]:
                            kc[2] = t1; self.m['i2d'].append((t1 - kc[1]) * 1000)
                else: self.m['frames_wasted'] += 1
            nxt += self.inflight / 35; time.sleep(max(0, nxt - time.perf_counter()))   # the page issues at most 35 frames per second

    def tick_loop(self):
        c = conn(); last = time.perf_counter(); quiet = False; sent = 0
        while not self.stop:
            now = time.perf_counter(); due = self.tick_every / 35
            if now - last < due: time.sleep(due - (now - last)); continue
            dt = max(1, min(5, round((now - last) * 35))); last = now
            k = self.keys(now - self.t0); light = quiet and not (k & 128) and not (sent & 128); sent = k
            t0 = time.perf_counter()
            try:
                q(c, P['tick_move' if light else 'tick'], dict(sess=self.sess, seq=1, keys=k, dt=dt), {'async_insert': 0, **tag('tick')})
                quiet = q(c, P['tick_quiet'], dict(sess=self.sess), tag('tick_quiet')).strip() == b'1'
            except Exception: self.m['err'] += 1; continue
            t1 = time.perf_counter()
            with self.lock: self.m['tick_lat'].append((t1 - t0) * 1000); self.m['game_ticks'] += dt; self.m['queries'] += 2; self.applied.append((k, t0, t1))

    def combat_loop(self):
        c = conn(); last = time.perf_counter(); calm = False
        while not self.stop:
            now = time.perf_counter(); k = self.keys(now - self.t0); active = not calm or (k & 256)
            due = max(self.tick_every, 4) / 35 if active else 0.5
            if now - last < due: time.sleep(min(0.003, due - (now - last))); continue
            dt = max(1, min(18, round((now - last) * 35))); last = now; t0 = time.perf_counter()
            try:
                q(c, P['tick_combat'], dict(sess=self.sess, keys=k, dt=dt, wpn=0), {'async_insert': 0, **tag('tick_combat')})
                calm = q(c, P['combat_calm'], dict(sess=self.sess), tag('combat_calm')).strip() == b'1'
            except Exception: self.m['err'] += 1; continue
            with self.lock: self.m['combat_lat'].append((time.perf_counter() - t0) * 1000); self.m['queries'] += 2

    def state_loop(self):
        c = conn()
        while not self.stop:
            try: q(c, P['state'] + '\nFORMAT Null', dict(sess=self.sess), tag('state')); self.m['queries'] += 1
            except Exception: pass
            time.sleep(0.2)


# ── v0.2: the page's engine — the game loop and the renderer are persistent queries; frames arrive on HTTP streams ──
def _varint(b, o):
    x = sh = 0
    while True:
        if o >= len(b): return -1, o
        c = b[o]; o += 1; x |= (c & 0x7f) << sh; sh += 7
        if c < 0x80: return x, o

class V2(Client):
    def run(self, secs):
        cfg = self.cfg; c = conn(); self.gen = 7; k = self.keys(0); self.cur_keys = k
        self.shown_t = -1.; self.key_evs = []; self.max_streams = cfg['workers'] or max(1, min(8, CORES - 2)); self.workers = 1; self.shown_times = []
        self.off = 0.; self.w0 = 0.; self.t0c = 0; self.latest = 0; self.ticks_seen = []
        q(c, P['sim_head'], dict(sess=self.sess, gen=self.gen, tick=0, keys=k), {'async_insert': 0})
        q(c, P['predict_live'], dict(sess=self.sess, gen=self.gen, tick=0, n=1, keys=k, wpn=0), {'async_insert': 0})
        q(c, P['eng_input_set'], dict(sess=self.sess, keys=k, wpn=0), {'async_insert': 0})
        q(c, P['eng_clock_set'], dict(sess=self.sess, gen=self.gen, t0=1, paused=0), {'async_insert': 0})
        self.where()
        self.qids = [f'bench_eng_{RUN}_{self.sess}']; self.stream_gen = 0
        def eng():
            try: q(conn(), P['engine_live'], dict(sess=self.sess, poll=0.002, life=int(secs) + 30), {'query_id': self.qids[0], 'async_insert': 0, **tag('engine_live')})
            except Exception as e:
                if not self.stop: print('engine stopped:', str(e)[:200])
        self.t0 = time.perf_counter()
        self.secs = secs; self.start_streams()
        ths = [threading.Thread(target=eng)] + [threading.Thread(target=x) for x in (self.input_loop, self.state_loop, self.where_loop, self.adapt_loop)]
        [t.start() for t in ths]; time.sleep(secs); self.stop = True
        self.elapsed = time.perf_counter() - self.t0
        for qid in self.qids + [f'bench_rnd_{RUN}_{self.sess}_%']:
            try: q(conn(), f"KILL QUERY WHERE query_id LIKE '{qid}' SYNC")
            except Exception: pass
        [t.join() for t in ths]; self.m['streams'] = self.workers
        self.m['game_ticks'] = (self.ticks_seen[-1][1] - self.ticks_seen[0][1]) if len(self.ticks_seen) > 1 else 0
        self.m['game_secs'] = (self.ticks_seen[-1][0] - self.ticks_seen[0][0]) if len(self.ticks_seen) > 1 else 1

    def start_streams(self):   # (re)start self.workers streams
        self.stream_gen += 1; g = self.stream_gen
        try: q(conn(), f"KILL QUERY WHERE query_id LIKE 'bench_rnd_{RUN}_{self.sess}_%' SYNC")
        except Exception: pass
        for i in range(self.workers): threading.Thread(target=self.stream, args=(i, self.secs, g)).start()

    def adapt_loop(self):   # as the page: one more stream while the frames shown stay below 90 % of the limit for 3 s
        slow = 0
        while not self.stop:
            time.sleep(0.5); now = time.perf_counter()
            shown = len([x for x in self.shown_times if now - x < 2]) / 2; target = self.cfg['fps'] or 1000
            if shown >= 0.9 * target or self.workers >= self.max_streams: slow = 0; continue
            if not slow: slow = now; continue
            if now - slow > 3: self.workers += 1; slow = 0; self.start_streams()

    def stream(self, i, secs, g=0):
        W, H = self.cfg['W'], self.cfg['H']
        c = http.client.HTTPConnection(HOST, PORT, timeout=secs + 60)
        qs = {'database': 'doom', 'query_id': f'bench_rnd_{RUN}_{self.sess}_{g}_{i}', 'enable_http_compression': 0, **tag('render_live')}
        qs.update({'param_' + k: v for k, v in dict(sess=self.sess, map=self.cfg['map'], W=W, H=H, fps=self.cfg['fps'], lag=1.35, life=int(secs) + 30, shard=i, shards=self.workers).items()})
        try:
            c.request('POST', '/?' + urllib.parse.urlencode(qs), body=(P['render_live'] + '\nFORMAT RowBinary').encode()); r = c.getresponse()
            if r.status != 200: print('render stream:', r.read()[:300]); return
            buf = b''
            while not self.stop and g == self.stream_gen:
                chunk = r.read1(1 << 20)
                if not chunk: break
                buf += chunk
                while len(buf) >= 17:
                    n, t = struct.unpack_from('<Qd', buf, 0); ln, o = _varint(buf, 16)
                    if ln >= 0 and (ln != W * H or not (0 <= t < 1e8)): return   # an error text, not a frame: this stream is over
                    if ln < 0 or len(buf) < o + ln: break
                    buf = buf[o + ln:]; now = time.perf_counter()
                    with self.lock:
                        self.m['frames_made'] += 1; self.m.setdefault('per_stream', {}).setdefault(i, 0); self.m['per_stream'][i] += 1
                        if t <= self.shown_t:
                            self.m['frames_wasted'] += 1
                            if TRACE and self.m['frames_wasted'] < 6: print('late', i, n, round(t, 2), 'shown', round(self.shown_t, 2))
                            continue
                        self.m['frames_shown'] += 1; self.shown_t = t; self.shown_times.append(now)
                        while self.key_evs and t >= self.key_evs[0][1]: self.m['i2d'].append((now - self.key_evs.pop(0)[0]) * 1000)
        except Exception as e:
            if not self.stop and g == self.stream_gen: self.m['err'] += 1; print('stream error:', repr(e)[:300])

    def where(self):
        c = getattr(self, 'wc', None) or conn(); self.wc = c
        t0 = time.perf_counter(); r = json.loads(q(c, P['eng_where'] + '\nFORMAT JSONEachRow', dict(sess=self.sess), tag('eng_where')))
        t1 = time.perf_counter(); self.m['queries'] += 1
        with self.lock:
            self.latest = r['latest']
            if t1 - t0 < 0.04: self.off = r['now_ms'] / 1000 - (t0 + t1) / 2
            self.w0 = r['w0_ms'] / 1000; self.t0c = r['t0']
            self.m.setdefault('lag', []).append(r['TGT'] - r['latest']); self.ticks_seen.append((t1, r['latest']))
        if r['TGT'] - r['latest'] > 48 and r['latest'] > 0:   # as the page: the clock restarts from the loop's last tic
            q(c, P['eng_clock_set'], dict(sess=self.sess, gen=self.gen, t0=r['latest'], paused=0), {'async_insert': 0}); self.m['reanchors'] = self.m.get('reanchors', 0) + 1

    def where_loop(self):
        while not self.stop:
            try: self.where()
            except Exception: pass
            time.sleep(0.1)

    def sim_now(self, now): return self.t0c + max(0, now + self.off - self.w0) * 35

    def input_loop(self):
        c = conn()
        while not self.stop:
            now = time.perf_counter(); k = self.keys(now - self.t0)
            if k != self.cur_keys:
                self.cur_keys = k; self.m['events'] += 1
                with self.lock: self.key_evs.append((now, self.sim_now(now) + 1))
                q(c, P['eng_input_set'], dict(sess=self.sess, keys=k, wpn=0), {'async_insert': 0, **tag('eng_input_set')}); self.m['queries'] += 1
            time.sleep(0.002)

    def state_loop(self):
        c = conn()
        while not self.stop:
            try:
                if self.shown_t >= 0: q(c, P['state_tl'] + '\nFORMAT Null', dict(sess=self.sess, tick=int(self.shown_t)), tag('state')); self.m['queries'] += 1
            except Exception: pass
            time.sleep(0.2)


def run(engine, scenario, seconds, window=35, fps=60, res='320x200', mode='batched', workers=0, evfast=8, sessions=1, mp=1, kb=0, spec=0, persist=1):
    global RUN
    RUN = uuid.uuid4().hex[:8]
    W, H = map(int, res.split('x'))
    cfg = dict(scenario=scenario, window=window, fps=fps, W=W, H=H, mode=mode, workers=workers, evfast=evfast, map=mp, kb=kb, spec=spec, persist=persist)
    c = conn()
    # a clean server for every run: no query of an earlier run (or anything else) may still be running
    for _ in range(50):
        others = rows(c, "SELECT query_id FROM system.processes WHERE query NOT LIKE '%system.processes%'")
        if not others: break
        q(c, "KILL QUERY WHERE query NOT LIKE '%system.processes%' SYNC"); time.sleep(0.2)
    rss0 = rows(c, "SELECT value FROM system.asynchronous_metrics WHERE metric = 'MemoryResident'")[0]['value']
    cls = V1 if engine == 'v01' else V2
    global LAST
    clients = [cls(i, cfg) for i in range(sessions)]; LAST = clients[0]
    t_start = time.time()
    ths = [threading.Thread(target=cl.run, args=(seconds,)) for cl in clients]; [t.start() for t in ths]; [t.join() for t in ths]
    q(c, "SYSTEM FLUSH LOGS")
    qs = rows(c, f"""SELECT replaceRegexpOne(log_comment, '^bench_[0-9a-f]+_', '') AS prog, count() AS n, round(avg(query_duration_ms), 1) AS avg_ms,
        round(quantile(0.95)(query_duration_ms), 1) AS p95_ms, round(avg(ProfileEvents['QueryAnalysisMicroseconds']) / 1000, 1) AS analysis_ms,
        round(avg(ProfileEvents['QueryPlanBuildMicroseconds'] + ProfileEvents['QueryPlanOptimizeMicroseconds']) / 1000, 1) AS planning_ms,
        round(avg(ProfileEvents['QueryParseMicroseconds']) / 1000, 1) AS parse_ms, round(sum(ProfileEvents['OSCPUVirtualTimeMicroseconds']) / 1e6, 2) AS cpu_s,
        max(memory_usage) AS max_mem
        FROM system.query_log WHERE log_comment LIKE 'bench_{RUN}_%' AND type IN (2, 4) AND event_time >= toDateTime({int(t_start) - 2}) GROUP BY prog ORDER BY cpu_s DESC""")
    rss1 = rows(c, "SELECT value FROM system.asynchronous_metrics WHERE metric = 'MemoryResident'")[0]['value']
    el = statistics.mean(cl.elapsed for cl in clients)
    agg = lambda k: sum(cl.m.get(k, 0) for cl in clients)
    cat = lambda k: [x for cl in clients for x in cl.m.get(k, [])]
    i2d, first = cat('i2d'), cat('first')
    shown, made = agg('frames_shown'), agg('frames_made')
    out = dict(engine=engine, persist=(persist if engine == 'v02' else None), scenario=scenario, seconds=seconds, window=window, fps_limit=fps, res=res, mode=mode if engine == 'v02' else 'legacy',
               workers=(clients[0].m.get('streams') if engine == 'v02' else clients[0].inflight), evfast=evfast if engine == 'v02' else None, sessions=sessions, cores=CORES,
               display_fps=round(shown / el / sessions, 1), sql_render_fps=round(made / el / sessions, 1),
               sim_tps=round((agg('game_ticks') / el / sessions) if engine == 'v01' else statistics.mean(cl.m['game_ticks'] / cl.m['game_secs'] for cl in clients), 1),
               engine_lag_p50=(pct(cat('lag'), .5) if engine == 'v02' else None), engine_lag_max=(max(cat('lag') or [0]) if engine == 'v02' else None),
               input_insert_ms_p50=(round(pct(cat('apply'), .5), 1) if engine == 'v02' else None),
               predicted_tps=round(agg('ticks_pred') / el / sessions, 1) if engine == 'v02' else None,
               pixels_per_s=round(made * W * H / el), queries_per_s=round(sum(x['n'] for x in qs) / el, 1),
               i2d_p50=round(pct(i2d, .5)), i2d_p95=round(pct(i2d, .95)), i2d_p99=round(pct(i2d, .99)), i2d_n=len(i2d),
               first_frame_p50=round(pct(first, .5)) if first else None,
               exact_p50=round(pct(cat('exact'), .5)) if engine == 'v02' else None, exact_p95=round(pct(cat('exact'), .95)) if engine == 'v02' else None,
               spec=(spec if engine == 'v02' else None), spec_hits=agg('spec_hit'), spec_misses=agg('spec_miss'), spec_runs=agg('spec_runs'),
               pred_hit_rate=(round(1 - agg('ticks_invalid') / max(1, agg('ticks_pred')), 3) if engine == 'v02' else None),
               invalidations_per_s=round(agg('events') / el / sessions, 2), ticks_invalidated=agg('ticks_invalid'),
               frames_wasted_pct=round(100 * agg('frames_wasted') / max(1, made), 1), stall_s=round(agg('stall_ms') / 1000 / sessions, 2),
               cpu_cores_used=round(sum(x['cpu_s'] for x in qs) / el, 2), rss_growth_mb=round((rss1 - rss0) / 1e6), errors=agg('err'),
               render_lat_p50=round(pct(cat('render_lat'), .5)), pred_lat_p50=round(pct(cat('pred_lat'), .5)) if engine == 'v02' else None,
               tick_lat_p50=round(pct(cat('tick_lat'), .5)) if engine == 'v01' else None, programs=qs)
    return out


def fmt(r):
    keys = ['engine', 'scenario', 'res', 'fps_limit', 'workers', 'sessions', 'display_fps', 'sql_render_fps', 'sim_tps', 'engine_lag_p50', 'engine_lag_max', 'i2d_p50', 'i2d_p95', 'i2d_p99',
            'frames_wasted_pct', 'cpu_cores_used', 'queries_per_s', 'errors']
    return ' '.join(f"{k}={r.get(k)}" for k in keys)


if A.cmd == 'run':
    r = run(A.engine, A.scenario, A.seconds, A.window, A.fps, A.res, A.mode, A.workers, A.evfast, A.sessions, A.map, A.kb, A.spec, A.persist)
    print(fmt(r)); print(json.dumps(r['programs'], indent=None))
    if TRACE: print('per stream', LAST.m.get('per_stream'))
    if False: print({k: v for k, v in LAST.m.items() if k.startswith('w_')}, 'made', LAST.m['frames_made'], 'shown', LAST.m['frames_shown'], 'pred_lat', [round(x) for x in LAST.m['pred_lat'][:12]], 'exact', [round(x) for x in LAST.m['exact'][:5]])
    if A.out: json.dump(r, open(A.out, 'w'), indent=1)
elif A.cmd == 'matrix':
    results = []
    plan = []
    for scn in ('idle', 'hold', 'walk', 'zigzag', 'combat', 'extreme'):
        plan.append(dict(engine='v01', scenario=scn)); plan.append(dict(engine='v02', scenario=scn))
    if A.scenario != 'cores':
        for f in (35, 60, 120, 0): plan.append(dict(engine='v02', scenario='walk', fps=f))
        for res in ('160x100', '640x400'):
            plan.append(dict(engine='v01', scenario='walk', res=res)); plan.append(dict(engine='v02', scenario='walk', res=res))
        plan.append(dict(engine='v01', scenario='walk', sessions=2)); plan.append(dict(engine='v02', scenario='walk', sessions=2))
    else:
        plan = [dict(engine=e, scenario=sc) for sc in ('hold', 'walk', 'zigzag') for e in ('v01', 'v02')]
    for i, p in enumerate(plan):
        kw = dict(seconds=A.seconds); kw.update(p)
        r = run(kw.pop('engine'), kw.pop('scenario'), kw.pop('seconds'), **{('mp' if k == 'map' else k): v for k, v in kw.items()}) if False else \
            run(p['engine'], p['scenario'], A.seconds, p.get('window', 35), p.get('fps', 60), p.get('res', '320x200'), p.get('mode', 'batched'),
                0, 0, p.get('sessions', 1), 1, 0, 0)
        results.append(r); print(f"[{i + 1}/{len(plan)}]", fmt(r), flush=True)
        json.dump(results, open(A.out or 'bench_matrix.json', 'w'), indent=1)
        time.sleep(2)
