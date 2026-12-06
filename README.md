<a name="top"></a>

[![English](https://img.shields.io/badge/Language-English-2563eb?style=for-the-badge)](#english)
[![Ortalama rota](https://img.shields.io/badge/Ortalama-Rota-dc2626?style=for-the-badge)](#ortalama-rota)
[![Koridor](https://img.shields.io/badge/Koridor-Olusturma-15803d?style=for-the-badge)](#koridor)

# AIS Path Filter

## Türkçe

QGIS’te geçmiş AIS kayıtlarından, seçtiğim bir alandan ayrılıp belirli bir yönde ilerleyen gemi seferlerini çıkarmak için bir Python betiği hazırladım. Araç farklı çalışma alanlarıyla kullanılabiliyor. Örnek olarak Esbjerg Limanı’ndan Kuzey Denizi’ne doğru batıya ilerleyen seferleri inceledim.

![Örnek çalışma alanındaki açık deniz rotaları](docs/images/offshore-tracks.png)

*Esbjerg çıkışında ortak bir kanalı izleyen seferler açık denize ulaştıklarında farklı kollara ayrıldı.*

### 1. AIS verisi ve tarih aralığı

Verileri Danimarka’nın [geçmiş AIS arşivinden](https://aisdata.ais.dk/) aldım. Günlük dosyalar `aisdk-YYYY-MM-DD.zip` biçiminde adlandırılmıştı. 1–27 Ekim 2026 arasındaki arşivleri indirdim ve içlerindeki CSV’leri bir ana klasör altında topladım.

![Danimarka AIS arşivindeki günlük dosyalar](docs/images/ais-archive.png)

Tarih aralığını [ais_path_filter.py](ais_path_filter.py) dosyasının başındaki şu satırlarda belirledim. Başka bir dönem için iki tarihi değiştirmek yeterli. Kod, başlangıç ve bitiş günlerini UTC olarak dahil etti. `csv_folder` boş bırakıldığında ana klasörü QGIS’te seçtim.

```python
csv_folder = ""
start_date = "2026-10-01"
end_date = "2026-10-27"
```

Kod Danimarka arşivindeki `Timestamp`, `Type of mobile`, `MMSI`, `Latitude` ve `Longitude` alanlarını bekledi. Aşağıdaki görselde ise farklı bir sağlayıcının CSV yapısını gösterdim. Bu dosyayı kullanmak için önce alanları uyarlamak ve `SHIP_ID` değerlerinin MMSI ile eşleştiğini doğrulamak gerekir.

![Farklı bir sağlayıcıya ait ham CSV örneği](docs/images/csv-schema-example.png)

### 2. Çıkış alanı, deniz maskesi ve hedef

Esbjerg örneğinde liman çıkış filtresi olarak [esbjerg.gpkg](examples/esbjerg.gpkg) dosyasını kullandım. Dosyanın içindeki poligon katmanının adı `esbjerg`. Kod, sefer adaylarını belirlemek için bu poligonun içindeki AIS gözlemlerini kullandı. Başka bir liman için `origin_layer_name` değerine yeni GeoPackage’taki poligon katmanının adı yazılabilir.

Deniz maskesiyle kara ve iç sulardaki kayıtları ayırmayı amaçladım. `sea_layer_name` alanına bir katman adı yazıldığında kod yalnızca bu poligonla kesişen AIS noktalarını işledi. Belirli bir açık deniz bölgesine ulaşmayı şart koşmak için `target_layer_name` ayarını ekledim. Hedef tanımlandığında kod, çıkış alanı dışında kaydedilmiş en az bir AIS noktasının hedef poligonla kesişmesini aradı. Bu koşul, hedef bölgeye ulaşan seferleri seçti ve seferin hangi limanda bittiği hakkında bir bilgi üretmedi.

![Esbjerg Limanı ve kanal çevresindeki örnek su poligonu](docs/images/example-water-polygon.png)

*Liman ve kanal çevresindeki su poligonu. Açık deniz rotalarını korumak için kullanılan maske, incelenen deniz alanını da kapsamalı.*

```python
origin_layer_name = "esbjerg"
sea_layer_name = ""
target_layer_name = ""
exit_direction = "W"
```

Deniz maskesini ve hedef alanı isteğe bağlı bıraktım. Örnek GeoPackage’i çıkış filtresi olarak kullandım. Deniz maskesi için ayrı bir katman gerekir. Bunlardan birini kullanmak için ilgili GeoPackage katmanının adı boş alana yazılabilir. Yönü `W` (batı), `E` (doğu), `N` (kuzey) veya `S` (güney) olarak seçilebilir hale getirdim.

### 3. Seferleri nasıl seçtim?

Batıya giden seferleri seçerken geminin liman çıkışındaki hareketini de korumak istedim. Kod önce çıkış alanında gözlenen Class A ve Class B gemilerin MMSI’lerini buldu. İkinci taramada aynı gemilerin tarih aralığındaki alan dışı kayıtlarını da topladı ve her MMSI’nin konumlarını zaman sırasına koydu.

| Ölçüt | Örnek çalışmadaki ayar ve uygulaması |
| --- | --- |
| Çıkışın belirlenmesi | Kod alan içinde en az 60 saniyeye yayılan 2 kayıt ve çıkıştan sonra en az 3 kayıt aradı. Kabul edilen seferde son kesintisiz alan ziyaretini de korudu. |
| Batıya ilerleme | En az bir kayıt, poligonun en batı boylamından `0.01°` daha batıya geçti. Son alan içi konumdan ölçülen en büyük batı ilerlemesi en az 5 km’ye ulaştı ve en büyük kuzey-güney sapmasına eşit veya ondan büyük oldu. |
| Seferin bölünmesi | Kod, ardışık kayıtlar arasında 60 dakikadan uzun boşluk veya konumlardan hesaplanan 80 knot üzeri hız gördüğünde seferi kesti. |

Başlangıçta kısa bir süre batıya gidip sonra ağırlıklı olarak kuzeye veya güneye dönen seferleri ayırmak için ileri ve yanal ilerlemeyi karşılaştırdım. Kod yön kararını zaman sıralı AIS konumlarından verdi. `Heading` gemi burnunun baktığı yönü, `COG` yer üzerindeki hareket yönünü, `SOG` ise yer üzerindeki hızı gösterdi. Kod `COG` ve `SOG` değerlerini nokta çıktısına yazdı. Yönü veya konum sıçramasını belirlerken bu alanları eşik olarak kullanmadı.

```python
edge_margin_degrees = 0.01
min_forward_metres = 5000
min_forward_cross_ratio = 1.0
gap_minutes = 60
jump_knots = 80
```

### 4. QGIS’te çalıştırma ve çıktılar

Ana betiği QGIS Python Konsolu’nun editöründen çalıştırdım. Çıkış alanı sorulduğunda örnek `esbjerg.gpkg` dosyasını seçtim. İlk çalıştırmada **Reuse previous staged data** sorusuna **No** yanıtı verdim ve CSV’lerin ana klasörünü ve çıktı klasörünü seçtim. Kod, kabul ettiği seferlerin nokta ve çizgi katmanlarını QGIS’e ekledi.

| Çıktı | İçeriği |
| --- | --- |
| `trip_points.csv` / `ais_GG-AA` | Kabul edilen seferlerin zaman damgalı AIS noktaları. |
| `trip_paths.csv` / `path_GG-AA` | Noktaların zaman sırasıyla birleştirilmesiyle oluşan sefer çizgileri. |
| `direction_review.csv` | Her aday için ileri ve yanal ilerleme, sınır ve hedef koşulları ile kabul kararı. |
| `summary.json` | Kullanılan ayarlar ile çıkış alanında görülen benzersiz MMSI ve kabul edilen sefer sayıları. |

![QGIS’te sefer noktalarının öznitelik tablosu](docs/images/point-attributes.png)

*Tablodaki `trip_id = 6157` satırları aynı seferin farklı zamanlardaki AIS noktalarını gösterdi. `mmsi` gemiyi, `trip_id` ise ilgili çalışmadaki seferi tanımladı.*

### 5. Sonuçları nasıl yorumladım?

Liman yakınındaki haritada seferlerin aynı kanal kesiminde toplandığını, açık denizdeki haritada ise farklı rotalara ayrıldığını gördüm. Çıkış alanının genişliği nedeniyle sonuçları seçtiğim alan ve yön koşullarına uyan **aday seferler** olarak değerlendirdim. Bir seferin belirli bir rıhtımdan başladığını doğrulamak için liman içindeki noktaları ayrı incelemek gerekir.

![Liman ve kanal çevresindeki seferler](docs/images/harbour-tracks.png)

Zaman etiketli örnekte iki AIS gözlemi arasında 13 dakika 29 saniye vardı. Kod bu noktaları bir çizgiyle birleştirdi. Aradaki çizgiyi geminin gözlemlenmiş rotası olarak yorumlamadım, çünkü bu süre içinde alınan yolu gösteren kayıt yoktu.

![Zaman etiketleriyle görülen iki AIS kaydı arasındaki boşluk](docs/images/ais-observation-gap.png)

### 6. Ortalama rota ve koridor aşaması

[AIS Path Filter](ais_path_filter.py) ile çıkarılan seferlerden sonra, benzer güzergâhları birlikte değerlendirmek için [ais_mean_manual.py](ais_mean_manual.py) betiği kullanılır. Bu ikinci aşamanın amacı, farklı tarihlerde benzer güzergâhlardan geçen gemilerin hareketlerinden ortak bir ortalama rota çıkarmak ve referans rotaların yayılımına göre genişliği değişen bir anomali koridoru oluşturmaktır.

Proje geliştirme aşamasındadır. İstenen rota grubunu değerlendirmek için işlemler şimdilik manuel alan seçimiyle yapılır. Ortalama çıkarma betiği ham CSV arşivini yeniden taramaz; QGIS'te yüklü ve ayarlarda işaretlenen AIS nokta katmanlarını kullanır. Doğu ve batı yönleri ayrı değerlendirilir.

<a name="ortalama-rota"></a>

### 7. Ortalama rota oluşturma

Önce manuel olarak çevrelenen alandaki uygun AIS kayıtları seçilir. Aynı MMSI ve UTC gününe ait geçerli, tekrarsız kayıtların en az **%47,5'i** bu alanın içindeyse, o günün manuel çizilen alan dışında kalan uygun kayıtları da değerlendirmeye alınır. Oran, yalnızca seçilen yüklü katmanlardaki kayıtlar üzerinden hesaplanır. Aynı geminin farklı günleri birbirine karıştırılmaz. `trip_id` varsa farklı seferler ayrı tutulur.

Gemi konumları ortak kesitlerde eşleştirilir. Bu sürümde doğu–batı doğrultusundaki rotalar için aynı doğu koordinatına karşılık gelen kesitler kullanılır. Kayıtlar tam bu konumlarda değilse, ardışık kayıtlardan aradaki konum hesaplanır. Böylece aynı ilerleme konumuna karşılık gelen referanslar karşılaştırılabilir.

Her kesitte referans konumlarının aritmetik ortalaması alınır:

$$
\bar{y}_k = \frac{y_{1k}+y_{2k}+\cdots+y_{nk}}{n}
$$

Burada $n$, o kesite katkı veren sefer sayısıdır. Her sefer bir katkı verir; daha sık AIS mesajı gönderen gemiye daha fazla ağırlık verilmez. Hesaplanan kırmızı ortalama noktalar sırayla birleştirilerek rota oluşturulur.

Veri boşlukları komşu konumlardan tahmin edilerek tamamlanır. Ani ve kısa sapmalar yerel olarak kontrol edilir; referansların tutarlı biçimde desteklediği kıvrımlar korunur. Tahmini ve düzeltilen noktalar öznitelik tablosunda işaretlenir.

### 8. Veri boşluklarının tamamlanması

Boşluğun iki tarafındaki ortalama noktalar bulunur. Aralarına, belirlenen nokta aralığına göre yeni noktalar yerleştirilir. Yeni noktaların konumu iki uç nokta arasında doğrusal enterpolasyonla hesaplanır:

$$
P(t)=(1-t)P_A+tP_B,\qquad 0\leq t\leq1
$$

| Sembol | Açıklama |
| --- | --- |
| $P_A$ | Boşluğun başlangıcındaki bilinen konum. |
| $P_B$ | Boşluğun sonundaki bilinen konum. |
| $t$ | İki konum arasındaki ilerleme oranı; saat veya süre değildir. |
| $P(t)$ | Bu orana karşılık gelen tahmini konum. |

X ve Y koordinatları ayrı ayrı hesaplanır. Örneğin boşluğun tam ortasında $t=0{,}5$ olur ve yeni konum iki uç noktanın ortasına yerleştirilir. İki uç noktaya ulaşma süreleri 10 dakika ve 14 dakika ise, aradaki orta noktaya 12 dakika atanır.

Bu noktalar gerçek AIS kaydı değildir. Tamamen boşluğu doldurmak için üretilen noktalar QGIS öznitelik tablosunda `is_estimated=true` ve `n_refs=0` olarak işaretlenir. Tek bir seferin desteklediği düşük destekli noktalar da tahmin olarak işaretlenebilir; bu durumda `n_refs=1` olur. Bu yöntem boşluğu düz bir bağlantıyla tamamlar; geminin boşluk içindeki gerçek kıvrımlarını bilemez. Boşluk uzadıkça tahmine ilişkin belirsizlik artar.

### 9. Ani sapma kontrolü

Her ortalama nokta, varsayılan olarak önündeki 5 ve arkasındaki 5 komşu noktayla karşılaştırılır. Bu pencere iki tarafta da bulunabildiğinde komşular arasındaki eğimler hesaplanır ve ortanca değerleri kullanılarak yerel bir ilerleme eğilimi belirlenir. Ortanca kullanılması, tek bir aşırı sapmanın bu eğilimi fazla değiştirmesini önler.

İncelenen noktanın yerel eğilimden kuzey–güney yönündeki uzaklığı şu eşiği aşarsa nokta düzeltme adayı olur:

$$
\text{Eşik}=\max\left(50\text{ metre},\;3\times\text{yerel yayılım}\right)
$$

$$
\text{Yerel yayılım}=\text{medyan}\left(\lvert r_i\rvert\right)\times1{,}4826
$$

- **$r_i$:** Komşu noktanın hesaplanan yerel eğilimden kuzey–güney yönündeki farkıdır.
- **Medyan:** Mutlak farklar sıralandığında ortada kalan değerdir.
- **1,4826:** MAD yönteminde kullanılan normal dağılıma göre ölçekleme katsayısıdır; medyan farkını standart sapmayla karşılaştırılabilir bir yayılım ölçeğine taşır.
- **3:** Yerel yayılımın üç katı kadar tolerans tanımlar.
- **max:** İki değerden büyüğünü seçer; varsayılan eşik 50 metrenin altına düşmez.

Buradaki yerel yayılım yaklaşık bir ölçüdür. Artıkların normal dağılımı doğrulanmış değildir; eşik kesin bir güven sınırı olarak yorumlanmaz. 50 metre ve komşuluk boyutu ayarlardan değiştirilebilir.

Yalnızca mesafeye bakılarak düzeltme yapılmaz. O noktaya katkı veren seferlerin, komşu kesitlerdeki seferlerle ne kadar örtüştüğü de kontrol edilir. Katkı veren sefer kümesi belirgin biçimde değişmişse ve nokta yerel eğilimden fazla uzaklaşmışsa, nokta bu eğilime yaklaştırılır. Düzeltme `was_adjusted=true` olarak kaydedilir; önceki kuzey koordinatı `raw_y` alanında tutulur.

Aynı seferler komşu kesitlerde de benzer bir kıvrımı destekliyorsa düzeltme uygulanmaz. Böylece kısa bir sıçrama hafifletilirken bütün rota zorla düzleştirilmez. Bu kontrol, kıvrımın gerçek olduğunu kesin olarak kanıtlamaz; referansların tutarlılığını esas alır.

<a name="koridor"></a>

### 10. Anomali koridoru oluşturma

Her kesitte ortalama ile en dıştaki uygun referans arasındaki mesafe $x$ olarak alınır. Referansın dışına, ortalamadan uzaklaşan yönde bu mesafenin **1,75 katı** kadar ek pay bırakılır:

$$
R=x+1{,}75x=2{,}75x
$$

Burada $R$, ortalamadan koridorun tek tarafındaki sınıra olan uzaklıktır. Örneğin referans ortalamadan 40 metre uzaktaysa, referanstan dışarı doğru 70 metre daha ilerlenir. Koridor sınırı ortalamadan 110 metre uzaklıkta oluşur. Aynı uzaklık karşı tarafa da uygulanır; bu kesitte toplam koridor genişliği 220 metre olur.

Yeşil sınır noktaları bu uzaklıklardan hesaplanır ve üst-alt tarafta kendi sıralarında çizgilerle birleştirilir. Koridor ortalama merkezli ve simetriktir. Çember veya dairesel tampon kullanılmaz. Referansların yayılımı arttığında koridor genişler, azaldığında daralır. Ani daralmaları önlemek ve referansları kapsamak için komşu kesitlerin en büyük sapması da hesaba katılabilir; bu nedenle yerel sınır tek bir kayda göre hesaplanan mesafeden daha dışarıda kalabilir.

Mevcut kodda $x$, aynı doğu koordinatındaki kuzey–güney kesitinde ölçülür; kıvrımlı ortalama çizgiye en kısa dik mesafe değildir. Tam çakışan referanslarda sıfır genişlikli poligon oluşmasını önlemek için 0,01 metre sayısal alt sınır kullanılır.

![Referans rotalar, kırmızı ortalama rota ve yeşil anomali koridoru](docs/images/mean-path-corridor-tr.png)

*Referans rotalardan hesaplanan kırmızı ortalama rota ve bu rotayı merkez alan yeşil koridor. Görselde ortalama–referans uzaklığı x, referansın dışındaki ek mesafe 1,75x olarak gösterilir.*

Bu koridor, referans hareketlerden farklılaşan konumları incelemek için bir başlangıç sağlar. Koridor dışında olmak tek başına tehlikeli veya yasa dışı hareket kanıtı değildir. Tahmini rota bağlantıları kara/deniz maskesiyle otomatik doğrulanmaz.

### 11. Ortalama ve koridor betiğini QGIS'te kullanma

1. İlk aşamada üretilen AIS **nokta katmanlarını** QGIS'te açık tut.
2. QGIS Python Konsolu editöründen [ais_mean_manual.py](ais_mean_manual.py) dosyasını açıp çalıştır.
3. Ayar penceresinde kullanılacak nokta katmanlarını ve çıktı klasörünü seç. Gerekirse tarih aralığı ile zaman, MMSI ve sefer alanlarını belirt.
4. Hesaplama için metre cinsinden bir projeksiyon kullan. Esbjerg örneğinde `EPSG:32632` kullanılır; harita projesinin CRS'si farklı olabilir.
5. Harita üzerinde sol tıklayarak köşeler ekle. Sağ tık veya Enter alanı tamamlar ve hesaplamayı başlatır. Backspace/Delete son köşeyi siler; Esc çizimi iptal eder.

| Çıktı | İçeriği |
| --- | --- |
| `mean_ais-1` | Kırmızı ortalama noktalar; destek, tahmin, düzeltme ve süre bilgileri. |
| `mean_path1` | Ortalama noktaları birleştiren kesintisiz kırmızı rota. |
| `coridor_1` / `coridor_points_1` | Yeşil koridor sınır çizgileri ve bunları oluşturan noktalar. |
| `coridor_area_1` / `selection_1` | Koridor poligonu ve manuel seçim alanı; başlangıçta gizlidir. |
| `report.html` / `summary.json` | Yöntem, ayarlar, tahminler ve kontrol sonuçları. |
| CSV dökümleri | Gün bazında tamamlama, referans–ortalama farkları, ortalama noktalar ve sınır noktaları. |

Sonraki sonuçlarda numara artar. Kaynak AIS katmanları değiştirilmez ve yeni referans nokta/rota katmanları oluşturulmaz; referanslar hesaplamada kullanılır ve farkları dökümlere yazılır. Öznitelik tablosundaki `mean_elapsed`, süreyi `00:12:32,44` biçiminde gösterir. Hesaplamalarda kullanılan sayısal saniye değeri de korunur. Süre başlangıcı aynı gün ve seferin yüklü ilk kaydıdır; doğrulanmış rıhtım kalkışı değildir.

Daha önce kaydedilen sonuçları hesaplamayı tekrarlamadan açmak için [open_manual_results.py](open_manual_results.py) kullanılabilir. Bu betik önce ana Python dosyasını, ardından tamamlanmış sonuç klasörünü seçtirir.

[Başa dön](#top) · [English: mean path](#mean-path) · [English: corridor](#corridor)


*Not: Python betiklerinin hazırlanmasında yapay zekâ desteğinden yararlanılmıştır.*

---

<a name="english"></a>

## English

[Mean path](#mean-path) · [Corridor](#corridor) · [Türkçe](#top)


I wrote a Python script for QGIS to extract vessel trips that left a selected area and travelled in a specified direction from historical AIS records. The tool can be used with different study areas. As an example, I examined trips travelling west from Esbjerg Harbour into the North Sea.

![Offshore tracks in the example study area](docs/images/offshore-tracks.png)

*Trips followed a shared channel out of Esbjerg and branched once they reached open water.*

### 1. AIS data and date range

I obtained the data from the Danish [historical AIS archive](https://aisdata.ais.dk/). Daily files were named `aisdk-YYYY-MM-DD.zip`. I downloaded the archives for 1–27 October 2026 and gathered the extracted CSVs under one parent folder.

![Daily files in the Danish AIS archive](docs/images/ais-archive.png)

I set the date range in the following lines at the top of [ais_path_filter.py](ais_path_filter.py). To use another period, change the two dates. The script included both the first and last day in UTC. With `csv_folder` blank, I selected the parent folder in QGIS.

```python
csv_folder = ""
start_date = "2026-10-01"
end_date = "2026-10-27"
```

The script expected the Danish archive fields `Timestamp`, `Type of mobile`, `MMSI`, `Latitude` and `Longitude`. In the image below, I showed a CSV schema from a different provider. To use that file, first adapt its fields and verify that the `SHIP_ID` values map to MMSIs.

![Raw CSV example from a different provider](docs/images/csv-schema-example.png)

### 2. Origin area, sea mask and target

In the Esbjerg example, I used [esbjerg.gpkg](examples/esbjerg.gpkg) as the port departure filter. The polygon layer inside the file is named `esbjerg`. The script used AIS observations inside this polygon to identify candidate trips. For another port, set `origin_layer_name` to the name of the polygon layer inside the new GeoPackage.

I used the sea mask to separate marine observations from records on land and inland waters. When a layer name was entered in `sea_layer_name`, the script processed only AIS points that intersected that polygon. I added `target_layer_name` to require a trip to reach a specific offshore area. When a target was defined, the script looked for at least one AIS point recorded outside the origin that intersected the target polygon. This condition selected trips that reached the target area and provided no information about the port where the trip ended.

![Example water polygon around Esbjerg Harbour and its channel](docs/images/example-water-polygon.png)

*Water polygon around the harbour and channel. To retain offshore tracks, the mask used should also cover the marine area under study.*

```python
origin_layer_name = "esbjerg"
sea_layer_name = ""
target_layer_name = ""
exit_direction = "W"
```

I left the sea mask and target optional. I used the example GeoPackage as the departure filter. The sea mask requires a separate layer. To use either one, enter the relevant GeoPackage layer name in the blank setting. I made the direction selectable as `W` (west), `E` (east), `N` (north) or `S` (south).

### 3. How I selected trips

When selecting westbound trips, I wanted to retain vessel movements through the harbour exit as well. The script first found the MMSIs of Class A and Class B vessels observed inside the origin. On the second pass, it also collected records outside the area for the same vessels and date range, and ordered each MMSI’s positions by time.

| Criterion | Setting and application in the example study |
| --- | --- |
| Departure detection | The script required 2 observations spanning at least 60 seconds inside the origin and at least 3 observations after the exit. For accepted trips, it also retained the last continuous visit inside the origin. |
| Westward progress | At least one observation passed `0.01°` west of the polygon’s westernmost longitude. The greatest westward progress from the last position inside the origin reached at least 5 km and equalled or exceeded the maximum north–south displacement. |
| Trip splitting | The script split a trip when consecutive observations were more than 60 minutes apart or the speed inferred from their positions exceeded 80 knots. |

I compared forward and lateral displacement to separate trips that initially travelled west and then turned mainly north or south. The script determined direction from the time-ordered AIS positions. `Heading` indicated where the bow was pointing, `COG` indicated course over ground, and `SOG` indicated speed over ground. The script wrote `COG` and `SOG` to the point output. It used none of these fields as thresholds for direction or position jumps.

```python
edge_margin_degrees = 0.01
min_forward_metres = 5000
min_forward_cross_ratio = 1.0
gap_minutes = 60
jump_knots = 80
```

### 4. Running in QGIS and outputs

I ran the main script from the QGIS Python Console editor. When prompted for the origin area, I selected the example `esbjerg.gpkg`. On the first run, I answered **No** to **Reuse previous staged data** and selected the parent CSV folder and the output folder. The script added point and line layers for accepted trips to QGIS.

| Output | Contents |
| --- | --- |
| `trip_points.csv` / `ais_DD-MM` | Timestamped AIS points for accepted trips. |
| `trip_paths.csv` / `path_DD-MM` | Trip lines formed by connecting the points in chronological order. |
| `direction_review.csv` | Forward and lateral displacement, boundary and target conditions, and acceptance decision for each candidate. |
| `summary.json` | Run settings, the number of distinct MMSIs seen inside the origin, and the number of accepted trips. |

![Attribute table for trip points in QGIS](docs/images/point-attributes.png)

*Rows with `trip_id = 6157` showed different AIS observations from the same trip. The `mmsi` identified the vessel, and the `trip_id` identified the trip within that run.*

### 5. How I interpreted the results

In the harbour close-up, I saw trips converge along the same channel segment. In the offshore overview, I saw them branch into different routes. Given the width of the origin area, I treated these results as **candidate trips** that met my area and direction criteria. Confirming that a trip started at a specific berth requires inspecting the observations inside the harbour separately.

![Trips around the harbour and channel](docs/images/harbour-tracks.png)

In the timestamped example, two AIS observations were 13 minutes and 29 seconds apart. The script connected the points with a line. I did not interpret that segment as the vessel’s observed route because there were no records showing the path it took during that interval.

![Gap between two AIS observations shown with timestamp labels](docs/images/ais-observation-gap.png)

### 6. Mean path and corridor stage

After trips have been extracted with [AIS Path Filter](ais_path_filter.py), [ais_mean_manual.py](ais_mean_manual.py) is used to evaluate similar paths together. This second stage derives a shared mean path from vessels travelling along similar routes on different dates and creates an anomaly corridor whose width varies with the spread of the reference paths.

The project is still under development. A manual area selection is currently used to identify the path family to be examined. The mean-path script uses AIS point layers already loaded and checked in QGIS; it does not rescan the raw CSV archive. Eastbound and westbound movements are processed separately.

<a name="mean-path"></a>

### 7. Creating the mean path

Suitable AIS records inside the manually enclosed area are selected first. If at least **47.5%** of the valid unique records for the same MMSI and UTC day lie inside the area, suitable records outside the polygon for that day are also considered. The denominator includes only records available in the checked loaded layers. Different days for the same vessel are kept separate. Different trips remain separate when a `trip_id` field is available.

Vessel positions are matched at shared sections. For east–west paths, this version uses sections at common easting coordinates. When a record does not fall exactly on a section, its position is interpolated between consecutive observations. Reference positions at the same stage of spatial progress can then be compared.

The arithmetic mean of the reference positions is calculated at each section:

$$
\bar{y}_k = \frac{y_{1k}+y_{2k}+\cdots+y_{nk}}{n}
$$

Here, $n$ is the number of voyages contributing to that section. Each voyage contributes one position; a vessel reporting more frequently receives no additional weight. The red mean points are connected in order to form the mean path.

Data gaps are estimated from neighbouring positions. Short abrupt deviations are reviewed locally while bends consistently supported by the references are retained. Estimated and adjusted points are identified in the attribute table.

### 8. Filling data gaps

The mean points on either side of a gap are identified. New points are placed between them using the selected section spacing. Their positions are calculated by linear interpolation:

$$
P(t)=(1-t)P_A+tP_B,\qquad 0\leq t\leq1
$$

| Symbol | Meaning |
| --- | --- |
| $P_A$ | Known position at the start of the gap. |
| $P_B$ | Known position at the end of the gap. |
| $t$ | Fractional progress between the positions; it is not a time or duration. |
| $P(t)$ | Estimated position at that fraction. |

The X and Y coordinates are calculated separately. At the midpoint, $t=0.5$ places the new position halfway between the endpoints. If the elapsed times at the endpoints are 10 and 14 minutes, the midpoint is assigned 12 minutes.

These points are not actual AIS observations. Points created entirely to fill a gap are marked `is_estimated=true` and `n_refs=0` in the QGIS attribute table. Low-support positions derived from one voyage may also be marked as estimated; those points have `n_refs=1`. The method fills the gap with a straight connection and cannot recover the vessel's actual turns within the missing interval. Longer gaps involve greater uncertainty.

### 9. Reviewing abrupt deviations

Each mean point is compared with the previous 5 and following 5 neighbouring points by default. Where this window is available on both sides, slopes between the neighbours are calculated and their medians are used to establish a local trend. The median limits the effect of an individual extreme deviation on that trend.

A point becomes a correction candidate if its northing difference from the local trend exceeds this threshold:

$$
\text{Threshold}=\max\left(50\text{ metres},\;3\times\text{local spread}\right)
$$

$$
\text{Local spread}=\text{median}\left(\lvert r_i\rvert\right)\times1.4826
$$

- **$r_i$:** Northing residual of a neighbouring point relative to the local trend.
- **Median:** Middle value after the absolute residuals are sorted.
- **1.4826:** Normal-consistency scaling factor used with MAD; it puts the median residual on a scale comparable to standard deviation.
- **3:** Sets a tolerance of three times the local spread.
- **max:** Selects the larger value; the default threshold cannot fall below 50 metres.

This local spread is an approximate measure. Normality of the residuals has not been established, so the threshold is not an exact confidence limit. The 50-metre setting and neighbourhood size can be changed in the dialog.

Distance alone does not determine whether a point is corrected. The overlap between voyages contributing to that point and those contributing to neighbouring sections is also checked. If the contributor set changes substantially and the point lies too far from the local trend, its position is moved towards that trend. The change is recorded as `was_adjusted=true` and the original northing is retained in `raw_y`.

If the same voyages support a similar bend in neighbouring sections, no correction is applied. A short excursion can therefore be reduced without forcing the entire path into a straight line. This check does not prove that a bend is real; it uses consistency among the references.

<a name="corridor"></a>

### 10. Creating the anomaly corridor

At each section, $x$ is the distance from the mean to the outermost suitable reference. An extra distance of **1.75 times** this value is added beyond the reference in the direction away from the mean:

$$
R=x+1.75x=2.75x
$$

Here, $R$ is the distance from the mean to the boundary on one side of the corridor. If the reference is 40 metres from the mean, the boundary is placed a further 70 metres beyond it. The boundary is therefore 110 metres from the mean. The same distance is applied on the opposite side, giving a total corridor width of 220 metres at that section.

Green boundary points are calculated from these distances and connected in order along the upper and lower sides. The corridor is symmetric about the mean. Circles and circular buffers are not used. The corridor widens where the references spread out and narrows where they converge. Maximum deviations from neighbouring sections may also be included to avoid abrupt narrowing and retain reference coverage, so the local boundary can lie farther out than a distance calculated from a single observation.

In the current code, $x$ is measured along the north–south section at the same easting. It is not the shortest perpendicular distance to a curved mean path. A numerical floor of 0.01 metres prevents a zero-width polygon when reference positions coincide exactly.

![Reference paths, the red mean path and the green anomaly corridor](docs/images/mean-path-corridor-en.png)

*The red mean path is calculated from the reference paths and forms the centre of the green corridor. The image labels the mean-to-reference distance as x and the extra outward distance beyond the reference as 1.75x.*

The corridor provides a starting point for examining positions that differ from the reference movements. Being outside it is not sufficient evidence of dangerous or unlawful activity. Estimated path connections are not automatically checked against a land/sea mask.

### 11. Using the mean-path and corridor script in QGIS

1. Keep the AIS **point layers** produced in the first stage open in QGIS.
2. Open [ais_mean_manual.py](ais_mean_manual.py) in the QGIS Python Console editor and run it.
3. Select the point layers and output folder in the dialog. Set the date range and time, MMSI or trip fields if needed.
4. Use a projected calculation CRS in metres. The Esbjerg example uses `EPSG:32632`; the map project's CRS may differ.
5. Add polygon vertices with left clicks. Right click or Enter completes the selection and starts processing. Backspace/Delete removes the last vertex and Esc cancels the drawing.

| Output | Contents |
| --- | --- |
| `mean_ais-1` | Red mean points with support, estimate, correction and elapsed-time attributes. |
| `mean_path1` | Continuous red path connecting the mean points. |
| `coridor_1` / `coridor_points_1` | Green corridor boundary lines and the points used to build them. |
| `coridor_area_1` / `selection_1` | Corridor polygon and manual selection area; initially hidden. |
| `report.html` / `summary.json` | Method, settings, estimates and verification results. |
| CSV reports | Daily expansion decisions, reference-to-mean differences, mean points and boundary points. |

The number increases for subsequent results. Source AIS layers remain unchanged. New reference point/path layers are not created; references are used internally and their differences are written to the reports. In the attribute table, `mean_elapsed` displays a duration such as `00:12:32,44`. Numeric elapsed seconds are retained for calculations. The time origin is the first loaded record for the same voyage and day rather than a confirmed berth departure.

To reopen saved results without repeating the calculation, run [open_manual_results.py](open_manual_results.py). It first asks for the main Python script and then for the completed result folder.

[Back to top](#top) · [Türkçe: ortalama rota](#ortalama-rota) · [Türkçe: koridor](#koridor)

*Note: AI tools assisted with the preparation of the Python scripts.*
