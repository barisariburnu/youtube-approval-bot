import base64
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from approval import App, Channel, Settings, Store, create_app, handle_callback, work_once
from providers import APIError, YouTube


class FakeYouTube:
    def __init__(self):
        self.calls = []

    def upload(self, channel, job, path, save_session):
        self.calls.append(('upload', channel.channel_id, path.read_bytes()))
        save_session('https://youtube.googleapis.com/session')
        return 'abcdefghijk'

    def decide(self, channel, job, action):
        self.calls.append((action, channel.channel_id, job['video_id']))


class FakeTelegram:
    def __init__(self):
        self.calls = []

    def call(self, method, payload):
        self.calls.append((method, payload))


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.channel = Channel('Kanal B', 'UC' + 'b' * 22, 'example-refresh-token')
        self.settings = Settings('bot-token', 42, 'test-key', 'client', 'secret',
                                 {'kanal-b': self.channel}, 1024)
        self.store = Store(Path(self.tmp.name))
        self.app = App(self.settings, self.store)
        self.youtube = FakeYouTube()
        self.telegram = FakeTelegram()
        self.media = b'test-media'
        self.metadata = dict(channel='kanal-b', channel_id=self.channel.channel_id,
                             title='Deneme', description='Açıklama', category='22',
                             made_for_kids=False, synthetic=False, size=len(self.media),
                             sha256=hashlib.sha256(self.media).hexdigest())
        self.update_key()

    def update_key(self):
        self.raw = json.dumps(self.metadata).encode()
        self.job_id = hashlib.sha256(self.raw).hexdigest()

    def request(self, media=None, token='test-key', method='PUT'):
        headers = {}
        body = self.media if media is None else media
        response, = self.app({
            'REQUEST_METHOD': method, 'PATH_INFO': '/v1/jobs/' + self.job_id,
            'CONTENT_LENGTH': str(len(body)), 'wsgi.input': io.BytesIO(body),
            'HTTP_AUTHORIZATION': 'Bearer ' + token,
            'HTTP_X_UPLOAD_METADATA': base64.urlsafe_b64encode(self.raw).decode(),
        }, lambda status, _: headers.update(status=status))
        return int(headers['status'].split()[0]), json.loads(response)

    def callback(self, action, user=42, chat=42, kind='private'):
        job = self.store.get(self.job_id)
        handle_callback(self.settings, self.store, self.telegram, {
            'id': 'query', 'from': {'id': user}, 'data': action + ':' + job['button_id'],
            'message': {'message_id': 15, 'chat': {'id': chat, 'type': kind}},
        })

    def ready(self):
        self.assertEqual(self.request()[0], 202)
        work_once(self.settings, self.store, self.youtube)
        self.assertEqual(self.store.get(self.job_id)['state'], 'pending')

    def test_ingest_checks_token_digest_and_channel(self):
        self.assertEqual(self.request(token='wrong')[0], 401)
        self.assertEqual(self.request(media=b'test-xxxxx')[0], 400)
        self.metadata['channel_id'] = 'UC' + 'a' * 22
        self.update_key()
        self.assertEqual(self.request()[0], 400)
        self.assertIsNone(self.store.get(self.job_id))

    def test_approval_is_authorized_and_idempotent_across_restart(self):
        self.ready()
        self.assertEqual(self.request()[0], 200)
        self.store = Store(Path(self.tmp.name))
        self.callback('p', user=900)
        self.callback('p', chat=-42, kind='group')
        work_once(self.settings, self.store, self.youtube)
        self.assertEqual(len(self.youtube.calls), 1)
        self.callback('p')
        self.callback('p')
        work_once(self.settings, self.store, self.youtube)
        self.assertEqual(self.store.get(self.job_id)['state'], 'published')
        self.assertEqual([call[0] for call in self.youtube.calls], ['upload', 'publish'])

    def test_rejection_requires_confirmation(self):
        self.ready()
        self.callback('d')
        work_once(self.settings, self.store, self.youtube)
        self.assertEqual(len(self.youtube.calls), 1)
        self.callback('x')
        self.callback('p')
        self.callback('x')
        work_once(self.settings, self.store, self.youtube)
        self.assertEqual(self.store.get(self.job_id)['state'], 'deleted')
        self.assertEqual([call[0] for call in self.youtube.calls], ['upload', 'delete'])

    def test_setup_mode_starts_without_credentials_or_workers(self):
        with patch.dict(os.environ, {'SETUP_MODE': '1', 'DATA_DIR': self.tmp.name}, clear=True), \
                patch('approval.threading.Thread') as thread:
            app = create_app()
        thread.assert_not_called()
        self.assertEqual(app.route({'REQUEST_METHOD': 'GET', 'PATH_INFO': '/healthz'}), (200, {'ok': True, 'mode': 'setup'}))
        code, _ = app.route({'REQUEST_METHOD': 'PUT', 'PATH_INFO': '/v1/jobs/' + self.job_id})
        self.assertEqual(code, 503)


class ProviderTests(unittest.TestCase):
    def test_resumable_initiation_is_private(self):
        youtube = YouTube('client', 'secret')
        recorded = []

        def api(token, method, url, *, payload=None, data=None, headers=None):
            recorded.append((method, payload, headers))
            if method == 'POST':
                return 200, {'Location': 'https://youtube.googleapis.com/upload?upload_id=test'}, {}
            return 201, {}, {'id': 'abcdefghijk', 'status': {'privacyStatus': 'private'},
                             'snippet': {'channelId': 'UC' + 'b' * 22}}

        youtube.api = api
        youtube.verified_token = lambda channel: 'access-token'
        channel = Channel('Kanal', 'UC' + 'b' * 22, 'refresh-token')
        metadata = dict(title='Deneme', description='', category='22', made_for_kids=False,
                        synthetic=False, size=3)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'video.mp4'
            path.write_bytes(b'mp4')
            result = youtube.upload(channel, {'metadata': json.dumps(metadata), 'session': None},
                                    path, lambda url: self.assertIn('upload_id=', url))
        self.assertEqual(result, 'abcdefghijk')
        self.assertEqual(recorded[0][1]['status']['privacyStatus'], 'private')
        self.assertEqual(recorded[1][2]['Content-Range'], 'bytes 0-2/3')

    def test_resumes_from_acknowledged_byte(self):
        youtube = YouTube('client', 'secret')
        channel = Channel('Kanal', 'UC' + 'b' * 22, 'refresh-token')
        session = 'https://www.googleapis.com/upload/youtube/v3/videos?upload_id=example'
        youtube.verified_token = lambda channel: 'access-token'
        ranges = []

        def api(token, method, url, *, headers, data):
            self.assertEqual((method, url), ('PUT', session))
            ranges.append((headers['Content-Range'], data))
            if len(ranges) == 1:
                return 308, {'Range': 'bytes=0-2'}, {}
            return 201, {}, {'id': 'abcdefghijk', 'status': {'privacyStatus': 'private'},
                             'snippet': {'channelId': channel.channel_id}}

        youtube.api = api
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / 'video.mp4'
            path.write_bytes(b'foobar')
            youtube.upload(channel, {'metadata': '{"size":6}', 'session': session}, path,
                           lambda _: self.fail('Must reuse the stored session'))
        self.assertEqual(ranges, [('bytes */6', b''), ('bytes 3-5/6', b'bar')])

    def test_publish_keeps_flags_and_delete_refuses_a_public_video(self):
        youtube = YouTube('client', 'secret')
        channel = Channel('Kanal', 'UC' + 'b' * 22, 'refresh-token')
        youtube.verified_token = lambda channel: 'access-token'
        status = {'privacyStatus': 'private', 'selfDeclaredMadeForKids': False, 'containsSyntheticMedia': True,
                  'embeddable': True, 'publicStatsViewable': True, 'license': 'youtube'}
        updates = []

        def api(token, method, url, *, payload=None):
            if method == 'GET':
                return 200, {}, {'items': [{'snippet': {'channelId': channel.channel_id}, 'status': status}]}
            self.assertEqual(method, 'PUT')
            updates.append(payload['status'])
            return 200, {}, payload

        youtube.api = api
        job = {'video_id': 'abcdefghijk', 'metadata': '{"made_for_kids":false,"synthetic":true}'}
        youtube.decide(channel, job, 'publish')
        self.assertEqual(updates, [{**status, 'privacyStatus': 'public'}])
        status['privacyStatus'] = 'public'
        with self.assertRaises(APIError):
            youtube.decide(channel, job, 'delete')
        self.assertEqual(len(updates), 1)
