"""Song radio: an endless "up next" that starts from one song.

YouTube Music's radio for the song says what sounds close to it; the owner's own evidence says which of
those songs they enjoy; and this listening session steers the rest of the station, towards songs close
to what was just heard through and away from what was just skipped. Only library songs can play, so a
station start also asks the pool for a few of the radio's songs that are not in the library yet, never
by the seed's own artist.
"""
from __future__ import annotations

import json
import math
import random
import shutil
import threading
import time
from collections import Counter

from .similar import DECAY, RADIO_LENGTH, REFRESH_SECONDS, artist_keys, healthy, song_keys
from .taste import SAME_ARTIST, Evidence, affection, closeness, interleave, session_value, sourness

SESSION_SECONDS = 3 * 3600   # a listening session never reaches further back than this
LIMIT = 25
HOP = 1.0                    # total weight of the radios of the seed radio's own songs
REVERSE = .8                 # a song whose own radio leads back to the seed
SESSION_LIKE = .8            # total weight of songs heard through in this session
# Per-artist limits within one batch, (positions, songs per artist), and the spacing between one artist's songs.
CAPS = ((5, 1), (12, 2), (25, 3))
SPACING = 4
FAMILIAR = .6                # share of already-heard songs
OFF_STATION = .3             # songs no radio links to the station only fill in after every linked one
PREFETCH = 3                 # songs from the seed's radio queued for download when a station starts
PREFETCH_DAILY = 15


class Station:
    def __init__(self, app):
        self.a = app
        self.lock = threading.Lock()
        self.cached = (None, {})

    def radios(self):
        """Every healthy cached radio, parsed once per change of the cache."""
        with self.a.db() as c:
            stamp = tuple(c.execute("SELECT COUNT(*),COALESCE(MAX(fetched),0) FROM similar_radios WHERE status='ok'").fetchone())
            if self.cached[0] == stamp:
                return self.cached[1]
            radios = {r['video']: json.loads(r['tracks']) for r in
                      c.execute("SELECT video,tracks FROM similar_radios WHERE status='ok'")}
        with self.lock:
            self.cached = (stamp, radios)
        return radios

    def video(self, track):
        """The seed's YouTube Music song, looked up once when no import or earlier lookup knows it."""
        with self.a.db() as c:
            known = self.a.similar.videos(c).get(track['id'])
            looked = c.execute('SELECT video FROM similar_lookups WHERE track=?', (track['id'],)).fetchone()
        if known or looked:
            return known or looked[0]
        try:
            self.a.similar.resolve(self.a.similar.client(), dict(track))
        except Exception:
            return ''
        with self.a.db() as c:
            row = c.execute('SELECT video FROM similar_lookups WHERE track=?', (track['id'],)).fetchone()
        return row[0] if row else ''

    def radio(self, video, now):
        """The seed's radio: cached while fresh, otherwise fetched now, falling back to an older copy."""
        with self.a.db() as c:
            row = c.execute('SELECT fetched,status,tracks FROM similar_radios WHERE video=?', (video,)).fetchone()
        old = json.loads(row['tracks']) if row and row['status'] == 'ok' else []
        if row and (old and now - row['fetched'] < REFRESH_SECONDS or not old and now - row['fetched'] < 3600):
            return old
        try:
            tracks = self.a.similar.fetch(self.a.similar.client(), video)
        except Exception:
            return old
        if not healthy(video, tracks):
            return old
        with self.a.db() as c:
            c.execute('INSERT OR REPLACE INTO similar_radios VALUES(?,?,?,?)', (video, now, 'ok', json.dumps(tracks, ensure_ascii=False)))
        return tracks

    def session(self, c, since, now):
        """Songs heard through and songs skipped early in this listening session."""
        liked, skipped, heard = Counter(), Counter(), set()
        for r in c.execute('SELECT track,seconds,duration,outcome FROM playback_sessions WHERE at>=? AND at<=?',
                           (max(since, now - SESSION_SECONDS), now)):
            like, dislike = session_value(r['seconds'], r['duration'], r['outcome'])
            if like:
                liked[r['track']] += like
                heard.add(r['track'])
            if dislike >= 1:
                skipped[r['track']] += 1
        return liked, skipped, heard

    def closeness(self, seed_video, seed_artist, radios, liked, skipped):
        """(near, avoid) by video: closeness to the station and to songs skipped in this session."""
        seed_radio = radios.get(seed_video, [])[:RADIO_LENGTH]
        own = artist_keys(seed_artist)
        near = Counter({t['id']: t['score'] for t in closeness(radios, {seed_video: 1.}, {})} if seed_radio else {})
        info = {t['id']: t for t in seed_radio}
        # Second hop: the radios of songs in the seed's radio, sharing one seed's weight between them.
        hops = {}
        for position, track in enumerate(seed_radio):
            if track.get('id') in radios and track['id'] != seed_video:
                weight = 1 / (1 + position / DECAY)
                hops[track['id']] = weight * (SAME_ARTIST if own & artist_keys(track.get('artists') or []) else 1)
        total = sum(hops.values())
        if total:
            for t in closeness(radios, {v: HOP * w / total for v, w in hops.items()}, {}):
                near[t['id']] += t['score']
                info.setdefault(t['id'], t)
        # Reverse edges: a library song whose own radio contains the seed is close to it too.
        if seed_video:
            for video, tracks in radios.items():
                ids = [t.get('id') for t in tracks[:RADIO_LENGTH]]
                if video == seed_video or seed_video not in ids or not healthy(video, tracks):
                    continue
                mine = next(t for t in tracks[:3] if t.get('id') == video)
                weight = REVERSE / (1 + ids.index(seed_video) / DECAY)
                near[video] += weight * (SAME_ARTIST if own & artist_keys(mine.get('artists') or []) else 1)
                info.setdefault(video, mine)
        avoid = Counter()
        total = sum(liked.values())
        if liked or skipped:
            positive = {v: SESSION_LIKE * w / total for v, w in liked.items()} if total else {}
            for t in closeness(radios, positive, dict(skipped)):
                near[t['id']] += t['score']
                avoid[t['id']] += t['avoid']
                info.setdefault(t['id'], t)
        return near, avoid, info

    def build(self, seed, queue=(), since=0., limit=LIMIT, start=False, now=None, rng=None):
        """The next `limit` library songs of the station that starts from track `seed`."""
        now = now or time.time()
        rng = rng or random.Random()
        excluded = self.a.quality.excluded()
        songs = [s for s in self.a.library() if s['id'] not in excluded and s.get('pool') not in ('retiring', 'retired')]
        by_id = {s['id']: s for s in songs}
        seed_song = by_id.get(seed)
        if seed_song is None:
            raise KeyError(seed)
        with self.a.db() as c:
            disliked = self.a.radio.disliked(c)
            evidence = Evidence(c, now)
            videos = self.a.similar.videos(c)
            liked, skipped, heard_now = self.session(c, since, now)
        seed_video = self.video(seed_song)
        radios = dict(self.radios())
        if seed_video:
            radio = self.radio(seed_video, now)
            if radio:
                radios[seed_video] = radio
        session_videos = {k: Counter() for k in ('liked', 'skipped')}
        for name, counts in (('liked', liked), ('skipped', skipped)):
            for track, value in counts.items():
                if videos.get(track) in radios and track != seed:
                    session_videos[name][videos[track]] += value
        near_v, avoid_v, info = self.closeness(seed_video, seed_song['artist'], radios,
                                               session_videos['liked'], session_videos['skipped'])

        # Library songs inherit the closeness of any YouTube Music song they match.
        by_key = {}
        for video, item in info.items():
            for key in song_keys(item.get('title'), item.get('artists'), video):
                old = by_key.get(key, (0., 0.))
                by_key[key] = (max(old[0], near_v[video]), max(old[1], avoid_v[video]))
        queue = list(queue)
        queued = set(queue) | {seed}
        candidates = [s for s in songs if s['id'] not in queued and s['id'] not in disliked]
        near, bad_now = {}, {}
        for song in candidates:
            found = [by_key[k] for k in song_keys(song['title'], song['artist'], videos.get(song['id'], '')) if k in by_key]
            if found:
                near[song['id']] = max(f[0] for f in found)
                bad_now[song['id']] = max(f[1] for f in found)
        top = max(near.values(), default=0)
        worst = max(bad_now.values(), default=0)
        # One skip is a hint, a second one a direction.
        steer = min(1., len(session_videos['skipped']) / 2)
        try:
            global_near, global_bad = self.a.similar.similarity(candidates)
        except Exception:
            global_near, global_bad = {}, {}
        love = affection(evidence, candidates)

        familiar, fresh = [], []
        for song in candidates:
            sid = song['id']
            close = math.sqrt(near.get(sid, 0) / top) if top else 0.
            session_bad = steer * bad_now.get(sid, 0) / worst if worst else 0.
            heard = evidence.heard(sid)
            if heard:
                pull, sour = .3 * love.get(sid, 0), 1.2 * sourness(evidence, sid)
            else:
                pull, sour = .2 * global_near.get(sid, 0), .6 * min(1., evidence.dislike[sid])
            score = (close + pull - .5 * global_bad.get(sid, 0) - 1. * session_bad - sour
                     - .8 * (sid in heard_now) - OFF_STATION * (close == 0) + .1 * rng.random())
            reason = '与这首歌相似' if close >= .3 else '你最近常听' if heard and evidence.recent[sid] >= 1 else '你可能喜欢'
            (familiar if heard else fresh).append({**song, 'score': round(score, 4), 'reason': reason,
                                                   'kind': 'familiar' if heard else 'new'})
        familiar.sort(key=lambda s: s['score'], reverse=True)
        fresh.sort(key=lambda s: s['score'], reverse=True)
        # Everything already queued is neither repeated nor duplicated; the last few set the spacing.
        before = ([] if seed in queue else [seed_song]) + [by_id[t] for t in queue if t in by_id]
        chosen = interleave(familiar, fresh, FAMILIAR, limit, caps=CAPS, spacing=SPACING, before=before)
        if start and seed_video:
            try:
                self.prefetch(seed_song, radios.get(seed_video, []), now)
            except Exception:
                pass
        return chosen

    def prefetch(self, seed_song, radio, now):
        """Queue a few of the seed radio's songs that are not in the library, one per artist."""
        config = self.a.radio.config()
        if not config['enabled'] or shutil.disk_usage(self.a.ROOT).free < 1073741824:
            return 0
        with self.a.db() as c:
            pending = c.execute("SELECT COUNT(*) FROM jobs WHERE origin='pool' AND status IN ('queued','downloading')").fetchone()[0]
            today = c.execute("""SELECT COUNT(*) FROM pool_entries WHERE created>? AND
                json_extract(metadata,'$.source')='station'""", (now - 86400,)).fetchone()[0]
        if today >= PREFETCH_DAILY or self.a.radio.used() + (pending + PREFETCH) * 12_000_000 > config['budgetBytes']:
            return 0
        known = self.a.similar.library_keys()
        with self.a.db() as c:
            known |= {('id', video) for video in self.a.similar.videos(c).values()}
        own = artist_keys(seed_song['artist'])
        skipped = {t['id'] for t in self.a.similar.table() if t['avoid'] > t['score']}
        offers, artists = [], set()
        for track in radio[1:RADIO_LENGTH]:
            keys = artist_keys(track.get('artists') or [])
            if (not keys or keys & own or keys & artists or track['id'] in skipped
                    or song_keys(track.get('title'), track.get('artists'), track['id']) & known):
                continue
            artists |= keys
            offers.append({'id': track['id'], 'title': track.get('title', ''), 'artist': ', '.join(track.get('artists') or []),
                           'artists': track.get('artists') or [], 'source': 'station', 'seed': seed_song['id'],
                           'videoType': track.get('videoType', '')})
        count = min(PREFETCH, PREFETCH_DAILY - today)
        return self.a.radio.queue_candidates(self.a.similar.admit(offers), count)
