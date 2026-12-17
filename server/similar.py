"""Song-to-song neighbours from YouTube Music radios, seeded by the owner's list and real listening.

Artist names alone cannot reach songs whose artist appears once in the owner's list, so candidates
come from the radios of concrete songs instead. Radios are cached; ranking only reads the cache.
"""
from __future__ import annotations
import json
import math
import os
import random
import re
import threading
import time
import unicodedata
from collections import Counter

REFRESH_SECONDS = 7 * 86400
QUIET_REFRESH_SECONDS = 30 * 86400   # seeds whose evidence has mostly faded
RETRY_SECONDS = 86400
BATCH = 8
DECAY = 5
GENERIC_SHARE = .4
AVOID = 1.0                 # weight of closeness to skipped songs when choosing downloads
POOL_ARTIST_LIMIT = 2       # unheard automatic songs one artist may hold at a time
SKIPPED_ARTIST = (3, .6)    # an artist with this many early skips at this share gets no new downloads
# YouTube Music appends unrelated promotions after the requested 50 radio songs.
RADIO_LENGTH = 50
TRUSTED_TYPES = {'MUSIC_VIDEO_TYPE_ATV', 'MUSIC_VIDEO_TYPE_OMV'}
# "ヰ世界情緒 -Isekaijoucho-" and "Kenshi Yonezu  米津玄師" carry two spellings of one name.
CREDIT_SPLIT = re.compile(r'\s*/\s*|\s*,\s*|\s*、\s*|\s*&\s*|\s*×\s*|\s+x\s+|\s+feat\.?\s+|\s+ft\.?\s+|\s+and\s+|\s+-\s*|\s{2,}|[()（）\[\]【】|]', re.I)
CHANNEL_WORDS = re.compile(r'\b(?:official|youtube|channel|vevo|topic)\b|公式|オフィシャル', re.I)


def text_key(value):
    value = unicodedata.normalize('NFKC', str(value or '')).casefold()
    return ''.join(ch for ch in value if ch.isalnum())


def title_key(title):
    """Base title: YouTube Music appends ' - English Title' and bracketed version notes."""
    return text_key(re.split(r'\s+-\s+|\s*[(（\[【]', unicodedata.normalize('NFKC', str(title or '')))[0])


def artist_keys(artists):
    """Credit keys that survive channel suffixes and collaboration separators."""
    labels = [artists] if isinstance(artists, str) else list(artists or [])
    keys = set()
    for label in labels:
        for part in [label] + CREDIT_SPLIT.split(str(label or '')):
            key = text_key(CHANNEL_WORDS.sub('', unicodedata.normalize('NFKC', str(part or ''))))
            if key and key != 'unknown' and key != '未知歌手':
                keys.add(key)
    return keys


def song_keys(title, artists, video=''):
    keys = {('id', video)} if video else set()
    base = title_key(title)
    if len(base) >= 2:
        keys |= {('song', base, artist) for artist in artist_keys(artists)}
    return keys


def healthy(seed, tracks):
    # Unplayable or unknown seeds come back as a generic feed that no longer starts with the seed.
    return seed in [t.get('id') for t in tracks[:3]]


class Similar:
    def __init__(self, app):
        self.a = app
        self.lock = threading.Lock()
        self.cached = (None, [])
        self.status = ''

    def initialize(self):
        with self.a.db() as c:
            c.executescript('''
                CREATE TABLE IF NOT EXISTS similar_radios(video TEXT PRIMARY KEY,fetched REAL NOT NULL,
                    status TEXT NOT NULL,tracks TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS similar_lookups(track TEXT PRIMARY KEY,video TEXT NOT NULL,checked REAL NOT NULL);
            ''')

    def client(self):
        from ytmusicapi import YTMusic
        proxy = os.getenv('YOUTUBE_PROXY_URL')
        return YTMusic(proxies={'http': proxy, 'https': proxy} if proxy else None)

    def videos(self, c):
        """Library track -> YouTube video, from pool provenance, imports and title lookups."""
        rows = c.execute("""SELECT track,video FROM similar_lookups WHERE video!='' UNION ALL
            SELECT track,video FROM jobs WHERE track!='' UNION ALL
            SELECT track,video FROM pool_entries WHERE track!=''""").fetchall()
        return {r[0]: r[1] for r in rows}

    def seeds(self, now=None):
        """Positive and negative seed weights by video, and local songs that still need a video lookup.

        Any song heard through recently is a seed, weighted by decayed plays; songs skipped more than
        heard are negative seeds. The owner's list counts as a mild prior for its songs.
        """
        from .taste import Evidence, LISTED
        now = now or time.time()
        rows = self.a.seeds.rows()
        listed = set()
        for row in rows:
            listed |= song_keys(row['title'], row['artists'], row['video'])
        positive = {row['video']: round(math.log1p(LISTED), 3) for row in rows}
        negative, lookups = {}, []
        excluded = self.a.quality.excluded()
        with self.a.db() as c:
            evidence = Evidence(c, now)
            videos = self.videos(c)
            looked = {r[0] for r in c.execute('SELECT track FROM similar_lookups')}
            tracks = {r['id']: dict(r) for r in c.execute('SELECT id,title,artist,duration FROM tracks')}
        # Retired automatic songs are gone from tracks, yet their skips still say what to avoid.
        for track in set(tracks) | evidence.tracks():
            if track in excluded:
                continue
            row = tracks.get(track)
            video = videos.get(track, '')
            in_list = bool(row and song_keys(row['title'], row['artist'], video) & listed)
            like, avoid = evidence.seed(track, in_list), evidence.avoid(track)
            if not (like or avoid):
                continue
            if video:
                if like:
                    positive[video] = max(positive.get(video, 0), like)
                if avoid:
                    positive.pop(video, None)
                    negative[video] = max(negative.get(video, 0), avoid)
            elif row and track not in looked:
                lookups.append((like + avoid, row))
        lookups.sort(key=lambda item: -item[0])
        return positive, negative, [row for _, row in lookups]

    def resolve(self, client, row):
        """Find the YouTube Music song for a local file; ambiguous matches are recorded as unknown."""
        wanted_title, wanted_artists = title_key(row['title']), artist_keys(row['artist'])
        duration = float(row.get('duration') or 0)
        video = ''
        if wanted_title and wanted_artists:
            for item in client.search(f"{row['title']} {row['artist']}", filter='songs', limit=5)[:5]:
                if not item.get('videoId') or title_key(item.get('title')) != wanted_title:
                    continue
                # Credits are often localized ("ヰ世界情緒" / "Isekaijoucho"); an equal length confirms instead.
                names = [a.get('name', '') for a in item.get('artists') or []]
                same_length = duration > 0 and abs(float(item.get('duration_seconds') or -99) - duration) <= 8
                if artist_keys(names) & wanted_artists or same_length:
                    video = item['videoId']
                    break
        with self.a.db() as c:
            c.execute('INSERT OR REPLACE INTO similar_lookups VALUES(?,?,?)', (row['id'], video, time.time()))

    def fetch(self, client, video):
        reply = client.get_watch_playlist(videoId=video, radio=True, limit=50)
        return [{'id': t.get('videoId'), 'title': t.get('title', ''), 'artists': [a.get('name', '') for a in t.get('artists') or []],
                 'album': (t.get('album') or {}).get('name', ''), 'videoType': t.get('videoType', ''), 'length': t.get('length', '')}
                for t in reply.get('tracks', []) if t.get('videoId')][:RADIO_LENGTH]

    def refresh(self, budget=BATCH, now=None, pause=.3):
        """Fetch a few due radios per call so the background loop stays responsive."""
        if not self.lock.acquire(blocking=False):
            return 0
        try:
            now = now or time.time()
            positive, negative, lookups = self.seeds(now)
            weights = {**positive, **negative}
            with self.a.db() as c:
                fetched = {r['video']: (r['fetched'], r['status']) for r in c.execute('SELECT video,fetched,status FROM similar_radios')}

            def stale(video):
                if video not in fetched:
                    return True
                at, status = fetched[video]
                if status != 'ok':
                    return now - at > RETRY_SECONDS
                return now - at > (REFRESH_SECONDS if weights[video] >= .3 else QUIET_REFRESH_SECONDS)
            due = [v for v in sorted(weights, key=lambda v: -weights[v]) if stale(v)]
            work = [('lookup', row) for row in lookups] + [('radio', v) for v in due]
            if not work:
                self.status = 'ready'
                return 0
            client = self.client()
            done = 0
            for kind, item in work[:budget]:
                try:
                    if kind == 'lookup':
                        self.resolve(client, item)
                    else:
                        tracks = self.fetch(client, item)
                        status = 'ok' if healthy(item, tracks) else 'unavailable'
                        with self.a.db() as c:
                            c.execute('INSERT OR REPLACE INTO similar_radios VALUES(?,?,?,?)',
                                      (item, now, status, json.dumps(tracks, ensure_ascii=False)))
                except Exception:
                    if kind == 'radio':
                        with self.a.db() as c:
                            c.execute('INSERT OR REPLACE INTO similar_radios VALUES(?,?,?,?)', (item, now, 'error', '[]'))
                    else:
                        with self.a.db() as c:
                            c.execute('INSERT OR REPLACE INTO similar_lookups VALUES(?,?,?)', (item['id'], '', now))
                done += 1
                time.sleep(pause)
            self.status = 'updating'
            return done
        finally:
            self.lock.release()

    def table(self):
        """Taste and avoid scores of every radio neighbour; reused until a seed or radio changes."""
        from .taste import closeness
        positive, negative, _ = self.seeds()
        with self.a.db() as c:
            fetched = c.execute("SELECT video,fetched FROM similar_radios WHERE status='ok' ORDER BY video").fetchall()
            stamp = (tuple(sorted(positive.items())), tuple(sorted(negative.items())),
                     tuple((r['video'], r['fetched']) for r in fetched))
            if self.cached[0] == stamp:
                return self.cached[1]
            radios = {r['video']: json.loads(r['tracks']) for r in
                      c.execute("SELECT video,tracks FROM similar_radios WHERE status='ok'")}
        ranked = closeness(radios, positive, negative)
        self.cached = (stamp, ranked)
        return ranked

    def library_keys(self):
        keys = set()
        for song in self.a.library():
            keys |= song_keys(song['title'], song['artist'])
        return keys

    def similarity(self, songs):
        """(near, avoid): 0..1 closeness of library songs to liked and to skipped songs."""
        from .taste import scale
        ranked = self.table()
        if not ranked:
            return {}, {}
        by_key = {}
        for item in ranked:
            for key in song_keys(item.get('title'), item.get('artists'), item['id']):
                old = by_key.get(key, (0, 0))
                by_key[key] = (max(old[0], item['score']), max(old[1], item['avoid']))
        with self.a.db() as c:
            videos = self.videos(c)
        near, avoid = {}, {}
        for song in songs:
            found = [by_key[k] for k in song_keys(song['title'], song['artist'], videos.get(song['id'], '')) if k in by_key]
            if found:
                near[song['id']] = max(f[0] for f in found)
                avoid[song['id']] = max(f[1] for f in found)
        return scale(near), scale(avoid)

    def listed(self, songs):
        """Library songs that are entries of the owner's list."""
        rows = self.a.seeds.rows()
        if not rows:
            return set()
        wanted = set()
        for row in rows:
            wanted |= song_keys(row['title'], row['artists'], row['video'])
        with self.a.db() as c:
            videos = self.videos(c)
        return {s['id'] for s in songs if song_keys(s['title'], s['artist'], videos.get(s['id'], '')) & wanted}

    def quota(self):
        """Artists that should get no more automatic songs for now, by credit key.

        An artist is full while it holds POOL_ARTIST_LIMIT unheard automatic songs, and closed while
        the owner keeps skipping its songs early.
        """
        from .taste import session_value
        busy, plays, skips = Counter(), Counter(), Counter()
        with self.a.db() as c:
            for row in c.execute("""SELECT t.artist FROM pool_entries p JOIN tracks t ON t.id=p.track
                    WHERE p.state='explore' UNION ALL
                    SELECT json_extract(p.metadata,'$.artist') FROM pool_entries p JOIN jobs j ON j.video=p.video
                    WHERE p.state='pending' AND j.status IN ('queued','downloading')"""):
                busy.update(artist_keys(row[0] or ''))
            for row in c.execute("""SELECT t.artist,p.seconds,p.duration,p.outcome FROM playback_sessions p
                    JOIN tracks t ON t.id=p.track WHERE p.at>?""", (time.time() - 60 * 86400,)):
                like, dislike = session_value(row['seconds'], row['duration'], row['outcome'])
                for key in artist_keys(row['artist']):
                    plays[key] += like > 0
                    skips[key] += dislike >= 1
        count, share = SKIPPED_ARTIST
        closed = {k for k, n in skips.items() if n >= count and n > share * (n + plays[k])}
        return busy, closed

    def admit(self, candidates, limit=POOL_ARTIST_LIMIT):
        """Keep candidates in order while no artist exceeds its quota."""
        busy, closed = self.quota()
        taken, result = Counter(), []
        for song in candidates:
            keys = artist_keys(song.get('artists') or song.get('artist') or '')
            if keys & closed or any(busy[k] + taken[k] >= limit for k in keys):
                continue
            taken.update(keys)
            result.append(song)
        return result

    def list_candidates(self, rng=None):
        """List songs not yet in the library; songs whose radio proved playable go first."""
        rng = rng or random.Random()
        known = self.library_keys()
        with self.a.db() as c:
            status = {r[0]: r[1] for r in c.execute('SELECT video,status FROM similar_radios')}
        rows = [r for r in self.a.seeds.rows() if not song_keys(r['title'], r['artists']) & known]
        rng.shuffle(rows)
        rows.sort(key=lambda r: {'ok': 0, 'unavailable': 2, 'error': 2}.get(status.get(r['video']), 1))
        return self.admit([{'id': r['video'], 'title': r['title'], 'artist': r['artists'][0], 'artists': r['artists'],
                            'source': 'list', 'album': r['album']} for r in rows], limit=POOL_ARTIST_LIMIT + 1)

    def radio_candidates(self, rng=None, depth=150):
        """Best neighbours not already owned, net of closeness to skipped songs, one artist at a time."""
        rng = rng or random.Random()
        known = self.library_keys()
        for row in self.a.seeds.rows():
            known |= song_keys(row['title'], row['artists'], row['video'])
        ranked = [dict(t, value=t['score'] - AVOID * t['avoid']) for t in self.table()
                  if not song_keys(t.get('title'), t.get('artists'), t['id']) & known]
        ranked = sorted((t for t in ranked if t['value'] > 0), key=lambda t: -t['value'])[:depth]
        # Weighted order without replacement (Efraimidis–Spirakis): higher values tend to come first.
        ranked.sort(key=lambda t: rng.random() ** (1 / t['value']), reverse=True)
        return self.admit([{'id': t['id'], 'title': t.get('title', ''), 'artist': ', '.join(t.get('artists') or []),
                            'artists': t.get('artists') or [], 'source': 'radio', 'videoType': t.get('videoType', ''),
                            'similarity': round(t['value'], 4), 'support': t['support']} for t in ranked])

    def summary(self):
        with self.a.db() as c:
            counts = {r[0]: r[1] for r in c.execute('SELECT status,COUNT(*) FROM similar_radios GROUP BY status')}
        return {'radios': counts, 'neighbours': len(self.cached[1]), 'status': self.status}
