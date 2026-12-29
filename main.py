import base64
import http.client
import ssl
import csv
import getpass
import json
import time
from pathlib import Path


folder = Path(__file__).resolve().parent
path = "/redfish/v1/Managers/Self/EthernetInterfaces/eth0"
# Контроллеры используют самоподписанные сертификаты.
context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
context.check_hostname = False
context.verify_mode = ssl.CERT_NONE


# Одна функция для обоих запросов. Сам сценарий начинается с шага 1.
def request(ip, method, headers, body=None):
    timeout = 10
    if method == "PATCH":
        timeout = 15

    connection = http.client.HTTPSConnection(ip, timeout=timeout, context=context)
    try:
        connection.request(method, path, body=body, headers=headers)
        reply = connection.getresponse()
        text = reply.read().decode("utf-8", errors="replace")
        return reply.status, reply.getheader("ETag"), text
    finally:
        connection.close()



def log(ip, message):
    print(ip, message, flush=True)
    record = {"time": time.ctime(), "old": ip, "message": message}
    line = json.dumps(record, ensure_ascii=False)
    with open(folder / "journal.jsonl", "a", encoding="utf-8") as file:
        print(line, file=file)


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


# 2. Показываем значения из CSV без проверки адресации.
for server in servers:
    for column in ["old_ip", "new_ip", "mask", "gateway"]:
        server[column] = server[column].strip()
    print(server["old_ip"], "->", server["new_ip"], server["mask"], server["gateway"])


# 3. GET — читаем настройки всех BMC до первой записи.
login = input("Логин BMC: ")
password = getpass.getpass("Пароль: ")
# Redfish принимает логин и пароль в заголовке HTTP Basic.
credentials = login + ":" + password
token = base64.b64encode(credentials.encode("latin-1")).decode("ascii")
auth = "Basic " + token
macs = []

for server in servers:
    old_ip = server["old_ip"]
    try:
        headers = {"Authorization": auth}
        status, etag, text = request(old_ip, "GET", headers)
        if status != 200:
            raise SystemExit(f"{old_ip} — ошибка чтения HTTP {status}")
        data = json.loads(text)
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise SystemExit(f"{old_ip} — ошибка чтения: {error}")

    check_bmc(old_ip, data)
    mac = data["MACAddress"]
    if not mac or mac.lower() in macs:
        raise SystemExit(old_ip + " — MAC отсутствует или повторяется")
    macs.append(mac.lower())

    # ETag — версия настроек. При записи BMC сможет проверить, что они не изменились.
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

    headers = {"Authorization": auth, "Content-Type": "application/json"}
    if server["etag"]:
        headers["If-Match"] = server["etag"]

    log(old_ip, "Отправляю настройки для " + new_ip)
    sent += 1
    try:
        body = json.dumps(data)
        status, etag, text = request(old_ip, "PATCH", headers, body)
    except (OSError, http.client.HTTPException) as error:
        # Связь могла пропасть при смене IP. Переходим к следующему BMC.
        log(old_ip, f"Результат неизвестен: {error}")
        continue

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
