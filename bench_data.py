"""AI Bench 的作品扫描、评分文件和综合榜导出。"""

import csv
import hashlib
import io
import json
import os
import re
import sys
import tempfile
import threading
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path


def _bad_constant(token):
    raise ValueError(f"不是有效的 JSON 数字 {token}")


def _number(value):
    # bool 是 int 的子类，但 true/false 不是作答或评分。
    return type(value) in (int, float) and -sys.float_info.max <= value <= sys.float_info.max


class _MetadataFound(Exception):
    """找到元数据就结束解析，跳过后续的大型 SVG 和脚本。"""


class _MetadataParser(HTMLParser):
    """只取第一段符合约定的 script，不执行作品中的代码。"""

    collecting = False
    block = None

    def handle_starttag(self, tag, attrs):
        if tag == "script" and self.block is None:
            attributes = dict(attrs)
            mime_type = (attributes.get("type") or "").strip().lower()
            self.collecting = attributes.get("id") == "bench-meta" and mime_type == "application/json"

    def handle_data(self, data):
        if self.collecting:
            self.block = (self.block or "") + data

    def handle_endtag(self, tag):
        if tag == "script" and self.collecting:
            raise _MetadataFound


def _metadata(html):
    parser = _MetadataParser()
    try:
        try:
            parser.feed(html.decode("utf-8-sig"))
            parser.close()
        except _MetadataFound:
            pass
        data = json.loads(parser.block or "{}", parse_constant=_bad_constant)
    except (ValueError, AssertionError, RecursionError):
        data = {}
    if not isinstance(data, dict):
        data = {}

    def text(key):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip().encode("utf-8", "replace").decode("utf-8")
        return None

    def answer(key):
        value = data.get(key)
        return value if _number(value) else text(key)

    channel, model = text("channel"), text("model")
    a, b = answer("answer_A"), answer("answer_B")
    allocation = data.get("allocation")
    if not (isinstance(allocation, list) and len(allocation) == 3
            and all(type(i) is int for i in allocation)):
        allocation = None
    return {
        "channel": channel or "未知渠道", "model": model or "未标注模型",
        "answer_A": a, "answer_B": b, "allocation": allocation,
        "valid": all(v is not None for v in (channel, model, a, b, allocation)),
    }


_AXES = ("reasoning", "visual")
_FILE_LOCK = threading.Lock()


def _check_truth(truth):
    if not isinstance(truth, dict) or truth.keys() != {"A", "B"} or not all(map(_number, truth.values())):
        raise ValueError("标准答案 A、B 都必须是有效数字")


def _review(values):
    if not isinstance(values, dict):
        raise ValueError("评分记录必须是对象")
    scores = {axis: values.get(axis) for axis in _AXES}
    filled = [v for v in scores.values() if v is not None]
    if any(not _number(v) or not 0 <= v <= 10 or round(v, 1) != v for v in filled):
        raise ValueError("推理和画面评分须为 0 到 10 的数字，最多一位小数，也可留空")
    scores["total"] = round(sum(filled), 1) if filled else None
    return scores


def _rank_key(entry):
    score = entry["total"]
    return (score is None, -(score or 0), -entry["mtime"], entry["filename"])


class Bench:
    def __init__(self, root: Path):
        self.entries = Path(root) / "entries"
        self.scores = Path(root) / "scores.json"
        self.entries.mkdir(exist_ok=True, parents=True)
        with _FILE_LOCK:
            if not self.scores.exists():
                self._write({"ground_truth": {"A": 35, "B": 35}, "reviews": {}})

    def _read(self):
        try:
            data = json.loads(self.scores.read_text(encoding="utf-8-sig"), parse_constant=_bad_constant)
            if not isinstance(data, dict) or not isinstance(data.get("reviews"), dict):
                raise ValueError("缺少有效的 reviews")
            _check_truth(data.get("ground_truth"))
            for record in data["reviews"].values():
                _review(record)
                total = record.get("total")
                if total is not None and (not _number(total) or not 0 <= total <= 20):
                    raise ValueError("已存总分须为 0 到 20 的数字，也可留空")
            return data
        except OSError as error:
            raise ValueError(f"无法读取 scores.json，请检查文件和权限。{error}") from error
        except (ValueError, RecursionError) as error:
            raise ValueError(f"scores.json 无效，请备份后修复。{error}") from error

    def _write(self, data):
        # 在评分文件的同一目录落盘，再一次性替换，写入中断时保留原件。
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.scores.parent, prefix=".scores-", delete=False
            ) as target:
                temp_path = Path(target.name)
                json.dump(data, target, ensure_ascii=False, indent=2, allow_nan=False)
                target.write("\n")
                target.flush()
                os.fsync(target.fileno())
            temp_path.replace(self.scores)
        except (ValueError, OSError) as error:
            raise ValueError(f"无法保存 scores.json，请检查文件和目录写入权限。{error}") from error
        finally:
            if temp_path:
                temp_path.unlink(missing_ok=True)

    def _files(self):
        for path in self.entries.iterdir():
            if path.suffix.lower() == ".html" and not path.is_symlink() and path.is_file():
                yield path

    def snapshot(self) -> dict:
        with _FILE_LOCK:
            data = self._read()
        entries = []
        for path in self._files():
            try:
                with path.open("rb") as file:
                    html = file.read()
                    mtime = os.fstat(file.fileno()).st_mtime_ns / 1_000_000
            except FileNotFoundError:
                continue  # 用户正在从 entries 移走作品。
            except OSError as error:
                raise ValueError(f"无法读取作品 {path.name}。{error}") from error
            entries.append({
                "filename": path.name, "size": len(html), "mtime": mtime,
                "version": hashlib.sha256(html).hexdigest(),
                **_metadata(html), **_review(data["reviews"].get(path.name, {})),
            })
        entries.sort(key=_rank_key)
        for rank, entry in enumerate(entries, 1):
            entry["rank"] = rank
        return {"ground_truth": data["ground_truth"], "entries": entries}

    def save(self, payload: dict) -> None:
        if not isinstance(payload, dict) or not payload or payload.keys() - {"ground_truth", "reviews"}:
            raise ValueError("请提交标准答案或评分记录")
        changes = payload.get("reviews", {})
        if not isinstance(changes, dict):
            raise ValueError("评分记录必须按文件名提交")
        with _FILE_LOCK:
            data = self._read()
            if "ground_truth" in payload:
                _check_truth(payload["ground_truth"])
                data["ground_truth"] = payload["ground_truth"]
            if changes:
                present = {file.name for file in self._files()}
                for name, patch in changes.items():
                    if name not in present:
                        raise ValueError(f"作品已移出，请按原名放回后重试。{name}")
                    if not isinstance(patch, dict) or not patch or patch.keys() - set(_AXES):
                        raise ValueError("每件作品仅可提交推理和画面评分")
                    record = data["reviews"].setdefault(name, {})
                    record.update(_review(record | patch))
            self._write(data)


def _verdict(answer, expected):
    if answer is not None and "_" not in str(answer):
        try:
            if Decimal(str(answer)) == Decimal(str(expected)):
                return "正确"
        except InvalidOperation:
            pass
    return "错误"


def _cell(value):
    """避免把作品中的文本当作表格公式执行。"""
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")):
        if not re.fullmatch(r"[+-](?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", value):
            return "'" + value
    return value


def export_csv(entries, ground_truth) -> bytes:
    _check_truth(ground_truth)
    output = io.StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(["综合排名", "文件名", "渠道", "模型", "体积（字节）", "修改时间",
                     "A", "A 判定", "B", "B 判定", "配比", "推理", "画面", "总分", "格式"])
    for rank, item in enumerate(sorted(entries, key=_rank_key), 1):
        modified = datetime.fromtimestamp(item["mtime"] / 1000, UTC)
        a, b = item["answer_A"], item["answer_B"]
        writer.writerow([
            rank, _cell(item["filename"]), _cell(item["channel"]), _cell(item["model"]),
            item["size"], modified.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            _cell(a), _verdict(a, ground_truth["A"]), _cell(b), _verdict(b, ground_truth["B"]),
            " / ".join(map(str, item["allocation"] or [])), item["reasoning"], item["visual"],
            item["total"], "正常" if item["valid"] else "格式违规",
        ])
    return output.getvalue().encode("utf-8-sig")
