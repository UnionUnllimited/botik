#!/bin/sh
# What the router knows about itself, in words (the fleet card's Diagnostics).
D=/tmp/titan
st="$(titan status 2>/dev/null)"
j() { printf '%s' "$st" | jsonfilter -e "$1" 2>/dev/null; }
day() { [ "${1:-0}" -gt 0 ] 2>/dev/null && date -d "@$1" '+%d.%m.%Y %H:%M' 2>/dev/null; }
yn() { [ "$1" = true ] && echo да || echo нет; }
svc() { case "$1" in direct) echo "напрямую, обход работает";; vpn) echo "через VPN";; searching) echo "ищет обход";; *) echo "${1:-неизвестно}";; esac; }
dev="$(uci -q get network.wan.device)"
ip="$(ubus call network.interface.wan status 2>/dev/null | jsonfilter -e '@["ipv4-address"][0].address' 2>/dev/null)"
echo "ИНТЕРНЕТ"
if [ "$(cat /sys/class/net/$dev/carrier 2>/dev/null)" = 1 ]; then echo "  кабель в WAN: есть"; else echo "  кабель в WAN: НЕТ"; fi
echo "  тип: $(uci -q get network.wan.proto), адрес: ${ip:-не выдан}"
case "$ip" in 192.168.*|10.*|172.1[6-9].*|172.2[0-9].*|172.3[01].*) echo "  стоит за другим роутером или в сети провайдера (адрес частный)";; esac
if [ -f $D/wan_down ]; then echo "  ПРОВАЙДЕР НЕ ПУСКАЕТ в интернет"; elif [ -n "$ip" ]; then echo "  интернет отвечает"; fi
echo
echo "ПОДПИСКА"
url="$(uci -q get titan.main.sub_url)"; tok="${url##*/}"; host="${url#*://}"; host="${host%%/*}"
if [ -z "$url" ]; then echo "  ССЫЛКИ НЕТ: роутер не активирован"; else echo "  ссылка: $host, токен ${tok%"${tok#????}"}…"; fi
if [ "$(j @.unpaid)" = true ]; then echo "  НЕ ОПЛАЧЕНА: VPN, YouTube и Discord выключены"; else echo "  оплачена до $(day "$(j @.expire)")"; fi
echo "  обновлена: $(day "$(j @.updated)")"
[ -n "$(j @.error)" ] && echo "  ошибка обновления: $(j @.error)"
echo
echo "VPN"
alive=$(titan nodes 2>/dev/null | grep -o '"alive":true' | wc -l)
srv="$(j @.server)"; [ "$srv" = auto ] && srv="авто, самый быстрый"
echo "  включён: $(yn "$(j @.enabled)"), работает: $(yn "$(j @.running)"), сервер: $srv"
echo "  серверов отвечает: $alive из $(j @.nodes)"
[ -f $D/all_dead ] && echo "  НИ ОДИН СЕРВЕР НЕ ОТВЕЧАЕТ"
[ "$(j @.failopen)" = true ] && echo "  VPN АВАРИЙНО ОТКЛЮЧЁН: заблокированное не откроется"
echo
echo "YOUTUBE И DISCORD"
echo "  YouTube: $(svc "$(j @.services.youtube.state)")"
echo "  Discord: $(svc "$(j @.services.discord.state)")"
echo
echo "WI-FI"
echo "  2,4 ГГц: $(uci -q get wireless.default_radio0.ssid), 5 ГГц: $(uci -q get wireless.default_radio1.ssid)"
n=0; for w in $(iwinfo 2>/dev/null | awk '/ESSID/{print $1}'); do n=$((n + $(iwinfo "$w" assoclist 2>/dev/null | grep -c dBm))); done
echo "  по Wi-Fi подключено: $n, всего в сети: $(wc -l < /tmp/dhcp.leases 2>/dev/null)"
f_ssid="$(titan-factory env 2>/dev/null | sed -n 's/^F_SSID=//p')"
[ -n "$f_ssid" ] && [ "$f_ssid" != "$(uci -q get wireless.default_radio0.ssid)" ] && echo "  клиент сменил название сети (на наклейке $f_ssid)"
echo
echo "ПАНЕЛЬ"
f_pass="$(titan-factory env 2>/dev/null | sed -n 's/^F_PASS=//p')"
if [ -n "$f_pass" ] && [ "$(uci -q get atl_panel.main.pass)" = "$f_pass" ]; then echo "  пароль как на наклейке"; else echo "  пароль клиент сменил"; fi
if [ "$(uci -q get atl_panel.main.setup_done)" = 1 ]; then echo "  первая настройка пройдена"; else echo "  первая настройка НЕ пройдена"; fi
echo
echo "ПОСЛЕДНЕЕ В ЖУРНАЛЕ"
tail -n 8 $D/titan.log 2>/dev/null | sed 's/^/  /'
echo
echo "ПРОШИВКА"
ota="$(uci -q get atl_panel.main.ota_url)"
case "$ota" in */test/*) ring="ТЕСТОВЫЙ, получает черновики";; "") ring="обычный";; *) ring="свой адрес: $ota";; esac
echo "  сборка $(cat /etc/titan_version 2>/dev/null), канал обновлений: $ring"
os="$(awk '{print $1}' /etc/titan_ota_status 2>/dev/null)"
case "$os" in no_update) os="новее нет";; update_available) os="есть новее";; not_in_rollout) os="ждёт своей очереди";; ok) os="поставлено";; download_failed) os="не скачалось";; sha_mismatch) os="файл повредился";; flash_failed) os="образ не подошёл";; no_image) os="нет образа для этой модели";; esac
[ -n "$os" ] && echo "  последняя проверка: $os, $(day "$(awk '{print $2}' /etc/titan_ota_status 2>/dev/null)")"
if [ -s /etc/titan/lastboot.log ]; then
  echo
  echo "ПЕРЕД ПРОШЛОЙ ПЕРЕЗАГРУЗКОЙ ($(head -n 1 /etc/titan/lastboot.log | sed 's/^== saved //; s/,.*//'))"
  grep -E 'titan|xray|frpc|nfqws|kernel' /etc/titan/lastboot.log | tail -n 8 | cut -c1-160 | sed 's/^/  /'
fi
