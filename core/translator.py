"""Hy-MT2-1.8B Q8_0 本地字幕翻译（8086，唯一翻译后端）。

- 只连 loopback，不走代理、不允许重定向；
- 日语/英语 -> 简体中文；
- 3～5 条/批，编号 1:1 对应；截断/不完整自动二分缩小；
- 病态重复拟声词先压缩，避免模型无限复读；
- 2 路并发请求（服务端 --parallel 2）；
- 按字幕内容缓存，断点续传，失败逐条重试；
- 不调用任何在线翻译。
"""
from __future__ import annotations

import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .hy_service import (
    ALIAS,
    BASE_URL,
    ServiceError,
    chat_completion,
    discover_model as discover_hy_model,
)
from .srt import (
    Cue,
    apply_glossary,
    apply_translations,
    compare_timeline,
    has_kana,
    looks_like_chinese,
    normalize_source_for_translation,
    normalize_translation,
    parse_glossary,
    parse_srt,
    translated_looks_valid,
    wrap_text,
    write_srt,
)
from .utils import atomic_write_json, app_data_dir, read_json, safe_rmtree, sanitize_message, sha1_text

MODEL_LABEL = "Hy-MT2-1.8B Q8_0"
SOURCE_NAMES = {"ja": "日语", "en": "英语", "auto": "日语或英语"}
MAX_NEW_TOKENS = 4096
MAX_GROUP_LINES = 5
MAX_GROUP_CHARS = 1200
MAX_CUE_ATTEMPTS = 5
RETRY_SLEEPS = (0.15, 0.30, 0.45, 0.60)


class TranslationError(RuntimeError):
    pass


class TranslationCancelled(TranslationError):
    pass


class OutputTruncated(TranslationError):
    """finish_reason=length：输出达到 max_tokens 上限。"""


class IncompleteOutput(TranslationError):
    """返回行数不足或编号不完整。"""


def _is_control_exception(exc: BaseException) -> bool:
    """停止/取消必须向上传播，不能被“单条失败重试”吞掉。"""
    return isinstance(exc, (KeyboardInterrupt, SystemExit, TranslationCancelled)) or (
        exc.__class__.__name__ in {"ProcessStopped"}
    )


def _is_service_failure(exc: BaseException) -> bool:
    """区分服务/网络失败与内容/格式失败；后者才切换采样策略。"""
    if isinstance(exc, ServiceError):
        return True
    cause = getattr(exc, "__cause__", None)
    if isinstance(cause, ServiceError):
        return True
    msg = str(exc)
    return any(
        k in msg
        for k in (
            "无法访问本地 Hy-MT2 服务",
            "HTTP Error",
            "HTTP 5",
            "HTTP 4",
            "timed out",
            "连接",
        )
    )


def _should_switch_sampling(exc: BaseException) -> bool:
    """哪些失败值得换 temperature/repetition_penalty 再试。

    内容校验失败要换；HTTP 5xx 也可能是模型坏输出被 llama-server
    的 PEG 解析器拒绝（本次 #142 就是），同样要换。
    连接拒绝/超时等服务不可用不换采样参数。
    """
    if _is_control_exception(exc):
        return False
    msg = str(exc)
    if "HTTP Error 5" in msg or "HTTP 5" in msg:
        return True
    if "peg-native" in msg or "does not match the expected" in msg:
        return True
    return not _is_service_failure(exc)


@dataclass
class TranslationFailure:
    cue_index: int
    position: int
    source: str
    error: str
    attempts: int
    start_ms: int = 0
    end_ms: int = 0

    def to_dict(self) -> dict:
        return {
            "index": self.cue_index,
            "position": self.position,
            "source": self.source,
            "error": self.error,
            "attempts": self.attempts,
            "start_ms": self.start_ms,
            "end_ms": self.end_ms,
        }


@dataclass
class TranslationOutcome:
    texts: list[str]
    failures: list[TranslationFailure] = field(default_factory=list)
    success_count: int = 0
    failed_count: int = 0
    skipped_count: int = 0

    def require_publishable(self) -> None:
        if self.failed_count and not self.success_count:
            detail = f"。首条错误：{self.failures[0].error}" if self.failures else ""
            raise TranslationError(f"需要翻译的 {self.failed_count} 条字幕全部失败，未写入目标字幕{detail}")

    def to_dict(self) -> dict:
        return {
            "texts": self.texts,
            "success_count": self.success_count,
            "failed_count": self.failed_count,
            "skipped_count": self.skipped_count,
            "failures": [f.to_dict() for f in self.failures],
        }


def discover_model() -> str:
    """兼容旧调用点：确认 8086 服务中的 Hy-MT2 模型。"""
    try:
        return discover_hy_model()
    except ServiceError as exc:
        raise TranslationError(str(exc)) from exc


def _stabilize_repetition(text: str) -> str:
    """压缩病态重复的拟声词/短句，避免模型陷入无限复读。

    只处理连续重复 >=6 次的单字符，或 2-8 字符单元连续重复 >=5 次；
    保留两次重复以传达语气。正常对白（如“だめだめだめ”三次）不受影响。
    """
    def compress(match: re.Match) -> str:
        unit = match.group(1)
        # 全角数字、汉字数字等也可能是金额、编号或电话号码。
        return match.group(0) if any(ch.isnumeric() for ch in unit) else unit * 2

    text = re.sub(r"(.)\1{5,}", compress, text)
    return re.sub(r"(.{2,8}?)\1{4,}", compress, text)


class HyMT2Translator:
    last_provider = "Hy-MT2-1.8B Q8_0 (8086)"

    def __init__(self, settings, log=None):
        self.settings = settings
        self.log = log or (lambda level, msg: None)
        self.model = discover_model()
        self.last_stats: dict = {}
        if "hy-mt2" not in self.model.lower() and "hy_mt2" not in self.model.lower():
            raise TranslationError(
                f"8086 上的模型不是 Hy-MT2：{self.model}。"
                "请确认本地服务加载了 Hy-MT2-1.8B-Q8_0.gguf。"
            )

    def _payload(self, lines: list[str], fallback: bool = False) -> dict:
        source = SOURCE_NAMES.get((self.settings.language or "ja").lower(), "日语")
        stable_lines: list[str] = []
        changed = 0
        for line in lines:
            stable = _stabilize_repetition(line)
            if stable != line:
                changed += 1
                self.log(
                    "DEBUG",
                    f"检测到重复拟声词/短句，输入压缩 {len(line)} -> {len(stable)} 字符",
                )
            stable_lines.append(stable)
        if changed:
            # 不刷屏，只在文件日志记录一次汇总。
            self.log("DEBUG", f"本批 {changed}/{len(lines)} 条含病态重复，已压缩后再翻译")
        lines = stable_lines
        glossary = parse_glossary(self.settings.glossary)
        glossary_text = ""
        if glossary:
            glossary_text = "\n参考译名（仅用于统一术语）：\n" + "\n".join(
                f"{src} = {dst}" for src, dst in glossary[:80]
            )
        if len(lines) == 1:
            if fallback:
                # 第二策略：官方最短单条提示词，不附加术语/格式要求。
                prompt = (
                    "将以下文本翻译为简体中文，"
                    "注意只需要输出翻译后的结果，不要额外解释：\n\n"
                    f"{lines[0]}"
                )
            else:
                # 官方单条格式：指令尽量短，避免模型复述提示词。
                prompt = (
                    f"将以下{source}翻译为自然、准确的简体中文，"
                    "注意只需要输出翻译后的结果，不要额外解释：\n\n"
                    f"{glossary_text}\n{lines[0]}"
                )
        else:
            numbered = "\n".join(f"{i + 1}. {line}" for i, line in enumerate(lines))
            prompt = (
                f"将以下 {len(lines)} 条{source}电影字幕逐条翻译为自然、准确的简体中文，"
                "只输出翻译后的结果，不要额外解释。\n"
                f"输出 {len(lines)} 行，保持编号，格式为“编号. 译文”；"
                "不合并不拆分，保留人名、称谓和语气。\n"
                f"{glossary_text}\n"
                f"{numbered}"
            )
        return {
            "model": self.model,
            "messages": [{"role": "user", "content": prompt}],
            # 首轮保持字幕确定性；内容/格式失败后的第二轮改用官方采样参数。
            "temperature": 0.7 if fallback else 0.0,
            "top_p": 0.6,
            "top_k": 20,
            "repeat_penalty": 1.1 if fallback else 1.05,
            # Hy-MT2 官方推荐 max_tokens=4096。小批次提示词很短，
            # 4096 输出 + 提示词仍低于每槽 8192 上下文。
            "max_tokens": MAX_NEW_TOKENS,
            "stream": False,
        }

    @staticmethod
    def _looks_like_instruction(text: str) -> bool:
        """防止模型把提示词/格式要求当成译文输出。"""
        compact = re.sub(r"\s+", "", text)
        patterns = (
            r"输出\d*行",
            r"保持编号",
            r"格式为",
            r"不要额外解释",
            r"不合并不拆分",
            r"待翻译字幕",
            r"将以下.*翻译",
            r"只输出翻译后的结果",
            r"电影字幕逐条翻译",
            r"参考译名",
            r"术语表",
        )
        return any(re.search(p, compact) for p in patterns)

    @staticmethod
    def _extract_numbered(content: str, expected: int) -> list[str]:
        text = content.strip()
        text = re.sub(r"<think>.*?</think>", "", text, flags=re.S | re.I).strip()
        text = re.sub(r"^```(?:\w+)?\s*", "", text, flags=re.I)
        text = re.sub(r"\s*```$", "", text).strip()
        raw_lines = [ln.strip() for ln in text.replace("\r", "\n").split("\n") if ln.strip()]
        runs: list[list[str]] = []
        current: list[str] = []
        expected_idx = 1
        for line in raw_lines:
            # “1.5 万元”和“1:30”是正文；编号后的数值可写成“1. 1.5 万元”。
            m = re.match(r"^\s*(?:\*\*)?(\d+)(?:\*\*)?\s*[\.、:：\)](?!\d)\s*(.+?)\s*$", line)
            if not m:
                continue
            idx = int(m.group(1))
            value = m.group(2).strip().strip("*").strip()
            if idx == 1:
                if current:
                    runs.append(current)
                current = [value]
                expected_idx = 2
            elif current and idx == expected_idx:
                current.append(value)
                expected_idx += 1
        if current:
            runs.append(current)
        complete = [r for r in runs if len(r) == expected]
        if complete:
            return complete[-1]
        # 没有编号但正好 N 行时也可用
        if not runs and len(raw_lines) == expected:
            return raw_lines
        counts = ",".join(str(len(r)) for r in runs) or "0"
        raise IncompleteOutput(f"编号译文行数不完整（需要 {expected} 条，收到 {counts}）")

    def translate_batch(self, lines: list[str], fallback: bool = False) -> list[str]:
        if not lines:
            return []
        payload = self._payload(lines, fallback=fallback)
        timeout = max(30, int(getattr(self.settings, "openai_timeout", 240) or 240))
        self.last_stats = {
            "lines": len(lines),
            "max_tokens": MAX_NEW_TOKENS,
            "finish_reason": "",
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "temperature": payload["temperature"],
            "repeat_penalty": payload["repeat_penalty"],
            "fallback": bool(fallback),
        }
        try:
            data = chat_completion(payload, timeout=timeout)
            choice = (data.get("choices") or [{}])[0]
            usage = data.get("usage") or {}
            finish = str(choice.get("finish_reason", ""))
            self.last_stats.update({
                "finish_reason": finish,
                "prompt_tokens": int(usage.get("prompt_tokens", 0) or 0),
                "completion_tokens": int(usage.get("completion_tokens", 0) or 0),
            })
            if finish.lower() == "length":
                self.log(
                    "WARN",
                    "Hy-MT2 输出被截断：finish_reason=length，"
                    f"prompt_tokens={self.last_stats['prompt_tokens']}，"
                    f"completion_tokens={self.last_stats['completion_tokens']}，"
                    f"max_tokens={MAX_NEW_TOKENS}，lines={len(lines)}",
                )
                raise OutputTruncated(
                    "模型输出被截断（finish_reason=length，"
                    f"prompt={self.last_stats['prompt_tokens']}, "
                    f"completion={self.last_stats['completion_tokens']}, "
                    f"max_tokens={MAX_NEW_TOKENS}）"
                )
            msg = choice.get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):
                content = "".join(x.get("text", "") for x in content if isinstance(x, dict))
            if not isinstance(content, str) or not content.strip():
                raise TranslationError("Hy-MT2 返回空译文")
            result = self._extract_numbered(content, len(lines))
            if len(result) != len(lines):
                raise IncompleteOutput(
                    f"译文数量与原文不一致：{len(result)}/{len(lines)}"
                )
            for src, dst in zip(lines, result):
                if not dst.strip():
                    raise TranslationError("存在空译文")
                if self._looks_like_instruction(dst):
                    raise IncompleteOutput("模型复述了提示词/格式要求")
                ok, msg_text = translated_looks_valid(src, dst)
                if not ok:
                    raise TranslationError(f"译文校验失败：{msg_text}")
            return [normalize_translation(x) for x in result]
        except (OutputTruncated, IncompleteOutput):
            raise
        except Exception as exc:
            # 单次失败由上层按“每条最多 5 次”重试；这里不重复叠加重试。
            raise TranslationError(f"Hy-MT2 翻译失败：{sanitize_message(str(exc), 300)}") from exc


def build_translator(settings, log=None) -> HyMT2Translator:
    return HyMT2Translator(settings, log)


def _build_groups(indices: list[int], sources: list[str], max_lines: int, max_chars: int) -> list[list[int]]:
    groups: list[list[int]] = []
    current: list[int] = []
    chars = 0
    for i in indices:
        ln = len(sources[i])
        if current and (len(current) >= max_lines or chars + ln > max_chars):
            groups.append(current)
            current, chars = [], 0
        current.append(i)
        chars += ln + 1
    if current:
        groups.append(current)
    return groups


def translate_cues(
    cues: list[Cue],
    settings,
    work_dir: Path,
    log: Callable[[str, str], None],
    progress_cb: Callable[[int, int], None] | None = None,
    pause_cb: Callable[[], None] | None = None,
    stop_cb: Callable[[], None] | None = None,
) -> TranslationOutcome:
    """翻译全部字幕；单条失败最多重试 5 次，之后留空并继续，不终止整部电影。"""
    if not cues:
        raise TranslationError("没有可翻译的字幕")
    translator = build_translator(settings, log)
    glossary = parse_glossary(settings.glossary)
    glossary_key = sha1_text(json.dumps(glossary, ensure_ascii=False), 8)
    total = len(cues)
    cache_path = Path(work_dir) / "translation_cache.json"
    cache = read_json(cache_path, {}) or {}
    if not isinstance(cache, dict):
        cache = {}

    sources = [normalize_source_for_translation(c.text) for c in cues]
    source_key = sha1_text(json.dumps(sources, ensure_ascii=False), 32)
    model_key = sha1_text(translator.model, 8)

    def cache_key(index: int, version: str = "hy-mt2-v3-numbers") -> str:
        return f"{version}|{model_key}|{settings.language}|{glossary_key}|{source_key}|{index}"

    results: list[str | None] = [None] * total
    skipped: set[int] = set()
    for i, src in enumerate(sources):
        if looks_like_chinese(src) or not _needs_translation(src):
            results[i] = src
            skipped.add(i)
            continue
        key = cache_key(i)
        cached = cache.get(key)
        if cached is None and not any(ch.isnumeric() for ch in src):
            # 旧版本可能截短输入数字，或剥掉了译文起始的小数/时刻前缀。
            # 没有输入数字、译文也不以数字开头的旧断点仍可复用。
            legacy_version = "hy-mt2-v2-stable" if _stabilize_repetition(src) != src else "hy-mt2-v1"
            legacy = cache.get(cache_key(i, legacy_version))
            if isinstance(legacy, str) and not re.match(r"\s*\d", legacy):
                cached = legacy
        if isinstance(cached, str) and cached.strip():
            try:
                ok, _msg = translated_looks_valid(src, cached)
            except Exception:
                ok = False
            if ok:
                results[i] = cached
            else:
                # 旧缓存可能是截断/复述提示词/未翻译的坏结果，丢弃后重译。
                cache.pop(key, None)
                log("DEBUG", f"第 {cues[i].index} 条缓存译文未通过校验，已重新翻译")
    if progress_cb:
        progress_cb(sum(1 for x in results if x is not None), total)

    missing = [i for i, x in enumerate(results) if x is None]
    configured = int(getattr(settings, "translation_group_size", MAX_GROUP_LINES) or MAX_GROUP_LINES)
    max_lines = max(3, min(MAX_GROUP_LINES, configured))
    workers = max(1, min(4, int(getattr(settings, "translation_workers", 2) or 2)))
    groups = _build_groups(missing, sources, max_lines=max_lines, max_chars=MAX_GROUP_CHARS)

    state_lock = threading.Lock()
    cache_lock = threading.Lock()
    failures: list[TranslationFailure] = []
    cache_errors: list[str] = []
    done = sum(1 for x in results if x is not None)

    def report(delta: int) -> None:
        nonlocal done
        with state_lock:
            done += delta
            current = done
        if progress_cb:
            try:
                progress_cb(current, total)
            except Exception:
                pass

    def save_cache() -> None:
        with cache_lock:
            try:
                atomic_write_json(cache_path, cache)
            except Exception as exc:
                cache_errors.append(f"翻译断点保存失败：{sanitize_message(str(exc), 120)}")

    def record_failure(index: int, error: str, attempts: int) -> None:
        cue = cues[index]
        failure = TranslationFailure(
            cue_index=cue.index,
            position=index + 1,
            source=sources[index],
            error=sanitize_message(error, 500),
            attempts=attempts,
            start_ms=cue.start_ms,
            end_ms=cue.end_ms,
        )
        with state_lock:
            failures.append(failure)
        log(
            "WARN",
            f"第 {cue.index} 条字幕翻译失败（已尝试 {attempts} 次），保留空字幕继续：{failure.error}",
        )

    def translate_one(index: int) -> tuple[str, int, str]:
        """单条最多 5 次；失败后切换官方采样参数/短提示词，不重复同一策略。"""
        last_error = ""
        use_fallback = False
        for attempt in range(1, MAX_CUE_ATTEMPTS + 1):
            if pause_cb:
                pause_cb()
            if stop_cb:
                stop_cb()
            try:
                text = translator.translate_batch([sources[index]], fallback=use_fallback)[0]
                text = normalize_translation(apply_glossary(text, glossary))
                ok, msg = translated_looks_valid(sources[index], text)
                if not ok:
                    raise TranslationError(f"译文校验失败：{msg}")
                return text, attempt, ""
            except Exception as exc:
                if _is_control_exception(exc):
                    raise
                last_error = sanitize_message(str(exc), 400)
                if not use_fallback and _should_switch_sampling(exc):
                    use_fallback = True
                    log(
                        "DEBUG",
                        f"第 {cues[index].index} 条失败属于内容/解析/5xx，"
                        "下一次改用官方采样参数重试",
                    )
                if attempt < MAX_CUE_ATTEMPTS:
                    time.sleep(RETRY_SLEEPS[min(attempt - 1, len(RETRY_SLEEPS) - 1)])
        record_failure(index, last_error, MAX_CUE_ATTEMPTS)
        return "", MAX_CUE_ATTEMPTS, last_error

    def translate_indices(group: list[int]) -> dict[int, str]:
        """翻译一组；截断/不完整/HTTP 错误时自动二分缩小，最终单条重试 5 次。"""
        if not group:
            return {}
        if pause_cb:
            pause_cb()
        if stop_cb:
            stop_cb()
        if len(group) == 1:
            text, _attempts, _err = translate_one(group[0])
            return {group[0]: text} if text else {}
        src_lines = [sources[i] for i in group]
        # 完全重复的字幕（如连续“はい”）只请求一次，避免模型去重导致行数不足。
        unique = list(dict.fromkeys(src_lines))
        if len(unique) == 1:
            text, attempts, err = translate_one(group[0])
            if text:
                return {idx: text for idx in group}
            # 同一条失败：其余同文行同样记失败，避免重复请求。
            for idx in group[1:]:
                record_failure(idx, err, attempts)
            return {}
        try:
            texts = translator.translate_batch(src_lines)
            return dict(zip(group, texts))
        except Exception as exc:
            if _is_control_exception(exc):
                raise
            mid = max(1, len(group) // 2)
            reason = "输出截断" if isinstance(exc, OutputTruncated) else "整组翻译失败"
            log(
                "WARN",
                f"第 {group[0] + 1}-{group[-1] + 1} 条{reason}，"
                f"自动缩小批次 {len(group)} -> {mid}+{len(group) - mid}："
                f"{sanitize_message(str(exc), 220)}",
            )
            merged: dict[int, str] = {}
            merged.update(translate_indices(group[:mid]))
            merged.update(translate_indices(group[mid:]))
            return merged

    def translate_group(gi: int, group: list[int]) -> None:
        if pause_cb:
            pause_cb()
        if stop_cb:
            stop_cb()
        translated_map = translate_indices(group)
        successes = 0
        for idx in group:
            src = sources[idx]
            dst = translated_map.get(idx, "")
            if not dst:
                continue
            dst = normalize_translation(apply_glossary(dst, glossary))
            ok, msg = translated_looks_valid(src, dst)
            if not ok:
                # 批次输出通过但术语表后校验失败：按单条再试 5 次。
                dst, _attempts, _err = translate_one(idx)
                if not dst:
                    continue
            results[idx] = dst
            with cache_lock:
                cache[cache_key(idx)] = dst
            successes += 1
        save_cache()
        report(successes)

    # 分块并发，避免一次把所有组都排进线程池；每块内 2 路请求对应服务端 2 个 slot。
    for start in range(0, len(groups), workers):
        if stop_cb:
            stop_cb()
        chunk = list(enumerate(groups[start:start + workers], start=start + 1))
        with ThreadPoolExecutor(max_workers=max(1, len(chunk)), thread_name_prefix="HyMT2") as pool:
            futures = [pool.submit(translate_group, gi, group) for gi, group in chunk]
            first_error: BaseException | None = None
            for fut in futures:
                try:
                    fut.result()
                except BaseException as exc:  # 取消/停止需要立即向外传播
                    if first_error is None:
                        first_error = exc
            if first_error is not None:
                raise first_error

    if progress_cb:
        try:
            progress_cb(total, total)
        except Exception:
            pass
    texts = [normalize_translation(x or "") for x in results]
    failures.sort(key=lambda f: f.position)
    # 失败项留空；其余 None 也按空处理，确保 SRT 条数/时间轴不丢。
    skipped_count = len(skipped - {f.position - 1 for f in failures})
    success_count = total - len(failures) - skipped_count
    if cache_errors:
        log("WARN", f"{cache_errors[-1]}；已完成字幕仍保留在内存/缓存")
    log(
        "INFO",
        f"翻译结束：成功 {success_count} 条，失败 {len(failures)} 条，"
        f"跳过/非对白 {skipped_count} 条"
        + (f"；失败编号 {', '.join(str(f.cue_index) for f in failures[:12])}" if failures else ""),
    )
    return TranslationOutcome(
        texts=texts,
        failures=failures,
        success_count=max(0, success_count),
        failed_count=len(failures),
        skipped_count=max(0, skipped_count),
    )


def _needs_translation(text: str) -> bool:
    if not text.strip():
        return False
    if re.fullmatch(r"[\s♪♫\-—…\.。,，!！?？~～\d:：()（）\[\]【】]+", text):
        return False
    return True


def test_translation(settings, text: str, log=None) -> tuple[str, str]:
    translator = build_translator(settings, log)
    result = translator.translate_batch([text])
    return result[0], translator.last_provider


def translate_srt_file(
    settings,
    source: str | Path,
    destination: str | Path | None = None,
    log=None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> tuple[Path, TranslationOutcome]:
    """翻译已有 SRT；失败字幕留空，仍写出完整时间轴 SRT。"""
    log = log or (lambda level, msg: None)
    source = Path(source)
    if not source.is_file():
        raise TranslationError(f"SRT 文件不存在：{source}")
    cues = parse_srt(source)
    if not cues:
        raise TranslationError(f"SRT 没有可翻译字幕：{source}")
    if settings.language == "auto":
        joined = "\n".join(c.text for c in cues[:200])
        settings = settings.copy()
        settings.language = "ja" if has_kana(joined) else "en"
    if destination is None:
        destination = source.with_name(source.stem + ".zh-CN.srt")
    destination = Path(destination)
    if destination.resolve() == source.resolve():
        raise TranslationError("输出不能覆盖原字幕，请指定其他文件名")
    work = app_data_dir() / "tmp" / ("srt-" + sha1_text(str(source.resolve())))
    work.mkdir(parents=True, exist_ok=True)
    outcome = translate_cues(cues, settings, work, log, progress_cb=progress_cb)
    outcome.require_publishable()
    output_cues = apply_translations(cues, outcome.texts, max_chars=settings.max_line_chars)
    report = compare_timeline(cues, output_cues)
    if not report.ok:
        raise TranslationError("翻译后时间轴校验失败：" + "；".join(report.messages[:3]))
    write_srt(destination, output_cues)
    log(
        "INFO",
        f"SRT 翻译完成：{destination}（成功 {outcome.success_count} 条，"
        f"失败 {outcome.failed_count} 条，跳过 {outcome.skipped_count} 条；失败项留空）",
    )
    if getattr(settings, "cleanup", True):
        safe_rmtree(work, app_data_dir() / "tmp")
    return destination, outcome


def retranslate_failed_srt(
    output_path: str | Path,
    failures: list[dict],
    settings,
    log=None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> tuple[TranslationOutcome, list[dict]]:
    """只补翻译已有 SRT 中留空的失败项；不动已成功字幕。

    返回（本次补翻译结果，仍需保留的失败记录）。
    """
    log = log or (lambda level, msg: None)
    output_path = Path(output_path)
    if not output_path.is_file():
        raise TranslationError(f"字幕文件不存在：{output_path}")
    cues = parse_srt(output_path, keep_empty=True)
    by_index = {c.index: c for c in cues}
    subset: list[Cue] = []
    for failure in failures or []:
        try:
            idx = int(failure.get("index", 0))
        except (TypeError, ValueError):
            continue
        cue = by_index.get(idx)
        source = str(failure.get("source") or "")
        if not cue or not source or cue.text.strip():
            continue
        subset.append(Cue(cue.index, cue.start_ms, cue.end_ms, source))
    if not subset:
        empty = TranslationOutcome(texts=[], success_count=0, failed_count=0, skipped_count=0)
        return empty, list(failures or [])

    work = app_data_dir() / "tmp" / ("partial-" + sha1_text(str(output_path.resolve()) + "|" + str(len(subset))))
    work.mkdir(parents=True, exist_ok=True)
    try:
        outcome = translate_cues(
            subset,
            settings,
            work,
            log,
            progress_cb=progress_cb,
        )
        for cue, text in zip(subset, outcome.texts):
            if text.strip() and cue.index in by_index:
                by_index[cue.index].text = wrap_text(text, max_chars=settings.max_line_chars)
        write_srt(output_path, cues)

        new_errors = {f.cue_index: f for f in outcome.failures}
        remaining: list[dict] = []
        for failure in failures or []:
            try:
                idx = int(failure.get("index", 0))
            except (TypeError, ValueError):
                continue
            cue = by_index.get(idx)
            if not cue:
                remaining.append(failure)
                continue
            if cue.text.strip():
                continue  # 已补成功
            if idx in new_errors:
                remaining.append(new_errors[idx].to_dict())
            else:
                remaining.append(failure)
        log(
            "INFO",
            f"补翻译：成功 {outcome.success_count} 条，仍失败 {len(remaining)} 条",
        )
        return outcome, remaining
    finally:
        if getattr(settings, "cleanup", True):
            safe_rmtree(work, app_data_dir() / "tmp")
