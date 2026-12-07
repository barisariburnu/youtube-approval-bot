import argparse
import base64
import getpass
import hashlib
import http.client
import json
import os
import stat
from pathlib import Path
from urllib.parse import urlsplit

from approval import CHANNEL_ID, CHANNEL_SLUG, DIGEST, LABELS, MAX_SIZE, Channel, Settings, validate_metadata


def endpoint(value):
    url = urlsplit(value)
    if (url.scheme != 'https' or not url.hostname or url.username or url.password
            or url.path not in ('', '/') or url.query or url.fragment):
        raise ValueError('Yükleme adresi yalnızca HTTPS ve alan adı içermeli.')
    return url


def call(url, token, method, job_id, body=None, metadata=None, size=None):
    headers = {'Authorization': 'Bearer ' + token}
    if metadata is not None:
        headers.update({'Content-Type': 'video/mp4', 'Content-Length': str(size),
                        'X-Upload-Metadata': base64.urlsafe_b64encode(metadata).decode()})
    client = http.client.HTTPSConnection(url.hostname, url.port, timeout=120)
    try:
        client.request(method, '/v1/jobs/' + job_id, body=body, headers=headers)
        response = client.getresponse()
        try:
            result = json.loads(response.read(64 * 1024))
        except (ValueError, UnicodeError):
            result = {}
        return response.status, result
    finally:
        client.close()


def submit(args, url, token):
    if args.file.suffix.lower() != '.mp4' or not args.file.is_file():
        raise ValueError('Mevcut bir MP4 dosyası seçin.')
    if not CHANNEL_SLUG.fullmatch(args.channel) or not CHANNEL_ID.fullmatch(args.channel_id):
        raise ValueError('Kanal takma adı veya UC ile başlayan kanal kimliği geçersiz.')
    description = args.description_file.read_text(encoding='utf-8-sig') if args.description_file else ''
    with args.file.open('rb') as media:
        info = os.fstat(media.fileno())
        if not stat.S_ISREG(info.st_mode) or not 1 <= info.st_size <= MAX_SIZE:
            raise ValueError('MP4 dosya boyutu geçersiz.')
        item = {'channel': args.channel, 'channel_id': args.channel_id, 'title': args.title,
                'description': description, 'category': args.category, 'made_for_kids': args.audience == 'kids',
                'synthetic': args.synthetic, 'size': info.st_size, 'sha256': hashlib.file_digest(media, 'sha256').hexdigest()}
        metadata = json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
        validate_metadata(metadata, Settings('', 0, '', '', '', {args.channel: Channel('', args.channel_id, '')}, MAX_SIZE))
        job_id = hashlib.sha256(metadata).hexdigest()
        code, result = call(url, token, 'GET', job_id)
        if code != 404:
            return code, result
        print(f'Özel YouTube yüklemesi · {args.channel} ({args.channel_id}) · {args.title}\n{args.file}', flush=True)
        print('Bu yüklemeyi başlatarak içeriğin YouTube Hizmet Şartları ve Topluluk Kuralları’na uygun olduğunu '
              'onaylarsınız. https://www.youtube.com/t/terms', flush=True)
        if not args.confirm_upload and input('Bu dosyayı bu kanala özel olarak yüklemek için EVET yazın: ').strip() != 'EVET':
            raise ValueError('Yükleme iptal edildi.')
        media.seek(0)
        print(f'İş kimliği {job_id}', flush=True)
        return call(url, token, 'PUT', job_id, body=media, metadata=metadata, size=info.st_size)


def main():
    parser = argparse.ArgumentParser(description='MP4 dosyasını YouTube’da özel inceleme kuyruğuna gönderir.')
    parser.add_argument('--url', default=os.environ.get('UPLOAD_API_URL'), help='Coolify uygulamasının HTTPS adresi')
    sub = parser.add_subparsers(dest='command', required=True)
    upload = sub.add_parser('submit', help='Bir MP4 dosyasını kuyruğa ekle')
    upload.add_argument('file', type=Path)
    upload.add_argument('--channel', required=True)
    upload.add_argument('--channel-id', required=True)
    upload.add_argument('--title', required=True)
    upload.add_argument('--description-file', type=Path)
    upload.add_argument('--category', default='22')
    upload.add_argument('--audience', required=True, choices=['general', 'kids'])
    upload.add_argument('--synthetic', action='store_true', help='YouTube’un açıklama istediği sentetik içerik varsa işaretle')
    upload.add_argument('--confirm-upload', action='store_true', help='Özel yüklemeyi ve YouTube kurallarına uygunluğu açıkça onayla')
    status = sub.add_parser('status', help='Bir işin durumunu sorgula')
    status.add_argument('job_id')
    args = parser.parse_args()
    try:
        if not args.url:
            raise ValueError('--url veya UPLOAD_API_URL gerekli.')
        url = endpoint(args.url)
        if args.command == 'status' and not DIGEST.fullmatch(args.job_id):
            raise ValueError('İş kimliği geçersiz.')
        token = os.environ.get('UPLOAD_API_TOKEN') or getpass.getpass('Yükleme API anahtarı: ')
        if args.command == 'submit':
            code, result = submit(args, url, token)
        else:
            code, result = call(url, token, 'GET', args.job_id)
        if code not in (200, 202):
            raise ValueError(result.get('error', f'Yükleme servisi HTTP {code} döndürdü.'))
        print(f"{LABELS[result['state']]}\nİş kimliği {result['id']}")
        if result['video_id'] and result['state'] != 'deleted':
            print('https://youtu.be/' + result['video_id'])
        if result['error']:
            print(result['error'])
    except ValueError as error:
        parser.exit(1, f'{error}\n')
    except (OSError, EOFError, http.client.HTTPException):
        parser.exit(1, 'Dosya veya bağlantı hatası. Sorunu giderip aynı komutu yeniden çalıştırın.\n')


if __name__ == '__main__':
    main()
