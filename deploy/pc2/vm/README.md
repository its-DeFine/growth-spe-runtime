# Provision a private SPE guest

From an authorized Linux libvirt operator account, run the commands below in the checkout’s `deploy/pc2/vm` directory. The guest uses KVM, two vCPUs, 3 GiB of RAM, a 24 GiB sparse disk and an unused private IPv4 /28. It boots Debian 13 with UEFI. Docker and the QEMU guest agent start at boot. Its network and VM have libvirt autostart enabled. The host needs KVM and libvirt, including `virsh`, `virt-xml-validate` and the Python libvirt bindings. The provisioner also uses `ip`, `virt-install`, `qemu-img`, `cloud-localds` and the Open Virtual Machine Firmware (OVMF).

1. Read the existing domains, networks, routes and pool capacity. Choose a new name, an unused private subnet and an existing storage pool.
2. Download the dated generic cloud image from the official Debian HTTPS location in `provision.py`. Verify the SHA-512 against the release's `SHA512SUMS`. The provisioner checks the pinned digest again.
3. Run the command below with a new private work directory. The account must already have access to `qemu:///system`. The tool refuses a name collision and checks the network routes before writing. It records the domain UUID, disk and seed names in `identity.json`.

```sh
python3 provision.py "$DOMAIN" "$PRIVATE_SUBNET" "$VERIFIED_CLOUD_DISK" "$NEW_WORK_DIRECTORY" --pool "$POOL"
```

4. After cloud-init installs the signed Debian packages, verify the guest and Docker. The transfer check creates a temporary file under guest `/run`, verifies that a duplicate upload preserves it, and removes it.

```sh
python3 verify.py "$DOMAIN" "$NEW_WORK_DIRECTORY/identity.json"
python3 check-transfer.py "$DOMAIN"
```

5. Use the release's [container installation instructions](../containers/) to stage the exact reviewed artifacts. Keep private context, operational data and provider access separate. The guest has no SSH login or forwarded web port. The host operator can access a guest command through libvirt without copying SSH keys. For example, the following command gets the Docker engine version through the private guest-agent channel.

```sh
python3 guest.py "$DOMAIN" /usr/bin/docker version --format '{{.Server.Version}}' </dev/null
```

`guest.py DOMAIN --put-new /absolute/path` streams an operator-selected file from stdin. The destination must be new. It is published mode 0600. Stage restricted data in a private guest directory and apply the service ownership and permissions before starting the containers. The operator must have hypervisor authority. Keep the guest agent and Docker socket off public and tailnet interfaces.

The guest's virtual network filter passes DHCP and DNS to its private gateway and allows outbound TCP 80/443 to public addresses. It blocks other IPv4 private destinations, IPv6 and new inbound connections. Docker services should use only guest loopback or their private container networks.

## Recovery

Check `virsh -c qemu:///system domuuid "$DOMAIN"` against the saved identity before controlling a guest. Hold any live provider or decision work while reconciling uncertain effects. Restart only the affected container or this guest, preserve its disk and verify the same workflow, review binding, documents and accounting after restart. Run the check above and the application recovery check on the exact installed release. A domain in the running state alone does not show that the guest or application is ready.

For interrupted provisioning, inspect the recorded identity and the exact failing step. Preserve completed volumes and the guest. Resume that step only after verifying the existing object's identity. Never re-upload a base onto a disk that may contain records. For a reversible hold, stop the owned guest gracefully; retain its definitions, disk, seed and private data. Permanent removal or replacement is a separate owner decision.
