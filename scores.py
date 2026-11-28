"""Verified score showcases; callers can only request the linked account."""
from datetime import datetime
import json
import re
import time
from aiohttp import web

MODES = ('osu', 'taiko', 'fruits', 'mania')


def timestamp(score):
    try:
        value = datetime.fromisoformat((score.get('ended_at') or score.get('created_at') or '').replace('Z', '+00:00'))
        return value.timestamp() if value.tzinfo else 0
    except (ValueError, TypeError):
        return 0


def mod_names(score):
    result = []
    for mod in score.get('mods') or []:
        acronym = mod.get('acronym') if isinstance(mod, dict) else mod
        if isinstance(acronym, str) and re.fullmatch('[A-Z0-9]{1,4}', acronym) and acronym not in result:
            result.append(acronym)
    return result[:32]


async def showcase(profiles, roblox, kind):
    prefs = profiles.preferences(roblox)
    row = profiles.store.run('SELECT osu FROM links WHERE roblox=?', (roblox,)).fetchone()
    if not row:
        return {'available': False, 'message': 'Link your osu! account first.'}
    if prefs['hide_rank']:
        return {'available': False, 'message': 'Your performance is hidden. Change this in osu! settings.'}
    osu = row['osu']
    if kind == 'topplay':
        mode = prefs['mode']
        scores = await profiles.fetch(f'/api/v2/users/{osu}/scores/best?mode={mode}&limit=1', 60)
        score = scores[0] if scores else None
    else:
        candidates = []
        for mode in MODES:
            scores = await profiles.fetch(f'/api/v2/users/{osu}/scores/recent?mode={mode}&include_fails=1&limit=1', 60)
            if scores and timestamp(scores[0]) > 0:
                candidates.append((scores[0], mode))
        score, mode = max(candidates, key=lambda item: timestamp(item[0])) if candidates else (None, None)
    if not score:
        return {'available': False, 'message': 'No top play found.' if kind == 'topplay' else 'No recent play is available from osu!.'}
    beatmap = score.get('beatmap') or {}
    beatmapset = score.get('beatmapset') or {}
    mods = mod_names(score)
    maximum = None
    beatmap_id = beatmap.get('id') or score.get('beatmap_id')
    if isinstance(beatmap_id, int) and beatmap_id > 0:
        key = 'attributes:' + json.dumps([beatmap_id, mode, score.get('mods') or []], sort_keys=True)
        try:
            async with profiles.service.stats_lock:
                if key not in profiles.cache or profiles.cache[key][0] <= time.monotonic():
                    data = await profiles.service.osu_request('POST', f'/api/v2/beatmaps/{beatmap_id}/attributes',
                        headers={'Authorization': 'Bearer ' + profiles.service.access_token},
                        json={'ruleset_id': MODES.index(mode), 'mods': score.get('mods') or []})
                    profiles.cache[key] = (time.monotonic() + 300, data)
                maximum = (profiles.cache[key][1].get('attributes') or {}).get('max_combo')
        except web.HTTPException:
            pass  # Unknown maximum is displayed as N/A, never invented.
    current = profiles.store.run('SELECT osu FROM links WHERE roblox=?', (roblox,)).fetchone()
    if not current or current['osu'] != osu or profiles.preferences(roblox) != prefs:
        raise web.HTTPConflict(text='Link or settings changed. Try again.')
    return {'available': True, 'osu_id': str(osu), 'mode': mode,
            'background': profiles.images.beatmap_assets(beatmapset.get('id') or beatmap.get('beatmapset_id')),
            'title': f"{beatmapset.get('artist', '')} - {beatmapset.get('title', 'Beatmap')} [{beatmap.get('version', '')}]"[:220],
            'pp': score.get('pp'), 'score': score.get('total_score', score.get('score')),
            'accuracy': score.get('accuracy'), 'combo': score.get('max_combo'), 'max_combo': maximum,
            'mods': mods, 'grade': score.get('rank'), 'passed': score.get('passed', score.get('rank') != 'F'),
            'played_at': score.get('ended_at') or score.get('created_at'), 'id': str(score.get('id', ''))}
