import io
from types import SimpleNamespace
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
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
    def test_save_passes_bytes_sanitizes_long_names_and_handles_url_prefix(self):
        storage = CloudinaryMediaStorage(
            cloudinary_url='"CLOUDINARY_URL=cloudinary://key123:sec%40456@demo-cloud"',
            folder='isra_mobiles',
        )

        config_calls = []
        uploaded_payloads = []
        uploaded_kwargs = []

        mock_cloudinary = SimpleNamespace(
            config=lambda **kwargs: config_calls.append(kwargs)
        )

        def fake_upload(payload, **kwargs):
            uploaded_payloads.append((payload, payload.read() if hasattr(payload, 'read') else payload, getattr(payload, 'name', None)))
            uploaded_kwargs.append(kwargs)
            return {
                'public_id': kwargs['public_id'],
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

        long_name = 'products/' + ('very long whatsapp image name (final copy) ' * 3) + '.webp'
        uploaded = SimpleUploadedFile('photo.webp', b'webp-binary-data', content_type='image/webp')

        with patch('core.storage.importlib.import_module', side_effect=fake_import):
            saved_name = storage._save(long_name, uploaded)
            url = storage.url(saved_name)

        self.assertEqual(config_calls[0]['cloud_name'], 'demo-cloud')
        self.assertEqual(config_calls[0]['api_key'], 'key123')
        self.assertEqual(config_calls[0]['api_secret'], 'sec@456')
        stream_obj, stream_bytes, stream_name = uploaded_payloads[0]
        self.assertIsInstance(stream_obj, io.BytesIO)
        self.assertTrue(bool(stream_name))
        self.assertEqual(stream_bytes, b'webp-binary-data')
        self.assertLessEqual(len(saved_name), 100)
        self.assertTrue(saved_name.startswith('isra_mobiles/products/'))
        self.assertTrue(saved_name.endswith('.webp'))
        self.assertTrue(url.startswith('https://res.cloudinary.com/demo-cloud/image/upload/'))
        self.assertEqual(
            storage.url('https://cdn.example.com/already-full.webp'),
            'https://cdn.example.com/already-full.webp',
        )
