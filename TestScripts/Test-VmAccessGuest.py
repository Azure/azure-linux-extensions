# Copyright (c) Microsoft Corporation.
# Licensed under the MIT license.

"""Root-only guest assertions and diagnostics for Test-VmAccessLinux.ps1."""

import base64
import ctypes
import ctypes.util
import datetime
import grp
import hashlib
import hmac
import io
import json
import os
from pathlib import Path
import pwd
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import xml.etree.ElementTree as ET
import zipfile


ROOT = Path("/var/tmp/vmaccess-validation")
FILES = (
    "/etc/ssh/sshd_config",
    "/etc/ssh/sshd_config.d/50-cloud-init.conf",
    "/etc/sudoers.d/waagent",
    "/var/cache/vmaccess/backup",
    "/var/lib/waagent/ovf-env.xml",
)


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(arguments, **kwargs):
    return subprocess.run(
        arguments, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        universal_newlines=True, timeout=180, **kwargs
    ).stdout


def account_fingerprint(users, groups):
    records = {}
    for filename, names in (
        ("/etc/passwd", users), ("/etc/shadow", users),
        ("/etc/group", groups), ("/etc/gshadow", groups),
    ):
        path = Path(filename)
        records[filename] = (
            sorted(line for line in path.read_text().splitlines()
                   if line.split(":", 1)[0] in names)
            if path.exists() else None
        )
    return hashlib.sha256(json.dumps(records, sort_keys=True).encode()).hexdigest()


def snapshot():
    users = [entry.pw_name for entry in pwd.getpwall()]
    groups = [entry.gr_name for entry in grp.getgrall()]
    require(not any(user.startswith("vmaccess-") for user in users),
            "A previous case left test accounts behind")
    directory = Path(tempfile.mkdtemp(prefix="state-", dir=str(ROOT)))
    files = []
    for index, filename in enumerate(FILES):
        source = Path(filename)
        if source.exists():
            info = source.stat()
            shutil.copy2(str(source), str(directory / str(index)))
            files.append({"exists": True, "uid": info.st_uid, "gid": info.st_gid})
        else:
            files.append({"exists": False})
    (directory / "firewall").write_text(run(["iptables-save"]))
    (directory / "state.json").write_text(json.dumps({
        "files": files, "users": users, "groups": groups,
        "fingerprint": account_fingerprint(users, groups),
    }))
    return {"snapshot": str(directory)}


def load_snapshot(request):
    directory = Path(request["snapshot"])
    require(directory.parent == ROOT and directory.name.startswith("state-")
            and not directory.is_symlink(), "Invalid state path")
    state = json.loads((directory / "state.json").read_text())
    return directory, state


def validate_unchanged_accounts(request):
    _, state = load_snapshot(request)
    require(hmac.compare_digest(account_fingerprint(state["users"], state["groups"]),
                                state["fingerprint"]),
            "Missing username changed existing account records")
    limits = {}
    for line in Path("/etc/login.defs").read_text().splitlines():
        fields = line.split()
        if fields and fields[0] in ("UID_MIN", "GID_MIN"):
            limits[fields[0]] = int(fields[1])
    require(all(limits.get(name, 0) > 0 for name in ("UID_MIN", "GID_MIN")),
            "Missing positive UID_MIN/GID_MIN in /etc/login.defs")
    users = [entry for entry in pwd.getpwall() if entry.pw_name not in state["users"]]
    groups = [entry for entry in grp.getgrall() if entry.gr_name not in state["groups"]]
    unexpected_users = [
        entry.pw_name for entry in users
        if not (0 < entry.pw_uid < limits["UID_MIN"]
                and 0 < entry.pw_gid < limits["GID_MIN"]
                and entry.pw_shell in ("/bin/false", "/usr/bin/false",
                                       "/sbin/nologin", "/usr/sbin/nologin")
                and not entry.pw_name.startswith("vmaccess-"))
    ]
    unexpected_groups = [
        entry.gr_name for entry in groups
        if not (0 < entry.gr_gid < limits["GID_MIN"]
                and not entry.gr_name.startswith("vmaccess-"))
    ]
    require(not unexpected_users and not unexpected_groups,
            "Missing username created unexpected users/groups: %s / %s" %
            (", ".join(sorted(unexpected_users)), ", ".join(sorted(unexpected_groups))))
    return {"backgroundSystemUsers": sorted(entry.pw_name for entry in users),
            "backgroundSystemGroups": sorted(entry.gr_name for entry in groups)}


def restore(request):
    directory, state = load_snapshot(request)
    run(["iptables-restore"], input=(directory / "firewall").read_text())
    for account in pwd.getpwall():
        if account.pw_name not in state["users"] and account.pw_name.startswith("vmaccess-"):
            run(["userdel", "-r", account.pw_name])
    for group in grp.getgrall():
        if group.gr_name not in state["groups"] and group.gr_name.startswith("vmaccess-"):
            run(["groupdel", group.gr_name])
    for index, filename in enumerate(FILES):
        target = Path(filename)
        saved = state["files"][index]
        if saved["exists"]:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(str(directory / str(index)), str(target))
            os.chown(str(target), saved["uid"], saved["gid"])
        elif target.exists():
            target.unlink()
    run(["/usr/sbin/sshd", "-t"])
    run(["systemctl", "restart", "ssh"])
    require(hmac.compare_digest(account_fingerprint(state["users"], state["groups"]),
                                state["fingerprint"]),
            "Existing account state changed; refusing to reuse this VM")
    shutil.rmtree(str(directory))
    return {}


def payload_directory():
    directories = list(Path("/var/lib/waagent").glob("Microsoft.OSTCExtensions.VMAccessForLinux-*"))
    directories = [path for path in directories if (path / "HandlerEnvironment.json").exists()]
    require(len(directories) == 1, "Expected exactly one installed VMAccess handler directory")
    return directories[0]


def patch_files(archive, directory):
    hashes = {}
    for entry in archive.infolist():
        relative = Path(entry.filename)
        require(not relative.is_absolute() and ".." not in relative.parts,
                "Unsafe ZIP member")
        if entry.is_dir():
            continue
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        content = archive.read(entry)
        if target.suffix == ".sh":
            require(b"\r\n" not in content, "Linux shell payload contains CRLF")
        target.write_bytes(content)
        os.chmod(str(target), 0o755 if target.suffix == ".sh" else 0o644)
        hashes[str(relative)] = hashlib.sha256(content).hexdigest()
    return hashes


def install(request):
    with urllib.request.urlopen(request["packageUri"], timeout=120) as response:
        package = response.read()
    require(hashlib.sha256(package).hexdigest() == request["sha256"], "Package SHA256 mismatch")
    directory = payload_directory()
    with zipfile.ZipFile(io.BytesIO(package)) as archive:
        hashes = patch_files(archive, directory)
    (ROOT / "payload.json").write_text(json.dumps({
        "directory": str(directory), "sha256": request["sha256"], "files": hashes,
    }))
    return verify_payload(request)


def verify_payload(request):
    manifest = json.loads((ROOT / "payload.json").read_text())
    require(manifest["sha256"] == request["sha256"], "Wrong locally built package")
    require(str(payload_directory()) == manifest["directory"], "Active handler directory changed")
    for relative, expected in manifest["files"].items():
        content = (Path(manifest["directory"]) / relative).read_bytes()
        require(hashlib.sha256(content).hexdigest() == expected,
                "Local payload was replaced: " + relative)
    return {"sha256": manifest["sha256"]}


def password_matches(password, stored):
    require(stored and not stored.startswith(("!", "*")), "Password hash is locked")
    name = ctypes.util.find_library("crypt")
    require(name is not None, "libcrypt is required")
    library = ctypes.CDLL(name)
    crypt = library.crypt
    crypt.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
    crypt.restype = ctypes.c_char_p
    actual = crypt(password.encode(), stored.encode())
    require(actual is not None, "crypt() failed")
    return hmac.compare_digest(actual, stored.encode())


def validate_account(request):
    account = pwd.getpwnam(request["username"])
    username = account.pw_name
    if any(key in request for key in ("password", "rejected_password", "expiration")):
        shadow = next(line.split(":") for line in Path("/etc/shadow").read_text().splitlines()
                      if line.split(":", 1)[0] == username)
        if "password" in request:
            require(password_matches(request["password"], shadow[1]), "Configured password does not match")
        if "rejected_password" in request:
            require(not password_matches(request["rejected_password"], shadow[1]),
                    "Old password still matches")
        if "expiration" in request:
            require((int(shadow[7]) if shadow[7] else -1) == request["expiration"],
                    "Incorrect account expiration")
    if "keys" in request:
        directory = Path(account.pw_dir) / ".ssh"
        authorized = directory / "authorized_keys"
        for path in (directory, authorized):
            info = path.stat()
            require(info.st_uid in (0, account.pw_uid), "Key owner must be root or the account user")
            require(stat.S_IMODE(info.st_mode) & 0o022 == 0, "Insecure key permissions")
        run(["ssh-keygen", "-l", "-f", str(authorized)])
        actual = [line.split()[:2] for line in authorized.read_text().splitlines()
                  if line.strip() and not line.lstrip().startswith("#")]
        expected = [key.split()[:2] for key in request["keys"]]
        require(all(key in actual for key in expected), "Expected public key missing")
        require(all(key.split()[:2] not in actual for key in request.get("absentKeys", [])),
                "Previous key was not removed")
        if request.get("onlyKeys"):
            require(actual == expected, "Unexpected or duplicate authorized keys")
    if "passwordless" in request:
        listing = run(["sudo", "-l", "-U", username])
        administrator_specs = []
        for run_as, commands in re.findall(r"^\s*\(([^)\n]+)\)[ \t]*(.+)$", listing, re.MULTILINE):
            users = {user.strip() for user in run_as.split(":", 1)[0].split(",")}
            if (users.intersection({"ALL", "root", "#0"})
                    and not any(user.startswith("!") for user in users)
                    and re.fullmatch(r"(?:[A-Z_]+:\s*)*ALL", commands.strip())):
                administrator_specs.append(commands)
        require(administrator_specs, "Missing administrator sudo permissions")
        result = subprocess.run(
            ["su", "-", username, "-c", "sudo -k; sudo -n true"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            universal_newlines=True, timeout=30
        )
        if request["passwordless"]:
            require(any("NOPASSWD:" in commands for commands in administrator_specs)
                    and result.returncode == 0, "Passwordless sudo failed")
        else:
            require(result.returncode == 1 and "password" in result.stderr.lower(),
                    "Sudo must require a password")
    return {}


def generate_key(request):
    with tempfile.TemporaryDirectory(prefix="key-", dir=str(ROOT)) as temporary:
        private = str(Path(temporary) / "key")
        format_ = request["format"]
        if format_ == "certificate":
            certificate = str(Path(temporary) / "certificate.pem")
            run(["openssl", "req", "-nodes", "-x509", "-newkey", "rsa:2048",
                 "-keyout", private, "-out", certificate,
                 "-subj", "/CN=vmaccess-validation", "-days", "1"])
            public = run(["ssh-keygen", "-y", "-f", private]).strip()
            setting = Path(certificate).read_text()
        else:
            require(format_ in ("rsa", "ed25519", "ssh2"), "Unsupported key format")
            run(["ssh-keygen", "-q", "-t", "ed25519" if format_ == "ed25519" else "rsa",
                 "-f", private, "-N", ""])
            public = Path(private + ".pub").read_text().strip()
            setting = run(["ssh-keygen", "-e", "-f", private + ".pub"]) if format_ == "ssh2" else public
        return {"setting": setting, "publicKey": public}


def provisioning_key(request):
    # Seed a test-owned provisioning account, never the VM administrator.
    username = request["username"]
    require(username == "vmaccess-fallback", "Invalid provisioning fixture account")
    path = Path("/var/lib/waagent/ovf-env.xml")
    tree = ET.parse(str(path))
    namespace = "http://schemas.microsoft.com/windowsazure"
    config = next(node for node in tree.iter()
                  if node.tag.split("}")[-1] == "LinuxProvisioningConfigurationSet")
    run(["useradd", "-m", username])
    account = pwd.getpwnam(username)
    directory = Path(account.pw_dir) / ".ssh"
    directory.mkdir(mode=0o700)
    authorized = directory / "authorized_keys"
    authorized.write_text(request["publicKey"] + "\n")
    authorized.chmod(0o600)
    for target in (directory, authorized):
        os.chown(str(target), account.pw_uid, account.pw_gid)
    next(node for node in config if node.tag.split("}")[-1] == "UserName").text = username
    for child in list(config):
        if child.tag.split("}")[-1] == "SSH":
            config.remove(child)
    ssh = ET.SubElement(config, "{%s}SSH" % namespace)
    keys = ET.SubElement(ssh, "{%s}PublicKeys" % namespace)
    key = ET.SubElement(keys, "{%s}PublicKey" % namespace)
    fingerprint = "A" * 40
    ET.SubElement(key, "{%s}Fingerprint" % namespace).text = fingerprint
    ET.SubElement(key, "{%s}Path" % namespace).text = str(authorized)
    tree.write(str(path))
    return {}


def collect(request):
    archive_path = ROOT / ("logs-" + request["correlationId"] + ".tar.gz")
    # Deliberately omit *.settings, private keys, OVF, and test state/shadow copies.
    sources = [Path("/var/log/waagent.log"), Path("/var/log/azure"),
               Path("/var/log/auth.log"), Path("/var/log/dpkg.log"),
               Path("/var/lib/waagent/waagent_status.json"), ROOT / "payload.json"]
    sources.extend(Path("/var/lib/waagent").glob("Microsoft.OSTCExtensions.VMAccessForLinux-*/status"))
    sources.extend(Path("/var/lib/waagent").glob("Microsoft.Azure.Extensions.CustomScript-*/status"))
    downloads = Path("/var/lib/waagent/custom-script/download")
    if downloads.exists():
        for directory in downloads.iterdir():
            sources.extend(directory / name for name in ("stdout", "stderr") if (directory / name).is_file())
    with tarfile.open(str(archive_path), "w:gz") as archive:
        for path in sources:
            if path.exists():
                archive.add(str(path), arcname=str(path).lstrip("/"))
        journal = run(["journalctl", "--no-pager", "-u", "walinuxagent", "-u", "ssh", "-n", "2000"])
        info = tarfile.TarInfo("journal.txt")
        data = journal.encode()
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    upload = urllib.request.Request(request["uploadUri"], data=archive_path.read_bytes(),
                                    headers={"x-ms-blob-type": "BlockBlob",
                                             "x-ms-client-request-id": request["correlationId"]},
                                    method="PUT")
    with urllib.request.urlopen(upload, timeout=120) as response:
        require(response.status == 201, "Log upload failed")
        print("Log upload correlationId=%s requestId=%s" %
              (request["correlationId"], response.headers.get("x-ms-request-id")), flush=True)
    archive_path.unlink()
    return {}


def main(request):
    require(os.geteuid() == 0, "Guest validation requires root")
    ROOT.mkdir(mode=0o700, exist_ok=True)
    os.chmod(str(ROOT), 0o700)
    operation = request["operation"]
    operations = {
        "install": install, "verify_payload": verify_payload,
        "restore": restore, "account": validate_account, "key": generate_key,
        "unchanged_accounts": validate_unchanged_accounts,
        "collect": collect, "provisioning_key": provisioning_key,
    }
    print("operation=%s correlationId=%s utc=%s" %
          (operation, request["correlationId"], datetime.datetime.utcnow().isoformat()), flush=True)
    if operation == "snapshot":
        return snapshot()
    if operation == "command":
        return {"stdout": run(["bash", "-euo", "pipefail", "-c", request["command"]])}
    require(operation in operations, "Unknown guest operation")
    return operations[operation](request)


if __name__ == "__main__":
    os.umask(0o077)
    config = json.loads(base64.b64decode(sys.argv[1]))
    try:
        result = main(config)
    except subprocess.CalledProcessError as error:
        # Do not echo argv: validation invocations may contain passwords.
        print("Guest command failed (exit %s): %s" % (error.returncode, error.stderr), file=sys.stderr)
        raise SystemExit(1)
    print(config["marker"] + json.dumps(result), flush=True)
