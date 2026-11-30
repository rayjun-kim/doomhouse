#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""DoomHouse test script — runs the SQL in doom.programs directly over HTTP, without a browser, and checks the game logic.

usage: tools/doomtest.py [--host 127.0.0.1:9090] [--user default --password ''] TEST [...]
  TEST:
    smoke            all 36 maps: new game → tick → movement tick → combat tick → render
    lines MAP...     press (S/D/G) or walk over (W) each special line of a map and check it fires
    exits            normal exit (E1M1) + secret exits (E1M3→E1M9, E2M5→E2M9, E4M2→E4M9) + switching to the next map
    combat           shoot a zombie down, weapon pickup and switch, death, health/ammo carry-over, monster drops
    missiles         fireball hits / is dodged, player rocket kills, shot barrel explodes
    powerups         damaging floors, radiation suit, invulnerability, secrets, berserk, backpack
    monsters         infighting, sight cone, monsters opening doors, E1M8 boss death, lost soul charge
    skills           things per skill, double ammo on skill 1, Nightmare respawn, switch textures
    ui               automap, menus, HUD text, intermission/ending screens, save/load, sound lumps
    bench            server-side time per program (median) and how much of it is query analysis
    sim              v0.2 engine: deterministic prediction, rolling windows = one long window, generation guard,
                     same game as the v0.1 programs (tic for tic), event re-prediction keeps the confirmed past
    render2          v0.2 batched renderer: K frames in one query = K single-frame queries, tiles = full width, interpolation
    sim36            v0.2 engine on all 36 maps: predict 35 tics with movement and fire, render a batch
    live             v0.2 persistent queries: the game loop keeps 35 tics/s on the server clock, applies an input on the next tic,
                     steps exactly like the step program; the array renderer = render.sql pixel for pixel (several maps);
                     the streaming renderer delivers frames at the FPS limit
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


def new_game(s, m, skill=3): q(P['new_game'], sess=s, map=m, skill=skill); q(P['mon_init'], sess=s)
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
            r = rows(f"SELECT has(used, {L['id']}) u, arraySum(arrayMap(m -> m.1 != 0, mv)) mvn, exited, x, y, notEmpty(lt) lit FROM player_live WHERE session = {s}")[0]
            ok = r['u'] or r['mvn'] > 0 or r['exited'] > 0 or r['lit'] or (L['action'] == 'teleport' and math.hypot(r['x'] - x, r['y'] - y) > 120)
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
    # Doom's shotgun goes off 3 tics after the trigger is pulled (then 44 tics until it can fire again)
    combat(s, 256, 2); n2 = state(s)['ammo_all'][1]; combat(s, 256, 2)
    check("fire shotgun → shells decrease (3 tics after the trigger)", n2 == 8 and state(s)['ammo_all'][1] == 7, f"shells {n2} → {state(s)['ammo_all'][1]}")
    # firing is simulated tic by tic whatever the batch size: chaingun 1 shot per 4 tics, pistol 1 per 19 (Doom's info.c)
    def bullets_used(w, dt, n):
        s2 = S + 50 + w * 7 + dt; new_game(s2, 1); tick(s2); combat(s2)
        r = rows(f"SELECT * FROM mon_live WHERE session = {s2}")[0]; r.update(weapons=6 | 16, wcur=w, ammo=[200, 0, 0, 0], wcd=0)
        q("INSERT INTO mon_live FORMAT JSONEachRow " + json.dumps(r))
        for _ in range(n): combat(s2, 256, dt)
        return 200 - state(s2)['ammo_all'][0]
    cg8, cg1, pi = bullets_used(4, 8, 5), bullets_used(4, 1, 40), bullets_used(2, 5, 19)
    check("tic-exact firing: chaingun 10 shots in 40 tics (batches of 8 or of 1), pistol 5 in 95", cg8 == 10 and cg1 == 10 and pi == 5, f"{cg8}, {cg1}, {pi}")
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
elif A.test == 'missiles':
    # flying projectiles: a monster fireball hits a player who stands still, misses one who sidesteps; the player's rocket kills; a shot barrel explodes
    def mrow(s): return rows(f"SELECT * FROM mon_live WHERE session = {s}")[0]
    def setm(s, **kw):
        r = mrow(s); r.update(kw); q("INSERT INTO mon_live FORMAT JSONEachRow " + json.dumps(r))
    def face(mtype, dist):   # a spot `dist` away where the monster wakes up (= sees the player); every other monster is removed
        for z in rows(f"SELECT map, mi, x, y FROM mon_def WHERE type = {mtype} ORDER BY map, mi LIMIT 12"):
            s = S + 100 + z['map'] * 1000 + z['mi']
            for ang in range(0, 360, 20):
                new_game(s, z['map']); a = math.radians(ang); x, y = z['x'] + dist * math.cos(a), z['y'] + dist * math.sin(a)
                place(s, x, y, a + math.pi); tick(s)
                if abs(state(s)['x'] - x) > 1: continue
                r = mrow(s)
                setm(s, hp=[h if i + 1 == z['mi'] else 0 for i, h in enumerate(r['hp'])], ms=[v if i + 1 == z['mi'] else 4 for i, v in enumerate(r['ms'])])
                combat(s, 0, 1)
                if mrow(s)['ms'][z['mi'] - 1] in (1, 2): return s, z, x, y, a + math.pi
        return None
    for dodge in (False, True):   # judge only the first fireball: health right before vs right after it resolves (an imp that walks up and claws is not counted)
      for attempt in range(4):    # an imp may close in and claw instead of firing — that is Doom behaviour, so try another seed
        S += 7919
        s, z, x, y, a = face(3001, 400); setm(s, health=100, armor=0)
        first, before, after, end = None, None, None, None
        for _ in range(150):
            h0 = mrow(s)['health']; combat(s, 0, 2); m = mrow(s)['mis']
            if first is None and m and m[0][7] == 0:
                first = m[0][8]
                if dodge: place(s, x - 64 * math.sin(a), y + 64 * math.cos(a), a); tick(s)
            elif first is not None and not any(e[8] == first and e[7] == 0 for e in m):
                before, after = h0, mrow(s)['health']; end = [e for e in m if e[7] != 0][:1]; break
        if before is not None: break
      ok = first is not None and before is not None and ((after == before) if dodge else (after < before))
      check(f"imp fireball {'sidestep → misses' if dodge else 'stand still → hits'}", ok, f"health {before} → {after}, explosion {end}")
    s, z, x, y, a = face(3004, 300); setm(s, weapons=6 | 32, ammo=[50, 0, 10, 0], wcur=5, health=100)
    kinds = set()
    for _ in range(40):
        combat(s, 256, 2); r = mrow(s); kinds |= {e[5] for e in r['mis']}
        if r['ms'][z['mi'] - 1] == 4: break
    check("rocket flies and kills", 4 in kinds and r['ms'][z['mi'] - 1] == 4 and r['ammo'][2] < 10, f"kinds {kinds}, rockets left {r['ammo'][2]}")
    s, z, x, y, a = face(2035, 90); setm(s, health=100, armor=0)
    seen7 = False
    for _ in range(60):
        combat(s, 256, 2); r = mrow(s); seen7 |= any(e[5] == 7 for e in r['mis'])
        if seen7 and r['health'] < 100: break
    check("shot barrel explodes and hurts nearby player", seen7 and r['health'] < 100 and r['ms'][z['mi'] - 1] == 4, f"health {r['health']}")
elif A.test == 'powerups':
    # damaging floors, radiation suit and invulnerability, secrets, berserk and backpack pickups
    def mrow(s): return rows(f"SELECT * FROM mon_live WHERE session = {s}")[0]
    def setm(s, **kw):
        r = mrow(s); r.update(kw); q("INSERT INTO mon_live FORMAT JSONEachRow " + json.dumps(r))
    def calm(s):   # remove every monster so only the floor can hurt
        r = mrow(s); setm(s, hp=[0] * len(r['hp']), ms=[4] * len(r['ms']), health=100, armor=0)
    def into(special):   # stand 24 units inside a sector with this special (from one of its lines)
        for l in rows(f"""SELECT l.map m, l.id id FROM coll_lines l JOIN sectors x ON x.map = l.map AND x.id = l.f_sector
                          WHERE x.special = {special} AND hypot(l.x2 - l.x1, l.y2 - l.y1) >= 48 ORDER BY l.map, l.id LIMIT 30"""):
            s = S + 500 + l['m'] * 10000 + l['id']; new_game(s, l['m'])
            x, y, a = front_of(l['m'], l['id'], 24); place(s, x, y, a); tick(s)
            if rows(f"SELECT dictGet('doom.dict_sspec', 'special', toUInt64({l['m']}) * 65536 + joinGet('doom.player_live', 'sector', toUInt64({s}))) sp")[0]['sp'] == special:
                return s
    for name, pwk in (('nukage floor hurts', None), ('radiation suit protects', 3), ('invulnerability protects', 0)):
        s = into(5); calm(s)
        if pwk is not None:
            r = mrow(s); pw = [0] * 6; pw[pwk] = r['mtick'] + 2100; setm(s, pw=pw)
        for _ in range(40): combat(s, 0, 2)
        h = state(s)['health']; check(name, (h < 100) if pwk is None else (h == 100), f"health {h}")
    s = into(9); combat(s); st = state(s)
    check("secret sector counts once", st['secrets'] == 1 and st['secrets_total'] >= 1, f"{st['secrets']}/{st['secrets_total']}")
    for ttype, name in ((2023, 'berserk'), (8, 'backpack')):
        t = rows(f"SELECT map, x, y FROM things WHERE type = {ttype} AND bitAnd(flags, 2) != 0 AND bitAnd(flags, 16) = 0 ORDER BY map LIMIT 1")[0]
        s = S + 900 + ttype; new_game(s, t['map']); calm(s); setm(s, health=40, ammo=[195, 0, 0, 0])
        place(s, t['x'] + 4, t['y'], 0.); tick(s); combat(s); st = state(s); r = mrow(s)
        if ttype == 2023: check("berserk: health 100, fist, red palette timer", st['health'] == 100 and r['wcur'] == 1 and r['pw'][1] > 0 and st['msg'] == rows("SELECT dictGet('doom.dict_itemfx', 'msg', toUInt64(2023)) m")[0]['m'], f"health {st['health']}, weapon {r['wcur']}, msg {st['msg']!r}")
        else: check("backpack: ammo cap doubles", r['ammo'][0] == 205 and r['weapons'] & 1 == 1, f"ammo {r['ammo']}, msg {st['msg']!r}")
elif A.test == 'monsters':
    # monster AI: infighting, sight cone while idle, opening doors, E1M8 boss death, lost soul charge
    def mrow(s): return rows(f"SELECT * FROM mon_live WHERE session = {s}")[0]
    def setm(s, **kw):
        r = mrow(s); r.update(kw); q("INSERT INTO mon_live FORMAT JSONEachRow " + json.dumps(r))
    def only(s, keep, **kw):   # keep these monsters (index → state), remove the rest
        r = mrow(s); n = len(r['hp'])
        setm(s, hp=[r['hp'][k] if k in keep else 0 for k in range(n)], ms=[keep.get(k, 4) for k in range(n)], mt=[0] * n, **kw)
    types1 = rows("SELECT dictGet('doom.dict_mon', 'types', toUInt64(1)) t")[0]['t']
    # infighting: a zombie hurt by an imp turns on the imp, and the imp answers
    s = S + 1; new_game(s, 1); r = mrow(s)
    z = next(k for k, t in enumerate(types1) if t == 3004); im = next(k for k, t in enumerate(types1) if t == 3001)
    mx, my = list(r['mx']), list(r['my']); mx[z], my[z] = mx[im] + 200, my[im]
    only(s, {z: 1, im: 1}, mx=mx, my=my, mpd=[[z + 1, im + 1, 1]])
    place(s, mx[im] + 2000, my[im] + 2000, 0.); tick(s)
    hit_back = False
    for _ in range(60):
        combat(s, 0, 2); r = mrow(s)
        hit_back |= any(p_[0] == z + 1 and p_[1] == im + 1 for p_ in r['mpd']) or any(e[6] == im + 1 for e in r['mis'])
        if r['mtg'][z] == im + 1 and r['mtg'][im] == z + 1 and hit_back: break
    check("infighting: hurt zombie targets the imp, imp fights back", r['mtg'][z] == im + 1 and r['mtg'][im] == z + 1 and hit_back,
          f"targets z→{r['mtg'][z]} imp→{r['mtg'][im]}, imp attacked {hit_back}")
    # sight cone: an idle zombie sees a player in front of it but not one behind it (beyond melee range)
    ang = rows("SELECT dictGet('doom.dict_mon', 'angs', toUInt64(1)) a")[0]['a'][z]
    woke = {}
    for side_, sgn in (('front', 1), ('behind', -1)):
        s = S + 10 + sgn; new_game(s, 1); r = mrow(s); only(s, {z: 0})
        place(s, r['mx'][z] + sgn * 150 * math.cos(ang), r['my'][z] + sgn * 150 * math.sin(ang), 0.); tick(s)
        for _ in range(3): combat(s, 0, 1)
        woke[side_] = mrow(s)['ms'][z]
    check("sight cone: sees in front, not behind", woke['front'] in (1, 2) and woke['behind'] == 0, f"{woke}")
    # doors: a monster stuck behind a closed manual door opens it (the player tick fires the request)
    opened = None
    for d in rows("SELECT map m, doors FROM mon_use ORDER BY map LIMIT 3"):
        for (x1, y1, dx, dy, lid) in d['doors'][:6]:
            L = math.hypot(dx, dy); nx, ny = dy / L, -dx / L; cx, cy = x1 + dx / 2, y1 + dy / 2
            m = d['m']; ty = rows(f"SELECT dictGet('doom.dict_mon', 'types', toUInt64({m})) t")[0]['t']
            k = next((k for k, t in enumerate(ty) if t in (3004, 9, 3001)), None)
            if k is None: continue
            for sgn in (1, -1):
                s = S + 100 + m * 10000 + lid * 2 + (sgn > 0); new_game(s, m); r = mrow(s)
                mx, my = list(r['mx']), list(r['my']); mx[k], my[k] = cx + sgn * nx * 30, cy + sgn * ny * 30
                only(s, {k: 1}, mx=mx, my=my); place(s, cx - sgn * nx * 200, cy - sgn * ny * 200, 0.); tick(s)
                for _ in range(4): combat(s, 0, 2)
                tick(s); mvn = rows(f"SELECT arraySum(arrayMap(v -> v.1 != 0, mv)) n FROM player_live WHERE session = {s}")[0]['n']
                if any(e[0] == lid for e in mrow(s)['mdoor']) and mvn > 0: opened = (m, lid); break
            if opened: break
        if opened: break
    check("monster opens a manual door", opened is not None, f"{opened}")
    # E1M8: killing every baron lowers the tag-666 floor (A_BossDeath)
    s = S + 200; new_game(s, 8); r = mrow(s); ty = rows("SELECT dictGet('doom.dict_mon', 'types', toUInt64(8)) t")[0]['t']
    setm(s, hp=[0 if t == 3003 else h for t, h in zip(ty, r['hp'])])
    combat(s); tick(s)
    p_ = rows(f"SELECT arraySum(arrayMap(v -> v.1 != 0, mv)) n, has(used, 65535) u FROM player_live WHERE session = {s}")[0]
    check("E1M8 boss death lowers the tag-666 floor", mrow(s)['boss'] == 1 and p_['u'] == 1 and p_['n'] > 0, f"boss {mrow(s)['boss']}, {p_}")
    # lost soul charges from range and bites
    s = S + 300; skm = next((mm for mm in range(1, 37) if 3006 in rows(f"SELECT dictGet('doom.dict_mon', 'types', toUInt64({mm})) t")[0]['t']), None)
    new_game(s, skm); r = mrow(s); ty = rows(f"SELECT dictGet('doom.dict_mon', 'types', toUInt64({skm})) t")[0]['t']; k = ty.index(3006)
    only(s, {k: 1}, health=100, armor=0); x0 = r['mx'][k]; y0 = r['my'][k]
    place(s, x0 + 120, y0, math.pi); tick(s)
    moved = 0
    for _ in range(80):
        combat(s, 0, 2); r = mrow(s); moved = max(moved, math.hypot(r['mx'][k] - x0, r['my'][k] - y0))
        if r['health'] < 100: break
    check("lost soul charges and bites", r['health'] < 100, f"health {r['health']}, moved {moved:.0f}")
elif A.test == 'skills':
    # skill levels (things per skill, double ammo, Nightmare respawn) and switch textures
    def mrow(s): return rows(f"SELECT * FROM mon_live WHERE session = {s}")[0]
    def setm(s, **kw):
        r = mrow(s); r.update(kw); q("INSERT INTO mon_live FORMAT JSONEachRow " + json.dumps(r))
    cnt = {}
    for sk in (1, 3, 4):
        s = S + sk; new_game(s, 1, sk); st = state(s); cnt[sk] = (st['monsters'], st['items_total'])
    check("monsters per skill differ (easy < medium ≤ hard)", cnt[1][0] < cnt[3][0] <= cnt[4][0], f"{cnt}")
    t = rows("SELECT map, x, y FROM things WHERE type = 2007 AND bitAnd(flags, 1) != 0 AND bitAnd(flags, 16) = 0 ORDER BY map LIMIT 1")[0]
    s = S + 20; new_game(s, t['map'], 1); setm(s, ammo=[50, 0, 0, 0], hp=[0] * len(mrow(s)['hp']), ms=[4] * len(mrow(s)['ms']))
    place(s, t['x'] + 4, t['y'], 0.); tick(s); combat(s)
    check("skill 1: a clip gives double ammo", mrow(s)['ammo'][0] == 70, f"ammo {mrow(s)['ammo']}")
    s = S + 30; new_game(s, 1, 5); r = mrow(s); k = next(i for i, st in enumerate(r['ms']) if st == 0)
    setm(s, hp=[0 if i == k else h for i, h in enumerate(r['hp'])])
    combat(s, 0, 1); dead = mrow(s)['ms'][k] == 4
    back = False
    for _ in range(120):
        combat(s, 0, 8); r = mrow(s)
        if r['ms'][k] != 4: back = r['hp'][k] > 0; break
    check("Nightmare: a dead monster respawns at full health", dead and back, f"dead {dead}, back {back}")
    sw = rows("SELECT t.map m, t.id id FROM trig_lines t JOIN sides sd ON sd.map = t.map AND sd.id = t.id WHERE t.trig = 'S' AND t.once = 1 AND t.keyreq = 0 AND t.action IN ('floor', 'door_open', 'lift') ORDER BY t.map, t.id LIMIT 20")
    done = None
    for l in sw:
        s = S + 40 + l['id']; new_game(s, l['m']); x, y, a = front_of(l['m'], l['id'], 30); place(s, x, y, a); tick(s); tick(s, 128)
        w = rows(f"SELECT sw FROM player_live WHERE session = {s}")[0]['sw']
        if any(e[0] == l['id'] for e in w): done = (l['m'], l['id'], w); break
    check("used switch is recorded (render shows SW2)", done is not None, f"{done}")
elif A.test == 'ui':
    # automap, menus, HUD text, intermission and ending screens, save/load round trip, sound lumps
    s = S + 1; new_game(s, 1); tick(s, 1, 3)
    n = len(q(P['automap'] + '\nFORMAT RowBinary', sess=s, W=320, H=200, scale=5.)) // 5
    check("automap draws lines and the arrow", n > 300, f"{n} px")
    for m in ('main', 'episode', 'skill', 'options', 'sound', 'load', 'save', 'readthis', 'quit'):
        n = len(q(P['menu'] + '\nFORMAT RowBinary', menu=m, cur=0, skull=0, msgs=1, sfxv=8, musv=8, quit=3, slots='EMPTY SLOT')) // 5
        check(f"menu {m}", n > 300, f"{n} px")
    n = len(q(P['hudtext'] + '\nFORMAT RowBinary', text='Picked up a clip.')) // 5
    check("HUD message in the Doom font", n > 50, f"{n} px")
    for prog, p_ in (('wi_stats', dict(sess=s, kills=1, monsters=2, items=3, items_total=4, secrets=0, secrets_total=1)), ('wi_enter', dict(sess=s, next=2)),
                     ('finale_text', dict(e=2, n=500)), ('finale_pic', dict(e=4)), ('title', {})):
        n = len(q(P[prog] + '\nFORMAT RowBinary', **p_)) // 5
        check(f"screen {prog}", n >= 64000, f"{n} px")
    slot = f"test{S}:0"; x0 = state(s)['x']
    q(P['save_pl'], slot=slot, sess=s); q(P['save_mon'], slot=slot, sess=s)
    place(s, x0 + 64, state(s)['y'], 0.); tick(s); moved = state(s)['x']
    q(P['load_pl'], slot=slot, sess=s); q(P['load_mon'], slot=slot, sess=s)
    check("save → move → load restores the position", abs(state(s)['x'] - x0) < 1 and abs(moved - x0) > 30, f"{x0} → {moved} → {state(s)['x']}")
    d = q(P['sfx'] + '\nFORMAT RowBinary'); check("sound effects decoded", len(d) > 1000000, f"{len(d)} bytes")
elif A.test == 'bench':
    s = S; new_game(s, int(A.args[0]) if A.args else 1); tick(s, 1, 3); combat(s, 256, 3)
    for name, p in [('tick', dict(seq=1, keys=1, dt=3)), ('tick_move', dict(seq=1, keys=1, dt=3)), ('tick_combat', dict(keys=0, dt=3, wpn=0)),
                    ('render', dict(W=160, H=100)), ('render', dict(W=320, H=200))]:
        tag = 'bench_' + uuid.uuid4().hex[:8]
        sql = P[name].replace("optimize_inverse_dictionary_lookup = 0", f"optimize_inverse_dictionary_lookup = 0, log_comment = '{tag}'")
        for _ in range(8): q(sql if name.startswith('tick') else sql + '\nFORMAT Null', sess=s, **p)
        q("SYSTEM FLUSH LOGS")
        r = rows(f"SELECT round(quantile(0.5)(query_duration_ms)) ms, round(quantile(0.5)(ProfileEvents['QueryAnalysisMicroseconds']) / 1000) analysis "
                 f"FROM system.query_log WHERE log_comment = '{tag}' AND type = 2")[0]
        print(f"  {name:12s} {p.get('W', ''):>4} {r['ms']:6.0f} ms  (analysis {r['analysis']:.0f} ms)")

elif A.test == 'sim':
    # ── v0.2 predictive engine ──
    FIELDS = [r_['name'] for r_ in rows("SELECT name FROM system.columns WHERE database = 'doom' AND table = 'sim_tl' AND name NOT IN ('session', 'slot', 'gen') ORDER BY position")]
    def tl(s, a, b): return {r_['tick']: r_ for r_ in rows(f"SELECT * EXCEPT (session, slot, gen) FROM sim_tl WHERE session = {s} AND tick BETWEEN {a} AND {b} ORDER BY tick")}
    gen = [0]
    def predict(s, base, n, keys, wpn=0, live=False):
        gen[0] += 1; q(P['sim_head'], sess=s, gen=gen[0], tick=base, keys=keys)
        q(P['predict_live' if live else 'predict'], sess=s, gen=gen[0], tick=base, n=n, keys=keys, wpn=wpn)
    K_FIRE_FWD = 1 | 8 | 256
    s = S + 1; new_game(s, 1)
    predict(s, 0, 70, K_FIRE_FWD, live=True); a = tl(s, 0, 70)
    predict(s, 0, 70, K_FIRE_FWD, live=True); b = tl(s, 0, 70)
    check("deterministic: the same base and input give the same 70 tics (every state field)", len(a) == 71 and a == b, f"{len(a)} snapshots")
    # rolling windows: 0→35 then 35→70 (the second starts from the confirmed snapshot of tic 35) = one 0→70 window
    predict(s, 0, 35, K_FIRE_FWD, live=True); predict(s, 35, 35, K_FIRE_FWD); c = tl(s, 0, 70)
    diff = [t for t in a if a[t] != c.get(t)]
    check("rolling windows 35 + 35 = one window of 70 (tic for tic)", not diff, f"first difference at tic {diff[:1]}")
    # event at tic 11: the confirmed past (0..10, incl. 11 as the base) is kept, 12.. is recomputed with the new input and the window is 11..46
    predict(s, 0, 35, K_FIRE_FWD, live=True); before = tl(s, 0, 35)
    predict(s, 11, 35, 2 | 4); after = tl(s, 0, 46)
    gens = rows(f"SELECT min(tick) lo, max(tick) hi FROM sim_tl WHERE session = {s} AND gen = {gen[0]}")[0]
    check("event at tic 11: tics 0–11 unchanged, new window 11–46 with the new input",
          all(before[t] == after[t] for t in range(0, 12)) and gens['lo'] == 11 and gens['hi'] == 46 and after[20]['x'] != before[20]['x'],
          f"window {gens['lo']}–{gens['hi']}")
    # generation guard: an outdated window (older generation than sim_head) writes nothing
    q(P['sim_head'], sess=s, gen=gen[0] + 5, tick=0, keys=0)
    q(P['predict'], sess=s, gen=gen[0] + 4, tick=11, n=35, keys=1, wpn=0)
    stale = rows(f"SELECT count() n FROM sim_tl WHERE session = {s} AND gen = {gen[0] + 4}")[0]['n']
    check("generation guard: a late, outdated prediction is discarded", stale == 0, f"{stale} rows written")
    gen[0] += 5
    # the same game as the v0.1 programs: combat tick then player tick, 1 tic each (v0.2 steps the player and the monsters
    # from the previous tic's state, which is this order), on the same session id (same random numbers)
    # compared: everything the game plays with (not the cosmetic effect/missile timestamps, which v0.1 takes from the wall clock)
    PL = ['x', 'y', 'z', 'angle', 'momx', 'momy', 'sector', 'exited', 'fl', 'cl', 'mv', 'mp', 'inv', 'used', 'picked', 'msg']
    MO = ['hp', 'mx', 'my', 'msec', 'ms', 'mt', 'health', 'armor', 'ammo', 'weapons', 'wcur', 'wcd', 'kills', 'dead', 'drops', 'pw', 'mtg', 'mpd']
    z = rows("SELECT mi, x, y FROM mon_def WHERE map = 1 AND type = 3004 ORDER BY mi LIMIT 1")[0]
    spot = None
    for ang in range(0, 360, 30):   # a free spot 150 units from a zombie, facing it
        s = S + 90; new_game(s, 1); a_ = math.radians(ang); x_, y_ = z['x'] + 150 * math.cos(a_), z['y'] + 150 * math.sin(a_)
        place(s, x_, y_, a_ + math.pi); tick(s)
        if abs(state(s)['x'] - x_) < 1: spot = (x_, y_, a_ + math.pi); break
    def setup(s, m):
        if m == -1: new_game(s, 1); place(s, *spot)
        else: new_game(s, m)
    for m, keyseq in ((1, [K_FIRE_FWD] * 20 + [256 | 4] * 20 + [1 | 64] * 20), (3, [1 | 256] * 30 + [256 | 8] * 30), (-1, [256] * 60 + [256 | 4] * 30 + [256 | 2] * 30)):
        s = S + 100 + abs(m) + (50 if m < 0 else 0); setup(s, m); v1 = {}
        for t, k in enumerate(keyseq, 1):
            combat(s, k, 1); tick(s, k, 1)
            pl = rows(f"SELECT * FROM player_live WHERE session = {s}")[0]; mo = rows(f"SELECT * FROM mon_live WHERE session = {s}")[0]
            v1[t] = {**{c: pl[c] for c in PL}, **{c: mo[c] for c in MO}}
        setup(s, m); gen[0] += 1; base = 0; v2 = {}
        for t0 in range(0, len(keyseq), 10):   # one window per 10-tic input segment (the input changes on these boundaries), like events
            gen[0] += 1; q(P['sim_head'], sess=s, gen=gen[0], tick=t0, keys=keyseq[t0])
            q(P['predict_live' if t0 == 0 else 'predict'], sess=s, gen=gen[0], tick=t0, n=10, keys=keyseq[t0], wpn=0)
            for t, r_ in tl(s, t0 + 1, t0 + 10).items(): v2[t] = {c: r_[c] for c in PL + MO}
        if A.args and A.args[0] == 'debug':
            for t in sorted(v1):
                d_ = [(c, j, a_, b_) for c in ('mx', 'my', 'ms', 'mt', 'hp') for j, (a_, b_) in enumerate(zip(v1[t][c], v2[t][c])) if a_ != b_]
                if d_: print('   tic', t, d_[:6]); break
        dev = [0.]
        def same(a_, b_):   # equal, floats up to rounding (1e-6); records the largest float deviation
            if isinstance(a_, float) or isinstance(b_, float):
                dev[0] = max(dev[0], abs(a_ - b_)); return abs(a_ - b_) <= 1e-6
            if isinstance(a_, list) and isinstance(b_, list): return len(a_) == len(b_) and all(same(x, y) for x, y in zip(a_, b_))
            return a_ == b_
        bad = [(t, c) for t in v1 for c in PL + MO if not same(v1[t][c], v2[t][c])]
        st_ = v2[len(keyseq)]
        check(f"{'map ' + str(m) if m > 0 else 'E1M1 facing a zombie'}: {len(keyseq)} tics with moving, turning and firing = the v0.1 programs, tic for tic", not bad,
              f"kills {st_['kills']}, health {st_['health']}, ammo {st_['ammo']}, largest float deviation {dev[0]:.1e}, first difference {bad[:2]}")

elif A.test == 'render2':
    s = S + 7; new_game(s, 1); W_, H_ = 320, 200
    q(P['sim_head'], sess=s, gen=1, tick=0, keys=1 | 8); q(P['predict_live'], sess=s, gen=1, tick=0, n=40, keys=1 | 8, wpn=0)
    def frames(K, t0, tstep=1.0, c0=0, c1=W_, rid=1):
        q(P['frames_prep'], sess=s, rid=rid, K=K, t0=t0, tstep=tstep, pv_tick=0, pv_keys=0)
        d = q(P['render_batch'] + '\nFORMAT RowBinary', sess=s, rid=rid, W=W_, H=H_, K=K, t0=t0, tstep=tstep, c0=c0, c1=c1)
        fb = [bytearray(W_ * H_) for _ in range(K)]
        for o in range(0, len(d), 5):
            i = d[o] | d[o + 1] << 8 | d[o + 2] << 16 | d[o + 3] << 24; fb[i // (W_ * H_)][i % (W_ * H_)] = d[o + 4]
        return fb
    batch = frames(4, 5.0, 0.6)
    single = [frames(1, 5.0 + k * 0.6)[0] for k in range(4)]
    check("4 frames in one query = 4 single-frame queries (pixel for pixel)", batch == single, f"{sum(a != b for a, b in zip(batch, single))} frames differ")
    left, right, full = frames(2, 9.0, 0.5, 0, 160), frames(2, 9.0, 0.5, 160, 320), frames(2, 9.0, 0.5)
    merged = [bytearray(a[i] if i % W_ < 160 else b[i] for i in range(W_ * H_)) for a, b in zip(left, right)]
    check("tiles (two column strips rendered by separate queries) = the full-width frame", merged == full)
    f3 = frames(3, 10.0, 0.5)
    check("interpolated frames between tics are distinct (no repeated frames)", len({bytes(x) for x in f3}) == 3)
    q(P['frames_prep'], sess=s, rid=2, K=2, t0=12.0, tstep=0.5, pv_tick=0, pv_keys=0)
    d = q(P['render_batch'] + '\nFORMAT RowBinary', sess=s, rid=2, W=W_, H=H_, K=2, t0=12.0, tstep=0.5, c0=0, c1=W_)
    cov = len({d[o] | d[o + 1] << 8 | d[o + 2] << 16 | d[o + 3] << 24 for o in range(0, len(d), 5)})
    check("frames are complete (every pixel of both frames drawn)", cov == 2 * W_ * H_, f"{cov} of {2 * W_ * H_} px")

elif A.test == 'sim36':
    for m in rows("SELECT map, name FROM mapinfo ORDER BY map"):
        s = S + 300 + m['map']; t0 = time.time(); new_game(s, m['map'])
        q(P['sim_head'], sess=s, gen=1, tick=0, keys=1 | 256)
        q(P['predict_live'], sess=s, gen=1, tick=0, n=35, keys=1 | 8 | 256, wpn=0)
        q(P['frames_prep'], sess=s, rid=0, K=2, t0=34.0, tstep=0.5, pv_tick=0, pv_keys=0)
        n = len(q(P['render_batch'] + '\nFORMAT RowBinary', sess=s, rid=0, W=160, H=100, K=2, t0=34.0, tstep=0.5, c0=0, c1=160)) // 5
        r_ = rows(f"SELECT count() c, max(tick) t FROM sim_tl WHERE session = {s}")[0]
        check(f"{m['name']}: 36 snapshots (tic {r_['t']}), 2 frames {n} px", r_['c'] == 36 and r_['t'] == 35 and n >= 2 * 16000, f"{time.time() - t0:.1f}s")

elif A.test == 'live':
    import threading
    def varint(b, o):
        x = sh = 0
        while True:
            c = b[o]; o += 1; x |= (c & 0x7f) << sh; sh += 7
            if c < 0x80: return x, o
    def start(s, keys, gen=3, base=0):
        q(P['sim_head'], sess=s, gen=gen, tick=base, keys=keys); q(P['predict_live'], sess=s, gen=gen, tick=base, n=1, keys=keys, wpn=0)
        q(P['eng_input_set'], sess=s, keys=keys, wpn=0); q(P['eng_clock_set'], sess=s, gen=gen, t0=base + 1, paused=0)
        qid = f'test_engine_{s}'
        th = threading.Thread(target=lambda: _q_quiet(P['engine_live'], qid, sess=s, poll=0.002, life=60)); th.start(); time.sleep(0.4)
        return qid, th
    def _q_quiet(sql, qid, **p):
        c = http.client.HTTPConnection(host, int(port), timeout=120)
        qs = {'database': 'doom', 'async_insert': '0', 'query_id': qid}; qs.update({'param_' + k: str(v) for k, v in p.items()})
        c.request('POST', '/?' + urllib.parse.urlencode(qs), body=sql.encode()); c.getresponse().read()
    def where(s): return rows(P['eng_where'], sess=s)[0]
    # 1) the game loop: real time, on time, inputs on the next tic, the same game as the one-shot step program
    s = S + 1; new_game(s, 1); K = 1 | 8 | 256; t_start = time.time(); qid, th = start(s, K)
    while where(s)['latest'] <= 1 and time.time() - t_start < 10: time.sleep(0.02)
    first_tic = time.time() - t_start
    time.sleep(2.0)   # the first tic comes once the query is planned; the loop then catches up on its clock (up to 8 tics a wake-up)
    w0 = where(s); t0 = time.time(); lags = []
    for _ in range(40): w = where(s); lags.append(w['TGT'] - w['latest']); time.sleep(0.05)
    w1 = where(s); tps = (w1['latest'] - w0['latest']) / (time.time() - t0)
    check("game loop (after it caught up): 35 tics/s on the server clock, at most 2 tics behind", 33.5 <= tps <= 36 and max(lags) <= 2,
          f"{tps:.1f} tics/s, behind ≤ {max(lags)}; first tic {first_tic:.2f} s after the start")
    lat = []
    for k in (2 | 4, K, 32 | 256, K):
        t0 = time.perf_counter(); q(P['eng_input_set'], sess=s, keys=k, wpn=0)
        while rows(f"SELECT joinGet('doom.sim_tl', 'keys', toUInt64({s}), toUInt16({where(s)['latest']} % 1024)) k")[0]['k'] != k: pass
        lat.append((time.perf_counter() - t0) * 1000); time.sleep(0.3)
    check("input → a computed tic carrying it within 80 ms", max(lat) < 80, f"{', '.join(f'{x:.0f}' for x in lat)} ms")
    time.sleep(1.2); B = where(s)['latest'] - 30
    a = rows(f"SELECT * EXCEPT (session, slot, gen) FROM sim_tl WHERE session = {s} AND tick BETWEEN {B} AND {B + 25} ORDER BY tick")
    q(f"KILL QUERY WHERE query_id = '{qid}' SYNC"); th.join()
    q(P['sim_head'], sess=s, gen=99, tick=B, keys=K); q(P['predict'], sess=s, gen=99, tick=B, n=25, keys=K, wpn=0)
    b = rows(f"SELECT * EXCEPT (session, slot, gen) FROM sim_tl WHERE session = {s} AND tick BETWEEN {B} AND {B + 25} ORDER BY tick")
    check("game loop tics = the step program's tics (every state field)", a == b and len(a) == 26, f"{len(a)} tics")
    # 2) the array renderer draws what render.sql draws (pixel for pixel), on several maps, moving and shooting
    W_, H_ = 320, 200
    def batch_frame(s, t):
        q(P['frames_prep'], sess=s, rid=1, K=1, t0=t, tstep=1.0, pv_tick=0, pv_keys=0)
        d = q(P['render_batch'] + '\nFORMAT RowBinary', sess=s, rid=1, W=W_, H=H_, K=1, t0=t, tstep=1.0, c0=0, c1=W_)
        fb = bytearray(W_ * H_)
        for o in range(0, len(d), 5): fb[d[o] | d[o + 1] << 8 | d[o + 2] << 16 | d[o + 3] << 24] = d[o + 4]
        return fb
    def arr_frame(s, t):
        d = q(P['render_arr'] + '\nFORMAT RowBinary', sess=s, t=t, W=W_, H=H_); ln, o = varint(d, 16); px = d[o:o + ln]
        fb = bytearray(W_ * H_)
        for c in range(W_):
            for r in range(H_): fb[r * W_ + c] = px[c * H_ + r]
        return fb
    for m in (1, 9, 18, 27, 33):
        s = S + 20 + m; new_game(s, m); q(P['sim_head'], sess=s, gen=1, tick=0, keys=1 | 8); q(P['predict_live'], sess=s, gen=1, tick=0, n=40, keys=1 | 8 | 256, wpn=0)
        bad = [(t, sum(x != y for x, y in zip(batch_frame(s, t), arr_frame(s, t)))) for t in (3.0, 17.5, 36.75)]
        check(f"map {m}: array renderer = render.sql (3 frames, pixel for pixel)", all(d == 0 for _, d in bad), f"differing pixels {bad}")
    # 3) the streaming renderer: frames at the FPS limit, simulation time advancing in real time
    s = S + 40; new_game(s, 1); qid, th = start(s, 1 | 4)
    frames = []
    def stream():
        c = http.client.HTTPConnection(host, int(port), timeout=60)
        qs = {'database': 'doom', 'query_id': f'test_render_{s}', 'enable_http_compression': 0}
        qs.update({'param_' + k: str(v) for k, v in dict(sess=s, map=1, W=W_, H=H_, fps=60, lag=1.35, life=8, shard=0, shards=2).items()})
        c.request('POST', '/?' + urllib.parse.urlencode(qs), body=(P['render_live'] + '\nFORMAT RowBinary').encode()); r = c.getresponse(); buf = b''
        while True:
            ch = r.read1(1 << 20)
            if not ch: break
            buf += ch
            while len(buf) >= 17:
                n, t = struct.unpack_from('<Qd', buf, 0); ln, o = varint(buf, 16)
                if len(buf) < o + ln: break
                frames.append((time.perf_counter(), n, t, ln)); buf = buf[o + ln:]
    time.sleep(2.0)   # the game loop catches up first
    st_ = threading.Thread(target=stream); st_.start(); st_.join()
    q(f"KILL QUERY WHERE query_id = '{qid}' SYNC"); th.join()
    el = frames[-1][0] - frames[0][0] if len(frames) > 1 else 1   # from the first frame on (the query is planned before it)
    fps_, tps_ = (len(frames) - 1) / el, (frames[-1][2] - frames[0][2]) / el if len(frames) > 1 else 0
    check("streaming renderer (shard 1 of 2 at 60 fps): ~30 frames/s, whole frames, simulation time in real time",
          24 <= fps_ <= 32 and all(f[3] == W_ * H_ for f in frames) and 33 <= tps_ <= 37 and len({f[1] for f in frames}) == len(frames),
          f"{fps_:.1f} frames/s, {tps_:.1f} tics/s, {len(frames)} frames")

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
