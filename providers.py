import json
import re
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


API = 'https://www.googleapis.com/youtube/v3'
UPLOAD = 'https://www.googleapis.com/upload/youtube/v3/videos'
TOKEN = 'https://oauth2.googleapis.com/token'
SCOPE = 'https://www.googleapis.com/auth/youtube.force-ssl'
VIDEO_ID = re.compile(r'[A-Za-z0-9_-]{11}')
CHUNK_SIZE = 8 * 1024 * 1024


class APIError(Exception):
    def __init__(self, label, status=0, retry=False):
        super().__init__(label)
        self.status = status
        self.retry = retry


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def request(method, url, *, payload=None, data=None, headers=None, timeout=45):
    headers = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        headers['Content-Type'] = 'application/json'
    req = Request(url, data=data, headers=headers, method=method)
    try:
        try:
            response = build_opener(NoRedirect()).open(req, timeout=timeout)
        except HTTPError as error:
            response = error
        with response:
            code = response.code
            raw = response.read(2 * 1024 * 1024)
            try:
                body = json.loads(raw) if raw else {}
            except (ValueError, UnicodeError):
                body = {}
            return code, response.headers, body
    except (URLError, OSError, HTTPException):
        raise APIError('Ağ bağlantısı kesildi.', retry=True) from None


def google_token(**values):
    status, _, body = request('POST', TOKEN, data=urlencode(values).encode(),
                              headers={'Content-Type': 'application/x-www-form-urlencoded'})
    if status == 200 and body.get('access_token'):
        return body
    raise APIError(f'Google OAuth erişimi başarısız (HTTP {status}).', status,
                   status == 429 or status >= 500)


def channel_ids(token):
    _, _, body = YouTube.api(token, 'GET', API + '/channels?part=id&mine=true')
    return [channel['id'] for channel in body.get('items', [])]


class YouTube:
    def __init__(self, client_id, client_secret):
        self.client_id = client_id
        self.client_secret = client_secret

    def verified_token(self, channel):
        body = google_token(client_id=self.client_id, client_secret=self.client_secret,
                            refresh_token=channel.refresh_token, grant_type='refresh_token')
        access_token = body['access_token']
        if channel_ids(access_token) != [channel.channel_id]:
            raise APIError('Google yetkisi yapılandırılan YouTube kanalıyla eşleşmiyor.')
        return access_token

    @staticmethod
    def api(token, method, url, *, payload=None, data=None, headers=None):
        headers = dict(headers or {})
        headers['Authorization'] = 'Bearer ' + token
        code, response_headers, body = request(method, url, payload=payload, data=data, headers=headers)
        if code in (200, 201, 204, 308):
            return code, response_headers, body
        details = body.get('error', {}) if isinstance(body, dict) else {}
        if not isinstance(details, dict):
            details = {}
        reasons = {item.get('reason') for item in details.get('errors', [])}
        retryable = code in (408, 429) or code >= 500 or bool(reasons & {'rateLimitExceeded', 'userRateLimitExceeded'})
        if reasons & {'quotaExceeded', 'dailyLimitExceeded', 'uploadLimitExceeded'}:
            raise APIError('YouTube kota veya yükleme sınırına ulaşıldı (otomatik olarak yeniden denenecek).',
                           code, retry=True)
        safe_reason = next((reason for reason in sorted(filter(None, reasons))
                            if re.fullmatch(r'[A-Za-z][A-Za-z0-9]{0,50}', reason)), '')
        label = f'YouTube işlemi başarısız (HTTP {code}' + (f', {safe_reason}' if safe_reason else '') + ').'
        raise APIError(label, code, retryable)

    def upload(self, channel, job, path, save_session, *, privacy='private'):
        token = self.verified_token(channel)
        item = json.loads(job['metadata'])
        size = item['size']
        session = job['session']
        offset = 0
        if session:
            self.validate_session(session)
            response = self.upload_part(token, session, size, None, b'')
            if response[0] != 308:
                return self.uploaded_id(channel, response[2], privacy=privacy)
            offset = self.next_offset(response[1], size)
        else:
            _, headers, _ = self.api(token, 'POST', UPLOAD + '?uploadType=resumable&part=snippet,status&notifySubscribers=true',
                                     payload={'snippet': {'title': item['title'], 'description': item['description'],
                                                          'categoryId': item['category']},
                                              'status': {'privacyStatus': privacy,
                                                         'selfDeclaredMadeForKids': item['made_for_kids'],
                                                         'containsSyntheticMedia': item['synthetic']}},
                                     headers={'X-Upload-Content-Type': 'video/mp4', 'X-Upload-Content-Length': str(size)})
            session = headers.get('Location', '')
            self.validate_session(session)
            save_session(session)

        with path.open('rb') as media:
            while offset < size:
                media.seek(offset)
                data = media.read(min(CHUNK_SIZE, size - offset))
                if not data:
                    raise APIError('Sunucudaki yükleme dosyası eksik.')
                code, headers, result = self.upload_part(token, session, size, offset, data)
                if code != 308:
                    return self.uploaded_id(channel, result, privacy=privacy)
                next_offset = self.next_offset(headers, size)
                if next_offset <= offset:
                    raise APIError('YouTube yükleme ilerlemesi doğrulanamadı.', retry=True)
                offset = next_offset
        raise APIError('YouTube yükleme sonucunu doğrulamadı.', retry=True)

    def upload_part(self, token, session, size, offset, data):
        byte_range = f'bytes */{size}' if offset is None else f'bytes {offset}-{offset + len(data) - 1}/{size}'
        try:
            return self.api(token, 'PUT', session, headers={'Content-Range': byte_range, 'Content-Type': 'video/mp4'}, data=data)
        except APIError as error:
            if error.status in (404, 410):
                raise APIError('YouTube yükleme oturumu sona erdi. Yeni yüklemeden önce Studio’da videoyu kontrol edin.') from None
            if error.status == 401:
                raise APIError(str(error), retry=True) from None
            raise

    @staticmethod
    def validate_session(session):
        url = urlsplit(session)
        if url.scheme != 'https' or url.netloc not in {'www.googleapis.com', 'youtube.googleapis.com'}:
            raise APIError('YouTube yükleme adresi doğrulanamadı.')

    @staticmethod
    def next_offset(headers, size):
        value = headers.get('Range')
        match = re.fullmatch(r'bytes=0-(\d+)', value or '')
        if value is None:
            return 0
        if match and int(match[1]) + 1 < size:
            return int(match[1]) + 1
        raise APIError('YouTube yükleme aralığı doğrulanamadı.', retry=True)

    @staticmethod
    def uploaded_id(channel, result, *, privacy='private'):
        video_id = result.get('id', '')
        if (not VIDEO_ID.fullmatch(video_id) or result.get('snippet', {}).get('channelId') != channel.channel_id
                or result.get('status', {}).get('privacyStatus') != privacy):
            raise APIError('Yükleme sonucu, kanal ve istenen görünürlük bilgisiyle birlikte doğrulanamadı. Studio’yu kontrol edin.')
        return video_id

    def decide(self, channel, job, action):
        token = self.verified_token(channel)
        video_id = job['video_id']
        url = API + '/videos'
        _, _, result = self.api(token, 'GET', url + '?' + urlencode({'id': video_id, 'part': 'snippet,status'}))
        items = result.get('items', [])
        if not items and action == 'delete':
            return  # The owner token can no longer see a previously verified video.
        if len(items) != 1 or items[0]['snippet']['channelId'] != channel.channel_id:
            raise APIError('Video ve kanal eşleşmesi doğrulanamadı.')
        status = items[0]['status']
        if action == 'publish' and status['privacyStatus'] == 'public':
            return
        if status['privacyStatus'] != 'private' or status.get('publishAt'):
            raise APIError('Video Studio’da değiştirilmiş veya zamanlanmış. Durumunu Studio’dan kontrol edin.')
        if action == 'delete':
            try:
                self.api(token, 'DELETE', url + '?' + urlencode({'id': video_id}))
            except APIError as error:
                if error.status != 404:
                    raise
            return
        writable = {'license', 'embeddable', 'publicStatsViewable', 'selfDeclaredMadeForKids', 'containsSyntheticMedia'}
        update = {key: value for key, value in status.items() if key in writable}
        metadata = json.loads(job['metadata'])
        update.setdefault('selfDeclaredMadeForKids', metadata['made_for_kids'])
        update.setdefault('containsSyntheticMedia', metadata['synthetic'])
        update['privacyStatus'] = 'public'
        _, _, result = self.api(token, 'PUT', url + '?part=status', payload={'id': video_id, 'status': update})
        if result.get('status', {}).get('privacyStatus') != 'public':
            raise APIError('YouTube herkese açık görünürlüğü henüz doğrulamadı.', retry=True)


class Telegram:
    def __init__(self, token):
        self.base = 'https://api.telegram.org/bot' + token + '/'

    def call(self, method, payload):
        status, _, body = request('POST', self.base + method, payload=payload, timeout=20)
        if status == 200 and body.get('ok'):
            return body.get('result')
        raise APIError(f'Telegram işlemi başarısız (HTTP {status}).', status, status in (408, 429) or status >= 500)
