#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Load measurement that reproduces 'play conditions' without a browser: runs the render/tick SQL from doom.programs over HTTP as-is.
usage: tools/loadtest_play.py HOST:PORT PROGRAM W H CONCURRENCY SECONDS [TICK_EVERY] [MAP]   (MAP: 1=E1M1 … 36=E4M9)"""
import sys, time, threading, http.client, urllib.parse, statistics, json, random
hostport, prog, W, H, N, SECS = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5]), float(sys.argv[6])
TICK_EVERY = int(sys.argv[7]) if len(sys.argv) > 7 else 3
MAP = int(sys.argv[8]) if len(sys.argv) > 8 else 1
host, port = hostport.split(':')
def ch(conn, sql, params={}, settings={}):
    q = {'database': 'doom', **settings}; q.update({'param_' + k: v for k, v in params.items()})
    conn.request('POST', '/?' + urllib.parse.urlencode(q), body=sql.encode()); r = conn.getresponse(); b = r.read()
    if r.status != 200: raise RuntimeError(b[:300])
    return b
c0 = http.client.HTTPConnection(host, int(port))
P = {l['name']: l['sql'] for l in map(json.loads, ch(c0, "SELECT name, sql FROM doom.programs FORMAT JSONEachRow").decode().strip().split('\n'))}
sess = random.randint(1, 2**40); ch(c0, P['new_game'], {'sess': sess, 'map': MAP, 'skill': 3}, {'async_insert': 0}); ch(c0, P['mon_init'], {'sess': sess}, {'async_insert': 0})
stop = [False]; quiet = [False]; light = [0]; flat, tlat, frames, ticks = [], [], [0], [0]; lock = threading.Lock()
def render_worker():
    c = http.client.HTTPConnection(host, int(port)); nxt = time.perf_counter()
    while not stop[0]:
        t0 = time.perf_counter(); ch(c, P[prog] + '\nFORMAT RowBinary', {'sess': sess, 'W': W, 'H': H}); t1 = time.perf_counter()
        with lock: flat.append((t1 - t0) * 1000); frames[0] += 1
        nxt += N / 35; time.sleep(max(0, nxt - time.perf_counter()))   # 35 fps cap overall (shared by the N workers)
def tick_worker():
    c = http.client.HTTPConnection(host, int(port)); last = time.perf_counter(); k = 0
    while not stop[0]:
        now = time.perf_counter(); due = TICK_EVERY / 35
        if now - last < due: time.sleep(due - (now - last)); continue
        dt = max(1, min(5, round((now - last) * 35))); last = now; k += 1
        t0 = time.perf_counter(); ch(c, P['tick_move' if quiet[0] else 'tick'], {'sess': sess, 'seq': k, 'keys': 1 | 8, 'dt': dt}, {'async_insert': 0})
        quiet[0] = ch(c, P['tick_quiet'], {'sess': sess}).strip() == b'1'; light[0] += quiet[0]
        with lock: tlat.append((time.perf_counter() - t0) * 1000); ticks[0] += dt
clat = []
def combat_worker():   # combat tick: fire key held (monsters awake, 'in combat'), same interval as the tick
    c = http.client.HTTPConnection(host, int(port)); last = time.perf_counter()
    while not stop[0]:
        now = time.perf_counter(); due = TICK_EVERY / 35
        if now - last < due: time.sleep(due - (now - last)); continue
        dt = max(1, min(5, round((now - last) * 35))); last = now
        t0 = time.perf_counter(); ch(c, P['tick_combat'], {'sess': sess, 'keys': 256, 'dt': dt, 'wpn': 0}, {'async_insert': 0})
        with lock: clat.append((time.perf_counter() - t0) * 1000)
ths = [threading.Thread(target=render_worker) for _ in range(N)] + [threading.Thread(target=tick_worker), threading.Thread(target=combat_worker)]
t0 = time.perf_counter(); [t.start() for t in ths]; time.sleep(SECS); stop[0] = True; el = time.perf_counter() - t0; [t.join() for t in ths]
flat.sort(); tlat.sort()
print(f"map{MAP} {prog} {W}x{H} inflight{N} tick-every{TICK_EVERY}: {frames[0]/el:5.1f} fps | frame p50 {statistics.median(flat):5.1f}ms p95 {flat[int(len(flat)*.95)]:5.1f}ms"
      f" | ticks {len(tlat)/el:4.1f}/s p50 {statistics.median(tlat) if tlat else 0:5.1f}ms | game time {ticks[0]/el:4.1f} tics/s | move-only ticks {100*light[0]/max(1,len(tlat)):.0f}% | combat ticks {len(clat)/el:4.1f}/s p50 {statistics.median(clat) if clat else 0:5.1f}ms")
