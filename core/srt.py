"""SRT 读取、写入、清洗和时间轴校验。"""
from __future__ import annotations

import html
import re
import tempfile
import os
from dataclasses import dataclass, field
from pathlib import Path

_TIME_RE = re.compile(
    r"(?P<h1>\d{1,3}):(?P<m1>\d{2}):(?P<s1>\d{2})[,.]?(?P<ms1>\d{1,3})"
    r"\s*-->\s*"
    r"(?P<h2>\d{1,3}):(?P<m2>\d{2}):(?P<s2>\d{2})[,.]?(?P<ms2>\d{1,3})"
)
_KANA_RE = re.compile(r"[\u3040-\u30ff\u31f0-\u31ff]")
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_TAG_RE = re.compile(r"<[^>]+>|\{\\[^}]+\}")


@dataclass
class Cue:
    index: int
    start_ms: int
    end_ms: int
    text: str

    def copy(self) -> "Cue":
        return Cue(self.index, self.start_ms, self.end_ms, self.text)

    def to_text(self) -> str:
        return f"{format_timestamp(self.start_ms)} --> {format_timestamp(self.end_ms)}"


@dataclass
class TimelineReport:
    ok: bool
    messages: list[str] = field(default_factory=list)


def _decode_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "gb18030", "cp932", "utf-8"):
        try:
            text = data.decode(enc)
            if text and ("-->" in text or "\x00" not in text):
                return text.replace("\x00", "")
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", "replace")


def read_text(path: str | Path) -> str:
    return _decode_bytes(Path(path).read_bytes())


def parse_srt_text(text: str, keep_empty: bool = False) -> list[Cue]:
    text = text.replace("\ufeff", "").replace("\r\n", "\n").replace("\r", "\n")
    blocks = re.split(r"\n{2,}", text.strip())
    cues: list[Cue] = []
    for block in blocks:
        lines = [ln.rstrip() for ln in block.split("\n")]
        while lines and not lines[0].strip():
            lines.pop(0)
        if not lines:
            continue
        idx = len(cues) + 1
        time_line_index = 0
        if re.fullmatch(r"\d+", lines[0].strip()):
            try:
                idx = int(lines[0].strip())
            except ValueError:
                idx = len(cues) + 1
            time_line_index = 1
        if time_line_index >= len(lines):
            continue
        m = _TIME_RE.search(lines[time_line_index])
        if not m:
            # 有的字幕时间行和文字在同一行
            m = _TIME_RE.search(block)
            if not m:
                continue
            after = block[m.end():].strip("\n ")
            body = after.split("\n") if after else []
        else:
            body = lines[time_line_index + 1:]
        start = _to_ms(m.group("h1"), m.group("m1"), m.group("s1"), m.group("ms1"))
        end = _to_ms(m.group("h2"), m.group("m2"), m.group("s2"), m.group("ms2"))
        if end <= start:
            end = start + 500
        body_text = "\n".join(x for x in body if x is not None).strip("\n")
        if not body_text.strip() and not keep_empty:
            continue
        cues.append(Cue(idx, start, end, body_text))
    return cues


def parse_srt(path: str | Path, keep_empty: bool = False) -> list[Cue]:
    return parse_srt_text(read_text(path), keep_empty=keep_empty)


def _to_ms(h: str, m: str, s: str, ms: str) -> int:
    frac = ms
    if len(frac) == 1:
        frac = frac + "00"
    elif len(frac) == 2:
        frac = frac + "0"
    return int(h) * 3600000 + int(m) * 60000 + int(s) * 1000 + int(frac[:3])


def format_timestamp(ms: int) -> str:
    ms = max(0, int(ms))
    h, rem = divmod(ms, 3600000)
    m, rem = divmod(rem, 60000)
    s, milli = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{milli:03d}"


def cues_to_srt(cues: list[Cue]) -> str:
    out: list[str] = []
    for i, cue in enumerate(cues, 1):
        idx = cue.index if getattr(cue, "index", 0) > 0 else i
        text = cue.text.replace("\r\n", "\n").replace("\r", "\n").strip("\n")
        out.append(str(idx))
        out.append(f"{format_timestamp(cue.start_ms)} --> {format_timestamp(cue.end_ms)}")
        out.append(text)
        out.append("")
    return "\r\n".join(out)


def write_srt(path: str | Path, cues: list[Cue], bom: bool = True) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    content = cues_to_srt(cues)
    encoding = "utf-8-sig" if bom else "utf-8"
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def strip_tags(text: str) -> str:
    return _TAG_RE.sub("", text)


def has_kana(text: str) -> bool:
    return bool(_KANA_RE.search(text))


def has_cjk(text: str) -> bool:
    return bool(_CJK_RE.search(text))


# 仅简体中文专用写法；避免把日文常用汉字（時/見/電/話/買/車/門…）误判成中文。
_CHINESE_HINTS = set(
    "这说时们么为对开关让从还过没发现实应该电话见觉听写读买卖车东头长门问间样种儿两个吗吧呢"
)


def looks_like_chinese(text: str) -> bool:
    """判断原文是否已经明显是中文（而不是日文汉字姓名/短语）。"""
    plain = strip_tags(text)
    if not plain.strip() or has_kana(plain) or not has_cjk(plain):
        return False
    return any(ch in _CHINESE_HINTS for ch in plain)


def _is_preservable_identical(source: str, translated: str) -> bool:
    """原文与译文相同时，判断是否属于可原样保留的正常情况。

    典型：田中（日文汉字姓名）、DVD/BGM（缩写）、（笑）、已经是中文的短句。
    """
    src = normalize_source_for_translation(source)
    dst = normalize_translation(translated)
    if not src or src != dst:
        return False
    if has_kana(src):
        return False
    # 纯大写缩写/编号，如 DVD、BGM、OK。
    if re.fullmatch(r"[A-Z0-9][A-Z0-9 .\-_/&:+]{0,12}", src) and not re.search(r"[a-z]", src):
        return True
    # 无假名的汉字姓名/短语；中文短句也走这里。
    if has_cjk(src) and len(src) <= 20:
        return True
    return False


def looks_translatable(text: str) -> bool:
    """纯音乐符号、数字、空行不送翻译。"""
    plain = strip_tags(text)
    if not plain.strip():
        return False
    if has_kana(plain) or _CJK_RE.search(plain):
        return True
    if re.search(r"[A-Za-z]{2,}", plain):
        return True
    return False


def normalize_source_for_translation(text: str) -> str:
    """把一条字幕内部换行合成一行，保证源/译文 1:1 对应。"""
    plain = strip_tags(text).replace("\r", "\n")
    pieces = [p.strip() for p in plain.split("\n") if p.strip()]
    return "".join(pieces)


def normalize_translation(text: str) -> str:
    text = html.unescape(text or "")
    text = text.replace("\ufeff", "").replace("\r", "\n")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", text)
    text = re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[，。！？；：、])", "", text)
    text = re.sub(r"(?<=[，。！？；：、])\s+(?=[\u3400-\u9fff])", "", text)
    text = re.sub(r"[ \t]*\n[ \t]*", "\n", text)
    return text.strip()


def translated_looks_valid(source: str, translated: str) -> tuple[bool, str]:
    src = normalize_source_for_translation(source)
    dst = normalize_translation(translated)
    if not dst:
        return False, "译文为空"
    if dst == src and looks_translatable(src):
        if not _is_preservable_identical(src, dst):
            return False, "译文与原文完全相同"
        return True, ""
    if re.search(r"[A-Za-z]{2,}", src) and not has_cjk(dst):
        return False, "英语译文不含中文汉字"
    if has_kana(src):
        kana_count = len(_KANA_RE.findall(dst))
        if not has_cjk(dst):
            return False, "译文不含中文汉字"
        # 允许译文里保留少量专有名词假名；只有假名占主导才判失败。
        if kana_count >= max(4, len(dst) // 2):
            return False, "译文仍含大量日文假名"
    return True, ""


def wrap_text(text: str, max_chars: int = 40, max_lines: int = 2) -> str:
    """把单行译文折成最多两行；不改变时间轴。"""
    text = normalize_translation(text)
    if not text:
        return text
    if max_chars <= 0 or max_lines <= 1:
        return text
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if len(lines) >= max_lines:
        return "\n".join(lines[:max_lines])
    text = " ".join(lines)
    if _display_width(text) <= max_chars:
        return text

    # 优先在中日文标点/空格处断开
    break_points = [m.end() for m in re.finditer(r"(?<=[，。！？；：、,.!?;:])\s*", text)]
    best = ""
    for pos in break_points:
        left = text[:pos].strip()
        right = text[pos:].strip()
        if not left or not right:
            continue
        if _display_width(left) <= max_chars and _display_width(right) <= max_chars:
            return left + "\n" + right
        if not best and _display_width(left) <= max_chars:
            best = left + "\n" + right
    if best:
        return best

    # 没有标点时按宽度近似切分
    total = _display_width(text)
    target = total / 2
    acc = 0.0
    split_at = len(text)
    for i, ch in enumerate(text):
        acc += 1.0 if ord(ch) < 128 else 2.0
        if acc >= target:
            split_at = i + 1
            break
    left, right = text[:split_at].strip(), text[split_at:].strip()
    return (left + "\n" + right).strip() if left and right else text


def _display_width(text: str) -> float:
    return sum(1.0 if ord(ch) < 128 else 2.0 for ch in text)


def compare_timeline(source: list[Cue], translated: list[Cue]) -> TimelineReport:
    msgs: list[str] = []
    if len(source) != len(translated):
        msgs.append(f"字幕条数不一致：原文 {len(source)} 条，中文 {len(translated)} 条")
    for i, (a, b) in enumerate(zip(source, translated), 1):
        if a.index != b.index:
            msgs.append(f"第 {i} 条字幕编号变化：{a.index} -> {b.index}")
        if a.start_ms != b.start_ms or a.end_ms != b.end_ms:
            msgs.append(
                f"第 {i} 条时间轴变化：{format_timestamp(a.start_ms)}-{format_timestamp(a.end_ms)}"
                f" -> {format_timestamp(b.start_ms)}-{format_timestamp(b.end_ms)}"
            )
            if len(msgs) >= 8:
                break
    return TimelineReport(not msgs, msgs)


def apply_translations(source: list[Cue], translations: list[str], max_chars: int = 40) -> list[Cue]:
    if len(source) != len(translations):
        raise ValueError("翻译结果数量与字幕条数不一致")
    result: list[Cue] = []
    for cue, text in zip(source, translations):
        new = cue.copy()
        new.text = wrap_text(text, max_chars=max_chars)
        result.append(new)
    return result


def parse_glossary(raw: str) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        for sep in ("=>", "＝", "=", "\t"):
            if sep in line:
                src, dst = line.split(sep, 1)
                src, dst = src.strip(), dst.strip()
                if src and dst:
                    pairs.append((src, dst))
                break
    return pairs


def apply_glossary(text: str, pairs: list[tuple[str, str]]) -> str:
    for src, dst in pairs:
        if src and src in text:
            text = text.replace(src, dst)
    return text