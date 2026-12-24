from types import SimpleNamespace
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.test import SimpleTestCase
from rest_framework.test import APIClient

from core.storage import CloudinaryMediaStorage


class HealthCheckTests(SimpleTestCase):
    def test_health_endpoint_returns_ok_without_authentication(self):
        client = APIClient()
        response = client.get('/api/health/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'success')


class CloudinaryMediaStorageTests(SimpleTestCase):
    def test_save_and_url_use_cloudinary_sdk(self):
        storage = CloudinaryMediaStorage(
            cloud_name='demo-cloud',
            api_key='key',
            api_secret='secret',
            folder='isra_mobiles',
        )

        mock_cloudinary = SimpleNamespace(config=lambda **kwargs: None)
        uploaded_calls = []

        def fake_upload(content, **kwargs):
            uploaded_calls.append(kwargs)
            return {
                'public_id': 'isra_mobiles/products/iphone_17_abc',
                'format': 'webp',
            }

        mock_uploader = SimpleNamespace(
            upload=fake_upload,
            destroy=lambda *args, **kwargs: None,
        )
        mock_utils = SimpleNamespace(
            cloudinary_url=lambda name, **kwargs: (
                f'https://res.cloudinary.com/demo-cloud/image/upload/{name}',
                kwargs,
            )
        )

        def fake_import(name):
            return {
                'cloudinary': mock_cloudinary,
                'cloudinary.uploader': mock_uploader,
                'cloudinary.utils': mock_utils,
            }[name]

        with patch('core.storage.importlib.import_module', side_effect=fake_import):
            saved_name = storage._save('products/iphone_17.webp', ContentFile(b'bytes'))
            url = storage.url(saved_name)

        self.assertEqual(saved_name, 'isra_mobiles/products/iphone_17_abc.webp')
        self.assertEqual(
            url,
            'https://res.cloudinary.com/demo-cloud/image/upload/isra_mobiles/products/iphone_17_abc.webp',
        )
        self.assertEqual(uploaded_calls[0]['public_id'], 'isra_mobiles/products/iphone_17')
        self.assertEqual(storage.url('https://cdn.example.com/already-full.webp'), 'https://cdn.example.com/already-full.webp')
