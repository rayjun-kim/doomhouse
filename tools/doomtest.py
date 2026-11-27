#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""DoomHouse test script — runs the SQL in doom.programs directly over HTTP, without a browser, and checks the game logic.

usage: tools/doomtest.py [--host 127.0.0.1:9090] [--user default --password ''] TEST [...]
  TEST:
    smoke            all 36 maps: new game → tick → movement tick → combat tick → render
    lines MAP...     press (S/D/G) or walk over (W) each special line of a map and check it fires
    exits            normal exit (E1M1) + secret exits (E1M3→E1M9, E2M5→E2M9, E4M2→E4M9) + switching to the next map
    combat           shoot a zombie down, weapon pickup and switch, death, health/ammo carry-over, monster drops
    bench            server-side time per program (median) and how much of it is query analysis
    png MAP OUT.png  save the start position view as a 320×200 PNG (to check the renderer)
"""
import argparse, http.client, json, math, random, struct, sys, time, urllib.parse, uuid, zlib

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument('--host', default='127.0.0.1:9090')
ap.add_argument('--user', default='default')
ap.add_argument('--password', default='')
ap.add_argument('test')
ap.add_argument('args', nargs='*')
A = ap.parse_args()
host, port = A.host.split(':')
conn = http.client.HTTPConnection(host, int(port), timeout=120)


def q(sql, **params):
    qs = {'database': 'doom', 'async_insert': '0'}
    qs.update({'param_' + k: str(v) for k, v in params.items()})
    conn.request('POST', '/?' + urllib.parse.urlencode(qs), body=sql.encode(),
                 headers={'X-ClickHouse-User': A.user, 'X-ClickHouse-Key': A.password})
    r = conn.getresponse(); d = r.read()
    if r.status != 200:
        raise RuntimeError(d.decode(errors='replace')[:800])
    return d


def rows(sql, **p):
    return [json.loads(l) for l in q(sql + ' FORMAT JSONEachRow', **p).decode().splitlines() if l]


P = {r['name']: r['sql'] for r in rows("SELECT name, sql FROM programs")}
q(P['warmup'])


def new_game(s, m): q(P['new_game'], sess=s, map=m); q(P['mon_init'], sess=s)
def tick(s, keys=0, dt=1): q(P['tick'], sess=s, seq=0, keys=keys, dt=dt)
def combat(s, keys=0, dt=1, wpn=0): q(P['tick_combat'], sess=s, keys=keys, dt=dt, wpn=wpn)
def state(s): return rows(P['state'], sess=s)[0]


def place(s, x, y, a):  # teleport for tests: read the current row, change only the position, write it back
    r = rows(f"SELECT * FROM player_live WHERE session = {s}")[0]
    r.update(x=x, y=y, angle=a, momx=0, momy=0)
    q("INSERT INTO player_live FORMAT JSONEachRow " + json.dumps(r))


def front_of(m, line, dist):  # the point dist in front of a line's front (right) side, facing the line
    l = rows(f"SELECT x1, y1, x2, y2 FROM coll_lines WHERE map = {m} AND id = {line}")[0]
    dx, dy = l['x2'] - l['x1'], l['y2'] - l['y1']; n = math.hypot(dx, dy)
    nx, ny = dy / n, -dx / n
    return (l['x1'] + l['x2']) / 2 + nx * dist, (l['y1'] + l['y2']) / 2 + ny * dist, math.atan2(-ny, -nx)


ok_all = True
def check(name, cond, detail=''):
    global ok_all
    ok_all &= bool(cond)
    print(f"  {'OK  ' if cond else 'FAIL'} {name}" + (f"  ({detail})" if detail else ''))


S = random.randint(1 << 40, 1 << 47)

if A.test == 'smoke':
    maps = rows("SELECT map, name FROM mapinfo ORDER BY map")
    for m in maps:
        s = S + m['map']; t0 = time.time()
        new_game(s, m['map']); tick(s, 1, 3); q(P['tick_move'], sess=s, seq=1, keys=1, dt=3); combat(s, 256, 3)
        n = len(q(P['render'] + '\nFORMAT RowBinary', sess=s, W=160, H=100)) // 5
        sb = len(q(P['stbar'] + '\nFORMAT RowBinary', sess=s, look=1, ouch=0)) // 5   # status bar: 320×32 background + numbers and face
        st = state(s)
        check(f"{m['name']}: view {n} px, status bar {sb} px, monsters {st['monsters']}, items {st['items_total']}", n >= 16000 and sb > 320 * 32 and st['map_name'] == m['name'],
              f"{time.time() - t0:.1f}s")

elif A.test == 'lines':
    for m in map(int, A.args or ['1']):
        for L in rows(f"SELECT id, special, action, trig, keyreq FROM trig_lines WHERE map = {m} ORDER BY id"):
            s = S; new_game(s, m)
            if L['keyreq']:   # key doors are tested with all keys
                r = rows(f"SELECT * FROM player_live WHERE session = {s}")[0]; r['inv'] = 7
                q("INSERT INTO player_live FORMAT JSONEachRow " + json.dumps(r))
            walk = L['trig'] == 'W'
            x, y, a = front_of(m, L['id'], 24 if walk else 30); place(s, x, y, a); tick(s)
            if walk:
                for _ in range(4): tick(s, 1, 3)
            else:
                tick(s, 128); tick(s, 0, 2)
            r = rows(f"SELECT has(used, {L['id']}) u, arraySum(arrayMap(m -> m.1 != 0, mv)) mvn, exited, x, y FROM player_live WHERE session = {s}")[0]
            ok = r['u'] or r['mvn'] > 0 or r['exited'] > 0 or (L['action'] == 'teleport' and math.hypot(r['x'] - x, r['y'] - y) > 120)
            print(f"  {'OK  ' if ok else 'MISS'} map{m} line {L['id']} (special {L['special']}, {L['trig']} {L['action']})"
                  + ('' if ok else '  ← could not reach it from the test position (step or wall): may be the terrain'))

elif A.test == 'exits':
    for m, line, walk, want in [(1, 407, False, 'E1M2'), (3, 993, False, 'E1M9'), (14, 440, True, 'E2M9'), (29, 3872, False, 'E4M9')]:
        s = S + m; new_game(s, m)
        x, y, a = front_of(m, line, 24 if walk else 30); place(s, x, y, a); tick(s)
        if walk:
            for _ in range(4): tick(s, 1, 3)
        else:
            tick(s, 128)
        ex = state(s)['exited']; q(P['next_level'], sess=s); q(P['mon_carry'], sess=s)
        check(f"map{m} line {line} → {want}", ex > 0 and state(s)['map_name'] == want, f"exited={ex}")

elif A.test == 'combat':
    s = S; new_game(s, 1)
    z = rows("SELECT mi, x, y FROM mon_def WHERE map = 1 AND type = 3004 ORDER BY mi LIMIT 1")[0]
    for ang in range(0, 360, 30):   # find a free spot where the zombie is visible
        a = math.radians(ang); x, y = z['x'] + 150 * math.cos(a), z['y'] + 150 * math.sin(a)
        place(s, x, y, a + math.pi); tick(s)
        if abs(state(s)['x'] - x) < 1: break
    for _ in range(16):
        combat(s, 256, 3)
        if rows(f"SELECT ms[{z['mi']}] st FROM mon_live WHERE session = {s}")[0]['st'] == 4: break
    st = state(s); check("kill a zombie", st['kills'] >= 1, f"kills {st['kills']}, bullets {st['ammo']}")
    # hold out with 1 health among monsters woken by the gunfire → death → does the player tick stop movement?
    r = rows(f"SELECT * FROM mon_live WHERE session = {s}")[0]; r.update(health=1, armor=0)
    q("INSERT INTO mon_live FORMAT JSONEachRow " + json.dumps(r))
    for _ in range(200):
        combat(s, 0, 5)
        if state(s)['dead']: break
    st = state(s); tick(s, 1, 3)
    check("death → movement stops", st['dead'] == 1 and state(s)['speed'] == 0, f"health {st['health']}, awake monsters {st['awake']}")
    sg = rows("SELECT map, x, y FROM things WHERE type = 2001 AND bitAnd(flags, 2) != 0 AND bitAnd(flags, 16) = 0 ORDER BY map LIMIT 1")[0]
    s = S + 1; new_game(s, sg['map']); place(s, sg['x'] + 10, sg['y'], 0.); tick(s); combat(s)
    st = state(s); check("pick up shotgun → auto switch", st['wcur'] == 3 and st['ammo_all'][1] == 8, f"{st['weapon']} {st['ammo_all']}")
    combat(s, 256); check("fire shotgun → shells decrease", state(s)['ammo_all'][1] == 7)
    combat(s, 0, 1, 2); check("key 2 → pistol", state(s)['wcur'] == 2)
    r = rows(f"SELECT * FROM mon_live WHERE session = {s}")[0]; r.update(health=3, ammo=[77, 5, 0, 0])
    q("INSERT INTO mon_live FORMAT JSONEachRow " + json.dumps(r))
    x, y, a = front_of(sg['map'], rows(f"SELECT id FROM trig_lines WHERE map = {sg['map']} AND action = 'exit' LIMIT 1")[0]['id'], 30)
    place(s, x, y, a); tick(s); tick(s, 128); q(P['next_level'], sess=s); q(P['mon_carry'], sess=s)
    st = state(s); check("health and ammo carry over to the next map", st['health'] == 3 and st['ammo_all'][0] == 77, f"{st['map_name']} health {st['health']}")
    # like the original, shotgun guys (9) drop a shotgun and zombiemen (3004) a clip; walking over it picks it up
    for mtype, kind, name in ((9, 2, 'shotgun guy → shotgun'), (3004, 1, 'zombieman → clip')):
        for k, z in enumerate(rows(f"SELECT map, mi, x, y FROM mon_def WHERE map = 1 AND type = {mtype} ORDER BY mi LIMIT 6")):   # until one has a clear line of fire
            s = S + 10 + mtype * 10 + k; new_game(s, z['map'])
            for ang in range(0, 360, 30):
                a = math.radians(ang); x, y = z['x'] + 150 * math.cos(a), z['y'] + 150 * math.sin(a)
                place(s, x, y, a + math.pi); tick(s)
                if abs(state(s)['x'] - x) < 1: break
            for _ in range(30):
                combat(s, 256, 3)
                if rows(f"SELECT ms[{z['mi']}] st FROM mon_live WHERE session = {s}")[0]['st'] == 4: break
            if rows(f"SELECT ms[{z['mi']}] st FROM mon_live WHERE session = {s}")[0]['st'] == 4: break
        d = rows(f"SELECT drops FROM mon_live WHERE session = {s}")[0]['drops']
        mine = [e for e in d if e[3] == kind]
        before = state(s)
        if mine:
            place(s, mine[-1][0], mine[-1][1], 0.); tick(s); combat(s)
        st = state(s); left = rows(f"SELECT drops FROM mon_live WHERE session = {s}")[0]['drops']
        got = (st['wcur'] == 3 and st['ammo_all'][1] >= 4) if kind == 2 else st['ammo_all'][0] == before['ammo_all'][0] + 5
        check(f"{name} dropped → picked up", bool(mine) and got and len(left) == len(d) - 1, f"dropped {d}, weapon {st['weapon']}, ammo {st['ammo_all']}")
elif A.test == 'bench':
    s = S; new_game(s, int(A.args[0]) if A.args else 1); tick(s, 1, 3); combat(s, 256, 3)
    for name, p in [('tick', dict(seq=1, keys=1, dt=3)), ('tick_move', dict(seq=1, keys=1, dt=3)), ('tick_combat', dict(keys=0, dt=3, wpn=0)),
                    ('render_lite', dict(W=160, H=100)), ('render', dict(W=160, H=100)), ('render', dict(W=320, H=200))]:
        tag = 'bench_' + uuid.uuid4().hex[:8]
        sql = P[name].replace("optimize_inverse_dictionary_lookup = 0", f"optimize_inverse_dictionary_lookup = 0, log_comment = '{tag}'")
        for _ in range(8): q(sql if name.startswith('tick') else sql + '\nFORMAT Null', sess=s, **p)
        q("SYSTEM FLUSH LOGS")
        r = rows(f"SELECT round(quantile(0.5)(query_duration_ms)) ms, round(quantile(0.5)(ProfileEvents['QueryAnalysisMicroseconds']) / 1000) analysis "
                 f"FROM system.query_log WHERE log_comment = '{tag}' AND type = 2")[0]
        print(f"  {name:12s} {p.get('W', ''):>4} {r['ms']:6.0f} ms  (analysis {r['analysis']:.0f} ms)")

elif A.test == 'png':
    m, out = int(A.args[0]), A.args[1]; s = S; new_game(s, m); tick(s); combat(s)
    W, H = 320, 200
    pal = q(P['palette'] + '\nFORMAT RowBinary'); d = q(P['render'] + '\nFORMAT RowBinary', sess=s, W=W, H=H)
    fb = bytearray(W * H * 3)
    for o in range(0, len(d), 5):
        i = d[o] | d[o + 1] << 8 | d[o + 2] << 16 | d[o + 3] << 24; c = d[o + 4]
        fb[i * 3:i * 3 + 3] = pal[c * 3:c * 3 + 3]
    raw = b''.join(b'\0' + bytes(fb[y * W * 3:(y + 1) * W * 3]) for y in range(H))
    ch = lambda t, b: struct.pack('>I', len(b)) + t + b + struct.pack('>I', zlib.crc32(t + b))
    open(out, 'wb').write(b'\x89PNG\r\n\x1a\n' + ch(b'IHDR', struct.pack('>IIBBBBB', W, H, 8, 2, 0, 0, 0)) + ch(b'IDAT', zlib.compress(raw)) + ch(b'IEND', b''))
    print('  saved:', out)
else:
    sys.exit('unknown test: ' + A.test)

sys.exit(0 if ok_all else 1)
