import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path

from providers import APIError, Telegram, YouTube


CHANNEL_ID = re.compile(r'UC[A-Za-z0-9_-]{22}')
CHANNEL_SLUG = re.compile(r'[a-z][a-z0-9-]{0,47}')
DIGEST = re.compile(r'[0-9a-f]{64}')
MAX_SIZE = 256 * 1024**3
LOG = logging.getLogger(__name__)
LABELS = {
    'queued': 'YouTube yüklemesi bekliyor', 'pending': 'Özel · karar bekliyor',
    'confirm_delete': 'Kalıcı silme için son onay bekleniyor',
    'publish': 'Yayınlama bekliyor', 'delete': 'Silme bekliyor',
    'published': 'Herkese açık', 'deleted': 'YouTube’dan silindi',
    'attention': 'Studio kontrolü gerekiyor',
}


@dataclass(frozen=True)
class Channel:
    label: str
    channel_id: str
    refresh_token: str


@dataclass(frozen=True)
class Settings:
    telegram_token: str
    telegram_user: int
    upload_token: str
    client_id: str
    client_secret: str
    channels: dict[str, Channel]
    max_bytes: int

    @classmethod
    def from_env(cls):
        try:
            channels = {}
            for slug, entry in json.loads(os.environ['CHANNELS_JSON']).items():
                channel = Channel(**entry)
                if (not CHANNEL_SLUG.fullmatch(slug) or not CHANNEL_ID.fullmatch(channel.channel_id)
                        or not channel.refresh_token or not 1 <= len(channel.label) <= 120):
                    raise ValueError
                channels[slug] = channel
            settings = cls(os.environ['TELEGRAM_BOT_TOKEN'], int(os.environ['TELEGRAM_USER_ID']),
                           os.environ['UPLOAD_API_TOKEN'], os.environ['GOOGLE_CLIENT_ID'],
                           os.environ['GOOGLE_CLIENT_SECRET'], channels,
                           int(os.environ.get('MAX_UPLOAD_BYTES', 2 * 1024**3)))
            if (not channels or len({ch.channel_id for ch in channels.values()}) != len(channels)
                    or settings.telegram_user <= 0 or not 1 <= settings.max_bytes <= MAX_SIZE
                    or len(settings.upload_token) < 32 or not settings.client_id or not settings.client_secret
                    or not re.fullmatch(r'\d+:[A-Za-z0-9_-]+', settings.telegram_token)):
                raise ValueError
            return settings
        except (KeyError, ValueError, TypeError, AttributeError):
            raise RuntimeError('Ortam değişkenleri geçersiz. Kurulum belgesindeki değerleri kontrol edin.') from None


class Store:
    def __init__(self, folder):
        self.folder = folder
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        with self.db() as db:
            db.execute('PRAGMA journal_mode = WAL')
            db.execute('''CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, channel_id TEXT NOT NULL, label TEXT NOT NULL, metadata TEXT NOT NULL,
                button_id TEXT NOT NULL UNIQUE, state TEXT NOT NULL DEFAULT 'queued', video_id TEXT,
                session TEXT, error TEXT, retry_at REAL NOT NULL DEFAULT 0, tries INTEGER NOT NULL DEFAULT 0,
                notify INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL)''')

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.folder / 'jobs.sqlite3', timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def path(self, job_id):
        return self.folder / (job_id + '.mp4')

    def get(self, job_id):
        with self.db() as db:
            return db.execute('SELECT * FROM jobs WHERE id = ?', (job_id,)).fetchone()

    def for_button(self, button_id):
        with self.db() as db:
            return db.execute('SELECT * FROM jobs WHERE button_id = ?', (button_id,)).fetchone()

    def add(self, job_id, channel, metadata):
        with self.db() as db:
            db.execute('''INSERT INTO jobs (id, channel_id, label, metadata, button_id, created)
                       VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING''',
                       (job_id, channel.channel_id, channel.label, metadata, secrets.token_hex(12), time.time()))

    def next_job(self):
        with self.db() as db:
            return db.execute('''SELECT * FROM jobs WHERE state IN ('queued', 'publish', 'delete') AND retry_at <= ?
                              ORDER BY state = 'queued', created LIMIT 1''', (time.time(),)).fetchone()

    def pending(self):
        with self.db() as db:
            return db.execute('''SELECT * FROM jobs WHERE state IN ('pending','confirm_delete','attention')
                              ORDER BY created LIMIT 10''').fetchall()

    def notifications(self):
        with self.db() as db:
            return db.execute('SELECT * FROM jobs WHERE notify = 1 ORDER BY created LIMIT 5').fetchall()

    def notified(self, job):
        with self.db() as db:
            db.execute('UPDATE jobs SET notify = 0 WHERE id = ? AND state = ? AND error IS ?',
                       (job['id'], job['state'], job['error']))

    def transition(self, job, state, *, error=None, video=None, notify=False):
        with self.db() as db:
            return db.execute('''UPDATE jobs SET state = ?, error = ?, tries = 0, retry_at = 0, notify = ?,
                              video_id = COALESCE(?, video_id), session = NULL WHERE id = ? AND state = ?''',
                              (state, error, notify, video, job['id'], job['state'])).rowcount == 1

    def session(self, job_id, url):
        with self.db() as db:
            db.execute('UPDATE jobs SET session = ? WHERE id = ?', (url, job_id))

    def defer(self, job, error):
        delay = min(1800, 15 * 2 ** min(job['tries'], 7))
        with self.db() as db:
            db.execute('UPDATE jobs SET error = ?, retry_at = ?, tries = tries + 1 WHERE id = ?',
                       (error, time.time() + delay, job['id']))


def validate_metadata(raw, settings):
    item = json.loads(raw)
    fields = {'channel', 'channel_id', 'title', 'description', 'category', 'made_for_kids', 'synthetic', 'size', 'sha256'}
    if not isinstance(item, dict) or item.keys() != fields:
        raise ValueError('Yükleme bilgileri eksik veya geçersiz.')
    for key in ('title', 'description', 'category', 'sha256', 'channel', 'channel_id'):
        if not isinstance(item[key], str):
            raise ValueError('Yükleme bilgileri geçersiz.')
    channel = settings.channels.get(item['channel'])
    if channel is None or channel.channel_id != item['channel_id']:
        raise ValueError('Kanal takma adı ve YouTube kanal kimliği eşleşmiyor.')
    if (not 1 <= len(item['title'].strip()) <= 100 or len(item['title']) > 100
            or '\n' in item['title'] or '\r' in item['title']
            or len(item['description'].encode()) > 5000 or re.search(r'[<>]', item['title'] + item['description'])
            or not re.fullmatch(r'[1-9]\d{0,2}', item['category']) or not DIGEST.fullmatch(item['sha256'])
            or type(item['made_for_kids']) is not bool or type(item['synthetic']) is not bool
            or type(item['size']) is not int or not 1 <= item['size'] <= settings.max_bytes):
        raise ValueError('Başlık, açıklama, kategori, işaretler veya dosya boyutu geçersiz.')
    return item, channel


class App:
    def __init__(self, settings: Settings | None, store):
        self.settings = settings
        self.store = store
        self.ingest_slots = threading.BoundedSemaphore(2)

    def __call__(self, env, respond):
        code, result = self.route(env)
        body = json.dumps(result, ensure_ascii=False).encode()
        respond(f'{code} {HTTPStatus(code).phrase}', [('Content-Type', 'application/json; charset=utf-8'),
                ('Content-Length', str(len(body))), ('Cache-Control', 'no-store')])
        return [body]

    def route(self, env):
        path = env['PATH_INFO']
        method = env['REQUEST_METHOD']
        if method == 'GET' and path == '/healthz':
            return 200, {'ok': True, 'mode': 'setup'} if self.settings is None else {'ok': True}
        job_id = path.removeprefix('/v1/jobs/')
        if path == job_id or not DIGEST.fullmatch(job_id):
            return 404, {'error': 'Adres bulunamadı.'}
        if self.settings is None:
            return 503, {'error': 'Bot kurulum modunda. Yükleme kapalı.'}
        auth = env.get('HTTP_AUTHORIZATION', '').encode()
        if not hmac.compare_digest(auth, ('Bearer ' + self.settings.upload_token).encode()):
            return 401, {'error': 'Yükleme anahtarı geçersiz.'}
        if method not in ('GET', 'PUT'):
            return 405, {'error': 'GET veya PUT kullanın.'}
        job = self.store.get(job_id)
        if job:
            return 200, self.details(job)
        if method == 'GET':
            return 404, {'error': 'İş bulunamadı.'}
        if not self.ingest_slots.acquire(blocking=False):
            return 503, {'error': 'Yükleme yuvaları dolu. Aynı komutu yeniden çalıştırın.'}
        try:
            return self.ingest(job_id, env)
        finally:
            self.ingest_slots.release()

    def ingest(self, job_id, env):
        try:
            header = env.get('HTTP_X_UPLOAD_METADATA', '')
            if len(header) > 8192:
                raise ValueError('Yükleme bilgileri çok uzun.')
            raw = base64.b64decode(header, altchars=b'-_', validate=True)
            if hashlib.sha256(raw).hexdigest() != job_id:
                raise ValueError('Yükleme kimliği doğrulanamadı.')
            metadata, channel = validate_metadata(raw, self.settings)
            if int(env.get('CONTENT_LENGTH') or 0) != metadata['size']:
                raise ValueError('Dosya boyutu eşleşmiyor.')
            self.save_media(job_id, metadata, env['wsgi.input'])
            self.store.add(job_id, channel, raw.decode())
        except (ValueError, TypeError, UnicodeError) as error:
            return 400, {'error': f'Yükleme reddedildi. {error}'}
        except OSError:
            return 503, {'error': 'Dosya alınamadı. Disk alanını ve bağlantıyı kontrol edin.'}
        job = self.store.get(job_id)
        if job['state'] != 'queued' and job['video_id']:
            self.store.path(job_id).unlink(missing_ok=True)
        return 202, self.details(job)

    def save_media(self, job_id, metadata, stream):
        remaining = metadata['size']
        digest = hashlib.sha256()
        fd, temp = tempfile.mkstemp(prefix=job_id + '-', suffix='.part', dir=self.store.folder)
        try:
            with os.fdopen(fd, 'wb') as target:
                while remaining:
                    chunk = stream.read(min(remaining, 1024**2))
                    if not chunk:
                        raise ValueError('Dosya aktarımı yarıda kesildi.')
                    target.write(chunk)
                    digest.update(chunk)
                    remaining -= len(chunk)
                if not hmac.compare_digest(digest.hexdigest(), metadata['sha256']):
                    raise ValueError('Dosya özeti eşleşmiyor.')
                target.flush()
                os.fsync(target.fileno())
            os.replace(temp, self.store.path(job_id))
        finally:
            Path(temp).unlink(missing_ok=True)

    @staticmethod
    def details(job):
        return {key: job[key] for key in ('id', 'channel_id', 'state', 'video_id', 'error')}


def work_once(settings, store, youtube):
    job = store.next_job()
    if not job:
        return False
    path = store.path(job['id'])
    state = job['state']
    try:
        channel = settings.channels.get(json.loads(job['metadata'])['channel'])
        if not channel or channel.channel_id != job['channel_id']:
            raise APIError('Bu işin YouTube kanalı yapılandırmada değişmiş.')
        if state == 'queued':
            if not path.is_file():
                raise APIError('Kuyruktaki MP4 dosyası bulunamadı.')
            video = youtube.upload(channel, job, path, lambda url: store.session(job['id'], url))
            store.transition(job, 'pending', video=video, notify=True)
            path.unlink(missing_ok=True)
        else:
            youtube.decide(channel, job, state)
            store.transition(job, 'published' if state == 'publish' else 'deleted', notify=True)
    except APIError as error:
        LOG.warning('İş %s · %s', job['id'][:12], error)
        if error.retry:
            store.defer(job, str(error))
        else:
            store.transition(job, 'attention' if state == 'queued' else 'pending', error=str(error), notify=True)
    return True


def review_message(job):
    item = json.loads(job['metadata'])
    text = f"{job['label']} · {job['channel_id']}\n{item['title']}\n{LABELS[job['state']]}"
    if job['video_id'] and job['state'] != 'deleted':
        text += f"\nhttps://youtu.be/{job['video_id']}"
    if job['error']:
        text += '\n' + job['error']
    buttons = []
    if job['state'] == 'pending':
        text += '\nİzlemek için yetkili YouTube hesabıyla giriş yapın.'
        buttons = [('Onayla ve herkese aç', 'p'), ('Reddet', 'd')]
    elif job['state'] == 'confirm_delete':
        text += '\nOnaylarsanız bu video YouTube’dan kalıcı olarak silinir.'
        buttons = [('Kalıcı olarak sil', 'x'), ('Vazgeç', 'c')]
    return {'text': text, 'link_preview_options': {'is_disabled': True}, 'reply_markup': {'inline_keyboard': [
        [{'text': label, 'callback_data': f"{action}:{job['button_id']}"} for label, action in buttons]
    ] if buttons else []}}


def handle_callback(settings, store, telegram, callback):
    query = {'callback_query_id': callback['id']}
    message = callback.get('message', {})
    chat = message.get('chat', {})

    def answer(text):
        try:
            telegram.call('answerCallbackQuery', {**query, 'text': text})
        except APIError:
            pass  # A Telegram callback can expire before an update is replayed.

    if (callback.get('from', {}).get('id') != settings.telegram_user or chat.get('type') != 'private'
            or chat.get('id') != settings.telegram_user):
        answer('Bu işlem için yetkiniz yok.')
        return
    action, _, button_id = callback.get('data', '').partition(':')
    transitions = {'p': ('pending', 'publish'), 'd': ('pending', 'confirm_delete'),
                   'x': ('confirm_delete', 'delete'), 'c': ('confirm_delete', 'pending')}
    job = store.for_button(button_id)
    if not job or action not in transitions or job['state'] != transitions[action][0]:
        answer('Bu işlem artık geçerli değil. /pending ile güncel durumu açın.')
        return
    new_state = transitions[action][1]
    if not store.transition(job, new_state, notify=(new_state in ('confirm_delete', 'pending'))):
        answer('İşin durumu değişti. /pending ile güncel durumu açın.')
        return
    answer(LABELS[new_state])
    current = store.get(job['id'])
    try:
        telegram.call('editMessageText', {'chat_id': settings.telegram_user, 'message_id': message['message_id'],
                                         **review_message(current)})
        if current['state'] == new_state:
            store.notified(current)
    except APIError:
        pass  # Pending/confirmation and final results are also delivered by the outbox.


def telegram_loop(settings, store):
    telegram = Telegram(settings.telegram_token)
    offset = None
    notify_after = 0
    while True:
        try:
            if time.monotonic() >= notify_after:
                for job in store.notifications():
                    try:
                        telegram.call('sendMessage', {'chat_id': settings.telegram_user, **review_message(job)})
                        store.notified(job)
                    except APIError as error:
                        LOG.warning('%s Telegram bildirim kuyruğu tekrar denenecek.', error)
                        notify_after = time.monotonic() + 30
                        break
            query = {'timeout': 8, 'allowed_updates': ['callback_query', 'message']}
            if offset is not None:
                query['offset'] = offset
            for update in telegram.call('getUpdates', query) or []:
                if 'callback_query' in update:
                    handle_callback(settings, store, telegram, update['callback_query'])
                message = update.get('message', {})
                chat = message.get('chat', {})
                if chat.get('type') == 'private' and chat.get('id') == settings.telegram_user:
                    command = message.get('text', '').split(maxsplit=1)
                    if command and command[0] in ('/start', '/pending'):
                        jobs = store.pending() if command[0] == '/pending' else []
                        if jobs:
                            for job in jobs:
                                telegram.call('sendMessage', {'chat_id': settings.telegram_user, **review_message(job)})
                                store.notified(job)
                        else:
                            reply = ('Bekleyen ilk 10 kararı görmek için /pending yazın.' if command[0] == '/start'
                                     else 'Karar veya Studio kontrolü bekleyen video yok.')
                            telegram.call('sendMessage', {'chat_id': settings.telegram_user, 'text': reply})
                offset = update['update_id'] + 1
        except (APIError, sqlite3.Error) as error:
            LOG.warning('Telegram döngüsü tekrar denenecek (%s).', type(error).__name__)
            time.sleep(5)


def run_worker(settings, store):
    # A replacement container can serve HTTP while waiting for the old worker's SQLite lock.
    with sqlite3.connect(store.folder / 'worker-lock.sqlite3', timeout=2) as lock:
        while True:
            try:
                lock.execute('BEGIN EXCLUSIVE')
                break
            except sqlite3.OperationalError:
                time.sleep(2)
        threading.Thread(target=telegram_loop, args=(settings, store), daemon=True).start()
        youtube = YouTube(settings.client_id, settings.client_secret)
        while True:
            try:
                if not work_once(settings, store, youtube):
                    time.sleep(2)
            except (OSError, sqlite3.Error) as error:
                LOG.warning('YouTube kuyruğu tekrar denenecek (%s).', type(error).__name__)
                time.sleep(10)


def create_app():
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format='%(levelname)s %(message)s')
    settings = None if os.environ.get('SETUP_MODE') == '1' else Settings.from_env()
    store = Store(Path(os.environ.get('DATA_DIR', '/data')))
    if settings is None:
        LOG.info('Kurulum modu etkin. YouTube ve Telegram işlemleri kapalı.')
        return App(settings, store)
    threading.Thread(target=run_worker, args=(settings, store), daemon=True).start()
    return App(settings, store)
