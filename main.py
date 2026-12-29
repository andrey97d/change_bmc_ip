import csv
import getpass
import ipaddress
import json
import time
from pathlib import Path

import requests
import urllib3

folder = Path(__file__).resolve().parent
path = "/redfish/v1/Managers/Self/EthernetInterfaces/eth0"
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


# Эти три функции помогают основному коду. Сам сценарий начинается с шага 1.
def log(ip, message):
    print(ip, message, flush=True)
    record = {"time": time.ctime(), "old": ip, "message": message}
    line = json.dumps(record, ensure_ascii=False)
    with open(folder / "journal.jsonl", "a", encoding="utf-8") as file:
        print(line, file=file)


def check_addresses(old_ip, new_ip, mask, gateway):
    for address in [old_ip, new_ip, gateway]:
        ip = ipaddress.IPv4Address(address)
        if ip.is_multicast or ip.is_loopback or ip.is_reserved or address.startswith("0."):
            raise SystemExit("Недопустимый IP: " + address)

    network = ipaddress.IPv4Network(new_ip + "/" + mask, strict=False)
    if str(network.netmask) != mask or network.prefixlen == 0:
        raise SystemExit("Неверная маска: " + mask)

    # Адрес сети и широковещательный адрес нельзя назначать устройствам.
    for address in [new_ip, gateway]:
        ip = ipaddress.IPv4Address(address)
        if ip not in network:
            raise SystemExit("Адрес вне подсети: " + address)
        if ip == network.network_address or ip == network.broadcast_address:
            raise SystemExit("Служебный адрес подсети: " + address)


def check_bmc(old_ip, data):
    dhcp = data["DHCPv4"]["DHCPEnabled"]
    if dhcp is not False:
        raise SystemExit(old_ip + " — проверьте DHCP")

    # Сравниваем действующие настройки с сохранёнными на BMC.
    active = data["IPv4Addresses"]
    saved = data["IPv4StaticAddresses"]
    if len(active) != 1 or len(saved) != 1:
        raise SystemExit(old_ip + " — нужен один статический IP")

    current = active[0]
    static = saved[0]
    if current["Address"] != old_ip:
        raise SystemExit(old_ip + " — IP не совпадает с eth0")

    for key in ["Address", "SubnetMask", "Gateway"]:
        if not current[key] or current[key] != static[key]:
            raise SystemExit(old_ip + " — проверьте " + key)


# 1. Читаем plan.csv. Одна строка — один сервер.
with open(folder / "plan.csv", encoding="utf-8-sig") as file:
    lines = file.readlines()

if not lines:
    raise SystemExit("Файл plan.csv пуст.")

separator = ","
if ";" in lines[0]:
    separator = ";"

rows = csv.DictReader(lines, delimiter=separator)
servers = list(rows)
if not servers:
    raise SystemExit("В plan.csv нет серверов.")


# 2. Проверяем адреса до подключения к серверам.
used_ips = []
for server in servers:
    for column in ["old_ip", "new_ip", "mask", "gateway"]:
        server[column] = server[column].strip()

    old_ip = server["old_ip"]
    new_ip = server["new_ip"]
    mask = server["mask"]
    gateway = server["gateway"]
    check_addresses(old_ip, new_ip, mask, gateway)

    for ip in [old_ip, new_ip]:
        if ip in used_ips:
            raise SystemExit("Повтор IP: " + ip)
        used_ips.append(ip)

    server["url"] = f"https://{old_ip}{path}"
    print(old_ip, "->", new_ip, mask, gateway)

# Теперь в used_ips есть адреса из всех строк, включая последнюю.
for server in servers:
    if server["gateway"] in used_ips:
        raise SystemExit("Шлюз совпадает с IP сервера.")


# 3. GET — читаем настройки всех BMC до первой записи.
login = input("Логин BMC: ")
password = getpass.getpass("Пароль: ")
auth = (login, password)
macs = []

for server in servers:
    old_ip = server["old_ip"]
    try:
        reply = requests.get(
            server["url"],
            auth=auth,
            verify=False,
            timeout=10,
            allow_redirects=False
        )
        if reply.status_code != 200:
            raise SystemExit(f"{old_ip} — ошибка чтения HTTP {reply.status_code}")
        data = reply.json()
    except requests.RequestException as error:
        raise SystemExit(f"{old_ip} — ошибка чтения: {error}")

    check_bmc(old_ip, data)
    mac = data["MACAddress"]
    if not mac or mac.lower() in macs:
        raise SystemExit(old_ip + " — MAC отсутствует или повторяется")
    macs.append(mac.lower())

    # ETag — версия настроек. При записи BMC сможет проверить, что они не изменились.
    etag = reply.headers.get("ETag")
    if not etag:
        etag = data.get("@odata.etag")
    server["etag"] = etag

    current = data["IPv4Addresses"][0]
    log(old_ip, f"MAC {mac}, исходные настройки {current}")


# 4. Подтверждаем запись один раз для всей таблицы.
total = len(servers)
print("Будет изменено серверов:", total)
answer = input("Для записи введите ДА: ")
if answer != "ДА":
    print("Отменено.")
    raise SystemExit(0)


# 5. PATCH — отправляем IP, маску и шлюз одним запросом на каждый BMC.
sent = 0
accepted = 0
for server in servers:
    old_ip = server["old_ip"]
    new_ip = server["new_ip"]
    settings = {
        "Address": new_ip,
        "SubnetMask": server["mask"],
        "Gateway": server["gateway"]
    }
    data = {"IPv4StaticAddresses": [settings]}

    headers = {}
    if server["etag"]:
        headers["If-Match"] = server["etag"]

    log(old_ip, "Отправляю настройки для " + new_ip)
    sent += 1
    try:
        reply = requests.patch(
            server["url"],
            json=data,
            headers=headers,
            auth=auth,
            verify=False,
            timeout=15,
            allow_redirects=False
        )
    except requests.RequestException as error:
        # Связь могла пропасть при смене IP. Переходим к следующему BMC.
        log(old_ip, f"Результат неизвестен: {error}")
        continue

    status = reply.status_code
    text = reply.text
    log(old_ip, f"HTTP {status} {text[:500]}")
    if status not in [200, 202, 204]:
        print("Ошибка HTTP. Останавливаю отправку.")
        break
    if "ExtendedInfo" in text or '"error"' in text:
        print("Проверьте ответ BMC. Останавливаю отправку.")
        break
    accepted += 1


# 6. HTTP 202 означает, что BMC принял задачу.
print("По плану:", total, "Отправлено:", sent, "Принято:", accepted)
if accepted != total:
    raise SystemExit(1)
