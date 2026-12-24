import importlib
import os
import posixpath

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
        self.folder = (folder or os.getenv('CLOUDINARY_MEDIA_FOLDER', 'isra_mobiles')).strip().strip('/')

    def _get_cloudinary(self):
        cloudinary = importlib.import_module('cloudinary')
        uploader = importlib.import_module('cloudinary.uploader')
        utils = importlib.import_module('cloudinary.utils')

        if self.cloud_name and self.api_key and self.api_secret:
            cloudinary.config(
                cloud_name=self.cloud_name,
                api_key=self.api_key,
                api_secret=self.api_secret,
                secure=True,
            )
        else:
            cloudinary.config(secure=True)

        return cloudinary, uploader, utils

    def _normalize_public_id(self, name):
        cleaned = str(name or '').replace('\\', '/').lstrip('/')
        stem, _ = posixpath.splitext(cleaned)
        if self.folder and not stem.startswith(f'{self.folder}/'):
            return f'{self.folder}/{stem}' if stem else self.folder
        return stem

    def _save(self, name, content):
        _, uploader, _ = self._get_cloudinary()
        public_id = self._normalize_public_id(name)

        if hasattr(content, 'seek'):
            content.seek(0)

        result = uploader.upload(
            content,
            public_id=public_id,
            resource_type='image',
            overwrite=False,
            unique_filename=True,
        )

        saved_id = result.get('public_id') or public_id
        fmt = result.get('format') or ''
        return f'{saved_id}.{fmt}' if fmt and not saved_id.endswith(f'.{fmt}') else saved_id

    def exists(self, name):
        # Always treat incoming upload names cleanly via unique_filename / UploadField naming.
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
