import importlib
import io
import os
import posixpath
import re
import uuid
from urllib.parse import quote, unquote, urlsplit

from django.core.files.storage import Storage
from django.utils.deconstruct import deconstructible


@deconstructible
class CloudinaryMediaStorage(Storage):
    """Django 5.2+ compatible media storage backed by the official Cloudinary SDK."""

    def __init__(self, cloudinary_url='', cloud_name='', api_key='', api_secret='', folder=''):
        self.cloudinary_url = cloudinary_url or os.getenv('CLOUDINARY_URL', '').strip()
        self.cloud_name = cloud_name or os.getenv('CLOUDINARY_CLOUD_NAME', '').strip()
        self.api_key = api_key or os.getenv('CLOUDINARY_API_KEY', '').strip()
        self.api_secret = api_secret or os.getenv('CLOUDINARY_API_SECRET', '').strip()
        self.folder = (
            folder or os.getenv('CLOUDINARY_MEDIA_FOLDER', 'isra_mobiles')
        ).strip().strip('/')

    def _resolve_credentials(self):
        if self.cloud_name and self.api_key and self.api_secret:
            return self.cloud_name, self.api_key, self.api_secret

        raw_url = (self.cloudinary_url or os.getenv('CLOUDINARY_URL', '')).strip()
        # Handle accidental surrounding quotes and/or leading "CLOUDINARY_URL=" pasted in hosting UIs
        raw_url = raw_url.strip('\'"').strip()
        if raw_url.upper().startswith('CLOUDINARY_URL='):
            raw_url = raw_url[len('CLOUDINARY_URL='):].strip()
        raw_url = raw_url.strip('\'"').strip()

        if raw_url:
            parsed = urlsplit(raw_url)
            cloud_name = (parsed.hostname or '').strip()
            api_key = unquote(parsed.username or '').strip()
            api_secret = unquote(parsed.password or '').strip()
            if cloud_name and api_key and api_secret:
                return cloud_name, api_key, api_secret

        raise ValueError(
            'Cloudinary credentials are incomplete. Check CLOUDINARY_URL '
            '(cloudinary://API_KEY:API_SECRET@CLOUD_NAME) or CLOUDINARY_CLOUD_NAME/KEY/SECRET.'
        )

    def _get_cloudinary(self):
        cloud_name, api_key, api_secret = self._resolve_credentials()

        # Ensure os.environ['CLOUDINARY_URL'] is cleanly formatted before cloudinary imports
        if 'CLOUDINARY_URL' in os.environ:
            os.environ['CLOUDINARY_URL'] = (
                f'cloudinary://{quote(api_key, safe="")}:{quote(api_secret, safe="")}@{cloud_name}'
            )

        cloudinary = importlib.import_module('cloudinary')
        uploader = importlib.import_module('cloudinary.uploader')
        utils = importlib.import_module('cloudinary.utils')

        cloudinary.config(
            cloud_name=cloud_name,
            api_key=api_key,
            api_secret=api_secret,
            secure=True,
        )
        return cloudinary, uploader, utils

    def _normalize_public_id(self, name):
        cleaned = str(name or '').replace('\\', '/').lstrip('/')
        stem, _ = posixpath.splitext(cleaned)
        dir_part, file_stem = posixpath.split(stem)

        safe_dir = re.sub(r'[^a-zA-Z0-9/_-]+', '-', dir_part).strip('-/')
        safe_file = re.sub(r'[^a-zA-Z0-9_-]+', '-', file_stem).strip('-_') or 'image'
        safe_file = safe_file[:36]
        unique_file = f'{safe_file}_{uuid.uuid4().hex[:6]}'

        parts = [p for p in (self.folder, safe_dir, unique_file) if p]
        public_id = '/'.join(parts)
        return public_id[:88]

    def _read_upload_bytes(self, content):
        if hasattr(content, 'closed') and content.closed and hasattr(content, 'open'):
            content.open('rb')
        if hasattr(content, 'seek'):
            content.seek(0)
        data = content.read()
        if isinstance(data, str):
            data = data.encode('utf-8')
        return data

    def _save(self, name, content):
        _, uploader, _ = self._get_cloudinary()
        public_id = self._normalize_public_id(name)
        file_bytes = self._read_upload_bytes(content)

        # Cloudinary Python SDK requires BytesIO streams to have a `.name` attribute
        stream = io.BytesIO(file_bytes)
        stream.name = posixpath.basename(str(name or '').replace('\\', '/')) or 'upload.webp'

        result = uploader.upload(
            stream,
            public_id=public_id,
            resource_type='image',
            overwrite=True,
            unique_filename=False,
        )

        saved_id = result.get('public_id') or public_id
        fmt = (result.get('format') or '').strip()
        stored_name = (
            f'{saved_id}.{fmt}' if fmt and not saved_id.endswith(f'.{fmt}') else saved_id
        )
        return stored_name[:100]

    def exists(self, name):
        return False

    def url(self, name):
        value = str(name or '').strip()
        if not value:
            return ''
        if value.startswith('http://') or value.startswith('https://'):
            return value

        _, _, utils = self._get_cloudinary()
        url, _ = utils.cloudinary_url(
            value,
            secure=True,
            resource_type='image',
        )
        return url

    def delete(self, name):
        cleaned = str(name or '').replace('\\', '/').lstrip('/')
        if not cleaned:
            return
        stem, _ = posixpath.splitext(cleaned)
        _, uploader, _ = self._get_cloudinary()
        uploader.destroy(stem, resource_type='image')

    def size(self, name):
        return 0
