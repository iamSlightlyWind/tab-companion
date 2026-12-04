# SPDX-License-Identifier: MIT
"""Guarded SM-X810 Arch port support + kernel transaction."""
import hashlib
import json
import os
import re
import runpy
import shutil
import stat
import tarfile
import tempfile
import zipfile
from pathlib import Path

RELEASE = "7.2.0-gts9wifi"
BOOT = {"boot.img": 100663296, "init_boot.img": 8388608,
        "vendor_boot.img": 100663296, "dtbo.img": 16777216}
LIMITS = {**BOOT, "support.pkg.tar.zst": 256 << 20, "modules.tar.gz": 1024 << 20}
CORE = "/usr/local/libexec/x810-kernel-update-core"


def unpack(bundle, directory):
    with zipfile.ZipFile(bundle) as archive:
        entries = archive.infolist()
        if len(entries) != len(LIMITS) + 1 or {e.filename for e in entries} != {*LIMITS, "transaction.json"}:
            raise ValueError("Unexpected Arch transaction members")
        if archive.getinfo("transaction.json").file_size > 65536:
            raise ValueError("Arch transaction manifest is too large")
        data = json.loads(archive.read("transaction.json"))
        if data.get("schema_version") != 1 or data.get("kernel_release") != RELEASE:
            raise ValueError("Unexpected Arch kernel release")
        files = data.get("files")
        if not isinstance(files, dict) or files.keys() != LIMITS.keys():
            raise ValueError("Arch transaction is missing required files")
        for name, limit in LIMITS.items():
            entry = archive.getinfo(name)
            record = files[name]
            size, expected = record["size"], record["sha256"]
            if (type(size) is not int or not 0 < size <= limit or size != entry.file_size
                    or (name in BOOT and size != limit) or not re.fullmatch(r"[0-9a-f]{64}", str(expected))):
                raise ValueError(f"Invalid size or checksum for {name}")
            digest = hashlib.sha256()
            written = 0
            with archive.open(entry) as source, (directory / name).open("xb") as output:
                while chunk := source.read(4 << 20):
                    written += len(chunk)
                    if written > size:
                        raise ValueError(f"{name} exceeds its declared size")
                    output.write(chunk)
                    digest.update(chunk)
            if written != size or digest.hexdigest() != expected:
                raise ValueError(f"{name} failed checksum verification")
        return files


def apply(bundle, backend, validate_support, target):
    if (backend.package_manager != "pacman" or target.get("os_id") != "archarm"
            or target.get("arch") != "aarch64" or target.get("device") != "SM-X810"):
        raise ValueError("Combined update is only for Arch Linux ARM on SM-X810")
    for path in (*reversed(Path(CORE).parents), Path(CORE)):
        info = path.lstat()
        expected = stat.S_ISREG if path == Path(CORE) else stat.S_ISDIR
        if not expected(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
            raise ValueError(f"Unsafe privileged updater path: {path}")
    core = runpy.run_path(CORE)
    if ("samsung,gts9pwifi" not in Path("/proc/device-tree/compatible").read_bytes().decode().split("\0")
            or os.uname().release != RELEASE):
        raise ValueError("Unexpected X810 hardware or running kernel")
    import subprocess
    source = subprocess.check_output(["findmnt", "-nro", "SOURCE", "/"], text=True, timeout=10).strip()
    if os.path.realpath(source) != "/dev/sda35":
        raise ValueError("Running system is not the X810 linuxroot")
    core["_validate_partlabel"]("linuxroot", "/dev/sda35")

    with core["_update_lock"](), tempfile.TemporaryDirectory(prefix="arch-transaction-", dir=bundle.parent) as work:
        stage = Path(work)
        files = unpack(bundle, stage)
        validate_support(stage / "support.pkg.tar.zst")
        core["_verify_module_archive"](stage / "modules.tar.gz", RELEASE)
        mod_root = Path("/usr/lib/modules")
        saved_root = Path("/var/lib/x810-boot-sets")
        # Same-filesystem replacements, while the previous state stays available.
        for directory in (mod_root, mod_root / RELEASE, saved_root, saved_root / "fedora"):
            info = directory.lstat()
            if not directory.is_dir() or directory.is_symlink() or info.st_uid or info.st_mode & 0o022:
                raise ValueError(f"Unsafe kernel directory: {directory}")
        backup_root = Path("/var/lib/tab-companion")
        backup_root.mkdir(mode=0o755, exist_ok=True)
        if backup_root.is_symlink() or backup_root.stat().st_uid or backup_root.stat().st_mode & 0o022:
            raise ValueError("Unsafe rollback directory")
        backup = Path(tempfile.mkdtemp(prefix="arch-kernel-backup-", dir=backup_root))
        print(f"X810 rollback images: {backup}", flush=True)
        with tempfile.TemporaryDirectory(prefix=".x810-modules-", dir=mod_root) as mod_work:
            pending = Path(mod_work) / RELEASE
            with tarfile.open(stage / "modules.tar.gz", "r:gz") as archive:
                archive.extractall(mod_work, filter="data")
            if not (pending / "modules.dep").is_file() or not (pending / "modules.dep").stat().st_size:
                raise ValueError("Module tree is missing modules.dep")
            for filename in BOOT:
                name = filename.removesuffix(".img")
                device, size = core["_partition_path_safe"](name)
                with open(device, "rb") as stream, (backup / filename).open("xb") as out:
                    shutil.copyfileobj(stream, out, 4 << 20)
                if (backup / filename).stat().st_size != size:
                    raise ValueError(f"Incomplete previous image backup: {name}")
            assets = {name: dict(size_bytes=r["size"], sha256=r["sha256"]) for name, r in files.items()}
            prepared = core["_prepare_fedora_boot_set"](stage, assets)
            (prepared / "name.txt").write_text("Arch Linux ARM\n")
            saved = saved_root / "fedora"
            old_mod = mod_root / ("." + backup.name)
            old_saved = saved_root / ("." + backup.name)
            for target_path in (old_mod, old_saved):
                if target_path.exists() or target_path.is_symlink():
                    raise ValueError(f"Unexpected pre-existing backup path: {target_path}")
            written = []
            os.sync()
            try:
                (mod_root / RELEASE).rename(old_mod)
                pending.rename(mod_root / RELEASE)
                for filename in BOOT:
                    name = filename.removesuffix(".img")
                    written.append(filename)
                    core["_write_image"](name, stage / filename, files[filename]["sha256"])
                saved.rename(old_saved)
                prepared.rename(saved)
                os.sync()
                backend.install_package("pacman-local", stage / "support.pkg.tar.zst")
            except Exception as original:
                errors = []
                for filename in reversed(written):
                    try:
                        previous = backup / filename
                        core["_write_image"](filename.removesuffix(".img"), previous, core["sha256_file"](previous))
                    except Exception as exc:
                        errors.append(str(exc))
                for prior, current in ((old_saved, saved), (old_mod, mod_root / RELEASE)):
                    if prior.exists():
                        try:
                            if current.exists():
                                current.rename(current.with_name(prior.name + ".failed"))
                            prior.rename(current)
                        except OSError as exc:
                            errors.append(str(exc))
                os.sync()
                if errors:
                    raise RuntimeError(f"{original}; rollback incomplete ({'; '.join(errors)}). Do not reboot.") from original
                raise ValueError(f"{original}; boot images and modules restored.") from original
            finally:
                if prepared.exists():
                    shutil.rmtree(prepared)
        print("Arch support, kernel modules, and boot images installed. Reboot to use the new kernel.", flush=True)
