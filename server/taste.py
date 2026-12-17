"""Song-level taste: what the owner enjoys now, what they keep skipping, and how close any song is.

Evidence is Echo's own playback. Completions and repeats raise a song, early skips lower it, and both
fade, so the model follows current listening rather than last month's. YouTube Music radios supply
song-to-song closeness. Two rules stop one artist from taking over: seeds by the same artist share
their weight, and a radio's songs by the seed's own artist count for less.
"""
from __future__ import annotations

import math
from collections import Counter

from .similar import DECAY, GENERIC_SHARE, RADIO_LENGTH, artist_keys, healthy, text_key, title_key

DAY = 86400
RECENT_HALF_LIFE = 21 * DAY     # current taste
LASTING_HALF_LIFE = 120 * DAY   # long-standing favourites
FAVORITE = 2.5
LISTED = .6                     # a song from the owner's YouTube Music list, before any Echo evidence
SAME_ARTIST = .35               # a radio's songs by the seed's own artist
DISLIKE_MARGIN = 1.5
# Per-artist limits while composing a list: (positions, songs per artist within them).
ARTIST_CAPS = ((10, 1), (24, 2), (40, 3))
FAMILIAR_SHARE = {'taste': .7, 'new': .25}   # share of already-heard songs per mode
RECENT_LOVE = .7                # weight of recent plays against long-standing plays for heard songs
FAMILIAR_JITTER, NEW_JITTER = .1, .3
SPACING = 3                     # beyond the caps, one artist never appears twice within this many songs


def session_value(seconds, duration, outcome):
    """(like, dislike) carried by one playback session."""
    duration = duration or 0
    fraction = seconds / duration if duration > 0 else 0
    threshold = min(30, duration / 2) if duration > 0 else 30
    if outcome == 'skipped':
        if seconds < 30 and (duration <= 0 or fraction < .25):
            return 0., 1.
        if fraction < .5:
            return 0., .35
        return .5, 0.
    if seconds < threshold:
        return 0., 0.
    return (1., 0.) if outcome == 'completed' or fraction >= .8 else (.6, 0.)


class Evidence:
    """Decayed per-track evidence as of `now`, from playback sessions, legacy listens and favorites."""

    def __init__(self, c, now):
        self.now = now
        self.recent, self.lasting, self.dislike, self.rejected = Counter(), Counter(), Counter(), Counter()
        self.plays, self.skips, self.last = Counter(), Counter(), {}
        sessions = set()
        for r in c.execute('SELECT event,track,seconds,duration,outcome,at FROM playback_sessions WHERE at<?', (now,)):
            sessions.add(r['event'])
            self.add(r['track'], r['at'], *session_value(r['seconds'], r['duration'], r['outcome']))
        for r in c.execute('SELECT event,track,at FROM listens WHERE at<?', (now,)):
            if r['event'] not in sessions:
                self.add(r['track'], r['at'], .6, 0.)
        self.favorites = {r[0] for r in c.execute('SELECT track FROM favorites WHERE liked=1 AND updated<=?', (now,))}

    def add(self, track, at, like, dislike):
        age = max(0., self.now - at)
        recent = .5 ** (age / RECENT_HALF_LIFE)
        if like:
            self.recent[track] += like * recent
            self.lasting[track] += like * .5 ** (age / LASTING_HALF_LIFE)
            self.plays[track] += 1
            self.last[track] = max(self.last.get(track, 0), at)
        if dislike:
            self.dislike[track] += dislike * recent
            # What the owner rejected stays informative for longer than a passing mood.
            self.rejected[track] += dislike * .5 ** (age / LASTING_HALF_LIFE)
            self.skips[track] += dislike >= 1

    def tracks(self):
        return set(self.recent) | set(self.dislike) | self.favorites

    def heard(self, track):
        return self.plays[track] > 0 or track in self.favorites

    def seed(self, track, listed=False):
        """Weight of a song as a 'more like this' seed; zero when skips outweigh its plays."""
        like = self.recent[track] + FAVORITE * (track in self.favorites) + LISTED * listed
        net = like - DISLIKE_MARGIN * self.dislike[track]
        return round(math.log1p(net), 3) if net > 0 else 0.

    def avoid(self, track):
        """Weight of a song as a 'less like this' seed; favorites never count."""
        if track in self.favorites:
            return 0.
        net = self.rejected[track] - self.lasting[track]
        return round(math.log1p(net), 3) if net >= 1 else 0.


def closeness(radios, positive, negative):
    """Neighbours of the seeds' radios with a taste score and an avoid score.

    radios maps a seed video to its YouTube Music radio; positive and negative map seed videos to weights.
    """
    lists = {seed: tracks[:RADIO_LENGTH] for seed, tracks in radios.items()}
    # Promotion slots recur across many radios and say nothing about similarity.
    spread = Counter(v for tracks in lists.values() for v in {t.get('id') for t in tracks})
    generic = {v for v, n in spread.items() if len(lists) >= 10 and n > GENERIC_SHARE * len(lists)}

    def usable(seed):
        tracks = lists.get(seed)
        return bool(tracks) and healthy(seed, tracks) and sum(t.get('id') in generic for t in tracks) <= len(tracks) / 2

    def credits(seed):
        own = next((t for t in lists[seed][:3] if t.get('id') == seed), {})
        return artist_keys(own.get('artists') or [])

    scores, avoid, support, info = Counter(), Counter(), Counter(), {}
    for table, weights in ((scores, positive), (avoid, negative)):
        seeds = {seed: credits(seed) for seed, weight in weights.items() if weight > 0 and usable(seed)}
        # Seeds by one artist share their weight: fifteen YOASOBI favourites are one direction, not fifteen.
        per_artist = Counter(key for keys in seeds.values() for key in keys)
        for seed, own in seeds.items():
            share = weights[seed] / math.sqrt(max((per_artist[k] for k in own), default=1))
            seen = set()
            for position, track in enumerate(lists[seed]):
                video = track.get('id')
                if not video or video == seed or video in generic or video in seen:
                    continue
                seen.add(video)
                near = 1 / (1 + position / DECAY)
                if own & artist_keys(track.get('artists') or []):
                    near *= SAME_ARTIST
                table[video] += share * near
                if table is scores:
                    support[video] += 1
                info.setdefault(video, track)
    return [{**info[v], 'score': round(scores[v], 4), 'avoid': round(avoid[v], 4), 'support': support[v]}
            for v in sorted(info, key=lambda v: (scores[v] - avoid[v], scores[v]), reverse=True)]


def scale(values):
    """0..1 relative to a high but robust reference (the 20th largest value)."""
    ordered = sorted((v for v in values.values() if v > 0), reverse=True)
    if not ordered:
        return {}
    reference = ordered[min(19, len(ordered) - 1)]
    return {k: min(1., math.sqrt(v / reference)) for k, v in values.items() if v > 0}


def affection(evidence, songs):
    """0..1 love of each heard song, from lasting and recent plays relative to the most played song."""
    top_lasting = max((evidence.lasting[s['id']] for s in songs), default=0) + FAVORITE
    top_recent = max((evidence.recent[s['id']] for s in songs), default=0) + FAVORITE
    result = {}
    for song in songs:
        sid = song['id']
        if evidence.heard(sid):
            bonus = FAVORITE * (sid in evidence.favorites)
            result[sid] = ((1 - RECENT_LOVE) * math.log1p(evidence.lasting[sid] + bonus) / math.log1p(top_lasting)
                           + RECENT_LOVE * math.log1p(evidence.recent[sid] + bonus) / math.log1p(top_recent))
    return result


def sourness(evidence, track):
    """Skipping through favourites is common; only skips that outnumber plays lower a heard song."""
    return min(1., max(0., evidence.dislike[track] - evidence.recent[track]))


def score_songs(songs, evidence, near, avoid, listed, rng, now):
    """Split library songs into familiar and new, each scored on its own scale."""
    love = affection(evidence, songs)
    familiar, fresh = [], []
    for song in songs:
        sid = song['id']
        close, bad = near.get(sid, 0.), avoid.get(sid, 0.)
        if evidence.heard(sid):
            soured = sourness(evidence, sid)
            just_heard = .5 if now - evidence.last.get(sid, 0) < 3600 else 0.
            score = love[sid] + .6 * close - .4 * bad - 1.2 * soured - just_heard + FAMILIAR_JITTER * rng.random()
            reason = '你最近常听' if evidence.recent[sid] >= 1 else '你喜欢过的歌'
            familiar.append({**song, 'score': round(score, 4), 'reason': reason, 'kind': 'familiar'})
        else:
            own_collection = .15 if not song.get('pool') else 0.
            skipped = min(1., evidence.dislike[sid])
            score = close - .9 * bad - .6 * skipped + .45 * (sid in listed) + own_collection + NEW_JITTER * rng.random()
            reason = ('来自你的口味清单' if sid in listed else '与你喜欢的歌相似' if close >= .3 else
                      '你的音乐库里还没听过' if not song.get('pool') else '探索新歌')
            fresh.append({**song, 'score': round(score, 4), 'reason': reason, 'kind': 'new'})
    familiar.sort(key=lambda s: s['score'], reverse=True)
    fresh.sort(key=lambda s: s['score'], reverse=True)
    return familiar, fresh


def interleave(familiar, fresh, share, limit, keys=None, caps=ARTIST_CAPS, spacing=SPACING, before=()):
    """Merge familiar and new songs at `share` familiar, keeping one artist from crowding the list.

    `before` are songs already queued ahead of this list, most recent last: the list does not repeat
    them and keeps its spacing from their artists.
    """
    keys = keys or (lambda song: artist_keys(song['artist']))
    queues = {'familiar': list(familiar), 'new': list(fresh)}
    credits = {s['id']: keys(s) for q in (*queues.values(), before) for s in q}
    chosen, taken, recent = [], Counter(), [credits[s['id']] for s in before]
    counts, picked, lengths = Counter(), set(), {}

    def duplicate(song):
        """The whole title with a shared credit, or the same base title at about the same length.

        Whole titles are needed with credits: base titles of uploads like "Mili - Mili - Rosetta" are
        just the artist. The length check catches one song under two spellings of its artist
        ("椎名もた" and "siinamota"), including an MV upload a little longer than the audio.
        """
        own, title = credits[song['id']], text_key(song['title'])
        base, length = title_key(song['title']), float(song.get('duration') or 0)
        if len(base) < 2 or base in own:
            base = ''
        same = {(title, key) for key in own} if len(title) >= 2 else set()
        twin = bool(base) and length > 0 and any(abs(length - other) <= .1 * max(length, other) for other in lengths.get(base, ()))
        return same, base, length, bool(same & picked) or twin

    def allowed(song, position, capped=True):
        own = credits[song['id']]
        if spacing > 1 and any(own & previous for previous in recent[-(spacing - 1):]):
            return False
        for span, cap in caps if capped else ():
            if position < span:
                return all(taken[k] < cap for k in own)
        return True

    for song in before:
        same, base, length, _ = duplicate(song)
        picked |= same
        if base and length > 0:
            lengths.setdefault(base, []).append(length)
    while len(chosen) < limit and (queues['familiar'] or queues['new']):
        position = len(chosen)
        # Rounded, so a mostly-new list (Explore) opens with a new song and For You with a familiar one.
        want = 'familiar' if counts['familiar'] < math.floor(share * (position + 1) + .5) else 'new'
        pick = None
        # Caps first; when every remaining song breaks one, keep at least the spacing.
        for capped in (True, False):
            for kind in (want, 'new' if want == 'familiar' else 'familiar'):
                pick = next((s for s in queues[kind] if allowed(s, position, capped)), None)
                if pick:
                    break
            if pick:
                break
        if pick is None:
            # Every remaining song breaks a cap; continue with the best one rather than stop short.
            kind = max((k for k in queues if queues[k]), key=lambda k: queues[k][0]['score'])
            pick = queues[kind][0]
        queues[kind].remove(pick)
        # A song kept twice in the library (two uploads, two folders, two spellings) appears once.
        same, base, length, repeated = duplicate(pick)
        if repeated:
            continue
        picked |= same
        if base and length > 0:
            lengths.setdefault(base, []).append(length)
        chosen.append(pick)
        counts[kind] += 1
        own = credits[pick['id']]
        taken.update(own)
        recent.append(own)
    return chosen


def rank(songs, evidence, near, avoid, listed, rng, mode='taste', limit=40):
    familiar, fresh = score_songs(songs, evidence, near, avoid, listed, rng, evidence.now)
    return interleave(familiar, fresh, FAMILIAR_SHARE.get(mode, FAMILIAR_SHARE['taste']), limit)
