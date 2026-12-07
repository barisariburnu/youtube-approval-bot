# YouTube Approval Bot

Yerel bir MP4’ü seçtiğiniz YouTube kanalına **Özel** (`private`) olarak yükleyin. Bot, video bağlantısını ve kanal kimliğini yetkili Telegram hesabına özel mesajla gönderir. **Onayla ve herkese aç** videoyu `public` yapar. **Reddet → Kalıcı olarak sil** videoyu YouTube’dan siler. **Vazgeç** videoyu karar kuyruğuna döndürür. Bot, YouTube’un bildirdiği sonucu Telegram’da gösterir.

Özel bağlantıyı, kanalınıza erişebilen Google hesabıyla açın. İkinci bir izleyici gerekiyorsa erişimi YouTube Studio’dan paylaşın. Telegram’da bağlantının gelmesi, YouTube’un video işlemesini tamamladığı anlamına gelmez. [YouTube özel video erişimi](https://support.google.com/youtube/answer/77272?hl=tr)

## 1. Telegram ve Google erişimi

1. BotFather’da bot için yeni bir anahtar alın. Eldeki anahtar paylaşılmışsa `/revoke` ile iptal edin. Yerelde Python 3.11 veya üstüyle `python setup_access.py telegram-id` çalıştırın. Yardımcının gösterdiği bota kendi Telegram hesabınızdan özel `/start` gönderin ve çıkan kimliklerden kendi hesabınızı seçin. Bu işlemi konteyneri başlatmadan önce yapın. Daha önce webhook ile kullanılan bir botu taşıyorsanız Bot API’de mevcut webhook’u kaldırın. [Telegram Bot API](https://core.telegram.org/bots/api#getupdates)
2. Google Cloud’da tek bir projede **YouTube Data API v3**’ü etkinleştirin. OAuth izin ekranını ve **Desktop app** türünde OAuth istemcisini hazırlayın. İstemci JSON dosyasını deponun dışında saklayın. `External / Testing` durumunda YouTube yetkisinin yenileme anahtarı yedi gün içinde sona erer. Uzun süreli kullanım için Google’ın uygulamanıza gösterdiği yayın ve doğrulama adımlarını izleyin. [Masaüstü uygulaması OAuth](https://developers.google.com/identity/protocols/oauth2/native-app) · [Yenileme anahtarı süresi](https://developers.google.com/identity/protocols/oauth2#expiration)
3. Her kanal için komutu ayrı çalıştırın. Kendinize ait takma adı, YouTube’un `UC…` kimliğini ve görünen adı girin. Açılan Google ekranında o kanalı seçin. Komut yetkiyi YouTube kanal kimliğiyle karşılaştırır ve doğrulanan kanalları aynı çıktı dosyasına ekler. [YouTube kanal kimliğini bulma](https://support.google.com/youtube/answer/3250431?hl=tr)

```powershell
python .\setup_access.py youtube `
  --client "$env:USERPROFILE\youtube-oauth\client_secret.json" `
  --output "$env:USERPROFILE\youtube-oauth\channels.local.json" `
  --channel 'ornek-kanal' --channel-id 'UCxxxxxxxxxxxxxxxxxxxxxx' --label 'Örnek Kanal'
```

`youtube-oauth` klasörünü önceden oluşturun. Aynı Google Cloud istemcisiyle diğer kanalları eklemek için komutu kendi kanal bilgileriyle tekrarlayın. Kanal yetkisi, uygulamanın yükleme, görünürlük ve silme işlemleri için `youtube.force-ssl` kapsamını kullanır. [YouTube Data API yetkileri](https://developers.google.com/youtube/v3/docs/videos/update#authorization)

## 2. Coolify kurulumu ve push ile otomatik dağıtım

1. Coolify’da **Kişisel → production → + New → Public Repository** seçin. Botun GitHub klon adresini girip `main` dalı, `Dockerfile` build pack ve `/` base directory seçin. **Ports Exposes** `8080`, sağlık kontrolü `GET /healthz` olsun. Uygulamaya geçerli TLS sertifikalı bir HTTPS alan adı verin. MP4 boyut sınırını ve aktarım zaman aşımını kullandığınız proxy’de de karşılayın. [Coolify Dockerfile kurulumu](https://coolify.io/docs/applications/builds/dockerfile)
2. **Persistent Storage** altında `/data` hedefine bir **named volume** ekleyin. Konteyner `10001:10001` kullanıcısıyla çalışır. Mevcut bir birim ya da bind mount kullanıyorsanız bu kimliğe yazma izni verin. Uygulamayı tek replika çalıştırın ve yeniden dağıtımlarda aynı birimi koruyun. SQLite kuyruğu ve tamamlanmamış MP4’ler burada tutulur.
3. Aşağıdaki değerleri Coolify **Environment Variables** ekranına çalışma zamanı değişkenleri olarak girin. Gizli değerleri GitHub’a, build argümanlarına veya `.env.example` dosyasına yazmayın.

| Değişken | Değer |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | BotFather’dan alınan yeni anahtar |
| `TELEGRAM_USER_ID` | Özel mesajı alacak tek yetkili Telegram kullanıcı kimliği |
| `UPLOAD_API_TOKEN` | En az 32 karakterlik rastgele anahtar. Örneğin `python -c "import secrets; print(secrets.token_urlsafe(32))"` ile üretin. |
| `GOOGLE_CLIENT_ID` | Masaüstü OAuth JSON dosyasındaki `installed.client_id` |
| `GOOGLE_CLIENT_SECRET` | Aynı dosyadaki `installed.client_secret` |
| `CHANNELS_JSON` | Yetkilendirme yardımcısının oluşturduğu JSON dosyasının tek satırlık içeriği. Coolify’da değeri **Literal** olarak saklayın. |
| `MAX_UPLOAD_BYTES` | İsteğe bağlı. Varsayılan 2 GiB (`2147483648`). |

İlk dağıtımı anahtarları girmeden sınamak için geçici olarak `SETUP_MODE=1` ekleyebilirsiniz. Bu modda `/healthz` yanıtı `{"ok":true,"mode":"setup"}` olur ve bot yükleme kabul etmez. Canlıya geçerken gerçek çalışma zamanı değişkenlerini girin, `SETUP_MODE` değerini `0` yapın ve yeniden dağıtın. Coolify’da ayrı sağlık kontrolü kullanıyorsanız **Container command** için `python /app/healthcheck.py` girin.

4. Coolify uygulamasında **Advanced → Deployment → Auto deploy → Deploy on push (webhooks)** seçeneğini açın. **Webhooks → Manual Git Webhooks → GitHub** bölümünde bir webhook sırrı üretip kaydedin ve GitHub için gösterilen URL’yi kopyalayın. GitHub deposunda **Settings → Webhooks → Add webhook** ekranına bu URL’yi ve aynı sırrı girin. **Content type** `application/json`, **SSL verification** açık, olay seçimi **Just the push event** olmalı. [Coolify GitHub webhook ayarları](https://coolify.io/docs/applications/deployments/manual-webhooks)
5. İlk dağıtımı başlatın, uygulamanın `/healthz` yanıtını ve dağıtım günlüğünü kontrol edin. Daha sonra `main` dalına push geldiğinde GitHub’daki **Recent deliveries** bölümünden teslimatı ve Coolify’da o commit için başlatılan Docker build’i doğrulayın. GitHub Actions aynı commit için testleri ve ayrı bir Docker build kontrolünü çalıştırır. Canlı dağıtımı Coolify webhook’u başlatır.

Uygulama, Telegram güncellemelerini long polling ile alır. HTTPS alan adı yerel MP4 yükleyicisinin erişimi içindir. Uygulama `/healthz` dışındaki iş uçlarında yalnızca `UPLOAD_API_TOKEN` ile istek kabul eder.

## 3. Bir MP4’ü özel incelemeye gönderme

Üretim klasörünüzden aşağıdaki komutu çalıştırın. Komut, dosya ve hedef kanalı gösterir ve aktarım için `EVET` bekler. `--audience` için `kids` veya `general` girin. Gerekirse `--description-file` ile UTF-8 açıklama dosyası ekleyin. YouTube’un açıklanmasını istediği yapay veya değiştirilmiş içerikler için `--synthetic` kullanın.

```powershell
$env:UPLOAD_API_URL = 'https://video-bot.example.org'
python .\youtube-approval-bot\upload.py submit '.\channels\ornek-kanal\episodes\bolum\video.mp4' `
  --channel 'ornek-kanal' --channel-id 'UCxxxxxxxxxxxxxxxxxxxxxx' `
  --title 'Video başlığı' --audience general
```

Komut anahtarı ekrana yazmadan sorar. Otomasyon için aynı anahtarı işlemin `UPLOAD_API_TOKEN` ortam değişkenine bir gizli değer olarak verin ve yalnızca içeriği ve hedefi onayladığınızda `--confirm-upload` ekleyin. Kanalı değiştirmek için ilgili `--channel` ve `--channel-id` çiftini kullanın.

```powershell
python .\youtube-approval-bot\upload.py status '<iş kimliği>'
```

Bir ağ hatasından sonra aynı dosya ve seçeneklerle komutu yeniden çalıştırın. Bot özeti aynı olan işi yeniden oluşturmadan durumunu döndürür. YouTube’a yarım kalan yükleme, geçerli yükleme oturumundan sürer. YouTube oturumu kaybolursa bot işi durdurur ve Studio kontrolü ister. Yeni bir yükleme başlatmadan önce aynı videonun Studio’da oluşup oluşmadığını kontrol edin. Telegram’da `/pending` bekleyen ilk 10 inceleme veya Studio kontrolünü gösterir.

## Veri ve erişim

Bot temel iş bilgilerini `/data` altında saklar ve yükleme doğrulandıktan sonra oradaki MP4 kopyasını kaldırır. Yerel kaynak dosya kalır. İşleme hataları ve kesilmiş aktarımların bıraktığı dosyaları uygulama dururken inceleyebilirsiniz. `/data` birimini ve yedeklerini, özel video bağlantıları ve tamamlanmamış yüklemeler içerebilecek özel veri olarak saklayın. Google yetkisini [Google Hesabı bağlantılarından](https://myaccount.google.com/connections) iptal edebilir, Telegram anahtarını BotFather’dan yenileyebilirsiniz. Uygulamayı kaldırırken sunucu birimini ve yedeklerini kendi saklama tercihinize göre silin. [Google Gizlilik Politikası](https://policies.google.com/privacy) · [YouTube Hizmet Şartları](https://www.youtube.com/t/terms)

Yerel doğrulama için proje kökünde `python -m unittest discover -s tests -v` ve `docker build -t youtube-approval-bot .` çalıştırın. [MIT lisansı](LICENSE)
