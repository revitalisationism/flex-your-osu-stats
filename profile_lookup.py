"""Read-only public osu! profile lookup; never creates or changes account links."""
from urllib.parse import quote
from aiohttp import web
from profiles import MODES

def linked_settings(profiles, osu):
    row = profiles.store.run('SELECT roblox FROM links WHERE osu=?', (str(osu),)).fetchone()
    return (row['roblox'], profiles.preferences(row['roblox'])) if row else (None, None)

async def lookup(profiles, username):
    if not isinstance(username, str) or not 1 <= len(username.strip()) <= 32 or any(ord(c)<32 for c in username):
        raise web.HTTPBadRequest(text='Enter an osu! username (up to 32 characters).')
    user = await profiles.fetch('/api/v2/users/' + quote('@'+username.strip(), safe=''), 300)
    osu = str(user['id'])
    owner, prefs = linked_settings(profiles, osu)
    mode = prefs['mode'] if prefs else user.get('playmode', 'osu')
    if mode not in MODES:
        mode = 'osu'
    # Request statistics explicitly for the chosen mode, not another profile mode.
    user = await profiles.fetch(f'/api/v2/users/{osu}/{mode}', 300)
    hidden = bool(prefs and prefs['hide_rank'])
    best = [] if hidden else await profiles.fetch(f'/api/v2/users/{osu}/scores/best?mode={mode}&limit=1', 300)
    favourites = await profiles.fetch(f'/api/v2/users/{osu}/beatmapsets/favourite?limit=1&offset=0', 300)
    if linked_settings(profiles, osu) != (owner, prefs):
        raise web.HTTPConflict(text='Profile privacy changed. Search again.')
    score = best[0] if best else None
    top = None
    if score:
        bm, bs = score.get('beatmap') or {}, score.get('beatmapset') or {}
        top = {'title': f"{bs.get('artist','')} - {bs.get('title','Beatmap')} [{bm.get('version','')}]"[:220],
               'pp':score.get('pp'), 'accuracy':score.get('accuracy')}
    favourite = favourites[0] if favourites else None
    return {'available':True, 'osu_id':osu, 'username':user['username'], 'mode':mode,
            'hidden':hidden, 'global_rank':None if hidden else (user.get('statistics') or {}).get('global_rank'),
            'total_pp':None if hidden else (user.get('statistics') or {}).get('pp'),
            'play_time':None if hidden else (user.get('statistics') or {}).get('play_time'),
            'top':top, 'favourite':None if not favourite else {
                'title':f"{favourite.get('artist','')} - {favourite.get('title','Beatmap')}"[:220],
                'id':str(favourite['id'])},
            **profiles.images.assets(osu,user), **profiles.assets(osu)}
