import argparse
import base64
import getpass
import hashlib
import hmac
import json
import os
import secrets
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from approval import CHANNEL_ID, CHANNEL_SLUG
from providers import APIError, SCOPE, Telegram, channel_ids, google_token


def request_code(client_id, verifier, scope=SCOPE):
    state = secrets.token_urlsafe(24)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
    result = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            uri = urlsplit(self.path)
            values = parse_qs(uri.query)
            if uri.path != '/' or not hmac.compare_digest(values.get('state', [''])[0], state):
                self.send_error(400, 'Invalid OAuth callback')
                return
            result['code'] = values.get('code', [''])[0]
            self.send_response(200)
            self.send_header('Content-Type', 'text/plain; charset=utf-8')
            self.end_headers()
            self.wfile.write('Tarayıcıyı kapatıp terminale dönün.'.encode())

    with HTTPServer(('127.0.0.1', 0), Callback) as server:
        server.timeout = 2
        redirect = f'http://127.0.0.1:{server.server_port}/'
        url = 'https://accounts.google.com/o/oauth2/v2/auth?' + urlencode({
            'client_id': client_id, 'redirect_uri': redirect, 'response_type': 'code', 'scope': scope,
            'access_type': 'offline', 'prompt': 'select_account consent', 'code_challenge': challenge,
            'code_challenge_method': 'S256', 'state': state,
        })
        print('Google ekranında bu uygulama için yetki vereceğiniz YouTube kanalını seçin.')
        if not webbrowser.open(url):
            print(url)
        deadline = time.monotonic() + 300
        while 'code' not in result and time.monotonic() < deadline:
            server.handle_request()
    if not result.get('code'):
        raise ValueError('Google yetkilendirmesi tamamlanmadı.')
    return result['code'], redirect


def authorize(args):
    if not CHANNEL_SLUG.fullmatch(args.channel) or not CHANNEL_ID.fullmatch(args.channel_id) or not 1 <= len(args.label) <= 120:
        raise ValueError('Kanal takma adı, YouTube kimliği veya görünen ad geçersiz.')
    client = json.loads(args.client.read_text(encoding='utf-8-sig')).get('installed')
    if not client:
        raise ValueError('Google Cloud’dan Desktop app türünde OAuth JSON dosyası indirin.')
    channels = json.loads(args.output.read_text(encoding='utf-8-sig')) if args.output.exists() else {}
    if any(key != args.channel and item['channel_id'] == args.channel_id for key, item in channels.items()):
        raise ValueError('Bu YouTube kimliği başka bir takma adla kayıtlı.')
    if args.channel in channels and channels[args.channel]['channel_id'] != args.channel_id:
        raise ValueError('Mevcut bir takma adı başka bir YouTube kanalına atayamazsınız.')
    print(f'Yetkilendirilecek kanal {args.label} ({args.channel_id})')
    verifier = secrets.token_urlsafe(48)
    code, redirect = request_code(client['client_id'], verifier)
    tokens = google_token(client_id=client['client_id'], client_secret=client['client_secret'], code=code,
                          redirect_uri=redirect, grant_type='authorization_code', code_verifier=verifier)
    if channel_ids(tokens['access_token']) != [args.channel_id]:
        raise ValueError('Seçilen Google yetkisi istenen YouTube kanalına ait değil.')
    if not tokens.get('refresh_token'):
        raise ValueError('Google yenileme anahtarı dönmedi. Kanalı seçip yeniden yetki verin.')
    channels[args.channel] = {'label': args.label, 'channel_id': args.channel_id, 'refresh_token': tokens['refresh_token']}
    temp = args.output.with_name(args.output.name + '.' + secrets.token_hex(6) + '.tmp')
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w', encoding='utf-8') as output:
            json.dump(channels, output, ensure_ascii=False, separators=(',', ':'))
        temp.replace(args.output)
    finally:
        temp.unlink(missing_ok=True)
    print('Kanal doğrulandı. Çıktıyı yalnızca Coolify çalışma zamanı gizli değişkeni CHANNELS_JSON olarak girin.')


def telegram_id():
    token = getpass.getpass('Yeni BotFather anahtarı: ')
    telegram = Telegram(token)
    me = telegram.call('getMe', {})
    print(f"Telegram’da @{me['username']} botuna özel konuşmada şimdi /start gönderin.")
    input('Gönderdikten sonra Enter’a basın. ')
    updates = telegram.call('getUpdates', {'limit': 100, 'allowed_updates': ['message']})
    user_ids = {}
    for update in updates:
        message = update.get('message', {})
        sender = message.get('from', {})
        chat = message.get('chat', {})
        if chat.get('type') == 'private' and message.get('text') == '/start' and chat.get('id') == sender.get('id'):
            user_ids[sender['id']] = sender.get('username', 'kullanıcı adı yok')
    if not user_ids:
        raise ValueError('Özel /start mesajı bulunamadı. Yardımcıyı bot konteyneri çalışmadan önce kullanın.')
    for user_id, name in user_ids.items():
        print(f'{name} · TELEGRAM_USER_ID={user_id}')


def main():
    parser = argparse.ArgumentParser(description='YouTube ve Telegram erişimini yerel olarak hazırlar.')
    sub = parser.add_subparsers(dest='command', required=True)
    youtube = sub.add_parser('youtube')
    youtube.add_argument('--client', type=Path, required=True)
    youtube.add_argument('--channel', required=True)
    youtube.add_argument('--channel-id', required=True)
    youtube.add_argument('--label', required=True)
    youtube.add_argument('--output', type=Path, required=True)
    sub.add_parser('telegram-id')
    args = parser.parse_args()
    try:
        if args.command == 'youtube':
            authorize(args)
        else:
            telegram_id()
    except APIError as error:
        parser.exit(1, f'{error}\n')
    except ValueError as error:
        parser.exit(1, f'{error}\n')
    except (OSError, KeyError, TypeError, AttributeError, EOFError):
        parser.exit(1, 'Kurulum girdileri okunamadı veya yazılamadı.\n')


if __name__ == '__main__':
    main()
