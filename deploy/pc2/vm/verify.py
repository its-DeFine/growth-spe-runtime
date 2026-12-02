#!/usr/bin/python3
"""Check actual libvirt boot, network and Docker state without a live model or a signature."""
import argparse
import json
from pathlib import Path
from xml.etree import ElementTree as ET

import libvirt

from guest import execute


def check(ok, name):
    if not ok:
        raise SystemExit("Incomplete: " + name)
    print("verified " + name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("domain")
    parser.add_argument("receipt", type=Path)
    args = parser.parse_args()
    receipt = json.loads(args.receipt.read_bytes())
    conn = libvirt.openReadOnly("qemu:///system")
    try:
        domain = conn.lookupByName(args.domain)
        check(domain.name() == receipt["domain"] and domain.UUIDString() == receipt["uuid"], "guest identity")
        check(domain.isActive() and domain.isPersistent() and domain.autostart(), "persistent guest and boot autostart")
        xml = ET.fromstring(domain.XMLDesc(0))
        check(xml.find("os").get("firmware") == "efi", "UEFI boot")
        iface, = xml.findall("devices/interface")
        net = conn.networkLookupByName(iface.find("source").get("network"))
        check(net.name() == args.domain and net.isActive() and net.isPersistent() and net.autostart(), "dedicated boot network")
        filt = conn.nwfilterLookupByName(iface.find("filterref").get("filter"))
        rules = ET.fromstring(filt.XMLDesc(0))
        check(rules.find("rule/mac[@protocolid='ipv4']") is not None, "IPv4 Ethernet passage to the IP rules")
        check(any(r.get("action") == "drop" and r.find("all[@dstipaddr='100.64.0.0']") is not None
                  for r in rules.findall("rule")), "private egress policy")
    finally:
        conn.close()
    # QEMU guest agent executes remote commands only on a read/write operator connection.
    conn = libvirt.open("qemu:///system")
    try:
        domain = conn.lookupByUUIDString(receipt["uuid"])
        for name, argv in [
            ("guest startup", ["/usr/bin/cloud-init", "status", "--wait"]),
            ("Docker boot enablement", ["/usr/bin/systemctl", "is-enabled", "docker.service"]),
            ("Docker engine", ["/usr/bin/docker", "info", "--format", "{{.ServerVersion}}"]),
            ("Docker Compose", ["/usr/bin/docker", "compose", "version", "--short"]),
        ]:
            status, out, _ = execute(domain, argv, timeout=120)
            check(status == 0, name)
            print(out.decode().strip())
    finally:
        conn.close()


if __name__ == "__main__":
    main()
