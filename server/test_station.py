import json
import random
import time

from server.similar import artist_keys
from server.test_app import api
from server.test_similar import store_radios, track


def add(a, tid, artist, video='', title='', duration=200.):
    with a.db() as c:
        c.execute('INSERT INTO tracks(id,path,title,artist,album,duration,size,mtime,added,genre,cover) VALUES(?,?,?,?,?,?,?,?,?,?,0)',
                  (tid, tid + '.m4a', title or tid, artist, '', duration, 1000, 1, time.time(), ''))
        if video:
            c.execute('INSERT OR REPLACE INTO similar_lookups VALUES(?,?,?)', (tid, video, time.time()))


def play(a, tid, seconds, outcome, at, duration=200.):
    with a.db() as c:
        c.execute('INSERT INTO playback_sessions VALUES(?,?,?,?,?,?,?,?,?)',
                  (f'{tid}-{at}', tid, seconds, seconds, duration, at - seconds, at, outcome, 1))


def station_library(a):
    """A YOASOBI seed whose radio leans on YOASOBI, a few other artists, and one unrelated song."""
    add(a, 'seed', 'YOASOBI', 'seedvideo01', 'Idol')
    for i in range(4):
        add(a, f'yoasobi{i}', 'YOASOBI', f'yoasobi000{i}')
    for name in ('Ado', 'Kanaria', 'Mili', 'Eve', 'Reol'):
        add(a, name.lower(), name, f'{name.lower():0<11}'[:11])
    add(a, 'unrelated', 'Zutomayo', 'unrelated01')
    radio = [track('seedvideo01', 'Idol', ['YOASOBI'])]
    for video, artist in (('yoasobi0000', 'YOASOBI'), ('ado00000000', 'Ado'), ('yoasobi0001', 'YOASOBI'),
                          ('kanaria0000', 'Kanaria'), ('yoasobi0002', 'YOASOBI'), ('mili0000000', 'Mili'),
                          ('yoasobi0003', 'YOASOBI'), ('newsong0001', 'Aimer'), ('newsong0002', 'YOASOBI'),
                          ('eve00000000', 'Eve')):
        radio.append(track(video, video, [artist]))
    store_radios(a, {'seedvideo01': radio,
                     # Reol is not in the seed's radio, but her own radio leads back to the seed.
                     'reol0000000': [track('reol0000000', 'reol', ['Reol']), track('seedvideo01', 'Idol', ['YOASOBI'])],
                     'ado00000000': [track('ado00000000', 'ado', ['Ado']), track('kanaria0000', 'k', ['Kanaria']),
                                     track('eve00000000', 'e', ['Eve'])]})


def test_station_follows_the_seed_without_crowding_its_artist(api):
    c, a = api
    station_library(a)
    songs = a.station.build('seed', rng=random.Random(1))
    ids = [s['id'] for s in songs]
    artists = [s['artist'] for s in songs]
    assert 'seed' not in ids
    # Right after a YOASOBI song comes someone else, and the first five hold one YOASOBI song at most.
    assert artists[0] != 'YOASOBI' and artists[:5].count('YOASOBI') <= 1
    early = [i for i, x in enumerate(artists[:8]) if x == 'YOASOBI']
    assert early and early[0] >= 3 and all(b - a >= 4 for a, b in zip(early, early[1:]))
    # Songs the radios link to the seed, including through Reol's own radio, play before an unrelated one.
    for linked in ('ado', 'kanaria', 'mili', 'eve', 'reol'):
        assert ids.index(linked) < ids.index('unrelated')


def test_station_skips_what_is_queued_and_steers_away_from_session_skips(api):
    c, a = api
    station_library(a)
    now = time.time()
    plain = [s['id'] for s in a.station.build('seed', queue=['seed', 'mili'], now=now, rng=random.Random(2))]
    assert 'mili' not in plain
    # Ado was just skipped twice early; Kanaria and Eve sit at the top of Ado's radio.
    play(a, 'ado', 3, 'skipped', now - 120)
    play(a, 'ado', 2, 'skipped', now - 60)
    steered = [s['id'] for s in a.station.build('seed', queue=['seed', 'mili'], since=now - 600, now=now, rng=random.Random(2))]
    assert steered.index('kanaria') > plain.index('kanaria') or steered.index('eve') > plain.index('eve')
    # Two early skips and no play make Ado a disliked song, which leaves the station altogether.
    assert 'ado' in plain and 'ado' not in steered


def test_station_endpoint_and_downloads_from_the_seed_radio(api):
    c, a = api
    station_library(a)
    response = c.post('/music/api/station', json={'seed': 'seed', 'queue': ['seed'], 'start': True})
    assert response.status_code == 200 and response.json()['tracks']
    with a.db() as con:
        queued = {r['video']: json.loads(r['metadata']) for r in con.execute('SELECT video,metadata FROM pool_entries')}
    # Songs not in the library are fetched for the station, never more of the seed's own artist.
    assert 'newsong0001' in queued and queued['newsong0001']['source'] == 'station'
    assert 'newsong0002' not in queued
    assert all(not artist_keys(m['artists']) & artist_keys('YOASOBI') for m in queued.values())
    # A continuation does not fetch again, and an unknown seed is reported.
    c.post('/music/api/station', json={'seed': 'seed', 'queue': ['seed']})
    with a.db() as con:
        assert con.execute('SELECT COUNT(*) FROM pool_entries').fetchone()[0] == len(queued)
    assert c.post('/music/api/station', json={'seed': 'missing'}).status_code == 404
