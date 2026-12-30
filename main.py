
import http.client
import base64
import ssl
import json
import csv
import ipaddress
import getpass


username = input("Enter username: ")
password = getpass.getpass("Enter password: ")

credentials = f"{username}:{password}".encode("utf-8")
token = base64.b64encode(credentials).decode("utf-8")

headers = {
    "Authorization": f"Basic {token}",
    "Content-Type": "application/json",
    "If-Match": "*"
}

path = "/redfish/v1/Managers/Self/EthernetInterfaces/eth0"

context = ssl.create_default_context()
context.check_hostname = False
context.verify_mode = ssl.CERT_NONE


def request(ip, method, path, headers, body=None):
    connection = http.client.HTTPSConnection(
        ip,
        timeout=10,
        context=context
    )

    try:
        connection.request(
            method,
            path,
            headers=headers,
            body=body
        )

        response = connection.getresponse()
        status = response.status
        data = response.read()

    finally:
        connection.close()

    return status, data


def check_bmc(ip, bmc_data):
    current_dhcp = bmc_data["DHCPv4"]["DHCPEnabled"]
    current_ip = bmc_data["IPv4Addresses"][0]["Address"]

    if current_dhcp is False and current_ip == ip:
        return True
    else:
        return False


def build_payload(new_ip, new_mask, new_gateway):
    settings = {
        "Address": new_ip,
        "Gateway": new_gateway,
        "SubnetMask": new_mask
    }

    payload = {
        "IPv4StaticAddresses": [settings]
    }

    body = json.dumps(payload, indent=4)

    return body


def read_csv(filename):
    servers = []

    with open(file=filename, newline="") as csvfile:
        reader = csv.DictReader(csvfile, delimiter=";")

        for row in reader:
            servers.append(row)

    return servers


def validate_network(new_ip, new_mask, new_gateway):
    try:
        ip = ipaddress.IPv4Address(new_ip)

        network = ipaddress.IPv4Network(
            f"{new_ip}/{new_mask}",
            strict=False
        )

        gateway = ipaddress.IPv4Address(new_gateway)

        if gateway not in network:
            return False

        if ip == network.network_address:
            return False

        if ip == network.broadcast_address:
            return False

        if gateway == network.network_address:
            return False

        if gateway == network.broadcast_address:
            return False

        if ip == gateway:
            return False

    except ValueError:
        return False

    return True


def check_duplicates(servers):
    old_ips = set()
    new_ips = set()

    for server in servers:
        old_ip = server["old_ip"]
        new_ip = server["new_ip"]

        if old_ip in old_ips:
            print(f"Duplicate old IP: {old_ip}")
            return False

        if new_ip in new_ips:
            print(f"Duplicate new IP: {new_ip}")
            return False

        old_ips.add(old_ip)
        new_ips.add(new_ip)

    return True


servers = read_csv("plan.csv")

if check_duplicates(servers) is False:
    print("Duplicate IP addresses in plan.csv")
    raise SystemExit(1)


ready_servers = []
failed_servers = []
successful_servers = []
unknown_servers = []


# ========================================
# STAGE 1: PRECHECK
# ========================================

print("\n==== PRECHECK ====")

for server in servers:
    old_ip = server["old_ip"]
    new_ip = server["new_ip"]
    new_mask = server["mask"]
    new_gateway = server["gateway"]

    valid = validate_network(
        new_ip=new_ip,
        new_mask=new_mask,
        new_gateway=new_gateway
    )

    if valid is False:
        failed_servers.append(server)
        print(f"{old_ip}: Network validation failed")
        continue

    try:
        status, data = request(
            ip=old_ip,
            method="GET",
            path=path,
            headers=headers
        )

        if status != 200:
            failed_servers.append(server)

            if status == 401:
                print(f"{old_ip}: Authentication failed")

            elif status == 403:
                print(f"{old_ip}: Access denied")

            elif status == 404:
                print(f"{old_ip}: Redfish resource not found")

            else:
                print(f"{old_ip}: HTTP error {status}")

            continue

        data = json.loads(data)

        result = check_bmc(
            ip=old_ip,
            bmc_data=data
        )

        if result is False:
            failed_servers.append(server)
            print(f"{old_ip}: BMC check failed")
            continue

        else:
            ready_servers.append(server)
            print(f"{old_ip}: BMC check successful")

    except (OSError, http.client.HTTPException) as error:
        failed_servers.append(server)
        print(f"{old_ip}: GET request failed: {error}")
        continue

    except (json.JSONDecodeError, KeyError, IndexError, TypeError) as error:
        failed_servers.append(server)
        print(f"{old_ip}: JSON error: {error}")
        continue


print("\n==== PRECHECK RESULT ====")
print(f"All servers: {len(servers)}")
print(f"Ready servers: {len(ready_servers)}")
print(f"Failed servers: {len(failed_servers)}")


# ========================================
# STAGE 2: MIGRATION
# ========================================

print("\n==== MIGRATION ====")

for server in ready_servers:
    old_ip = server["old_ip"]
    new_ip = server["new_ip"]
    new_mask = server["mask"]
    new_gateway = server["gateway"]

    body = build_payload(
        new_ip=new_ip,
        new_mask=new_mask,
        new_gateway=new_gateway
    )

    try:
        status, data = request(
            ip=old_ip,
            method="PATCH",
            path=path,
            headers=headers,
            body=body
        )

        print(f"{old_ip} -> {new_ip}: HTTP {status}")

        if status not in (200, 202, 204):
            failed_servers.append(server)
            print(data.decode("utf-8", errors="replace"))

        else:
            successful_servers.append(server)

    except (OSError, http.client.HTTPException) as error:
        unknown_servers.append(server)
        print(f"{old_ip}: PATCH result unknown: {error}")


# ========================================
# STAGE 3: FINAL REPORT
# ========================================

print("\n==== FINAL RESULT ====")

print(f"All servers: {len(servers)}")
print(f"Accepted PATCH requests: {len(successful_servers)}")
print(f"Failed servers: {len(failed_servers)}")
print(f"Unknown servers: {len(unknown_servers)}")


print("\n==== ACCEPTED PATCH REQUESTS ====")

for server in successful_servers:
    print(f'{server["old_ip"]} -> {server["new_ip"]}')


print("\n==== FAILED SERVERS ====")

for server in failed_servers:
    print(f'{server["old_ip"]} -> {server["new_ip"]}')


print("\n==== UNKNOWN SERVERS ====")

for server in unknown_servers:
    print(f'{server["old_ip"]} -> {server["new_ip"]}')
