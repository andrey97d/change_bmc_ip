import csv
import getpass
import ipaddress
import json
import os
import time
from pathlib import Path

import requests
import urllib3

# Все файлы лежат рядом со скриптом.
os.chdir(Path(__file__).resolve().parent)
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
path = "/redfish/v1/Managers/Self/EthernetInterfaces/eth0"


def log(ip, result):
    print(ip, result, flush=True)
    record = {"time": time.ctime(), "old": ip, "message": result}
    with open("journal.jsonl", "a") as file:
        file.write(json.dumps(record, ensure_ascii=False) + "\n")


# 1. Читаем таблицу и проверяем адреса.
with open("plan.csv", encoding="utf-8-sig") as file:
    separator = ","
    if ";" in file.readline():
        separator = ";"
    file.seek(0)
    servers = list(csv.DictReader(file, delimiter=separator))

if not servers:
    raise SystemExit("В plan.csv нет серверов.")

used = []
for server in servers:
    old = server["old_ip"].strip()
    new = server["new_ip"].strip()
    mask = server["mask"].strip()
    gateway = server["gateway"].strip()

    network = ipaddress.IPv4Network(new + "/" + mask, strict=False)
    if str(network.netmask) != mask or network.prefixlen == 0:
        raise SystemExit("Неверная маска: " + mask)
    for address in [old, new, gateway]:
        ip = ipaddress.IPv4Address(address)
        if ip.is_multicast or ip.is_loopback or ip.is_reserved or address.startswith("0."):
            raise SystemExit("Недопустимый IP: " + address)
    for address in [new, gateway]:
        ip = ipaddress.IPv4Address(address)
        if ip not in network or ip == network.network_address or ip == network.broadcast_address:
            raise SystemExit("Проверьте IP и шлюз для " + old)
    for address in [old, new]:
        if address in used:
            raise SystemExit("Повтор IP: " + address)
        used.append(address)

    server["old_ip"] = old
    server["target"] = {"Address": new, "SubnetMask": mask, "Gateway": gateway}


for server in servers:
    old = server["old_ip"]
    target = server["target"]
    if target["Gateway"] in used:
        raise SystemExit("Шлюз совпадает с IP сервера.")
    print(old, "->", target["Address"], target["SubnetMask"], target["Gateway"])

# 2. До записи читаем текущие настройки.
login = input("Логин BMC: ")
password = getpass.getpass("Пароль: ")
auth = (login, password)
macs = []

for server in servers:
    old = server["old_ip"]
    url = "https://" + old + path
    try:
        reply = requests.get(url, auth=auth, verify=False, timeout=10, allow_redirects=False)
        if reply.status_code != 200:
            raise SystemExit(f"{old} — ошибка чтения HTTP {reply.status_code}")
        data = reply.json()
    except requests.RequestException as error:
        raise SystemExit(f"{old} — ошибка чтения: {error}")

    if data["DHCPv4"]["DHCPEnabled"] is not False:
        raise SystemExit(old + " — включён DHCP")
    if len(data["IPv4Addresses"]) != 1 or len(data["IPv4StaticAddresses"]) != 1:
        raise SystemExit(old + " — нужен один статический IP")
    current = data["IPv4Addresses"][0]
    if current["Address"] != old:
        raise SystemExit(old + " — IP не совпадает с eth0")
    for key in ["Address", "SubnetMask", "Gateway"]:
        if not current[key] or current[key] != data["IPv4StaticAddresses"][0][key]:
            raise SystemExit(old + " — проверьте " + key)
    mac = data["MACAddress"]
    if not mac or mac.lower() in macs:
        raise SystemExit(old + " — MAC отсутствует или повторяется")
    macs.append(mac.lower())
    server["etag"] = reply.headers.get("ETag") or data.get("@odata.etag")
    log(old, f"MAC {mac}, исходные настройки {current}")


# 3. Одно подтверждение для всех серверов.
print("Будет изменено серверов:", len(servers))
if input("Для записи введите ДА: ") != "ДА":
    print("Отменено.")
    raise SystemExit(0)


# 4. Отправляем новые настройки.
accepted = 0
sent = 0
for server in servers:
    old = server["old_ip"]
    target = server["target"]
    url = "https://" + old + path

    headers = {}
    if server["etag"]:
        headers["If-Match"] = server["etag"]

    sent += 1
    log(old, "Отправляю настройки для " + target["Address"])
    try:
        reply = requests.patch(
            url,
            json={"IPv4StaticAddresses": [target]},
            headers=headers,
            auth=auth,
            verify=False,
            timeout=15,
            allow_redirects=False
        )
    except requests.RequestException as error:
        log(old, "Результат неизвестен: " + str(error))
        continue

    log(old, f"HTTP {reply.status_code} {reply.text[:500]}")
    if reply.status_code not in [200, 202, 204]:
        print("Ошибка HTTP. Останавливаю отправку.")
        break
    if "ExtendedInfo" in reply.text or '"error"' in reply.text:
        print("Проверьте ответ BMC. Останавливаю отправку.")
        break
    accepted += 1


print("По плану:", len(servers), "Отправлено:", sent, "Принято:", accepted)
if accepted != len(servers):
    raise SystemExit(1)
