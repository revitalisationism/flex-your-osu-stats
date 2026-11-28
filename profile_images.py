"""Optional Roblox-moderated image imports. Credentials stay on the backend."""
import asyncio
import io
import json
import os
import re
import time
from urllib.parse import urlsplit
import aiohttp


class ProfileImages:
    def __init__(self, service):
        self.service = service
        self.jobs = set()
        self.lock = asyncio.Lock()
        self.service.store.run('''CREATE TABLE IF NOT EXISTS profile_images (
            osu TEXT NOT NULL, kind TEXT NOT NULL, source TEXT NOT NULL,
            asset TEXT, operation TEXT, retry_after REAL NOT NULL, ready INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (osu, kind))''')

    def configured(self):
        return bool(os.getenv('ROBLOX_ASSET_API_KEY') and os.getenv('ROBLOX_ASSET_CREATOR_ID'))

    def assets(self, osu, user):
        rows = self.service.store.run('SELECT * FROM profile_images WHERE osu=?', (osu,)).fetchall()
        result = {row['kind'] + '_asset': row['asset'] for row in rows if row['asset']}
        if self.configured() and osu not in self.jobs:
            self.jobs.add(osu)
            task = asyncio.create_task(self.import_profile(osu, user))
            # Keep a strong reference and wait for cancellation at shutdown.
            self.service.image_tasks.add(task)
            task.add_done_callback(self.service.image_tasks.discard)
        return result

    async def import_profile(self, osu, user):
        try:
            async with self.lock:
                for kind, url in (('avatar', user.get('avatar_url')), ('banner', (user.get('cover') or {}).get('url'))):
                    try:
                        await self.import_one(osu, kind, url)
                    except Exception:
                        # Failure leaves the existing approved image/fallback in place.
                        print(f'Profile image import pending/failed: osu={osu}, kind={kind}')
        finally:
            self.jobs.discard(osu)

    async def api(self, method, path, **kwargs):
        async with self.service.http.request(method, 'https://apis.roblox.com' + path,
                headers={'x-api-key': os.environ['ROBLOX_ASSET_API_KEY']}, allow_redirects=False, **kwargs) as response:
            if response.status not in (200, 201, 202):
                raise ValueError(f'Roblox image API returned {response.status}')
            return await response.json()

    async def import_one(self, osu, kind, url):
        parsed = urlsplit(url or '')
        if parsed.scheme != 'https' or parsed.hostname not in ('a.ppy.sh', 'assets.ppy.sh', 'osu.ppy.sh') or parsed.port not in (None, 443):
            return
        row = self.service.store.run('SELECT * FROM profile_images WHERE osu=? AND kind=?', (osu, kind)).fetchone()
        now = time.time()
        if row and (row['retry_after'] > now or (row['source'] == url and row['ready'])):
            return
        operation = row['operation'] if row and row['source'] == url else None
        previous = row['asset'] if row else None
        self.service.store.run('INSERT OR REPLACE INTO profile_images VALUES (?,?,?,?,?,?,?)',
            (osu, kind, url, previous, operation, now + 3600, 0))
        if not operation:
            async with self.service.http.get(url, allow_redirects=False) as response:
                if response.status != 200:
                    raise ValueError('Image download failed')
                content = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    content.extend(chunk)
                    if len(content) > 5 * 1024 * 1024:
                        raise ValueError('Image is too large')
            def normalize():
                from PIL import Image
                Image.MAX_IMAGE_PIXELS = 16000000
                with Image.open(io.BytesIO(content)) as source:
                    source.seek(0)
                    source.thumbnail((1024, 512) if kind == 'banner' else (256, 256))
                    output = io.BytesIO()
                    source.convert('RGBA').save(output, format='PNG')
                    return output.getvalue()
            png = await asyncio.to_thread(normalize)
            creator_type = os.getenv('ROBLOX_ASSET_CREATOR_TYPE', 'userId')
            creator = os.environ['ROBLOX_ASSET_CREATOR_ID']
            if creator_type not in ('userId', 'groupId') or not creator.isdigit():
                raise ValueError('Invalid asset creator')
            data = aiohttp.FormData()
            data.add_field('request', json.dumps({'assetType': 'Image', 'displayName': f'osu {osu} {kind}',
                'description': 'Linked osu profile image', 'creationContext': {'creator': {creator_type: creator}}}))
            data.add_field('fileContent', png, filename=kind + '.png', content_type='image/png')
            result = await self.api('POST', '/assets/v1/assets', data=data)
            operation = result['path']
            if not re.fullmatch(r'operations/[A-Za-z0-9_-]+', operation):
                raise ValueError('Invalid operation path')
            self.service.store.run('UPDATE profile_images SET operation=? WHERE osu=? AND kind=?', (operation, osu, kind))
        if not re.fullmatch(r'operations/[A-Za-z0-9_-]+', operation):
            raise ValueError('Invalid stored operation')
        # Poll in this background task; stats requests never wait for moderation/upload.
        for _ in range(10):
            result = await self.api('GET', '/assets/v1/' + operation)
            if result.get('done'):
                asset = str((result.get('response') or {}).get('assetId', ''))
                if not asset.isdigit():
                    raise ValueError('Image operation failed')
                self.service.store.run('UPDATE profile_images SET asset=?, operation=NULL, ready=1, retry_after=? WHERE osu=? AND kind=?',
                                       (asset, now + 86400, osu, kind))
                return
            await asyncio.sleep(2)
        self.service.store.run('UPDATE profile_images SET retry_after=? WHERE osu=? AND kind=?', (time.time() + 60, osu, kind))
