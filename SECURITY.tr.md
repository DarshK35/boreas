# Güvenlik politikası

[English](SECURITY.md) · **Türkçe**

Boreas root olarak çalışan bir servis (`boreasd`) kurar, laptopun donanım yazılımı arayüzlerine yazar ve
bir çekirdek modülü (`boreas-smu`) yükleyebilir. GPU arka uçları firmware ve cardwire'dır. eBPF GPU geçişi,
ayrıca kurulan resmî `cardwired` servisini sistem D-Bus'ı üzerinden kullanır. Bu yollardaki bir açık,
sıradan bir masaüstü uygulamasındaki hatadan daha önemli olabilir; bu yüzden lütfen özelden bildirin.

## Desteklenen sürümler

Güvenlik düzeltmeleri yalnızca son sürüme gelir. Daha eski bir sürüm kullanıyorsanız önce güncelleyin ve
sorunun hâlâ olup olmadığına bakın.

## Açık bildirmek

GitHub'ın özel formunu kullanın: [Açık bildir](../../security/advisories/new). Bildirimi yalnızca siz ve
proje sahibi görebilir.

Güvenlik sorunları için lütfen herkese açık bir issue ya da tartışma açmayın.

Eklemeniz işe yarayacak bilgiler:

- Boreas sürümü ve nasıl kurulduğu (`install.sh` ya da bir paket; paketli sürümü `pacman -Q boreas`
  gösterir)
- laptop modeli, dağıtım ve çekirdek sürümü (`uname -r`)
- bir saldırganın ne yapabildiği ve hangi konumdan (başka bir yerel kullanıcı, masaüstü kullanıcısının bir
  süreci, hazırlanmış bir dosya, ağ)
- yeniden üretme adımları ya da bir kavram kanıtı

## Neler sayılır

Örneğin:

- `wheel` grubunda olmayan bir kullanıcının `boreasd` ve soketi (`/run/boreas.sock`) üzerinden donanım
  ayarlarını değiştirebilmesi ya da pkexec ile `boreas-setup` çalıştırabilmesi
- kurulum betiği, uygulama içi güncelleme ya da servis üzerinden root olarak kod çalıştırmak veya dosya
  yazmak
- çekirdek modülüne okumaması veya yazmaması gereken bir şeyi okutmak ya da yazdırmak
- uygulama içi güncellemenin yayımlanan sürümden başka bir şey kurması

Belirli bir laptopta kötü davranan fan, güç ya da sıcaklık ayarları güvenlik sorunu değil, hatadır: bunlar
için lütfen normal bir [issue](../../issues/new/choose) açın.

## Sonrası

Proje sahibi en kısa sürede yanıt verir. Sorun doğrulanınca düzeltme yeni bir sürümle çıkar ve güvenlik
duyurusu onunla birlikte yayımlanır. Adınızın anılmasını istiyorsanız belirtin.
