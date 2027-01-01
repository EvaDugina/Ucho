"""Две зашифрованные части одного снимка. Стандартный вывод — только протокол."""
import base64
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from bot import backup
from deploy.cutover import inspect_restored

BLOCK = 48 * 1024
MAGIC = b"UCHO1"
PARTS = ("data", "keys")
KEY_PATH = re.compile(
    r"[0-9]+/(?:authors\.key|service\.key|-?[0-9]+/(?:[\w-]+\.key|publication\.epoch)"
    r"|_publications/[0-9]+/[\w-]+\.(?:key|pending))", re.ASCII,
)


def require(value):
    if not value:
        raise ValueError("inconsistent backup")


def file_hash(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def entries(root, *, directories=False):
    require(root.is_dir() and not root.is_symlink())
    def fail(error):
        raise error

    for current, dirs, files in os.walk(root, onerror=fail):
        dirs.sort()
        for name in dirs:
            child = Path(current) / name
            require(not child.is_symlink())
            if directories:
                yield child.relative_to(root).as_posix(), child
        for name in sorted(files):
            item = Path(current) / name
            info = item.lstat()
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
            yield item.relative_to(root).as_posix(), item


def key_digest(root):
    # Имя тома не меняется при замене и отзыве отдельных ключей.
    digest = hashlib.sha256()
    if root is not None:
        for name, path in entries(root):
            require(KEY_PATH.fullmatch(name))
            digest.update(name.encode("ascii") + b"\0" + bytes.fromhex(file_hash(path)))
    return digest.hexdigest()


def wrapping():
    return padding.OAEP(mgf=padding.MGF1(hashes.SHA256()), algorithm=hashes.SHA256(), label=MAGIC)


class Envelope:
    """Сжимаем и шифруем по мере чтения. На сервере нет второго открытого архива."""
    def __init__(self, public, part, context, send):
        require(isinstance(public, rsa.RSAPublicKey) and public.key_size == 3072)
        self.send = send
        self.digest = hashlib.sha256()
        secret, nonce = os.urandom(32), os.urandom(12)
        header = MAGIC + public.encrypt(secret, wrapping()) + nonce
        self.encryptor = Cipher(algorithms.AES(secret), modes.GCM(nonce)).encryptor()
        self.encryptor.authenticate_additional_data(header + part.encode() + context)
        self.emit(header)

    def emit(self, data):
        self.digest.update(data)
        for offset in range(0, len(data), BLOCK):
            self.send(data[offset:offset + BLOCK])

    def write(self, data):
        self.emit(self.encryptor.update(data))
        return len(data)

    def finish(self):
        self.emit(self.encryptor.finalize() + self.encryptor.tag)
        return self.digest.hexdigest()


def pack(root, public, part, context, send):
    output = Envelope(public, part, context, send)
    with tarfile.open(fileobj=output, mode="w|gz", bufsize=BLOCK) as tar:
        if root is not None:
            for name, path in entries(root, directories=True):
                if part == "keys":
                    if path.is_file():
                        require(KEY_PATH.fullmatch(name))
                    elif not re.fullmatch(r"[0-9]+(?:/-?[0-9]+|/_publications(?:/[0-9]+)?)?", name):
                        raise ValueError("unknown key directory")
                else:
                    require(name in ("manifest.json", "data") or name.startswith("data/"))
                tar.add(path, arcname=name, recursive=False)
    return output.finish()


def unpack(source, private, part, context, target):
    # Никакой распаковки до проверки тега. Открытые данные остаются в tmpfs.
    target.mkdir(mode=0o700)
    with source.open("rb") as stream, tempfile.TemporaryFile(dir=target.parent) as clear:
        header = stream.read(len(MAGIC) + 384 + 12)
        require(header.startswith(MAGIC) and private.key_size == 3072)
        secret = private.decrypt(header[len(MAGIC):-12], wrapping())
        remaining = source.stat().st_size - len(header) - 16
        require(remaining > 0)
        decoder = Cipher(algorithms.AES(secret), modes.GCM(header[-12:])).decryptor()
        decoder.authenticate_additional_data(header + part.encode() + context)
        while remaining:
            block = stream.read(min(BLOCK, remaining))
            require(block)
            clear.write(decoder.update(block))
            remaining -= len(block)
        clear.write(decoder.finalize_with_tag(stream.read(16)))
        clear.seek(0)
        with tarfile.open(fileobj=clear, mode="r|gz") as tar:
            for item in tar:
                relative = PurePosixPath(item.name)
                require((item.isfile() or item.isdir()) and not relative.is_absolute() and ".." not in relative.parts
                        and relative.parts and "\\" not in item.name and relative.as_posix() == item.name)
                file = target / relative
                if item.isdir():
                    file.mkdir(mode=0o700, parents=True, exist_ok=True)
                    continue
                file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with tar.extractfile(item) as src, file.open("xb") as dest:
                    shutil.copyfileobj(src, dest)


def verify_groups(vault, keys):
    """Читаем без вызовов Store.load, генерации ключей и изменения согласий."""
    for name, file in entries(keys):
        if name.endswith(("/authors.key", "/service.key")):
            require(file.stat().st_size == 32)
        elif name.endswith(".key"):
            Fernet(file.read_bytes().splitlines()[0])
    groups = vault / "groups"
    if not groups.exists():
        return
    for bot in groups.iterdir():
        if not bot.is_dir():
            continue
        ring = keys / bot.name
        if (bot / "service.sqlite3").exists():
            require((ring / "service.key").is_file())
        for state in bot.glob("*/state.bin"):
            room = state.parent
            folder = ring / room.name
            data = json.loads(Fernet((folder / "room.key").read_bytes()).decrypt(state.read_bytes()))
            require(str(data["chat"]) == room.name)
            grants = set(data["grants"].values())
            for tag in grants:
                require(re.fullmatch(r"[\w-]+", tag, re.ASCII) and (folder / (tag + ".key")).is_file())
            pending = data.get("panels", {}).get("_accepted")
            if pending:
                require(pending["tag"] in grants)
                Fernet((folder / (pending["tag"] + ".key")).read_bytes()).decrypt(pending["data"].encode())
        for file in bot.rglob("*.bin"):
            if file.name == "channel.bin":
                chat = file.parent.name
                require(re.fullmatch(r"-[0-9]+", chat))
                key = (ring / chat / "channel.key").read_bytes()
                data = json.loads(Fernet(key).decrypt(file.read_bytes()))
                require(str(data["chat"]) == chat)
                for tag in data.get("grants", {}).values():
                    require(re.fullmatch(r"[\w-]+", tag, re.ASCII) and (ring / chat / (tag + ".key")).is_file())
                continue
            if file.parent.name == "_publications":
                require(re.fullmatch(r"[\w-]{16}", file.stem, re.ASCII))
                matches = list((ring / "_publications").glob("*/" + file.stem + ".key"))
                require(len(matches) == 1)
                key = matches[0]
                secret, *markers = key.read_bytes().splitlines()
                entry = json.loads(Fernet(secret).decrypt(file.read_bytes()))
                pending = key.with_suffix(".pending")
                if pending.is_file():
                    markers.append(pending.read_bytes())
                require(entry["id"] == file.stem and entry["checkpoint"].encode() in markers)
                continue
            if file.name == "state.bin":
                continue
            chat = file.relative_to(bot).parts[0]
            tag = file.stem.removeprefix("contact-") if file.name.startswith("contact-") else file.stem.split(".")[1]
            require(re.fullmatch(r"[\w-]+", tag, re.ASCII) and any(
                (bot / chat / state).is_file() for state in ("state.bin", "channel.bin")))
            json.loads(Fernet((ring / chat / (tag + ".key")).read_bytes()).decrypt(file.read_bytes()))


def verify_snap(snapshot, digest, count, size):
    require(file_hash(snapshot / "manifest.json") == digest and backup.verify_backup(snapshot))
    manifest = json.loads((snapshot / "manifest.json").read_bytes())
    require(manifest["file_count"] == int(count) and manifest["total_bytes"] == int(size))


def export(snapshot, keys, public, context):
    _, _, _, _, name, digest, count, size, _ = context.decode("ascii").split()
    require(name == snapshot.name)
    verify_snap(snapshot, digest, count, size)
    before = key_digest(keys)
    results = []
    for part, path in zip(PARTS, (snapshot, keys), strict=True):
        def send(block, label=part):
            print("PACK", label, base64.b64encode(block).decode("ascii"))
        results.append(pack(path, public, part, context, send))
    require(before == key_digest(keys))
    print("SEALED", before, *results)


def verify(directory, private, destination=None, current=None):
    meta = json.loads((directory / "manifest.json").read_bytes())
    fields = meta["context"].split(" ")
    attempt, revision, container, volume, name, digest, count, size, version = fields
    for field, expr in zip(fields, (
        r"[0-9a-f]{32}", r"[0-9a-f]{40}", r"[0-9a-f]{64}", r"(?:none|[0-9a-f]{64})",
        r"backup-[0-9]{8}T[0-9]{12}Z", r"[0-9a-f]{64}", r"[0-9]+", r"[0-9]+",
        r"[0-9]+\.[0-9]+\.[0-9]+",
    ), strict=True):
        require(re.fullmatch(expr, field))
    with tempfile.TemporaryDirectory() as tmp:
        snapshot, keys = Path(tmp) / name, Path(tmp) / "keys"
        for part, target in zip(PARTS, (snapshot, keys), strict=True):
            path = directory / (part + ".enc")
            require(not path.is_symlink() and file_hash(path) == meta[part])
            unpack(path, private, part, meta["context"].encode("ascii"), target)
        require(key_digest(keys) == meta["keyset"])
        (snapshot / "data").mkdir(exist_ok=True)
        verify_snap(snapshot, digest, count, size)
        vault = backup.restore_backup(snapshot, Path(tmp) / "vault")
        inspect_restored(vault)
        verify_groups(vault, keys)
        if destination is not None:
            # Только аварийная выдача в пустой изолированный каталог.
            # Нельзя считать старый комплект доказательством действующего согласия.
            if current is not None:
                require(key_digest(current) == meta["keyset"])
            require(destination.is_dir() and not any(destination.iterdir()))
            with tempfile.TemporaryDirectory(dir=destination) as stage:
                shutil.copytree(snapshot / "data", Path(stage) / "vault")
                if current is not None:
                    shutil.copytree(keys, Path(stage) / "group-keys")
                    require(key_digest(current) == meta["keyset"])
                Path(stage).rename(destination / "recovered")
        return " ".join([attempt, revision, container, volume, name, digest,
                         meta["keyset"], meta["data"], meta["keys"]])


def main(args):
    os.umask(0o077)
    if args[0] in ("seal", "digest"):
        keys = Path("/group-keys") if args[1] != "none" else None
        if args[0] == "digest":
            print(key_digest(keys))
        else:
            public = serialization.load_der_public_key(bytes.fromhex(args[2]))
            export(Path("/source") / args[7], keys, public, " ".join(args[3:]).encode("ascii"))
    elif args in (["verify"], ["recover"], ["recover-current"]):
        private = serialization.load_der_private_key(sys.stdin.buffer.read(8192), password=None)
        print("VERIFIED", verify(Path("/archive"), private,
                                 Path("/output") if args[0] != "verify" else None,
                                 Path("/current") if args[0] == "recover-current" else None))
    else:
        raise ValueError()


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception:
        sys.exit("Не удалось проверить или передать резервную копию")
