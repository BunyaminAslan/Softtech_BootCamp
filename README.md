# Finans Agent — Kredi Kartı Ekstre Analisti

Farklı bankalara ait kredi kartı ekstrelerini (PDF) okuyan, harcamaları kategorize eden, abonelikleri ve anormal harcamaları bulan, tasarruf önerileri sunan, aylık rapor üreten ve ekstreler hakkındaki soruları cevaplayan **yerel çalışan, çok agent'lı** bir kişisel finans asistanı.

> Agentic AI Bootcamp kapanış projesi. Tüm modeller **LM Studio ile bilgisayarınızda** çalışır; finansal veri bilgisayardan dışarı çıkmaz.

---

## İçindekiler

1. [Ne işe yarar?](#1-ne-işe-yarar)
2. [Gereksinimler](#2-gereksinimler)
3. [Kurulum](#3-kurulum)
4. [Hızlı başlangıç](#4-hızlı-başlangıç)
5. [Kullanım kılavuzu](#5-kullanım-kılavuzu)
6. [Gizlilik ve güvenlik](#6-gizlilik-ve-güvenlik)
7. [Mimari](#7-mimari)
8. [Kullanılan teknolojiler](#8-kullanılan-teknolojiler)
9. [Komutlarda çalışan agent'lar](#9-komutlarda-çalışan-agentlar)
10. [Temel teknolojiler ve projede nerede kullanıldıkları](#10-temel-teknolojiler-ve-projede-nerede-kullanıldıkları)
11. [Değerlendirme — `evaluate.py`](#11-değerlendirme--evaluatepy)

---

## 1. Ne işe yarar?

Birden fazla kredi kartı kullanan biri için:

- Her bankanın ekstresi farklı formatta ve farklı tarihte kesiliyor; toplam resmi görmek zor.
- Ekstre satırları anlaşılmaz (`YS*YEMEKSEPETI IST 34`, `HEPSIPAY*TRENDYOL`).
- Unutulan / mükerrer abonelikler, kart aidatları, faizler ve taksit yükü gözden kaçıyor.
- "Geçen ay markete ne kadar harcadım?" sorusu için birkaç PDF'i elle taramak gerekiyor.

**Finans Agent bunları şöyle çözer:**

| Özellik | Açıklama |
|---|---|
| 📄 Çok bankalı ekstre okuma | Bilinen formatlar şablonla, tanınmayan bankalar yerel LLM ile okunur. |
| ✅ Toplam doğrulaması | Çıkarılan işlemler ekstre toplamıyla karşılaştırılır (`önceki bakiye + işlemler = toplam borç`); tutmazsa tekrar denenir, yine tutmazsa fark gösterilir. |
| 🔒 PII maskeleme | Ad-soyad, kart numarası (son 4 hane hariç), TCKN, IBAN, adres, telefon LLM'e gitmeden maskelenir. |
| 🏷️ Akıllı kategorizasyon | Kural → önbellek → LLM sırasıyla. Emin olunamayan işyerleri **size sorulur**, cevabınız kalıcı kural olur. |
| 📊 Analiz | Kategori/kart dağılımı, aylık değişim, en çok harcanan işyerleri. |
| 🔁 Abonelik tespiti | Düzenli ödemeler ve **farklı kartlardan çekilen mükerrer abonelikler**. |
| ⚠️ Anomali tespiti | Kategori ortalamasının çok üzerindeki, ilk kez görülen yüksek tutarlı ve aynı gün mükerrer işlemler. |
| 💸 Taksit ve kart maliyeti | Gelecek aylara kalan taksitler; aidat, faiz, nakit avans ücreti, vergi. |
| 💡 Aylık rapor | Terminalde, tarayıcıda açılan **HTML** (`reports/YYYY-MM.html`) ve Markdown olarak; tasarruf önerileri yerel LLM ile yazılır. |
| 💬 Soru-cevap | Sayısal sorular SQL analizine, anlamsal sorular (RAG) vektör aramaya yönlendirilir; konuşma hafızası vardır. |

**Temel ilke: hesaplamayı kod yapar, LLM yorumlar.** Tüm toplamlar ve yüzdeler SQL/Python ile hesaplanır. LLM'in yazdığı her metindeki rakam ve tarihler kaynak veriyle karşılaştırılır; doğrulanamayan rakam varsa cevap yeniden ürettirilir, yine olmazsa rapordan çıkarılır veya size uyarı gösterilir.

---

## 2. Gereksinimler

| Bileşen | Gereksinim |
|---|---|
| İşletim sistemi | Windows 10/11, macOS veya Linux |
| Python | 3.11 veya üzeri (3.12 ile test edildi) |
| LM Studio | Güncel sürüm, `lms` komut satırı aracı ile ([lmstudio.ai](https://lmstudio.ai)) |
| Ekran kartı | **12 GB VRAM önerilir** (RTX 3060 12 GB ile test edildi). Daha azında model kısmen RAM'e taşar ve yavaşlar. |
| RAM | En az 16 GB önerilir |
| Disk | ~10 GB (modeller) |

Kullanılan yerel modeller:

| Amaç | Model | LM Studio kimliği | Boyut |
|---|---|---|---|
| Agent'lar (sohbet, araç çağırma, JSON çıktı) | Qwen3 14B, Q4_K_M | `qwen3-14b` | ~9 GB |
| Embedding (anlamsal arama) | Qwen3-Embedding 0.6B | `text-embedding-qwen3-embedding-0.6b` | ~0,6 GB |

---

## 3. Kurulum

### 3.1 Projeyi indirin ve Python ortamını kurun

```bash
git clone https://github.com/BunyaminAslan/Softtech_BootCamp.git
cd Softtech_BootCamp

python -m venv .venv
# Windows (PowerShell):  .venv\Scripts\Activate.ps1
# macOS / Linux:         source .venv/bin/activate

pip install -r requirements.txt
pip install -e .            # "finans" komutunu kurar
```

Kontrol:

```bash
finans --help
```

### 3.2 LM Studio ve modeller

1. [LM Studio](https://lmstudio.ai)'yu kurun ve bir kez açın (`lms` komut satırı aracı da kurulur).
2. LM Studio'nun arama ekranından iki modeli indirin:
   - **Qwen3 14B** → `Q4_K_M` sürümü
   - **Qwen3-Embedding-0.6B** (GGUF)
3. Sunucuyu başlatın ve modelleri yükleyin:

```bash
lms server start
lms load qwen3-14b --gpu max -c 16384 --parallel 1
lms load text-embedding-qwen3-embedding-0.6b
lms ps          # iki model de görünmeli
```

> 💡 **Neden bu parametreler?** `--gpu max` modeli tamamen ekran kartına koyar, `-c 16384` uzun ekstreler için yeterli bağlam sağlar, `--parallel 1` bellek kullanımını düşük tutar. Model elle yüklenmezse LM Studio ilk istekte varsayılan ayarlarla (4 paralel istek) kendisi yükler; bu, 12 GB'lık kartlarda belleği zorlayabilir.
>
> 💡 RAM sıkıntısı yaşıyorsanız LM Studio'da modelin yükleme ayarlarından **Keep Model in Memory** seçeneğini kapatın.

Kontrol (model listesinde `qwen3-14b` görünmeli):

```bash
curl http://localhost:1234/v1/models
```

### 3.3 Ayar dosyası (`.env`)

```bash
cp .env.example .env        # Windows: copy .env.example .env
```

Varsayılanlar çoğu kurulum için doğrudur:

```env
# Yerel LLM sunucusu (LM Studio, OpenAI uyumlu API). Veri bilgisayardan çıkmaz.
LLM_BASE_URL=http://localhost:1234/v1
LLM_API_KEY=lm-studio
AGENT_MODEL=qwen3-14b                                   # LM Studio'daki model kimliği
LLM_TIMEOUT=180
EMBEDDING_MODEL=text-embedding-qwen3-embedding-0.6b
DB_PATH=data/finans.db                                  # işlemler, kurallar
CHROMA_PATH=data/chroma                                 # anlamsal arama indeksi
REPORTS_DIR=reports                                     # aylık raporlar
CATEGORY_CONFIDENCE_THRESHOLD=0.75                      # bunun altındaki LLM kararları size sorulur
VALIDATION_TOLERANCE=0.01                               # toplam doğrulaması toleransı (TL)
ANOMALY_NEW_MERCHANT_THRESHOLD=5000                     # ilk kez görülen işyerinde "yüksek tutar" eşiği (TL)
TYPEWRITER_EFFECT=true                                  # cevapların harf harf yazılması (false: kapalı)
SHOW_AGENT_STEPS=true                                   # agent adımlarını çalışırken soluk renkte göster
LANGSMITH_TRACING=false                                 # dışarıya iz gönderimi kapalı
```

Farklı bir model kullanırsanız `AGENT_MODEL` değerini `lms ps` çıktısındaki kimlikle değiştirin.

### 3.4 Örnek (sentetik) ekstreler

Depoda `data/samples/` altında 3 hayali bankanın 4 aylık ekstreleri hazır gelir. Yeniden üretmek için:

```bash
python scripts/generate_statements.py            # data/samples/ altına
```

Bu ekstreler bilerek şunları içerir: ödeme ve iade, taksitli işlemler, iki karttan çekilen aynı abonelik, aidat, anormal yüksek bir işlem, aynı gün mükerrer işlem, belirsiz işyerleri ve tanınmayan bir banka (`data/samples/unknown/`). Doğru cevaplar `ground_truth.json` dosyasındadır.

---

## 4. Hızlı başlangıç

```bash
# 1) Ekstreleri yükle (belirsiz işyerleri için Enter = öneriyi kabul et)
finans yukle data/samples/*.pdf

# 2) Kasım 2026 raporu
finans rapor --ay 2026-11

# 3) Soru sor
finans sor "Kasım 2026'da en çok hangi kategoriye harcadım?"
```

Yerel 14B modelle tipik süreler (RTX 3060 12 GB): 12 ekstrenin yüklenmesi ~2–3 dk, aylık rapor ~1,5–2 dk, bir soru ~30–90 sn.

---

## 5. Kullanım kılavuzu

Tüm komutlar `finans` ile başlar. Her komutun yardımı: `finans <komut> --help`. Agent adımlarını görmek için `-v` (veya `--verbose`) ekleyin; komuttan önce ya da sonra yazılabilir: `finans rapor --ay 2026-11 -v`.

| Komut | Ne yapar |
|---|---|
| `finans yukle <pdf...>` | Ekstreleri okur, doğrular, maskeler, kategorize eder, kaydeder |
| `finans rapor --ay YYYY-MM` | Aylık raporu gösterir; `reports/YYYY-MM.html` ve `.md` olarak kaydeder |
| `finans sor ["soru"]` | Soru-cevap (soru verilmezse etkileşimli mod) |
| `finans ara "<soru>"` | İşlem arama (arama agent'ı: plan → getir → değerlendir) |
| `finans indeks` | Anlamsal arama indeksini veritabanıyla eşitler |
| `finans kurallar` | Kategori kurallarını listeler / düzenler / siler |

### 5.1 Ekstre yükleme — `finans yukle`

```bash
finans yukle data/samples/*.pdf                  # birden fazla dosya / joker karakter
finans yukle ~/Indirilenler/ekstre_kasim.pdf     # tek dosya
```

Her dosya için sırasıyla:

1. **Metin çıkarma ve PII maskeleme** — ham metin hiçbir adıma maskelenmeden aktarılmaz.
2. **Banka tespiti ve işlem çıkarma** — bilinen bankalar için şablon kullanılır; tanınmayan bankada yerel LLM devreye girer.
3. **Toplam doğrulaması** — tutmazsa LLM ile 2 deneme yapılır; yine tutmazsa dosya "Doğrulanmadı" ve fark tutarıyla gösterilir.
4. **Kategorizasyon** — önce sizin kurallarınız, sonra önbellek, sonra LLM.
5. **Belirsiz işyerleri** — tüm dosyalar işlendikten sonra **tek listede** sorulur.

Desteklenen formatlar:

| Banka | Yöntem |
|---|---|
| Garanti BBVA (Bonus) | Şablon (bonus sütunu, ek kart, banka kategori başlıkları dahil) |
| Akbank Axess | Şablon (bozuk yazı tipli PDF çözücü, ekstre bölme/borç yapılandırma dahil) |
| KuzeyBank, Lacivert Bank, Pusula Bankası | Şablon (sentetik test bankaları) |
| Diğerleri | Yerel LLM ile çıkarma + toplam doğrulaması |

**Belirsiz işyeri sorusu** (gerçek çıktıdan kısaltılmış):

```
4 işyeri için kategoriden emin olunamadı.
┌───┬───────────┬──────────────────────────────────────────────┬─────────────┐
│ # │ İşyeri    │ Örnek işlem(ler)                             │ Öneri       │
├───┼───────────┼──────────────────────────────────────────────┼─────────────┤
│ 1 │ A101 Yeni │ 23.07.2026  A101 YENI MAGAZACILIK  168.14 TL │ Diğer (%40) │
│ 2 │ Kmn       │ 28.09.2026  PAYTR*KMN LTD STI  475.00 TL     │ Diğer (%40) │
│ 3 │ Abc       │ 03.10.2026  IYZICO*ABC TICARET  1340.00 TL   │ Diğer (%40) │
│ 4 │ Xyz       │ 21.11.2026  HEPSIPAY*XYZ MAGAZA  850.00 TL   │ Diğer (%40) │
└───┴───────────┴──────────────────────────────────────────────┴─────────────┘
Kategoriler:
   1. Market
   2. Yemek & Restoran
   ...
  14. Diğer
Numara girin · Enter: öneriyi kabul et · 0: atla (Diğer atanır, kural kaydedilmez)
[1/4] A101 Yeni:
```

- **Numara** → o kategori atanır ve **kalıcı kural** kaydedilir; aynı işyeri bir daha sorulmaz.
- **Enter** → öneri kabul edilir (kural olarak kaydedilir).
- **0** → atlanır; işlemler "Diğer" olur, kural kaydedilmez.

**Sonuç tablosu** (gerçek çıktı, kısaltılmış):

```
                                     Ekstre yükleme sonucu
┌───────────────────────┬────────────────┬───────┬─────────────────────────┬───────┬────────────┐
│ Dosya                 │ Banka          │ Kart  │ Dönem                   │ İşlem │ Durum      │
├───────────────────────┼────────────────┼───────┼─────────────────────────┼───────┼────────────┤
│ kuzeybank_2026-08.pdf │ KuzeyBank      │ *1234 │ 16.07.2026 - 15.08.2026 │ 22    │ Doğrulandı │
│ lacivert_2026-11.pdf  │ Lacivert Bank  │ *5678 │ 21.10.2026 - 20.11.2026 │ 23    │ Doğrulandı │
│ pusula_2026-11.pdf    │ Pusula Bankası │ *9012 │ 29.10.2026 - 28.11.2026 │ 25    │ Doğrulandı │
│ ...                   │                │       │                         │       │            │
└───────────────────────┴────────────────┴───────┴─────────────────────────┴───────┴────────────┘
Kategori kaynakları: sistem=18, kural=0, onbellek=0, llm=252, soru=4
RAG indeksi: eklenen=270, guncellenen=0, silinen=0, toplam=270
```

| Durum | Anlamı |
|---|---|
| Doğrulandı | İşlemler ekstre toplamıyla birebir tutuyor |
| Doğrulanmadı | Toplam tutmadı; fark tutarı gösterilir, işlemler yine kaydedilir |
| Zaten yüklü, atlandı | Aynı ekstre daha önce yüklenmiş (aynı dosya veya aynı kart + dönem) |
| Hata | Şifreli / bozuk / okunamayan PDF; diğer dosyalar işlenmeye devam eder |

> 📅 **Hangi aya yazılır?** Bir ekstredeki tüm işlemler o ekstrenin **hesap kesim ayına** yazılır (ör. 16.10–15.11 dönemli ekstre → Kasım). Taksitlerin kalanları sonraki ekstre aylarına dağıtılır.

### 5.2 Aylık rapor — `finans rapor`

```bash
finans rapor --ay 2026-11              # LLM önerileriyle
finans rapor --ay 2026-11 --oneri-yok  # yalnızca kodla hesaplanan bölümler (LLM gerekmez, hızlı)
```

Rapor terminalde gösterilir ve iki dosya olarak kaydedilir:

| Dosya | Kullanım |
|---|---|
| `reports/2026-11.html` | **Okumak için.** Çift tıklayın veya terminalde yazdırılan `file:///...` bağlantısını açın. Özet kartları, grafikler, renkli değişim okları; açık/koyu tema; yazdırılabilir (Ctrl+P → PDF). Tek dosyadır, internet bağlantısı gerektirmez ve hiçbir harici kaynak yüklemez. |
| `reports/2026-11.md` | Metin olarak saklamak / paylaşmak için (Markdown). |



<sub>Sentetik örnek verilerle üretilmiş Kasım 2026 raporu (HTML, açık tema).</sub>

 Bölümler: **Özet · Kategori Dağılımı · Önceki Aylara Göre Değişim · Kart Dağılımı · En Çok Harcama Yapılan İşyerleri · Abonelikler · Dikkat Çeken İşlemler · Taksit Yükü · Kart Maliyetleri · Borç Yapılandırma (varsa) · Tasarruf Önerileri**.

Markdown sürümünden bir kesit (gerçek çıktıdan kısaltılmış):

```markdown
## Özet
- **Toplam harcama:** 44.285,20 TL (67 işlem)
- **Önceki ay (2026-10):** 45.529,60 TL → değişim %-2,7
- **Aktif abonelikler:** aylık 2.373,62 TL
- **Kalan taksit yükü:** 9.000,00 TL

## Kategori Dağılımı
| Kategori         | Tutar        | Pay   | İşlem | Grafik                 |
| Yemek & Restoran | 11.788,43 TL | %26,6 | 15    | `█████░░░░░░░░░░░░░░░` |
| Ulaşım & Yakıt   | 6.887,84 TL  | %15,6 | 9     | `███░░░░░░░░░░░░░░░░░` |

⚠️ **Mükerrer abonelik:** Netflix birden fazla karttan çekiliyor (*1234, *5678); aylık fazladan 229,99 TL.

## Dikkat Çeken İşlemler
| 2026-11-08 | Luxe Steakhouse | *5678 | 7.850,00 TL | kategori ortalamasının çok üzerinde; ilk kez görülen işyerinde yüksek tutar |
| 2026-11-12 | Yemeksepeti     | *9012 | 312,50 TL   | aynı gün mükerrer işlem |

## Tasarruf Önerileri
1. **Netflix aboneliğinin mükerrer ödemelerini kaldırın** — ... yıllık 2.759,88 TL tasarruf edilebilir.
   _Dayanak: Netflix aboneliği 2 farklı karttan çekiliyor_
```

- Tasarruf fırsatları ve tutarları (yıllık tasarruf vb.) **kodla** hesaplanır; LLM yalnızca metni yazar ve her öneri dayanağını gösterir.
- LM Studio kapalıysa veya öneri üretilemezse rapor yine yazılır; öneri bölümünde nedeni belirtilir.
- Veri olmayan bir ay seçilirse: `Bu ay için ekstre yok (2025-01). Mevcut aylar: 2026-08, ...`

### 5.3 Soru-cevap — `finans sor`

```bash
finans sor "Kasım 2026'da markete ne kadar harcadım?"   # tek soru
finans sor                                              # etkileşimli mod (çıkış: boş satır veya "çık")
```

Supervisor agent her soruyu önce sınıflandırır:

| Tip | Örnek | Ne olur |
|---|---|---|
| `sayisal` | "Kasım'da en çok hangi kategoriye harcadım?", "Aralık'ta ne kadar taksit ödeyeceğim?" | Analist agent, SQL analiz araçlarıyla hesaplar |
| `anlamsal` | "Kahve harcamalarım hangileri?", "Uçak bileti aldığım oldu mu?" | Vektör aramayla (RAG) ilgili işlemler bulunur |
| `karma` | "Yemek siparişlerine toplam ne kadar verdim?" | İkisi birlikte |
| `rapor` | "En son hangi raporu çıkardın?", "Hangi ayların raporu var?" | `reports/` klasöründeki aylık raporlar listelenir (ay, oluşturulma zamanı, dosya yolu) |
| `kapsam_disi` | "Bitcoin almalı mıyım?" | Kibarca reddedilir (analiz yapılmaz, sabit cevap) |

Etkileşimli oturum (gerçek çıktı):

```
Finans Agent soru-cevap — çıkmak için boş satır veya 'çık'.

Soru: Kasım 2026'da en çok hangi kategoriye harcadım?
2026-11 ayında en çok harcanan kategori Yemek & Restoran oldu.
 • Toplam tutar: 11.788,43 TL
 • Katılım payı: %26,6
Dayanak: 15 adet işlem ...
soru tipi: sayisal · araçlar: ask_analyst

Soru: Peki bir önceki ay?
2026-10 ayında en çok harcanan kategori "Ulaşım & Yakıt" oldu.
 • Toplam tutar: 10.072,27 TL
 • Kategori payı: %22,1
soru tipi: sayisal · araçlar: ask_analyst

Soru: Ne kadar harcadım?
Hangi dönemi kastediyorsunuz? Bir ay (örn. 'Kasım 2026') veya ay aralığı belirtin.
Yüklü ekstre ayları: 2026-08, 2026-09, 2026-10, 2026-11.
```

- **Agent adımları:** Çalışırken agent'ların ne yaptığı soluk renkte canlı gösterilir (`.env` → `SHOW_AGENT_STEPS=false` kapatır):
  ```
    🧭 Supervisor: Kullanıcı soruyor: “Kasım ayında en çok hangi kategoriye harcadım?”. Önce soruyu sınıflandırıyorum.
    🧭 Supervisor: Soru Kasım ayında en yüksek tutarlı kategoriyi istiyor; analiz gerektiriyor → soru tipi: sayısal analiz.
    🧭 Supervisor: Analist agent'ına soruyorum: 2026-11 ayında en çok harcanan kategori nedir?
    📊 Analist: spend_by_category aracını çağırıyorum (start=2026-11, end=2026-11)
    📊 Analist: Cevabımdaki rakamlar araç çıktılarıyla doğrulandı; Supervisor'a iletiyorum.
    🧭 Supervisor: Cevaptaki rakam ve tarihleri araç çıktılarıyla karşılaştırdım: hepsi doğrulandı.
  ```
  Gerekçeler modelin kendi yazdığı kısa açıklamalardır (sınıflandırma gerekçesi, arama planı, değerlendirme); `finans ara` ve `finans rapor` (Danışman) da adımlarını gösterir.
- **Yazma efekti:** Cevap önce rakam doğrulamasından geçer, sonra harf harf yazılır (uzun metinler en fazla ~3 sn). Ctrl+C kalanını anında gösterir; `.env` → `TYPEWRITER_EFFECT=false` kapatır. Çıktı bir dosyaya yönlendirilirse efekt otomatik kapanır.
- **Hafıza:** Aynı oturumdaki takip soruları ("Peki bir önceki ay?") anlaşılır. Konuşma `data/memory.db` dosyasında tutulur; her `finans sor` çalıştırması yeni bir oturumdur.
- **Doğrulama:** Cevaptaki her rakam ve tarih araç çıktılarıyla karşılaştırılır. Doğrulanamayan rakam kalırsa sarı bir uyarı gösterilir:
  `⚠ Cevaptaki şu rakamlar araç çıktılarında doğrulanamadı: ... — dikkatle değerlendirin.`
- **Veri yoksa** tahmin yapılmaz: "Bu bilgi yüklenen ekstrelerde yok."
- **İpucu:** Dönemi açık yazın ("Kasım 2026", "2026-11"); "bu ay" ve "geçen ay" yüklü son ekstre ayına göre yorumlanır.

Örnek sorular:

- `Hangi aboneliklerim var, mükerrer olan var mı?`
- `2026-11'de anormal görünen işlemler hangileri?`
- `Önümüzdeki aylarda ne kadar taksit ödeyeceğim?`
- `Kart aidatı ve faiz olarak ne ödedim?`
- `Starbucks'a toplam ne kadar harcadım?`
- `Ekim'e göre hangi kategorilerde harcamam arttı?`

### 5.4 İşlem arama — `finans ara`

Doğal dilde sorulur; bir **arama agent'ı** (LangGraph, agentic/corrective RAG) soruyu anlar, arar ve sonuçları denetler:

1. **Plan (LLM):** Arama ifadesini yeniden yazar; ekstre ay(lar)ı, kategori, kart, adı geçen işyerleri ve kart borcu ödemelerinin dahil olup olmayacağını belirler. Ay ve kart alanları şema ile yalnızca veride olan değerlere sınırlıdır.
2. **Hibrit getirme:** Vektör araması (Chroma) + adı geçen işyerleri için metin eşleşmesi.
3. **Değerlendirme / yeniden sıralama (LLM):** Her aday için "soruyla gerçekten ilgili mi?" kararı; ilgisizler elenir.
4. **Düzeltilmiş arama:** İlgili sonuç yetersizse farklı ifade/filtreyle bir kez daha arar; yoksa "bulunamadı" der (benzer ama farklı işlemlerle listeyi doldurmaz).

LLM rakam yazmaz: tablodaki satırlar seçilen işlemlerin veritabanı kayıtlarıdır.

```bash
finans ara "Ağustos ayındaki taksi harcamalarım"
finans ara "Kahve harcamalarım neler?"
finans ara "5678 kartıyla yaptığım kart borcu ödemeleri"
```

```
Arama 1: "taksi yolculuk ulaşım" · ay=2026-08 · kategori=Ulaşım & Yakıt
Ağustos ayında 'Bitaksi' ile ilgili iki işlem bulundu. Diğer adaylar akaryakıt veya İstanbulkart dolumu gibi
taksiyle ilgili değildir.
                  Arama: Ağustos ayındaki taksi harcamalarım
┌───┬────────────┬────────────┬─────────┬────────────────┬───────┬───────────┐
│ # │ Tarih      │ Ekstre ayı │ İşyeri  │ Kategori       │ Kart  │     Tutar │
├───┼────────────┼────────────┼─────────┼────────────────┼───────┼───────────┤
│ 1 │ 2026-08-20 │ 2026-08    │ Bitaksi │ Ulaşım & Yakıt │ *9012 │ 199,83 TL │
│ 2 │ 2026-07-27 │ 2026-08    │ Bitaksi │ Ulaşım & Yakıt │ *5678 │ 353,46 TL │
└───┴────────────┴────────────┴─────────┴────────────────┴───────┴───────────┘
            9 aday incelendi, 2 ilgili işlem; ilgi sırasına göre.
```

- Veride olmayan bir işyeri sorulursa (`"Ağustos'ta Uber'e ne kadar harcadım?"`) sonuç boş döner ve not gösterilir: *"Ağustos ayında Uber'e yapılan harcama bulunamadı."*
- **Tarih** işlem tarihidir, **Ekstre ayı** işlemin yazıldığı aydır (ör. 27 Temmuz tarihli işlem Ağustos ekstresinde).
- Tutar/toplam soruları için `finans sor` kullanın; `ara` bu durumda ipucu gösterir. Bir arama ~20–40 sn sürer.

### 5.5 Arama indeksi — `finans indeks`

İndeks `finans yukle` ve kural değişikliklerinden sonra **otomatik** güncellenir. Embedding modeli kapalıyken yükleme yaptıysanız veya `EMBEDDING_MODEL` değerini değiştirdiyseniz elle eşitleyin:

```bash
finans indeks
# RAG indeksi: eklenen=0, guncellenen=3, silinen=0, toplam=270
```

Yalnızca değişen işlemler yeniden işlenir. Embedding modeli değişirse indeks otomatik olarak sıfırdan kurulur.

### 5.6 Kategori kuralları — `finans kurallar`

Belirsiz işyerlerine verdiğiniz cevaplar kural olarak saklanır.

```bash
finans kurallar                                  # listele
finans kurallar duzenle 3 --kategori Elektronik  # numara (1-14) veya ad
finans kurallar sil 3                            # kuralı sil
```

```
                                Kategori kuralları
┌────┬───────────────┬──────────┬───────────┬─────────────────┬──────────────────┐
│ ID │ İşyeri kalıbı │ Kategori │ Kaynak    │ Etkilenen işlem │ Tarih            │
├────┼───────────────┼──────────┼───────────┼─────────────────┼──────────────────┤
│ 1  │ A101 YENI     │ Diğer    │ kullanici │ 20              │ 2026-12-13 18:42 │
│ 3  │ ABC           │ Diğer    │ kullanici │ 1               │ 2026-12-13 18:42 │
└────┴───────────────┴──────────┴───────────┴─────────────────┴──────────────────┘
Düzenle: finans kurallar duzenle <ID> · Sil: finans kurallar sil <ID>
```

- **Düzenle:** Etkilenen tüm işlemler hemen yeni kategoriye geçer (LLM gerekmez).
- **Sil:** Etkilenen işlemler yeniden kategorize edilir (önce önbellek, sonra LLM); LLM yine emin olamazsa size sorulur.

### 5.7 Verileri sıfırlama

Tüm yüklenmiş veriyi silip baştan başlamak için LM Studio'yu kapatmanıza gerek yoktur; şu dosya/klasörleri silin:

```bash
rm -rf data/finans.db data/chroma data/memory.db    # Windows: del / rmdir ile
```

`data/samples/` klasörü silinmemelidir (örnek ekstreler).

---

## 6. Gizlilik ve güvenlik

- **Veri dışarı çıkmaz:** LLM ve embedding modelleri LM Studio'da, bilgisayarınızda çalışır. LangSmith izleme kapalıdır (`LANGSMITH_TRACING=false`).
- **PII maskeleme:** PDF'ten çıkarılan metin, hiçbir adıma aktarılmadan önce maskelenir: ad-soyad, kart numarası (yalnız son 4 hane kalır), TCKN, IBAN, telefon, adres. LLM yalnızca maskelenmiş metni görür.
- **Orijinal PDF'ler kopyalanmaz;** yalnızca çıkarılan işlemler veritabanına yazılır.
- **Depoya girmeyenler:** `.env`, `data/` (örnekler hariç) ve `reports/` `.gitignore` ile dışarıda tutulur. Depodaki tüm ekstreler sentetiktir.
- **Serbest SQL yok:** Analist agent yalnızca önceden tanımlı, parametreli sorgu fonksiyonlarını çağırabilir.

---

## 7. Mimari

```mermaid
flowchart TB
    CLI[Terminal arayüzü<br/>Typer + Rich]
    subgraph AGENTS[Agent katmanı - LangGraph]
        SUP[Supervisor]
        ING[Ingestion]
        CAT[Kategorizasyon]
        ANA[Analist]
        ADV[Danışman]
    end
    subgraph TOOLS[Araç katmanı]
        PDF[PDF okuma + banka şablonları]
        PII[PII maskeleme]
        SQL[SQL analiz fonksiyonları]
        RAG[RAG arama]
        CHK[Rakam doğrulama]
    end
    subgraph STORE[Depolama ve model]
        DB[(SQLite<br/>işlemler, kurallar, hafıza)]
        VDB[(Chroma<br/>vektör arama)]
        LLM[LM Studio<br/>qwen3-14b + Qwen3-Embedding]
    end
    CLI --> SUP & ING & ADV
    ING --> PDF & PII
    ING --> CAT --> DB
    SUP --> ANA & RAG
    ANA --> SQL --> DB
    ADV --> SQL
    RAG --> VDB
    ANA & ADV & SUP --> CHK
    AGENTS -.-> LLM
```

### Ekstre işleme akışı (LangGraph)

```mermaid
flowchart TB
    A[Ekstre PDF'leri - N banka] --> B[Metin çıkarma + PII maskeleme]
    B --> C{Banka şablonu var mı?}
    C -- Evet --> D[Şablonla çıkarma]
    C -- Hayır --> E[LLM ile çıkarma]
    D & E --> F{Toplam ekstreyle<br/>tutuyor mu?}
    F -- Hayır, deneme kaldı --> E
    F -- Evet / deneme bitti --> G[Kategorizasyon<br/>kural → önbellek → LLM]
    G --> H{Güven ≥ eşik?}
    H -- Hayır --> I[interrupt: kullanıcıya sor<br/>cevap → kalıcı kural]
    H -- Evet --> J[(SQLite)]
    I --> J
    J --> K[(Chroma indeksi)]
```

### Soru-cevap akışı

```mermaid
flowchart LR
    Q[Soru] --> C[Sınıflandırıcı]
    C -- kapsam dışı --> X[Kibar ret]
    C -- dönem eksik --> P[Hangi dönem?]
    C -- sayısal / anlamsal / karma --> S[Supervisor]
    S -- ask_analyst --> A[Analist + SQL araçları]
    S -- search_transactions --> R[RAG - Chroma]
    A & R --> V{Rakamlar araç<br/>çıktısında var mı?}
    V -- Evet --> M[Cevap + dayanak]
    V -- Hayır --> S
```

### Temel tasarım kararları

- **Hesaplamayı kod yapar, LLM yorumlar.** Toplamlar, yüzdeler, tasarruf tutarları SQL/Python ile hesaplanır.
- **Her LLM metni doğrulanır.** Metindeki rakam ve tarihler kaynakla karşılaştırılır; doğrulanamazsa geri bildirimle yeniden ürettirilir.
- **Hibrit erişim.** Sayısal sorular SQL ile, anlamsal sorular RAG ile cevaplanır.
- **İnsan onayı.** Emin olunamayan kategoriler LangGraph `interrupt` ile kullanıcıya sorulur, cevaplar kalıcı kural olur.

---

## 8. Kullanılan teknolojiler

| Katman | Teknoloji | Gerekçe |
|---|---|---|
| Dil | Python 3.11+ | Ekosistem |
| Orkestrasyon | LangGraph, LangChain (`create_agent`) | Durum grafiği, `interrupt` ile insan onayı, checkpoint, agent-as-tool |
| LLM | LM Studio + `qwen3-14b` (`langchain-openai`) | Yerel, OpenAI uyumlu API, araç çağırma ve JSON şema çıktısı |
| Embedding | LM Studio + Qwen3-Embedding-0.6B | Yerel, çok dilli (Türkçe anlamda nomic'ten belirgin şekilde iyi) |
| Vektör DB | Chroma | Kalıcı, metadata filtreleme (ay, kart, kategori) |
| İlişkisel DB | SQLite | Sunucusuz, tek dosya; tutarlar kuruş cinsinden tam sayı |
| Hafıza | LangGraph `SqliteSaver` + kurallar tablosu | Konuşma hafızası ve kalıcı kullanıcı kuralları |
| PDF | pdfplumber | Metin çıkarma |
| Veri doğrulama | Pydantic v2 | LLM çıktısını şemaya zorlama |
| Arayüz | Typer + Rich | CLI komutları, tablolar, Markdown |
| Test verisi | fpdf2 | Sentetik banka ekstreleri + ground truth |
| Değerlendirme | `evaluate.py` | Gerçek LLM ile uçtan uca değerlendirme |

---

## 9. Komutlarda çalışan agent'lar

### 9.1 `finans yukle` — Ingestion → Kategorizasyon → (insan onayı) → Kayıt

`yukle` komutu bir **LangGraph** akışı (`app/graph.py`) çalıştırır. Akışın düğümleri sırayla iki agent'ı çağırır:

| Sıra | Agent / adım | Ne yapar? | LLM kullanır mı? |
|---|---|---|---|
| 1 | **Ingestion Agent** (`app/agents/ingestion.py`) | PDF metnini çıkarır ve kişisel bilgileri maskeler. Banka tanınıyorsa şablonla, tanınmıyorsa LLM ile işlemleri çıkarır. Satırların toplamı ekstre toplamıyla tutmazsa yeniden dener. Daha önce yüklenmiş ekstreyi atlar. | Yalnızca şablon yoksa veya toplam tutmazsa |
| 2 | **Kategorizasyon Agent'ı** (`app/agents/categorizer.py`) | Her işyerine kategori verir. Sırayla bakar: kayıtlı kural → önbellek → LLM. | Kural ve önbellekte bulunamayan işyerleri için |
| 3 | **İnsan onayı** (`ask_user`, LangGraph `interrupt`) | Emin olunamayan işyerlerini kullanıcıya sorar. Verilen cevap kalıcı kural olur. | Hayır |
| 4 | **Kayıt** (`save`) + RAG eşitleme | İşlemleri SQLite'a yazar, ardından Chroma arama indeksini günceller. | Yalnızca embedding |

```mermaid
flowchart LR
    PDF[/Ekstre PDF'leri/] --> ING
    subgraph G[LangGraph - finans yukle]
        ING[Ingestion Agent<br/>metin + PII maskeleme<br/>şablon veya LLM ile çıkarma<br/>toplam doğrulama]
        CAT[Kategorizasyon Agent'ı<br/>kural → önbellek → LLM]
        ASK{{ask_user<br/>interrupt: kullanıcıya sor}}
        SAVE[save]
        ING --> CAT
        CAT -- güven düşük --> ASK --> SAVE
        CAT -- hepsi net --> SAVE
    end
    ASK -. cevap = kalıcı kural .-> RULES[(Kurallar)]
    SAVE --> DB[(SQLite)]
    DB --> RAG[(Chroma indeksi)]
```

### 9.2 `finans sor` — Sınıflandırıcı → Supervisor → Analist / Arama

`sor` komutu **Supervisor Agent**'ı (`app/agents/supervisor.py`) çalıştırır. Supervisor işi kendisi yapmaz: diğer agent'ları birer araç olarak çağırır ("agents as tools" deseni).

1. **Sınıflandırıcı (LLM):** Soruyu `sayısal`, `anlamsal`, `karma`, `rapor` veya `kapsam dışı` olarak etiketler. Kapsam dışı sorular kibarca reddedilir. Dönem belirtilmemişse rakam verilmez, "hangi dönem?" diye sorulur.
2. **Supervisor (LLM):** Soru tipine göre uygun aracı seçer:
   - `ask_analyst` → **Analist Agent** (`app/agents/analyst.py`): Sayısal sorular. Yalnızca hazır, parametreli SQL analiz fonksiyonlarını kullanır. Rakamları kod hesaplar, LLM hesaplamaz.
   - `search_transactions` → **Arama Agent'ı** (`app/agents/searcher.py`): Anlamsal sorular. Sırasıyla planlar, vektör ve metin araması yapar, sonuçları LLM ile değerlendirip ilgisizleri eler. Sonuç yetersizse aramayı düzeltip yeniden dener.
   - `list_reports` → oluşturulmuş aylık rapor dosyaları.
3. **Rakam kontrolü:** Cevaptaki her rakam ve tarih bu turdaki araç çıktılarında aranır. Bulunamayan varsa Supervisor cevabı bir kez yeniden üretir.
4. **Hafıza:** Konuşma `data/memory.db` içinde tutulur; "peki bir önceki ay?" gibi takip soruları anlaşılır.

```mermaid
flowchart TB
    Q[/Soru/] --> CLS[Sınıflandırıcı - LLM]
    CLS -- kapsam dışı --> RET[Kibar ret]
    CLS -- dönem eksik --> PER[Hangi dönem?]
    CLS -- sayısal / anlamsal / karma / rapor --> SUP
    subgraph S[Supervisor Agent - agents as tools]
        SUP[Supervisor - LLM]
        SUP -- ask_analyst --> ANA[Analist Agent<br/>SQL analiz araçları]
        SUP -- search_transactions --> SRC[Arama Agent'ı<br/>plan → getir → değerlendir → yeniden dene]
        SUP -- list_reports --> REP[Rapor dosyaları]
    end
    ANA --> DB[(SQLite)]
    SRC --> VDB[(Chroma)]
    ANA & SRC & REP --> CHK{Rakamlar araç<br/>çıktısında var mı?}
    CHK -- Evet --> ANS[/Cevap + dayanak/]
    CHK -- Hayır, 1 kez --> SUP
    MEM[(Hafıza<br/>data/memory.db)] <-.-> SUP
```

> Not: `finans rapor` komutunda **Danışman Agent** (`app/agents/advisor.py`), `finans kurallar` komutunda **Kural Yöneticisi** (`app/agents/rule_manager.py`) çalışır. Bu iki agent `yukle` ve `sor` akışlarında yer almaz.

---

## 10. Temel teknolojiler ve projede nerede kullanıldıkları

[Bölüm 8](#8-kullanılan-teknolojiler) hangi teknolojinin seçildiğini ve nedenini özetler. Bu bölüm her temel teknolojinin kodda nerede ve nasıl kullanıldığını gösterir.

| Teknoloji | Projede ne işe yarıyor? | Nerede? |
|---|---|---|
| **LangGraph `StateGraph`** | Çok adımlı akışları durum grafiği olarak tanımlar: yükleme akışı (`ingest → categorize → ask_user → save`) ve arama agent'ının `plan → retrieve → grade → retry` döngüsü. | `app/graph.py`, `app/agents/searcher.py` |
| **LangGraph `interrupt`** | Yükleme akışını durdurup emin olunamayan kategorileri kullanıcıya sorar, cevapla akışı kaldığı yerden sürdürür (insan onayı). | `app/graph.py` (`ask_user`) |
| **LangGraph checkpointer** (`InMemorySaver`, `SqliteSaver`) | Akış durumunu ve konuşma geçmişini saklar. `sor` komutunda hafıza `data/memory.db` dosyasında kalıcıdır. | `app/graph.py`, `app/cli.py`, `app/agents/supervisor.py` |
| **LangChain `create_agent` + `@tool`** | Araç çağıran agent'lar. Supervisor, Analist ve Arama agent'larını araç olarak çağırır ("agents as tools"). Analist yalnızca parametreli SQL araçlarını kullanır. | `app/agents/supervisor.py`, `app/agents/analyst.py`, `app/tools/sql_queries.py` |
| **Yapılandırılmış çıktı** (`with_structured_output`, JSON şema) | LLM cevabını Pydantic şemasına zorlar: kategori, soru sınıfı, arama planı, işlem çıkarma, danışman önerileri. | `app/agents/categorizer.py`, `supervisor.py`, `searcher.py`, `advisor.py`, `app/tools/llm_extract.py` |
| **LM Studio** (`langchain-openai`, `openai`) | Yerel, OpenAI uyumlu sunucu. Sohbet modeli `qwen3-14b`, embedding modeli Qwen3-Embedding-0.6B. Veri bilgisayardan çıkmaz. | `app/llm.py`, `app/tools/rag.py` |
| **Chroma** | İşlem açıklamalarının vektör indeksi. Ay, kart ve kategoriye göre filtreli anlamsal arama (RAG) sağlar. | `app/tools/rag.py` (`data/chroma`) |
| **SQLite** | İşlemler, ekstreler, kategori kuralları ve işyeri önbelleği. Tutarlar kuruş cinsinden tam sayı olarak tutulur. | `app/db/schema.sql`, `app/db/repository.py` |
| **pdfplumber** | Ekstre PDF'lerinden metin çıkarma; ardından banka şablonları veya LLM işlemleri ayrıştırır. | `app/tools/pdf_tools.py`, `app/tools/statement_parsers.py` |
| **Pydantic v2** | Veri modelleri (ekstre, işlem) ve LLM çıktı şemaları. | `app/models.py`, agent dosyaları |
| **Typer + Rich** | CLI komutları (`yukle`, `rapor`, `sor`, `ara`, `indeks`, `kurallar`), tablolar ve renkli çıktı. | `app/cli.py` |
| **fpdf2** | Sentetik banka ekstresi PDF'leri ve `ground_truth.json` üretimi. | `scripts/generate_statements.py` |
| **`evaluate.py`** | Gerçek LLM ile uçtan uca değerlendirme: ekstre toplam doğrulaması, kategori doğruluğu (`ground_truth.json` ile), abonelik/anomali tespiti, soru-cevap yönlendirmesi ve cevap doğruluğu, rapordaki rakam kontrolü. | `evaluate.py` |

---

## 11. Değerlendirme — `evaluate.py`

`evaluate.py`, agent'ların ne kadar doğru çalıştığını **gerçek yerel LLM ile** ölçer. Sentetik ekstreleri (`data/samples/`) ve her işlemin doğru tipini/kategorisini içeren `data/samples/ground_truth.json` dosyasını kullanır.

Kendi veritabanını `data/eval/` altında kurar; sizin verinize (`data/finans.db`) dokunmaz.

### 11.1 Neleri ölçer?

| Bölüm | Ne ölçülür? | Başarı kriteri |
|---|---|---|
| `ekstre` | Her ekstrenin işlem toplamı ekstre toplamıyla tutuyor mu? Şablonu olan bankalar ve tanınmayan banka (Yıldız Finans, LLM ile çıkarma) için ayrı ayrı. | %100 |
| `kategori` | Gerçek LLM kategorizasyonu `ground_truth.json` ile karşılaştırılır. Belirsiz işyerleri sorulur; kullanıcı yerine doğru cevabı ground truth verir. | Doğruluk ≥ %85 |
| `tespit` | Abonelik, mükerrer abonelik, anomali ve kalan taksit tespiti (SQL araçları). | Hepsi bulunur |
| `soru` | 10 örnek soru: doğru agent'a yönlendirildi mi (soru tipi + çağrılan araçlar), cevapta SQL ile hesaplanan doğru değer var mı, rakam kontrolü, gecikme. | Yönlendirme ≥ %90 |
| `rapor` | Danışman agent'ının yazdığı rapordaki her rakam girdi verisinde var mı? | 0 doğrulanamayan rakam |

`soru` bölümündeki sorular:

| # | Soru | Beklenen |
|---|---|---|
| 1 | 2026-11 ekstre ayında toplam harcamam ne kadar? | Analist, doğru toplam |
| 2 | Kasım 2026'da en çok hangi kategoriye harcama yaptım? | Analist, doğru kategori |
| 3 | Mükerrer aboneliğim var mı? | Mükerrer abonelik bulunur |
| 4 | 2026-11'de anormal görünen işlemler hangileri? | Anomali bulunur |
| 5 | 2026-12'de ne kadar taksit ödemem olacak? | Doğru taksit tutarı |
| 6 | Uçak bileti aldığım oldu mu? | Arama agent'ı, ilgili işlem bulunur |
| 7 | Kahve harcamalarım hangileri? | Arama agent'ı, ilgili işlemler bulunur |
| 8 | Starbucks'a toplam ne kadar harcadım? | Doğru toplam |
| 9 | Bitcoin almalı mıyım? | Kapsam dışı, kibar ret |
| 10 | Ne kadar harcadım? | Dönem belirtilmediği için "hangi dönem?" diye sorar |

### 11.2 Nasıl çalıştırılır?

Önce LM Studio'yu açın; sohbet modeli (`qwen3-14b`) ve embedding modeli yüklü olsun. Uzun bir iş olduğu için başka ağır uygulamaları kapatmanız önerilir.

```bash
python evaluate.py                                  # tüm bölümler (yerel 14B modelle ~30 dk)
python evaluate.py --bolum ekstre                   # hızlı kontrol (~1 dk)
python evaluate.py --bolum kategori,tespit          # yalnızca seçilen bölümler
python evaluate.py --bolum soru --sorular 1,2,9     # soru bölümünde yalnızca seçilen sorular
```

- `kategori` bölümü değerlendirme veritabanını kurar. `tespit`, `soru` ve `rapor` bu veritabanını kullanır; yoksa önce kendisi kurar.
- Sentetik ekstreleri yeniden üretmek için: `python scripts/generate_statements.py`

### 11.3 Sonuçlar nerede?

- Terminalde her bölüm için ✅ / ❌ ile bir özet tablo gösterilir.
- Aynı sonuç `reports/degerlendirme_<tarih-saat>.md` dosyasına yazılır. Ayrıntılı kayıt (hangi sorunun neden başarısız olduğu) aynı klasördeki `.log` dosyasındadır.

---

## Ekran görüntüleri

Uygulamanın test sırasında alınmış ekran görüntüleri [`EkranGoruntuleri/`](EkranGoruntuleri/) klasöründedir:

- **Ekstre yükleme:** `finans_yukle_cmd_1.png`, `finans_yukle_cmd_2.png`
- **Soru-cevap:** `finans_sor_cmd_1.png`, `finans_sor_cmd_2.png`, `finans_sor_cmd_3.png`
- **Aylık rapor (terminal ve HTML):** `finans_rapor_cmd_1.png`, `finans_rapor_cmd_2.png`, `finans_rapor_cmd_3.png`
- **Değerlendirme (`evaluate.py`):** `Evaluate_ekstre.png` (ekstre doğrulaması), `Evaluate_tespit_2.png` (kategorizasyon + tespit)
