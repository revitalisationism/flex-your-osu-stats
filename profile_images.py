"""Optional Roblox-moderated image imports. Credentials stay on the backend."""
import asyncio
import io
import hashlib
import json
import os
import re
import time
from urllib.parse import urlsplit
import aiohttp


class ImageImportError(ValueError):
    """An intentionally public-safe diagnostic; never contains response bodies or keys."""


def prepare_image(content, kind, blur=False):
    from PIL import Image, ImageFilter
    Image.MAX_IMAGE_PIXELS = 16000000
    with Image.open(io.BytesIO(content)) as source:
        source.seek(0)
        source.thumbnail((1024, 512) if kind in ('banner', 'beatmap') else (256, 256))
        picture = source.convert('RGBA')
        if blur and kind == 'banner':
            picture = picture.filter(ImageFilter.GaussianBlur(radius=max(6, picture.width / 45)))
        output = io.BytesIO()
        picture.save(output, format='PNG')
        return output.getvalue()


def dominant_colour(content):
    """Return one colour only; never expose unapproved image pixels/layout."""
    from PIL import Image
    with Image.open(io.BytesIO(content)) as image:
        image = image.convert('RGB')
        image.thumbnail((64, 64))
        quantized = image.quantize(colors=8)
        _, index = max(quantized.getcolors(), key=lambda item: item[0])
        return quantized.getpalette()[index * 3:index * 3 + 3]


class ProfileImages:
    def __init__(self, service):
        self.service = service
        self.jobs = set()
        self.lock = asyncio.Lock()
        self.service.store.run('''CREATE TABLE IF NOT EXISTS profile_images (
            osu TEXT NOT NULL, kind TEXT NOT NULL, source TEXT NOT NULL,
            asset TEXT, operation TEXT, retry_after REAL NOT NULL, ready INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (osu, kind))''')
        columns = {r['name'] for r in self.service.store.run('PRAGMA table_info(profile_images)').fetchall()}
        for name, declaration in {'original_asset': 'TEXT', 'phase': "TEXT DEFAULT 'original'",
                                  'moderation': "TEXT DEFAULT 'Unknown'", 'variant': 'INTEGER DEFAULT 0', 'source_hash': 'TEXT', 'last_error': 'TEXT', 'colour': 'TEXT', 'panel_ink': 'TEXT'}.items():
            if name not in columns:
                self.service.store.run(f'ALTER TABLE profile_images ADD COLUMN {name} {declaration}')
        # Rebuild earlier unblurred/unverified imports, preserving account links.
        self.service.store.run("UPDATE profile_images SET asset=NULL, operation=NULL, ready=0, retry_after=0, variant=2 WHERE variant<>2")

    def configured(self):
        return bool(os.getenv('ROBLOX_ASSET_API_KEY') and os.getenv('ROBLOX_ASSET_CREATOR_ID'))

    def retry(self, osu):
        if osu not in self.jobs:
            self.service.store.run("UPDATE profile_images SET retry_after=0 WHERE osu=? AND moderation<>'Rejected'", (osu,))

    def diagnostic(self, osu):
        lines = ['Image upload configured: ' + ('yes' if self.configured() else 'no'),
                 'Import running/queued: ' + ('yes' if osu in self.jobs else 'no')]
        rows = {r['kind']: r for r in self.service.store.run('SELECT * FROM profile_images WHERE osu=?', (osu,)).fetchall()}
        for kind in ('avatar', 'banner'):
            row = rows.get(kind)
            if not row:
                lines.append(f'{kind}: no import recorded (profile not fetched or image URL unavailable).')
                continue
            delay = max(0, int(row['retry_after'] - time.time()))
            lines.append(f"{kind}: {row['moderation']}; phase={row['phase']}; asset={row['asset'] or 'none'}; retry in {delay}s")
            if row['last_error']:
                lines.append('Last error: ' + row['last_error'])
        return '\n'.join(lines)

    def assets(self, osu, user):
        rows = self.service.store.run('SELECT * FROM profile_images WHERE osu=?', (osu,)).fetchall()
        urls = {'avatar': user.get('avatar_url'), 'banner': (user.get('cover') or {}).get('url')}
        result = {row['kind'] + '_asset': row['asset'] for row in rows
                  if row['source'] == urls.get(row['kind']) and row['asset'] and row['ready']
                  and row['moderation'] == 'Approved'}
        if self.configured() and osu not in self.jobs:
            self.jobs.add(osu)
            task = asyncio.create_task(self.import_profile(osu, user))
            # Keep a strong reference and wait for cancellation at shutdown.
            self.service.image_tasks.add(task)
            task.add_done_callback(self.service.image_tasks.discard)
        return result

    def beatmap_assets(self, set_id):
        result = {'state': 'unavailable', 'colour': [65, 45, 85]}
        if type(set_id) is not int or set_id <= 0:
            return result
        key = f'beatmap:{set_id}'
        url = f'https://assets.ppy.sh/beatmaps/{set_id}/covers/cover@2x.jpg'
        row = self.service.store.run("SELECT * FROM profile_images WHERE osu=? AND kind='beatmap'", (key,)).fetchone()
        if row and row['source'] == url:
            if row['colour']:
                result['colour'] = json.loads(row['colour'])
            result['state'] = 'rejected' if row['moderation'] == 'Rejected' else 'pending'
            if row['ready'] and row['asset'] and row['moderation'] == 'Approved':
                result.update(state='approved', asset=row['asset'])
                if row['panel_ink']:
                    result['panel_ink'] = json.loads(row['panel_ink'])
                glass = self.service.store.run("SELECT * FROM profile_images WHERE osu=? AND kind='glass'", (key,)).fetchone()
                result['glass_pending'] = not glass or glass['moderation'] != 'Rejected'
                if glass and glass['source'] == url and glass['original_asset'] == row['asset'] and glass['ready'] and glass['moderation'] == 'Approved':
                    result.update(glass_asset=glass['asset'], panel_ink=json.loads(glass['panel_ink'] or '{}'), glass_pending=False)
        elif self.configured():
            result['state'] = 'pending'
        if self.configured() and key not in self.jobs:
            self.jobs.add(key)
            task = asyncio.create_task(self.import_beatmap(key, url))
            self.service.image_tasks.add(task)
            task.add_done_callback(self.service.image_tasks.discard)
        return result

    async def import_beatmap(self, key, url):
        try:
            async with self.lock:
                await self.import_one(key, 'beatmap', url)
                original = self.service.store.run("SELECT * FROM profile_images WHERE osu=? AND kind='beatmap'", (key,)).fetchone()
                if original and original['ready'] and original['moderation'] == 'Approved' and not original['panel_ink']:
                    # Only measure brightness; Roblox now renders the blur itself.
                    async with self.service.http.get(url, allow_redirects=False) as response:
                        if response.status != 200:
                            raise ImageImportError(f'Beatmap colour download returned HTTP {response.status}')
                        content = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            content.extend(chunk)
                            if len(content) > 5 * 1024 * 1024:
                                raise ImageImportError('Image exceeds the 5 MB limit')
                    normalized = await asyncio.to_thread(prepare_image, content, 'beatmap')
                    if hashlib.sha256(normalized).hexdigest() != original['source_hash']:
                        raise ImageImportError('Beatmap artwork changed; brightness measurement withheld')
                    from tv_glass import glass_image
                    _, inks = await asyncio.to_thread(glass_image, normalized)
                    self.service.store.run("UPDATE profile_images SET panel_ink=? WHERE osu=? AND kind='beatmap'", (json.dumps(inks), key))
        except Exception as exc:
            detail = str(exc) if isinstance(exc, ImageImportError) else type(exc).__name__
            self.service.store.run("UPDATE profile_images SET last_error=? WHERE osu=? AND kind='beatmap'", (detail, key))
            print(f'Beatmap image import failed: {key}, error={detail}', flush=True)
        finally:
            self.jobs.discard(key)

    async def import_profile(self, osu, user):
        try:
            async with self.lock:
                for kind, url in (('avatar', user.get('avatar_url')), ('banner', (user.get('cover') or {}).get('url'))):
                    try:
                        await self.import_one(osu, kind, url)
                    except Exception as exc:
                        # Failure leaves the existing approved image/fallback in place.
                        detail = str(exc) if isinstance(exc, ImageImportError) else type(exc).__name__
                        self.service.store.run('UPDATE profile_images SET last_error=? WHERE osu=? AND kind=?', (detail, osu, kind))
                        print(f'Profile image import failed: osu={osu}, kind={kind}, error={detail}', flush=True)
        finally:
            self.jobs.discard(osu)

    async def api(self, method, path, **kwargs):
        async with self.service.http.request(method, 'https://apis.roblox.com' + path,
                headers={'x-api-key': os.environ['ROBLOX_ASSET_API_KEY']}, allow_redirects=False, **kwargs) as response:
            if response.status not in (200, 201, 202):
                hint = ' Check Assets Read/Write permissions, key owner, creator ID and allowed IPs.' if response.status in (401, 403) else ''
                raise ImageImportError(f'Roblox {method} image API returned HTTP {response.status}.' + hint)
            return await response.json()

    async def import_one(self, osu, kind, url):
        parsed = urlsplit(url or '')
        if parsed.scheme != 'https' or parsed.hostname not in ('a.ppy.sh', 'assets.ppy.sh', 'osu.ppy.sh') or parsed.port not in (None, 443):
            return
        parent = None
        if kind == 'glass':
            parent = self.service.store.run("SELECT * FROM profile_images WHERE osu=? AND kind='beatmap'", (osu,)).fetchone()
            if not parent or parent['source'] != url or not parent['ready'] or parent['moderation'] != 'Approved':
                return
        row = self.service.store.run('SELECT * FROM profile_images WHERE osu=? AND kind=?', (osu, kind)).fetchone()
        now = time.time()
        if row and row['source'] == url and (row['retry_after'] > now or row['moderation'] == 'Rejected'):
            return
        if row and row['source'] == url and row['asset']:
            await self.check_moderation(osu, kind, row['asset'], row['phase'])
            return
        operation = row['operation'] if row and row['source'] == url else None
        phase = row['phase'] if row and row['source'] == url else 'original'
        original = row['original_asset'] if row and row['source'] == url else None
        source_hash = row['source_hash'] if row and row['source'] == url else None
        self.service.store.run('''INSERT OR REPLACE INTO profile_images
            (osu,kind,source,asset,operation,retry_after,ready,phase,original_asset,moderation,variant,source_hash,colour)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)''',
            (osu, kind, url, None, operation, now + 3600, 0, phase, original, 'Unknown', 2, source_hash,
             row['colour'] if row and row['source'] == url else None))
        if kind == 'glass' and row and row['source'] == url:
            self.service.store.run('UPDATE profile_images SET panel_ink=? WHERE osu=? AND kind=?', (row['panel_ink'], osu, kind))
        if not operation:
            async with self.service.http.get(url, allow_redirects=False) as response:
                if response.status != 200:
                    raise ImageImportError(f'osu image download returned HTTP {response.status}')
                content = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    content.extend(chunk)
                    if len(content) > 5 * 1024 * 1024:
                        raise ImageImportError('Image exceeds the 5 MB limit')
            normalized = await asyncio.to_thread(prepare_image, content, 'beatmap' if kind == 'glass' else kind)
            if kind == 'glass':
                if hashlib.sha256(normalized).hexdigest() != parent['source_hash']:
                    raise ImageImportError('Beatmap artwork changed; blurred derivative withheld')
                from tv_glass import glass_image
                normalized, inks = await asyncio.to_thread(glass_image, normalized)
                self.service.store.run('UPDATE profile_images SET panel_ink=?, original_asset=? WHERE osu=? AND kind=?',
                                       (json.dumps(inks), parent['asset'], osu, kind))
            if kind == 'beatmap':
                colour = await asyncio.to_thread(dominant_colour, normalized)
                self.service.store.run('UPDATE profile_images SET colour=? WHERE osu=? AND kind=?', (json.dumps(colour), osu, kind))
                from tv_glass import glass_image
                _, inks = await asyncio.to_thread(glass_image, normalized)
                self.service.store.run('UPDATE profile_images SET panel_ink=? WHERE osu=? AND kind=?', (json.dumps(inks), osu, kind))
            current_hash = hashlib.sha256(normalized).hexdigest()
            if phase == 'display':
                if current_hash != source_hash:
                    self.service.store.run("UPDATE profile_images SET phase='original', original_asset=NULL, source_hash=NULL, retry_after=0 WHERE osu=? AND kind=?", (osu, kind))
                    return
                # Do not create altered versions of images rejected by moderation.
                if await self.moderation(original) != 'Approved':
                    self.service.store.run("UPDATE profile_images SET moderation='Unknown', ready=0 WHERE osu=? AND kind=?", (osu, kind))
                    return
            png = await asyncio.to_thread(prepare_image, normalized, kind, True) if phase == 'display' else normalized
            self.service.store.run('UPDATE profile_images SET source_hash=? WHERE osu=? AND kind=?', (current_hash, osu, kind))
            creator_type = os.getenv('ROBLOX_ASSET_CREATOR_TYPE', 'userId')
            creator = os.environ['ROBLOX_ASSET_CREATOR_ID']
            if creator_type not in ('userId', 'groupId') or not creator.isdigit():
                raise ImageImportError('Invalid ROBLOX_ASSET_CREATOR_TYPE or ROBLOX_ASSET_CREATOR_ID')
            data = aiohttp.FormData()
            data.add_field('request', json.dumps({'assetType': 'Image', 'displayName': f'osu {osu} {kind}',
                'description': 'Linked osu profile image', 'creationContext': {'creator': {creator_type: creator}, 'expectedPrice': 0}}))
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
                self.service.store.run('UPDATE profile_images SET asset=?, operation=NULL WHERE osu=? AND kind=?', (asset, osu, kind))
                await self.check_moderation(osu, kind, asset, phase)
                return
            await asyncio.sleep(2)
        self.service.store.run('UPDATE profile_images SET retry_after=? WHERE osu=? AND kind=?', (time.time() + 60, osu, kind))

    async def moderation(self, asset):
        if not asset or not str(asset).isdigit():
            return 'Unknown'
        data = await self.api('GET', '/assets/v1/assets/' + str(asset))
        return (data.get('moderationResult') or {}).get('moderationState', 'Unknown')

    async def check_moderation(self, osu, kind, asset, phase):
        # A scheduled recheck does not revoke the last successful approval.
        # Keep it during network failures; an actual non-approved result hides it below.
        self.service.store.run("UPDATE profile_images SET last_error=NULL, retry_after=? WHERE osu=? AND kind=?",
                               (time.time() + 60, osu, kind))
        state = await self.moderation(asset)
        if kind == 'banner' and phase == 'display' and state == 'Approved':
            original = self.service.store.run('SELECT original_asset FROM profile_images WHERE osu=? AND kind=?', (osu, kind)).fetchone()['original_asset']
            state = await self.moderation(original)
        if state == 'Approved' and kind == 'banner' and phase == 'original':
            # The original never goes to game clients; next pass uploads the blurred version.
            self.service.store.run("UPDATE profile_images SET original_asset=?, asset=NULL, phase='display', moderation='Reviewing', retry_after=0 WHERE osu=? AND kind=?",
                                   (asset, osu, kind))
            return
        self.service.store.run('UPDATE profile_images SET ready=?, moderation=?, retry_after=? WHERE osu=? AND kind=?',
                               (int(state == 'Approved'), state, time.time() + (600 if state == 'Approved' else 60), osu, kind))
