#!/usr/bin/python3
"""Create one new private KVM guest using a verified Debian cloud disk; never replace an existing object."""
import argparse
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import uuid
from pathlib import Path

IMAGE = "debian-13-genericcloud-amd64-20261130-2678.qcow2"
IMAGE_URL = f"https://cloud.debian.org/images/cloud/trixie/20261130-2678/{IMAGE}"
IMAGE_SHA512 = "f5bb8e84eb2b99de53f38b2cfaad68364bdcebace3007235c367678f03b628d18b09fc20ee214c25c85a6f3e6eb4cdb68fce9978337e8939ca1f35d76ecf8407"
VIRSH = ["virsh", "-c", "qemu:///system"]


def run(*args):
    return subprocess.check_output(args, text=True).strip()


def create_filter(domain, gateway):
    # DHCP and DNS on the dedicated link are the only private destinations.
    rules = [
        '<filterref filter="no-mac-spoofing"/>',
        '<rule action="accept" direction="inout" priority="-900"><arp/></rule>',
        # Ethernet filtering runs before the TCP/UDP rules. Pass IPv4 frames to that layer.
        '<rule action="accept" direction="inout" priority="800"><mac protocolid="ipv4"/></rule>',
        '<rule action="accept" direction="out" priority="-890"><udp srcportstart="68" dstportstart="67"/></rule>',
        f'<rule action="accept" direction="in" priority="-890"><udp srcipaddr="{gateway}" srcportstart="67" dstportstart="68"/></rule>',
    ]
    for proto in ("udp", "tcp"):
        rules.append(f'<rule action="accept" direction="out" priority="-885"><{proto} dstipaddr="{gateway}" dstportstart="53"/></rule>')
    for subnet in ("0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16", "172.16.0.0/12", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4"):
        addr, mask = subnet.split("/")
        rules.append(f'<rule action="drop" direction="out" priority="-800"><all dstipaddr="{addr}" dstipmask="{mask}"/></rule>')
    for port in ("80", "443"):
        rules.append(f'<rule action="accept" direction="out" priority="-700"><tcp dstportstart="{port}"/></rule>')
    rules += ['<rule action="accept" direction="in" priority="-600"><all state="ESTABLISHED,RELATED"/></rule>',
              '<rule action="drop" direction="inout" priority="900"><all/></rule>',
              '<rule action="drop" direction="inout" priority="900"><all-ipv6/></rule>',
              '<rule action="drop" direction="inout" priority="1000"/>']
    return f'<filter name="{domain}-egress" chain="root">' + "".join(rules) + '</filter>'


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("domain", help="New libvirt domain and network name")
    p.add_argument("subnet", type=ipaddress.IPv4Network, help="Unused private IPv4 /28")
    p.add_argument("base", type=Path, help=f"Cloud disk from {IMAGE_URL}")
    p.add_argument("work", type=Path, help="New private directory on the hypervisor")
    p.add_argument("--pool", default="images")
    a = p.parse_args()
    os.umask(0o077)
    if not re.fullmatch(r"[a-z][a-z0-9-]{1,25}", a.domain) or not re.fullmatch(r"[A-Za-z0-9_-]+", a.pool):
        p.error("Use simple alphanumeric libvirt names")
    if a.subnet.prefixlen != 28 or not any(a.subnet.subnet_of(ipaddress.IPv4Network(s)) for s in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        p.error("Choose an unused RFC1918 /28")
    for row in json.loads(run("ip", "-4", "-j", "route", "show", "table", "all")):
        if row.get("dst") not in (None, "default", "0.0.0.0/0") and a.subnet.overlaps(ipaddress.IPv4Network(row["dst"], strict=False)):
            p.error("Subnet overlaps an existing route")
    d = a.domain
    disk, seed = d + ".qcow2", d + "-seed.iso"
    for cmd, wanted in [(["list", "--all", "--name"], d), (["net-list", "--all", "--name"], d),
                        (["nwfilter-list"], d + "-egress"), (["vol-list", a.pool], disk),
                        (["vol-list", a.pool], seed)]:
        if wanted in run(*VIRSH, *cmd).split():
            p.error("Libvirt name already exists: " + wanted)
    with a.base.open("rb") as b:
        if hashlib.file_digest(b, "sha512").hexdigest() != IMAGE_SHA512:
            p.error("Base image does not match the pinned Debian release")
    info = json.loads(run("qemu-img", "info", "--output=json", a.base))
    if info["format"] != "qcow2" or info.get("backing-filename"):
        p.error("Expected a standalone qcow2 disk")
    work = a.work.resolve()
    work.mkdir(mode=0o700)
    domain_id = str(uuid.uuid4())
    gateway, start, end = (a.subnet[i] for i in (1, 2, -2))
    net = work / "network.xml"
    net.write_text(f'<network><name>{d}</name><forward mode="nat"/><ip address="{gateway}" netmask="{a.subnet.netmask}"><dhcp><range start="{start}" end="{end}"/></dhcp></ip></network>')
    filt = work / "filter.xml"
    filt.write_text(create_filter(d, gateway))
    for f, typ in ((net, "network"), (filt, "nwfilter")):
        run("virt-xml-validate", f, typ)
    (work / "meta-data").write_text(f"instance-id: {domain_id}\nlocal-hostname: {d}\n")
    run("cloud-localds", work / seed, Path(__file__).with_name("cloud-config"), work / "meta-data")
    # No backing chain or tenant disk is attached to the new guest.
    run("qemu-img", "convert", "-O", "qcow2", a.base, work / disk)
    run("qemu-img", "resize", work / disk, "24G")
    (work / "identity.json").write_text(json.dumps({"domain": d, "uuid": domain_id, "pool": a.pool,
                                                   "disk": disk, "seed": seed, "base_sha512": IMAGE_SHA512}))
    for file, fmt, size in ((disk, "qcow2", "24G"), (seed, "raw", str((work / seed).stat().st_size))):
        run(*VIRSH, "vol-create-as", a.pool, file, size, "--format", fmt)
        run(*VIRSH, "vol-upload", file, str(work / file), "--pool", a.pool)
    run(*VIRSH, "nwfilter-define", filt)
    run(*VIRSH, "net-define", net)
    run(*VIRSH, "net-start", d)
    run(*VIRSH, "net-autostart", d)
    dom_xml = run("virt-install", "--connect", "qemu:///system", "--name", d, "--uuid", domain_id,
                  "--virt-type", "kvm", "--machine", "q35", "--boot", "uefi", "--memory", "3072", "--vcpus", "2",
                  "--import", "--osinfo", "debian12", "--graphics", "none", "--noautoconsole",
                  "--disk", f"vol={a.pool}/{disk},bus=virtio", "--disk", f"vol={a.pool}/{seed},device=cdrom,readonly=on",
                  "--network", f"network={d},model=virtio,filterref.filter={d}-egress",
                  "--channel", "unix,target_type=virtio,name=org.qemu.guest_agent.0", "--print-xml")
    xml = work / "domain.xml"
    xml.write_text(dom_xml)
    run("virt-xml-validate", xml, "domain")
    run(*VIRSH, "define", xml)
    run(*VIRSH, "start", d)
    run(*VIRSH, "autostart", d)
    print(run(*VIRSH, "dominfo", d))


if __name__ == "__main__":
    main()
