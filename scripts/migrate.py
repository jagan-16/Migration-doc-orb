#!/usr/bin/env python3
"""Local Docker Desktop -> OrbStack migration. Python standard library only."""
import argparse
import copy
import hashlib
import http.client
import json
import re
import socket
import subprocess
import sys
from urllib.parse import quote, unquote, urlsplit
from datetime import datetime

BUILTINS = {"bridge", "host", "none"}
SNAP_PREFIX = "orbstack-migration/"
TAR_CREATE = [
    "--sort=name", "--format=pax",
    "--pax-option=exthdr.name=%d/PaxHeaders/%f,delete=atime,delete=ctime",
    "--numeric-owner", "--acls", "--xattrs", "--xattrs-include=*",
    "-cpf", "-", "-C", "/transfer", ".",
]
TAR_EXTRACT = [
    "--numeric-owner", "--same-owner", "--same-permissions",
    "--acls", "--xattrs", "--xattrs-include=*",
    "-xpf", "-", "-C", "/transfer",
]


class MigrationError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise MigrationError(message)


class Docker:
    def __init__(self, name):
        self.name = name
        self.prefix = ["docker", "--context", name]
        context = self.json("context", "inspect", name)[0]
        endpoint = urlsplit(context["Endpoints"]["docker"]["Host"])
        require(endpoint.scheme == "unix" and not endpoint.netloc,
                f"{name}: expected a local Unix-socket Docker context")
        self.path = unquote(endpoint.path)
        self.server_id = self.read("info", "--format", "{{.ID}}").decode().strip()

    def cmd(self, *args):
        return self.prefix + list(args)

    def read(self, *args):
        return subprocess.check_output(self.cmd(*args))

    def json(self, *args):
        return json.loads(self.read(*args))

    def run(self, *args, **kw):
        subprocess.run(self.cmd(*args), check=True, **kw)

    def lines(self, *args):
        return self.read(*args).decode().splitlines()

    def inspect(self, kind, name, size=False):
        args = [kind, "inspect"]
        if size:
            args.append("--size")
        return self.json(*args, name)[0]

    def maybe_image(self, name):
        result = subprocess.run(
            self.cmd("image", "inspect", name), stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, check=False,
        )
        return json.loads(result.stdout)[0] if result.returncode == 0 else None

    def containers(self, size=False):
        return {name: self.inspect("container", name, size)
                for name in self.lines("ps", "-a", "--format", "{{.Names}}")}

    def volumes(self):
        return {name: self.inspect("volume", name)
                for name in self.lines("volume", "ls", "-q")}

    def networks(self):
        return {name: self.inspect("network", name)
                for name in self.lines("network", "ls", "--format", "{{.Name}}")}

    def image_tags(self):
        return sorted(set(tag for tag in self.lines(
            "image", "ls", "--format", "{{.Repository}}:{{.Tag}}"
        ) if "<none>" not in tag and not tag.startswith(
            (SNAP_PREFIX, "migration-snapshot/")
        )))

    def post(self, route, payload):
        path = self.path

        class UnixConnection(http.client.HTTPConnection):
            def connect(self):
                self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                self.sock.settimeout(self.timeout)
                self.sock.connect(path)

        connection = UnixConnection("localhost", timeout=120)
        try:
            connection.request("POST", route, json.dumps(payload),
                               {"Content-Type": "application/json"})
            response = connection.getresponse()
            body = response.read()
            if not 200 <= response.status < 300:
                # Do not disclose configuration bodies, environment or credentials.
                raise MigrationError(f"{self.name}: HTTP {response.status} at {route}")
            return json.loads(body) if body else {}
        finally:
            connection.close()


def snapshot_tag(container):
    name = container["Name"].lstrip("/").lower()
    name = re.sub(r"[^a-z0-9._-]", "-", name)
    return SNAP_PREFIX + name + ":" + container["Id"][:12]


def image_id(engine, name):
    info = engine.maybe_image(name)
    return info.get("Id") if info else None


def pipe(source_cmd, target_cmd):
    with subprocess.Popen(source_cmd, stdout=subprocess.PIPE) as source:
        with subprocess.Popen(target_cmd, stdin=source.stdout) as target:
            source.stdout.close()
            target_status = target.wait()
        source_status = source.wait()
    return source_status == 0 and target_status == 0


def transfer_image(src, dst, tag, replace=False):
    info = src.inspect("image", tag)
    expected = info["Id"]
    existing = image_id(dst, tag)
    if existing == expected:
        return True
    if existing and not replace:
        print(f"Destination tag differs: {tag}; use --replace-image-tag only after review",
              flush=True)
        return False
    platform = "/".join(filter(None, [
        info.get("Os"), info.get("Architecture"), info.get("Variant")
    ]))
    require(bool(info.get("Os") and info.get("Architecture")),
            f"Can't determine locally available platform for {tag}")
    save_flags = ["--platform", platform] if "--platform" in src.read("image", "save", "--help").decode() else []
    for reference in (tag, expected):
        if pipe(src.cmd("image", "save", *save_flags, reference),
                dst.cmd("image", "load")):
            if image_id(dst, tag) != expected and image_id(dst, expected) == expected:
                dst.run("image", "tag", expected, tag)
            if image_id(dst, tag) == expected:
                return True
    return False


def custom_bind(volume):
    options = volume.get("Options") or {}
    if not options:
        return False
    device = options.get("device", "")
    # Accept only existing Mac-path definitions already present in the source.
    require(options.get("type") == "none"
            and set(options.get("o", "").split(",")) <= {"bind", "rbind", "rw", "ro"}
            and bool({"bind", "rbind"}.intersection(options.get("o", "").split(",")))
            and device.startswith(("/Users/", "/Volumes/", "/private/")),
            f"Unsupported storage options for {volume['Name']}; review separately")
    return True


def volume_metadata(volume):
    return (volume["Driver"], volume.get("Options") or {}, volume.get("Labels") or {})


def mounts_signature(container):
    return sorted(
        (m["Type"], m.get("Name") if m["Type"] == "volume" else m.get("Source"),
         m["Destination"], bool(m["RW"]),
         m.get("Propagation") if m["Type"] == "bind" else "")
        for m in container.get("Mounts", [])
    )


def container_payload(container, source_networks):
    config = copy.deepcopy(container["Config"])
    host = copy.deepcopy(container["HostConfig"])
    require(not host.get("VolumesFrom") and not host.get("Links"),
            "VolumesFrom or legacy links require dependency-aware migration")
    require(not host.get("ContainerIDFile") and not host.get("Devices")
            and not host.get("DeviceRequests"),
            "ContainerIDFile/device mappings require a dedicated migration plan")
    for key in ("NetworkMode", "PidMode", "IpcMode", "UTSMode"):
        require(not str(host.get(key, "")).startswith("container:"),
                f"Shared namespace {key} needs dependency-aware migration")
    require(not host.get("AutoRemove"), "AutoRemove container requires separate handling")
    config["Image"] = snapshot_tag(container)
    binds = host.get("Binds") or []
    mounts = host.get("Mounts") or []
    for mount in container.get("Mounts", []):
        if mount["Type"] != "volume":
            continue
        target = mount["Destination"]
        # Explicitly attach the original anonymous or named volume. Preserve
        # legacy mode flags and typed mount options, including volume subpaths.
        matching = [b for b in binds
                    if target == (b.split(":")[1] if ":" in b else b)]
        binds = [b for b in binds if b not in matching]
        typed = [m for m in mounts if m["Target"] == target]
        if typed:
            typed[0]["Source"] = mount["Name"]
            options = typed[0].get("VolumeOptions") or {}
            options["NoCopy"] = True
            typed[0]["VolumeOptions"] = options
        else:
            mode = mount.get("Mode") or ("rw" if mount["RW"] else "ro")
            flags = [flag for flag in mode.split(",") if flag and flag != "nocopy"]
            if not ({"rw", "ro"} & set(flags)):
                flags.insert(0, "rw" if mount["RW"] else "ro")
            binds.append(f"{mount['Name']}:{target}:" + ",".join(flags + ["nocopy"]))
    # Strict bind mounts avoid Docker's legacy behavior of creating a missing
    # host directory. Keep the same path, read-only state and propagation.
    for mount in container.get("Mounts", []):
        if mount["Type"] != "bind":
            continue
        target = mount["Destination"]
        matching = [b for b in binds if target in b.split(":")[1:2]]
        binds = [b for b in binds if b not in matching]
        typed = [m for m in mounts if m["Target"] == target]
        if typed:
            opts = typed[0].get("BindOptions") or {}
            opts["CreateMountpoint"] = False
            typed[0]["BindOptions"] = opts
            continue
        flags = set(filter(None, (mount.get("Mode") or "").split(",")))
        allowed = {"rw", "ro", "private", "rprivate", "shared", "rshared",
                   "slave", "rslave", "consistent", "cached", "delegated"}
        require(flags <= allowed,
                f"Legacy bind flags at {target} require an explicit translation")
        opts = {"CreateMountpoint": False}
        if mount.get("Propagation"):
            opts["Propagation"] = mount["Propagation"]
        strict = {"Type": "bind", "Source": mount["Source"], "Target": target,
                  "ReadOnly": not mount["RW"], "BindOptions": opts}
        for mode in ("consistent", "cached", "delegated"):
            if mode in flags:
                strict["Consistency"] = mode
        mounts.append(strict)
    host["Binds"] = binds
    host["Mounts"] = mounts
    for name, network in source_networks.items():
        if host.get("NetworkMode") == network["Id"]:
            host["NetworkMode"] = name
    endpoints = {}
    for name, settings in container["NetworkSettings"]["Networks"].items():
        if name in {"host", "none"}:
            continue
        endpoints[name] = {key: settings[key] for key in
                           ("Aliases", "IPAMConfig", "Links", "DriverOpts")
                           if settings.get(key)}
    config["HostConfig"] = host
    config["NetworkingConfig"] = {"EndpointsConfig": endpoints}
    return config


def network_metadata(network):
    return {
        "Driver": network["Driver"], "IPAM": network.get("IPAM") or {},
        "Internal": network.get("Internal", False),
        "EnableIPv4": network.get("EnableIPv4", True),
        "EnableIPv6": network.get("EnableIPv6", False),
        "Attachable": network.get("Attachable", False),
        "Options": network.get("Options") or {},
        "Labels": network.get("Labels") or {},
    }


def timestamp(value):
    if not value:
        return None
    value = re.sub(r"(\.\d{6})\d+", r"\1", value).replace("Z", "+00:00")
    return datetime.fromisoformat(value)


def target_is_snapshot(src, dst, original, target):
    tag = snapshot_tag(original)
    source_image = src.maybe_image(tag)
    target_id = image_id(dst, tag)
    if not source_image or source_image["Id"] != target_id or target_id != target["Image"]:
        return False
    finished = timestamp(original["State"].get("FinishedAt"))
    created = timestamp(source_image.get("Created"))
    # A new run after the snapshot can change the filesystem; require a refreshed copy.
    return not finished or bool(created and finished <= created)


def config_differences(original, restored):
    diffs = []
    for key in ("Entrypoint", "Cmd", "Env", "User", "WorkingDir", "Labels",
                "Healthcheck", "ExposedPorts", "StopSignal", "StopTimeout",
                "Tty", "OpenStdin"):
        if original["Config"].get(key) != restored["Config"].get(key):
            diffs.append("Config." + key)
    for key in ("PortBindings", "RestartPolicy", "Privileged", "CapAdd", "CapDrop",
                "SecurityOpt", "ReadonlyRootfs", "LogConfig", "Memory",
                "NanoCpus", "PidsLimit", "Dns", "ExtraHosts", "Tmpfs",
                "CpuShares", "CpuQuota", "CpuPeriod", "CpusetCpus", "MemorySwap",
                "MemoryReservation", "ShmSize", "Ulimits", "Isolation", "Runtime",
                "Init", "DnsOptions", "DnsSearch", "GroupAdd", "Sysctls",
                "MaskedPaths", "ReadonlyPaths", "OomKillDisable", "OomScoreAdj",
                "PidMode", "IpcMode", "UTSMode", "CgroupnsMode", "UsernsMode",
                "AutoRemove"):
        if original["HostConfig"].get(key) != restored["HostConfig"].get(key):
            diffs.append("HostConfig." + key)
    if mounts_signature(original) != mounts_signature(restored):
        diffs.append("Mounts")
    left = original["NetworkSettings"]["Networks"]
    right = restored["NetworkSettings"]["Networks"]
    if set(left) != set(right):
        diffs.append("Networks")
    else:
        for name in left:
            if (left[name].get("IPAMConfig") or {}) != (right[name].get("IPAMConfig") or {}):
                diffs.append("Network static IPAM")
            if not set(left[name].get("Aliases") or []) <= set(right[name].get("Aliases") or []):
                diffs.append("Network aliases")
    return diffs


def helper(engine, image, volume, readonly, executable, *args):
    mount = f"type=volume,src={volume},dst=/transfer,volume-nocopy"
    if readonly:
        mount += ",readonly"
    return engine.cmd(
        "run", "--rm", "-i", "--pull", "never", "--network", "none",
        "--read-only", "--user", "0", "--mount", mount,
        "--entrypoint", executable, image, *args
    )


def archive_digest(engine, image, volume):
    digest = hashlib.sha256()
    with subprocess.Popen(helper(engine, image, volume, True, "tar", *TAR_CREATE),
                          stdout=subprocess.PIPE) as process:
        for chunk in iter(lambda: process.stdout.read(1024 * 1024), b""):
            digest.update(chunk)
        require(process.wait() == 0, f"Archive read failed: {volume}")
    return digest.hexdigest()


def volume_empty(engine, image, volume):
    result = subprocess.check_output(helper(
        engine, image, volume, True, "sh", "-c", "set -e; ls -A /transfer"
    ))
    return not result.strip()


def tar_available(engine, image):
    result = engine.read("run", "--rm", "--pull", "never", "--network", "none",
                         "--read-only", "--user", "0", "--entrypoint", "tar",
                         image, "--version").decode()
    require("GNU tar" in result, f"{image}: GNU tar is required")


def create_volume(dst, volume):
    args = ["volume", "create", "--driver", volume["Driver"]]
    for key, value in (volume.get("Labels") or {}).items():
        args += ["--label", f"{key}={value}"]
    for key, value in (volume.get("Options") or {}).items():
        args += ["--opt", f"{key}={value}"]
    dst.run(*args, volume["Name"])


def copy_volume(src, dst, source, destination, image, replace):
    name = source["Name"]
    bind = custom_bind(source)
    if destination and volume_metadata(destination) != volume_metadata(source):
        require(name in replace, f"Volume metadata conflict: {name}; review replacement")
        require(destination["Driver"] == "local" and not destination.get("Options"),
                f"Refusing to remove nonordinary volume: {name}")
        require(volume_empty(dst, image, name), f"Refusing to remove nonempty volume: {name}")
        dst.run("volume", "rm", name)  # Docker rejects attached volumes.
        destination = None
    if not destination:
        create_volume(dst, source)
    if bind:
        print(f"Restored bind-backed definition: {name}", flush=True)
        return
    expected = archive_digest(src, image, name)
    if archive_digest(dst, image, name) != expected:
        require(volume_empty(dst, image, name),
                f"Refusing to overwrite nonempty volume: {name}")
        require(pipe(helper(src, image, name, True, "tar", *TAR_CREATE),
                     helper(dst, image, name, False, "tar", *TAR_EXTRACT)),
                f"Volume transfer failed: {name}")
    require(archive_digest(dst, image, name) == expected,
            f"Volume verification failed: {name}")
    print(f"Verified volume: {name}", flush=True)


def inventory(src, dst):
    originals = src.containers(size=True)
    targets = dst.containers(size=True)
    vols = src.volumes()
    dest_vols = dst.volumes()
    nets = src.networks()
    dest_nets = dst.networks()
    return originals, targets, vols, dest_vols, nets, dest_nets


def show_plan(src, dst, data):
    originals, targets, vols, dest_vols, nets, dest_nets = data
    print(f"Source: {src.name} | {len(originals)} containers, {len(vols)} volumes")
    print(f"Target: {dst.name} | {len(targets)} containers, {len(dest_vols)} volumes")
    for name, item in originals.items():
        print(f"  {name}: {item['State']['Status']}, writable bytes={item.get('SizeRw', 'unknown')}, AutoRemove={item['HostConfig']['AutoRemove']}")
        if name in targets:
            print(f"    Destination: {targets[name]['State']['Status']}, "
                  f"writable bytes={targets[name].get('SizeRw', 'unknown')}")
    for name, volume in vols.items():
        kind = "custom options" if volume.get("Options") else "ordinary"
        conflict = name in dest_vols and volume_metadata(volume) != volume_metadata(dest_vols[name])
        print(f"  Volume {name}: {kind}" + ("; target metadata differs" if conflict else ""))
    image_tags = src.image_tags()
    print(f"Original image tags: {len(image_tags)}")
    for tag in image_tags:
        original_id = image_id(src, tag)
        destination_id = image_id(dst, tag)
        if destination_id and original_id != destination_id:
            print(f"  Conflicting destination image tag: {tag}")
    print("Plan read-only; application files, env values and bind paths were not displayed.")


def verify(src, dst, image, check_images=True):
    originals, targets, vols, dest_vols, nets, dest_nets = inventory(src, dst)
    require(not set(originals) - set(targets), "Missing containers")
    require(not set(vols) - set(dest_vols), "Missing volumes")
    require(not any(x["State"]["Running"] for x in (*originals.values(), *targets.values())),
            "Stop application containers before verifying archive contents")
    for name, original in originals.items():
        target = targets[name]
        require(target_is_snapshot(src, dst, original, target),
                f"Snapshot ID mismatch: {name}")
        diffs = config_differences(original, target)
        require(not diffs, f"{name}: configuration differences: {', '.join(diffs)}")
    for name, volume in vols.items():
        require(volume_metadata(volume) == volume_metadata(dest_vols[name]),
                f"Volume metadata differs: {name}")
        if not custom_bind(volume):
            require(archive_digest(src, image, name) == archive_digest(dst, image, name),
                    f"Volume content differs: {name}")
    for name in required_networks(originals) - BUILTINS:
        require(name in dest_nets and network_metadata(nets[name]) == network_metadata(dest_nets[name]),
                f"Network configuration differs: {name}")
    print(f"Verified {len(originals)} stopped containers and {len(vols)} volume definitions/data.")
    if check_images:
        missing = []
        for tag in src.image_tags():
            try:
                source_id = image_id(src, tag)
                if source_id is None or source_id != image_id(dst, tag):
                    missing.append(tag)
            except subprocess.CalledProcessError:
                missing.append(tag)
        if missing:
            print("Original image tags unavailable or different: " + ", ".join(missing))
            return 2
        print("Verified locally available original image IDs.")
    return 0


def required_networks(containers):
    return {network for container in containers.values()
            for network in container["NetworkSettings"]["Networks"]}


def apply(src, dst, args):
    originals, targets, vols, dest_vols, nets, dest_nets = inventory(src, dst)
    placeholders = set(args.replace_placeholder)
    replace_vols = set(args.replace_empty_volume)
    require(placeholders <= (set(originals) & set(targets)),
            "Named placeholders must exist in both inventories")
    require(replace_vols <= (set(vols) & set(dest_vols)),
            "Named volume replacements must exist in both inventories")
    require(not any(item["State"]["Running"] for item in targets.values()),
            "Destination contains running containers; stop or isolate them first")
    for unrelated in (set(targets) - set(originals)):
        shared = {mount["Name"] for mount in targets[unrelated].get("Mounts", [])
                  if mount["Type"] == "volume"} & set(vols)
        require(not shared, f"An unrelated destination container uses a source volume: {unrelated}")
    for name, original in originals.items():
        require(not original["State"].get("Paused") and not original["State"].get("Restarting"),
                f"Paused or restarting workload: {name}")
        container_payload(original, nets)  # Check unsupported configurations early.
        if name in targets:
            target = targets[name]
            if name in placeholders:
                require(target["State"]["Status"] == "created" and target.get("SizeRw") == 0,
                        f"Not an empty created placeholder: {name}")
            else:
                require(target_is_snapshot(src, dst, original, target),
                        f"Destination container conflict: {name}")
                require(not original["State"]["Running"],
                        f"Source restarted since existing snapshot: {name}; reassess")
    for name, volume in vols.items():
        require(volume["Driver"] == "local", f"Unsupported driver: {name}")
        custom_bind(volume)
        if name in dest_vols and volume_metadata(volume) != volume_metadata(dest_vols[name]):
            require(name in replace_vols, f"Volume metadata conflict: {name}")
    for name in required_networks(originals) - BUILTINS:
        require(name in nets and nets[name]["Driver"] == "bridge",
                f"Unsupported custom network: {name}")
        if name in dest_nets:
            require(network_metadata(nets[name]) == network_metadata(dest_nets[name]),
                    f"Existing network differs: {name}; review it without deleting data")

    require(src.maybe_image(args.helper_image), "The specified GNU tar helper is not local")
    require(transfer_image(src, dst, args.helper_image,
                           replace=args.helper_image in args.replace_image_tag),
            "Helper image transfer failed; choose a matching local image or authorize its tag")
    tar_available(src, args.helper_image)
    tar_available(dst, args.helper_image)

    # Check replacement volumes before stopping or removing anything.
    for name in replace_vols:
        volume = dest_vols[name]
        require(volume["Driver"] == "local" and not volume.get("Options"),
                f"Not an ordinary destination volume: {name}")
        require(volume_empty(dst, args.helper_image, name), f"Destination is not empty: {name}")

    for name, original in originals.items():
        if original["State"]["Running"]:
            src.run("stop", "-t", "60", name)
    previous_ids = {name: item["Id"] for name, item in originals.items()}
    originals = src.containers()
    require({name: item["Id"] for name, item in originals.items()} == previous_ids,
            "Source container inventory changed during the migration")
    require(not any(item["State"]["Running"] for item in originals.values()),
            "Source containers are still running")

    for name, original in originals.items():
        if name not in targets or name in placeholders:
            tag = snapshot_tag(original)
            src.run("commit", name, tag)
            # Internal tags are source-container-ID scoped. A retry may refresh one.
            require(transfer_image(src, dst, tag, replace=True), f"Snapshot transfer failed: {name}")
    # Delete only explicitly named, verified empty created destinations, never -v.
    for name in sorted(placeholders):
        item = dst.inspect("container", name, size=True)
        require(item["Id"] == targets[name]["Id"]
                and item["State"]["Status"] == "created"
                and item.get("SizeRw") == 0,
                f"Placeholder changed: {name}")
        dst.run("rm", item["Id"])

    for name, volume in vols.items():
        copy_volume(src, dst, volume, dest_vols.get(name),
                    args.helper_image, replace_vols)
    for name in required_networks(originals) - BUILTINS:
        if name not in dest_nets:
            dst.post("/networks/create", {"Name": name, **network_metadata(nets[name])})
    remaining = dst.containers()
    for name, original in originals.items():
        if name not in remaining:
            dst.post("/containers/create?name=" + quote(name, safe=""),
                     container_payload(original, nets))
            print(f"Created stopped container: {name}", flush=True)
    verify(src, dst, args.helper_image, check_images=False)

    # Cache transfer is separate: a failed unused tag cannot undo verified workloads.
    failures = []
    for tag in src.image_tags():
        try:
            if not transfer_image(src, dst, tag, replace=tag in args.replace_image_tag):
                failures.append(tag)
        except (subprocess.CalledProcessError, MigrationError):
            failures.append(tag)
    if failures:
        print("Container and volume migration verified. Original image tags still incomplete:")
        for tag in failures:
            print("  " + tag)
        return 2
    print("Migration verified. Original containers/data retained; destination is stopped.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["plan", "apply", "verify", "images"])
    parser.add_argument("--source", default="desktop-linux")
    parser.add_argument("--target", default="orbstack")
    parser.add_argument("--helper-image", default="postgres:16",
                        help="Existing trusted source image with GNU tar; never pulled")
    parser.add_argument("--replace-placeholder", action="append", default=[], metavar="NAME",
                        help="Explicitly authorized empty created destination container")
    parser.add_argument("--replace-empty-volume", action="append", default=[], metavar="NAME",
                        help="Explicitly authorized empty ordinary destination volume")
    parser.add_argument("--replace-image-tag", action="append", default=[], metavar="TAG",
                        help="Allow updating this conflicting destination image tag")
    parser.add_argument("--version", action="version", version="docker-to-orbstack 0.1.0-preview")
    args = parser.parse_args(argv)
    try:
        src = Docker(args.source)
        dst = Docker(args.target)
        require(src.path != dst.path and src.server_id and dst.server_id
                and src.server_id != dst.server_id,
                "Source and destination must be distinct engines")
        if args.action == "plan":
            show_plan(src, dst, inventory(src, dst))
            return 0
        if args.action == "apply":
            return apply(src, dst, args)
        if args.action == "images":
            failed = []
            for tag in src.image_tags():
                try:
                    if not transfer_image(src, dst, tag, replace=tag in args.replace_image_tag):
                        failed.append(tag)
                except (subprocess.CalledProcessError, MigrationError):
                    failed.append(tag)
            if failed:
                print("Unresolved original image tags: " + ", ".join(failed))
                return 2
            print("Original image tag transfer verified.")
            return 0
        require(image_id(src, args.helper_image) and
                image_id(src, args.helper_image) == image_id(dst, args.helper_image),
                "Matching local GNU tar utility images required; no pull performed")
        return verify(src, dst, args.helper_image)
    except (MigrationError, subprocess.CalledProcessError, OSError) as error:
        # CalledProcessError includes command arguments, which can contain paths/options.
        message = (f"Docker command failed (exit {error.returncode})"
                   if isinstance(error, subprocess.CalledProcessError) else str(error))
        print("Migration stopped: " + message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
