import json
import random
import threading
import time

from server.similar import artist_keys
from server.taste import Evidence, closeness, interleave, session_value
from server.test_app import api
from server.test_similar import store_radios, track


def radio(seed, artist, *others):
    """A radio whose seed is by `artist`; others are (video, artist) pairs in radio order."""
    return [track(seed, seed, [artist])] + [track(v, v, [a]) for v, a in others]


def test_session_values_separate_early_late_and_partial_skips():
    assert session_value(5, 200, 'skipped') == (0., 1.)
    assert session_value(60, 200, 'skipped') == (0., .35)
    assert session_value(150, 200, 'skipped') == (.5, 0.)
    assert session_value(200, 200, 'completed') == (1., 0.)
    assert session_value(40, 200, 'stopped') == (.6, 0.)
    assert session_value(10, 200, 'stopped') == (0., 0.)


def test_one_artists_many_seeds_do_not_bury_other_directions():
    # Eight favourites by one artist whose radios repeat that artist, and one favourite elsewhere.
    radios = {f'yoasobi{i:04d}': radio(f'yoasobi{i:04d}', 'YOASOBI', ('more0000001', 'YOASOBI'), ('ado00000001', 'Ado'))
              for i in range(8)}
    radios['other000001'] = radio('other000001', 'Mili', ('kanaria0001', 'Kanaria'))
    ranked = {t['id']: t['score'] for t in closeness(radios, {seed: 1. for seed in radios}, {})}
    # The artist's own songs count for less than the other artists its radios lead to.
    assert ranked['ado00000001'] > ranked['more0000001']
    # Eight seeds weigh about three times one seed, not eight; their artist's own song weighs about one.
    assert ranked['ado00000001'] < 3 * ranked['kanaria0001'] and ranked['more0000001'] < 1.5 * ranked['kanaria0001']


def test_skipped_songs_radios_mark_what_to_avoid():
    radios = {'liked000001': radio('liked000001', 'A', ('good0000001', 'B'), ('bad00000001', 'C')),
              'skipped0001': radio('skipped0001', 'D', ('bad00000001', 'C'))}
    ranked = {t['id']: t for t in closeness(radios, {'liked000001': 1.}, {'skipped0001': 1.})}
    assert ranked['bad00000001']['avoid'] > 0 and ranked['good0000001']['avoid'] == 0
    order = list(ranked)
    assert order.index('good0000001') < order.index('bad00000001')


def song(sid, artist, score, title=''):
    return {'id': sid, 'artist': artist, 'title': title or sid, 'score': score}


def test_interleave_limits_one_artist_per_screen_and_keeps_one_copy():
    familiar = [song(f'a{i}', 'Mili', 10 - i) for i in range(6)] + [song(f'b{i}', f'Other {i}', 1) for i in range(12)]
    familiar.insert(1, song('dup', 'Kenshi Yonezu  米津玄師', 9.5, 'JANE DOE'))
    familiar.insert(2, song('dup2', 'Kenshi Yonezu', 9.4, 'JANE DOE'))
    chosen = interleave(familiar, [], 1., 18)
    first_ten = [s['artist'] for s in chosen[:10]]
    assert first_ten.count('Mili') == 1
    assert sum('kenshiyonezu' in artist_keys(s['artist']) for s in chosen) == 1
    assert len(interleave(familiar, [], 1., 100)) == len(familiar) - 1
    # With only a few artists left, caps give way but one artist never plays twice within three songs.
    few = [song(f'a{i}', 'Mili', 10 - i) for i in range(6)] + [song(f'b{i}', f'Other {i % 3}', 1) for i in range(12)]
    everything = interleave(few, [], 1., 100)
    assert len(everything) == len(few)
    milis = [i for i, s in enumerate(everything) if s['artist'] == 'Mili']
    assert all(b - a >= 3 for a, b in zip(milis, milis[1:]))


def test_interleave_mixes_heard_and_new_songs():
    familiar = [song(f'f{i}', f'F{i}', 1) for i in range(20)]
    fresh = [song(f'n{i}', f'N{i}', 1) for i in range(20)]
    chosen = interleave(familiar, fresh, .7, 10)
    assert sum(s['id'].startswith('f') for s in chosen) == 7 and chosen[0]['id'].startswith('f')
    # Explore leads with something new.
    assert interleave(familiar, fresh, .25, 8)[0]['id'].startswith('n')


def test_one_song_under_two_spellings_of_its_artist_appears_once():
    heard = [dict(song('a', '椎名もた, 鏡音リン', 2, '少女A (feat. 鏡音リン)'), duration=244.)]
    fresh = [dict(song('b', 'siinamota', 1, '少女A'), duration=221.), dict(song('c', 'Mili', 1, 'Mili - Mili - Rosetta'), duration=236.),
             dict(song('d', 'Mili', 1, 'Mili - Mili - City Blue [MV]'), duration=240.)]
    assert [s['id'] for s in interleave(heard, fresh, .5, 10)] == ['a', 'c', 'd']
    # Covers by one singer share a title tag, not a song.
    covers = [dict(song(f'k{i}', 'ヰ世界情緒 -Isekaijoucho-', 1, f'【歌ってみた】{name} covered by ヰ世界情緒'), duration=240. + i)
              for i, name in enumerate(['垂直落下', 'ファタール', '人マニア'])]
    assert len(interleave(covers, [], 1., 10)) == 3


def test_skipping_a_favourite_now_and_then_does_not_sour_it(api):
    c, a = api
    tid = a.library()[0]['id']
    now = time.time()
    with a.db() as con:
        for n in range(6):
            con.execute('INSERT INTO playback_sessions VALUES(?,?,?,?,?,?,?,?,?)', (f'play-{n}', tid, 40, 40, 40, now - 3600, now - 3600 * (n + 1), 'completed', 1))
        con.execute('INSERT INTO playback_sessions VALUES(?,?,?,?,?,?,?,?,?)', ('skip-1', tid, 2, 2, 40, now - 60, now - 60, 'skipped', 1))
        evidence = Evidence(con, now)
    assert evidence.seed(tid) > 1 and evidence.avoid(tid) == 0
    familiar = [s for s in a.recommendations() if s['id'] == tid]
    assert familiar and familiar[0]['kind'] == 'familiar'


def test_songs_skipped_early_and_never_heard_become_negative_seeds(api):
    c, a = api
    tid = a.library()[0]['id']
    with a.db() as con:
        con.execute("INSERT INTO jobs(id,video,title,status,created,origin,visible,track) VALUES('j','skipped0001','S','complete',?,'pool',0,?)", (time.time(), tid))
        con.execute("INSERT INTO pool_entries(video,track,state,created,metadata) VALUES('skipped0001',?,'kept',?,'{}')", (tid, time.time()))
        for n in range(3):
            con.execute('INSERT INTO playback_sessions VALUES(?,?,?,?,?,?,?,?,?)', (f'skip-{n}', tid, 2, 2, 40, time.time() - 99, time.time() - 99, 'skipped', 1))
    positive, negative, _ = a.similar.seeds()
    assert negative == {'skipped0001': negative['skipped0001']} and 'skipped0001' not in positive


def test_downloads_respect_artist_quota_and_closed_artists(api):
    c, a = api
    lib = a.library()[0]
    with a.db() as con:
        # The library's only artist already holds an unheard automatic song …
        con.execute("INSERT INTO pool_entries(video,track,state,created,metadata) VALUES('heldsong001',?,'explore',?,'{}')", (lib['id'], time.time()))
    candidates = [{'id': f'cand{i:07d}', 'artist': lib['artist']} for i in range(3)] + [{'id': 'freshart001', 'artist': 'Fresh'}] * 3
    admitted = a.similar.admit(candidates)
    assert [s['id'] for s in admitted] == ['cand0000000', 'freshart001', 'freshart001']
    # … and once its songs are mostly skipped early, it gets none at all.
    with a.db() as con:
        for n in range(4):
            con.execute('INSERT INTO playback_sessions VALUES(?,?,?,?,?,?,?,?,?)', (f'skip-{n}', lib['id'], 2, 2, 40, time.time() - 99, time.time() - 99, 'skipped', 1))
    assert all(s['artist'] == 'Fresh' for s in a.similar.admit(candidates))


def test_radio_candidates_skip_songs_closer_to_skips_than_to_likes(api):
    c, a = api
    a.seeds.import_csv('Video ID,Song Title,Album Title,Artist Name 1\nliked000001,Liked,Album,A\n', 'songs.csv')
    store_radios(a, {'liked000001': radio('liked000001', 'A', ('good0000001', 'B'), ('bad00000001', 'C'))})
    with a.db() as con:
        con.execute("INSERT INTO jobs(id,video,title,status,created,origin,visible,track) VALUES('j','skipped0001','S','complete',?,'pool',0,'gone')", (time.time(),))
        con.execute("INSERT INTO pool_entries(video,track,state,created,metadata) VALUES('skipped0001','gone','retired',?,'{}')", (time.time(),))
        for n in range(4):
            con.execute('INSERT INTO playback_sessions VALUES(?,?,?,?,?,?,?,?,?)', (f'skip-{n}', 'gone', 2, 2, 40, time.time() - 99, time.time() - 99, 'skipped', 1))
    store_radios(a, {'skipped0001': radio('skipped0001', 'D', ('bad00000001', 'C'))})
    a.similar.cached = (None, [])
    ids = [s['id'] for s in a.similar.radio_candidates(random.Random(1))]
    assert 'good0000001' in ids and 'bad00000001' not in ids


def test_pool_loop_survives_a_failing_status_write(api, monkeypatch):
    c, a = api
    stop = threading.Event()

    def broken_tick():
        stop.set()
        a.radio.wake.set()
        raise OSError('disk I/O error')

    def broken_put(key, value):
        raise OSError('disk I/O error')
    monkeypatch.setattr(a.radio, 'tick', broken_tick)
    monkeypatch.setattr(a.radio, 'put', broken_put)
    a.radio.loop(stop)  # returns normally instead of dying inside the error handler
    assert a.radio.heartbeat > 0
