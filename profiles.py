"""Mode preferences and verified public profile/score reads."""
import json
import os
import re
import time
from pathlib import Path
from aiohttp import web
from profile_images import ProfileImages

MODES = ('osu', 'mania', 'taiko', 'fruits')
DEFAULTS = {'mode': 'osu', 'hide_rank': False, 'announce_scores': False, 'hide_flag': False}


class Profiles:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        self.cache = {}
        self.images = ProfileImages(service)
        self.store.run('''CREATE TABLE IF NOT EXISTS preferences (
            roblox TEXT PRIMARY KEY, mode TEXT NOT NULL, hide_rank INTEGER NOT NULL,
            announce_scores INTEGER NOT NULL)''')
        if 'hide_flag' not in {r['name'] for r in self.store.run('PRAGMA table_info(preferences)').fetchall()}:
            self.store.run('ALTER TABLE preferences ADD COLUMN hide_flag INTEGER NOT NULL DEFAULT 0')

    def preferences(self, roblox):
        row = self.store.run('SELECT * FROM preferences WHERE roblox=?', (roblox,)).fetchone()
        if not row:
            return dict(DEFAULTS)
        return {'mode': row['mode'], 'hide_rank': bool(row['hide_rank']),
                'announce_scores': bool(row['announce_scores']), 'hide_flag': bool(row['hide_flag'])}

    def save(self, roblox, data):
        # Older game servers must preserve the new preference when saving.
        if isinstance(data, dict) and set(data) == set(DEFAULTS) - {'hide_flag'}:
            data = {**data, 'hide_flag': self.preferences(roblox)['hide_flag']}
        if not isinstance(data, dict) or set(data) != set(DEFAULTS):
            raise web.HTTPBadRequest(text='Expected mode, hide_rank and announce_scores.')
        if not isinstance(data['mode'], str) or data['mode'] not in MODES or any(type(data[k]) is not bool for k in ('hide_rank', 'announce_scores', 'hide_flag')):
            raise web.HTTPBadRequest(text='Invalid display settings.')
        self.store.run('INSERT OR REPLACE INTO preferences (roblox,mode,hide_rank,announce_scores,hide_flag) VALUES (?,?,?,?,?)',
                       (roblox, data['mode'], data['hide_rank'], data['announce_scores'], data['hide_flag']))
        return self.preferences(roblox)

    def assets(self, osu):
        # Only administrator-configured, Roblox-moderated asset IDs reach the UI.
        try:
            mapping = json.loads(Path(os.getenv('PROFILE_ASSETS_PATH', 'profile-assets.json')).read_text())
            item = mapping.get(str(osu), {})
            if item.get('reviewed') is not True:
                return {}
            return {key: str(item[key]) for key in ('avatar_asset', 'banner_asset')
                    if (key != 'banner_asset' or item.get('banner_blurred') is True)
                    and re.fullmatch(r'[1-9][0-9]{0,19}', str(item.get(key, '')))}
        except (OSError, ValueError, TypeError, AttributeError):
            return {}

    async def fetch(self, path, ttl):
        # Shared lock/token across all modes, keeping simultaneous joins from duplicating calls.
        async with self.service.stats_lock:
            now = time.monotonic()
            self.cache = {k: v for k, v in self.cache.items() if v[0] > now}
            if path not in self.cache:
                if self.service.access_until <= now:
                    token = await self.service.token(grant_type='client_credentials', scope='public')
                    self.service.access_token = token['access_token']
                    self.service.access_until = now + max(0, token['expires_in'] - 60)
                result = await self.service.osu_request('GET', path,
                    headers={'Authorization': 'Bearer ' + self.service.access_token, 'x-api-version': '20220705'})
                self.cache[path] = (now + ttl, result)
            return self.cache[path][1]

    async def stats(self, roblox):
        row = self.store.run('SELECT osu FROM links WHERE roblox=?', (roblox,)).fetchone()
        prefs = self.preferences(roblox)
        if not row:
            return {'linked': False, 'settings': prefs}
        osu = row['osu']
        user = await self.fetch(f'/api/v2/users/{osu}/{prefs["mode"]}', 300)
        current = self.store.run('SELECT osu FROM links WHERE roblox=?', (roblox,)).fetchone()
        if not current or current['osu'] != osu:
            return {'linked': False, 'settings': self.preferences(roblox)}
        if self.preferences(roblox) != prefs:
            raise web.HTTPConflict(text='Settings changed. Refresh the profile.')
        stats = user.get('statistics') or {}
        result = {'linked': True, 'osu_id': int(osu), 'username': user['username'],
                  'country_code': '' if prefs['hide_flag'] else user.get('country_code', ''), 'settings': prefs,
                  'avatar_url': user.get('avatar_url'), 'banner_url': (user.get('cover') or {}).get('url'),
                  **self.images.assets(osu, user), **self.assets(osu)}
        # Hidden performance data is not sent to the game for replication.
        if not prefs['hide_rank']:
            result.update(pp=stats.get('pp'), global_rank=stats.get('global_rank'),
                country_rank=stats.get('country_rank'), accuracy=stats.get('hit_accuracy'),
                play_count=stats.get('play_count'))
        return result

    async def activity(self, roblox):
        prefs = self.preferences(roblox)
        row = self.store.run('SELECT osu FROM links WHERE roblox=?', (roblox,)).fetchone()
        if not row or prefs['hide_rank'] or not prefs['announce_scores']:
            return {'scores': [], 'mode': prefs['mode']}
        osu = row['osu']
        scores = await self.fetch(f'/api/v2/users/{osu}/scores/recent?mode={prefs["mode"]}&include_fails=0&limit=5', 60)
        current = self.store.run('SELECT osu FROM links WHERE roblox=?', (roblox,)).fetchone()
        if not current or current['osu'] != osu or self.preferences(roblox) != prefs:
            return {'scores': [], 'mode': prefs['mode']}
        result = []
        for score in scores:
            if not score.get('passed', True) or score.get('rank') not in ('XH', 'X', 'SH', 'S', 'A', 'B', 'C', 'D'):
                continue
            beatmap = score.get('beatmap') or {}
            beatmapset = score.get('beatmapset') or {}
            result.append({'id': str(score['id']), 'grade': score['rank'],
                'ended_at': score.get('ended_at') or score.get('created_at'),
                'title': f"{beatmapset.get('artist', '')} - {beatmapset.get('title', 'Beatmap')} [{beatmap.get('version', '')}]"[:220],
                'pp': score.get('pp'), 'accuracy': score.get('accuracy')})
        return {'scores': result, 'mode': prefs['mode']}
