"""Local batch deliveries. Callers serialize operations on each slot."""
import hashlib
import json
import os
import re
import stat
from pathlib import Path, PureWindowsPath

from .cloud_fetch import save_unique


class DeliveryError(ValueError):
    """Safe to include in a task receipt."""


def _plain(info, directory=False):
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if (not expected(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
            or (not directory and info.st_nlink != 1)):
        raise DeliveryError("归档路径存在链接、重定向或文件类型异常")


def _check_directory(path, create=False, preflight=False):
    if not path.is_absolute() or ".." in path.parts or path.drive.startswith("\\"):
        raise DeliveryError("请指定本地绝对归档目录")
    # Check every ancestor before creating children, including Windows junctions.
    current = Path(path.anchor)
    _plain(current.lstat(), directory=True)
    for part in path.parts[1:]:
        if os.name == "nt" and (part.endswith((" ", ".")) or PureWindowsPath(part).is_reserved()
                                or re.search(r'[<>:"|?*\x00-\x1f]', part)):
            raise DeliveryError("归档目录名称无效")
        current /= part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if preflight:
                continue
            if not create:
                raise
            current.mkdir(exist_ok=True)
            info = current.lstat()
        _plain(info, directory=True)


def validate_dest(dest):
    """Validate the root without creating it or testing write access."""
    try:
        path = Path(dest)
        _check_directory(path, preflight=True)
        return path
    except DeliveryError:
        raise
    except (OSError, ValueError, TypeError):
        raise DeliveryError("无法检查归档目录，请核对路径和访问权限") from None


def _slot(kind, queue_id, index):
    if (kind not in ("image", "video", "cloud") or not isinstance(queue_id, str)
            or not re.fullmatch("[0-9a-fA-F]{32}", queue_id)
            or type(index) is not int or index < 1):
        raise DeliveryError("归档用途、队列编号或序号无效")
    return Path(kind, queue_id.lower(), f"{index:04d}")


def folder(dest, kind, queue_id, index):
    """Create or re-open one slot under an explicit local root."""
    try:
        path = Path(dest) / _slot(kind, queue_id, index)
        _check_directory(path, create=True)
        return path
    except DeliveryError:
        raise
    except (OSError, ValueError, TypeError):
        raise DeliveryError("无法创建归档目录，请检查路径和写入权限") from None


def _mapping(path, task_id):
    _check_directory(path)
    kind, queue_id, number = path.parts[-3:]
    index = int(number)
    if (_slot(kind, queue_id, index).parts != path.parts[-3:]
            or not isinstance(task_id, str) or not re.fullmatch("[A-Za-z0-9_-]+", task_id)):
        raise DeliveryError("归档目录或任务编号无效")
    return dict(version=1, kind=kind, queue_id=queue_id, index=index, task_id=task_id)


def _verify(path, kind, entries, *, saved):
    if not isinstance(entries, list) or not entries:
        raise DeliveryError("归档缺少完整的文件回执")
    seen, results = set(), []
    for entry in entries:
        if not isinstance(entry, dict):
            raise DeliveryError("归档文件回执格式错误")
        if saved:
            if set(entry) != {"name", "size", "sha256"}:
                raise DeliveryError("归档清单文件字段无效")
            name = entry["name"]
        else:
            target = Path(entry.get("local_path") or entry["path"])
            name = target.name
            if (target.parent != path or entry.get("name", name) != name
                    or entry.get("ok", True) is not True or entry.get("verified", True) is not True):
                raise DeliveryError("归档回执未成功或文件不在指定目录")
        if (not isinstance(name, str) or not name or name.endswith((" ", "."))
                or re.search(r'[/\\:\x00-\x1f]', name) or PureWindowsPath(name).is_reserved()
                or name.casefold() == "manifest.json" or name.casefold() in seen
                or entry.get("kind", kind) != kind):
            raise DeliveryError("归档文件名无效、重复或用途不匹配")
        seen.add(name.casefold())
        file = path / name
        info = file.lstat()
        _plain(info)
        if type(entry["size"]) is not int or entry["size"] != info.st_size:
            raise DeliveryError("归档文件大小已变化，请检查原文件")
        digest = hashlib.sha256()
        with file.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != entry["sha256"]:
            raise DeliveryError("归档文件内容校验失败，请检查原文件")
        results.append(dict(name=name, kind=kind, path=str(file), size=info.st_size,
                            sha256=digest.hexdigest()))
    return results


def load(folder, task_id):
    """Return verified artifacts, or None only if there is no manifest."""
    try:
        path = Path(folder)
        mapping = _mapping(path, task_id)
        manifest = path / "manifest.json"
        try:
            info = manifest.lstat()
        except FileNotFoundError:
            return None
        _plain(info)
        record = json.loads(manifest.read_text(encoding="utf-8"))
        entries = record.pop("artifacts")
        if record != mapping or type(record["version"]) is not int or type(record["index"]) is not int:
            raise DeliveryError("归档清单与当前任务不匹配")
        return _verify(path, mapping["kind"], entries, saved=True)
    except DeliveryError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        raise DeliveryError("归档清单无效或文件缺失、不可读，已保留原目录") from None


def commit(folder, task_id, artifacts):
    """Verify local receipts and create the manifest without replacing any file."""
    try:
        path = Path(folder)
        record = _mapping(path, task_id)
        entries = [artifacts] if isinstance(artifacts, dict) else artifacts
        results = _verify(path, record["kind"], entries, saved=False)
        record["artifacts"] = [dict(name=a["name"], size=a["size"], sha256=a["sha256"])
                               for a in results]
        payload = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
        save_unique(str(path / "manifest.json"), payload.encode("utf-8"), exact=True)
        return results
    except DeliveryError:
        raise
    except FileExistsError:
        raise DeliveryError("归档清单已存在，未覆盖") from None
    except (OSError, ValueError, TypeError, KeyError):
        raise DeliveryError("归档文件缺失、回执无效或清单写入失败，已保留原文件") from None
