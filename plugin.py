"""
MaiMBot Reply Translator Plugin

Listens for quick translation commands that reply to someone else's message.
If the user types something like “翻译一下” while replying, the plugin
forwards the referenced content to the configured translation model and
returns the translated result. Optional parameters such as “翻译 --en-US”
or “翻译为en-US” override the default target language.
"""

from __future__ import annotations

import re
import textwrap
import time
from typing import Any, Iterable, List, Optional, Tuple

try:
    import httpx
except ModuleNotFoundError:  # pragma: no cover - optional dependency
    httpx = None
from src.common.data_models.database_data_model import DatabaseMessages
from src.common.message_repository import find_messages
from src.plugin_system import (
    BaseEventHandler,
    BasePlugin,
    ConfigField,
    CustomEventHandlerResult,
    EventType,
    MaiMessages,
    get_logger,
    register_plugin,
)
from src.plugin_system.apis import llm_api, message_api

logger = get_logger("maimbot_reply_translator")

DEFAULT_LANGUAGE_ALIASES = {
    "英语": "en",
    "英文": "en",
    "english": "en",
    "en": "en",
    "美式英语": "en-US",
    "英式英语": "en-GB",
    "日语": "ja",
    "日文": "ja",
    "日本語": "ja",
    "japanese": "ja",
    "ja": "ja",
    "中文": "zh-CN",
    "汉语": "zh-CN",
    "国语": "zh-CN",
}


class CommandMatch:
    """Parsed translation command."""

    __slots__ = ("triggered", "target_lang", "inline_text")

    def __init__(self, triggered: bool, target_lang: Optional[str] = None, inline_text: str = "") -> None:
        self.triggered = triggered
        self.target_lang = target_lang
        self.inline_text = inline_text


class ReplyTranslationEventHandler(BaseEventHandler):
    """Event handler that reacts to quick translation commands."""

    handler_name = "reply_translation"
    handler_description = "监听“翻译一下”并翻译被回复的消息"
    event_type = EventType.ON_MESSAGE
    weight = 20
    intercept_message = True

    _LANG_TOKEN_PATTERN = re.compile(r"--([A-Za-z][\w-]+)")
    _LANG_INLINE_PATTERN = re.compile(r"^翻译为\s*([A-Za-z][\w-]+)(.*)$")
    _LANG_ALIAS_PREFIX_PATTERN = re.compile(
        r"^(?:请你|帮我|麻烦你|请|能否|能不能|可以)?\s*翻译(?:成|为|到)\s*([^\s，。！？]+)(.*)$"
    )

    def __init__(self) -> None:
        super().__init__()
        self.logger = get_logger("reply_translation_handler")

    async def execute(
        self, message: MaiMessages | None
    ) -> Tuple[bool, bool, Optional[str], Optional[CustomEventHandlerResult], Optional[MaiMessages]]:
        if not message:
            return True, True, None, None, None
        if not self.get_config("plugin.enabled", True):
            return True, True, None, None, None

        debug_logging = self.get_config("plugin.debug_logging", False)

        plain_text = (message.plain_text or "").strip()
        raw_text = (message.raw_message or "").strip()
        if debug_logging:
            self.logger.debug(
                "[Debug] 收到消息 plain=%r raw=%r stream=%s",
                plain_text,
                raw_text,
                getattr(message, "stream_id", ""),
            )
        cmd_match = self._parse_command(plain_text or raw_text)
        if debug_logging:
            self.logger.debug(
                "[Debug] 解析结果 triggered=%s target=%s inline=%r",
                cmd_match.triggered,
                cmd_match.target_lang,
                cmd_match.inline_text,
            )
        if not cmd_match.triggered:
            return True, True, None, None, None

        default_lang = self.get_config("translation.default_target_lang", "zh-CN")
        target_lang = (cmd_match.target_lang or default_lang).strip()
        inline_text = cmd_match.inline_text.strip()

        fallback_text, fallback_record = self._resolve_reply_text(message, debug_logging=debug_logging)
        reply_text: str
        reply_record: Optional[DatabaseMessages]

        if not inline_text:
            reply_text, reply_record = fallback_text, fallback_record
        else:
            pruned_inline = self._strip_instruction_suffix(
                inline_text, target_lang=target_lang, debug_logging=debug_logging
            )
            if pruned_inline != inline_text and debug_logging:
                self.logger.debug("[Debug] 去除附加指令，保留内容=%r", pruned_inline)
            use_fallback = not pruned_inline
            if (
                not use_fallback
                and fallback_text
                and self._looks_like_instruction_request(pruned_inline)
            ):
                use_fallback = True
                if debug_logging:
                    self.logger.debug(
                        "[Debug] 附加文本疑似指令（%r），将改为翻译被回复的内容。",
                        pruned_inline,
                    )
            if use_fallback:
                reply_text, reply_record = fallback_text, fallback_record
            else:
                reply_text, reply_record = pruned_inline, None

        command_record = self._find_command_record(message, plain_text, debug_logging=debug_logging)

        if not reply_text:
            await self.send_text(
                stream_id=message.stream_id or "",
                text="❗ 未找到需要翻译的内容，请在回复消息时输入“翻译一下”。",
                set_reply=False,
            )
            if debug_logging:
                self.logger.debug("[Debug] 未找到可翻译文本（无回复或内容为空）")
            return True, False, "no_source_text", None, None

        source_family = self._detect_language_family(reply_text)
        target_family = self._normalize_lang_family(target_lang)
        if (
            source_family
            and target_family
            and source_family == target_family
            and reply_text.strip()
        ):
            same_lang_text = self._build_same_lang_response(reply_text, target_family)
            reply_target = command_record or reply_record
            await self.send_text(
                stream_id=message.stream_id or "",
                text=same_lang_text,
                set_reply=self.get_config("translation.set_reply", True) and reply_target is not None,
                reply_message=reply_target,
            )
            if debug_logging:
                self.logger.debug(
                    "[Debug] 源语言与目标语言一致 family=%s，直接返回原文/玩笑", source_family
                )
            return True, False, "same_lang_bounce", None, None

        success, translated, model_name = await self._translate(reply_text, target_lang)
        if not success or not translated:
            await self.send_text(
                stream_id=message.stream_id or "",
                text="⚠️ 翻译失败，请稍后再试。",
                set_reply=False,
            )
            if debug_logging:
                self.logger.debug("[Debug] 翻译失败 success=%s translated=%r", success, translated)
            return False, False, "translation_failed", None, None

        response_text = translated.strip()
        reply_target = command_record or reply_record

        await self.send_text(
            stream_id=message.stream_id or "",
            text=response_text,
            set_reply=self.get_config("translation.set_reply", True) and reply_target is not None,
            reply_message=reply_target,
        )
        return True, False, "translation_sent", None, None

    def _parse_command(self, text: str) -> CommandMatch:
        if not text:
            return CommandMatch(triggered=False)
        stripped = self._remove_at_mentions(text or "").strip()
        stripped = self._strip_reply_prefix(stripped)
        if self.get_config("plugin.debug_logging", False):
            self.logger.debug("[Debug] 归一化文本=%r", stripped)
        if not stripped:
            return CommandMatch(triggered=False)

        # Handle “翻译为en-US ...”
        lang_inline_match = self._LANG_INLINE_PATTERN.match(stripped)
        if lang_inline_match:
            lang = lang_inline_match.group(1)
            remainder = lang_inline_match.group(2).strip()
            return CommandMatch(triggered=True, target_lang=lang, inline_text=remainder)

        alias_match = self._match_language_alias_phrase(stripped)
        if alias_match:
            return alias_match

        base_keywords = self.get_config("trigger.keywords", ["翻译一下", "翻译下", "翻译"])
        matched_keyword = next((kw for kw in base_keywords if stripped.startswith(kw)), None)
        if not matched_keyword:
            return CommandMatch(triggered=False)

        remainder = stripped[len(matched_keyword) :].strip()
        lang = self._extract_lang_token(remainder)
        if lang:
            remainder = remainder.replace(f"--{lang}", "", 1).strip()

        if not lang:
            # Support “翻译为 en-US” with a space
            lang_after_kw = re.match(r"^为\s*([A-Za-z][\w-]+)(.*)$", remainder)
            if lang_after_kw:
                lang = lang_after_kw.group(1)
                remainder = lang_after_kw.group(2).strip()

        return CommandMatch(triggered=True, target_lang=lang, inline_text=remainder)

    def _extract_lang_token(self, text: str) -> Optional[str]:
        if not text:
            return None
        lang_match = self._LANG_TOKEN_PATTERN.search(text)
        if not lang_match:
            return None
        return lang_match.group(1)

    def _remove_at_mentions(self, text: str) -> str:
        if not text:
            return ""
        # CQ at format
        cleaned = re.sub(r"\[CQ:at,[^\]]+\]", "", text)
        # Mirai style @<name:id>
        cleaned = re.sub(r"@<[^>]+>", "", cleaned)
        # Basic @name
        cleaned = re.sub(r"@\S+", "", cleaned)
        return cleaned

    def _extract_reply_snapshot(self, text: str) -> str:
        if not text:
            return ""
        match = re.search(r"\[回复[^\]]*：\s*(.+?)\]\s*，?\s*说[:：]", text, flags=re.S)
        if match:
            return match.group(1).strip()
        return ""

    def _strip_instruction_suffix(self, text: str, target_lang: str = "", debug_logging: bool = False) -> str:
        if not text:
            return ""
        cleaned = text.strip()
        connectors = ["然后", "并且", "顺便", "另外", "再", "接着", "同时"]
        verbs = ["写", "输出", "生成", "画", "做", "发", "列", "显示", "打印", "跑", "给我", "帮", "提供"]
        if target_lang.lower().startswith("zh"):
            connectors = ["然后", "并且", "顺便", "另外", "再", "接着", "同时"]
        else:
            connectors = ["然后", "并且", "顺便", "另外", "再", "接着", "同时", "并", "以及"]
        if debug_logging:
            self.logger.debug("[Debug] 指令检测 connectors=%s verbs=%s", connectors, verbs)

        for connector in connectors:
            idx = cleaned.find(connector)
            if idx == -1:
                continue
            suffix = cleaned[idx + len(connector) :].strip()
            if not suffix:
                continue
            if any(verb in suffix for verb in verbs):
                return cleaned[:idx].rstrip("，,。；; ").strip()
        return cleaned

    def _looks_like_instruction_request(self, text: str) -> bool:
        if not text:
            return True
        stripped = text.strip()
        if not stripped:
            return True
        stripped = stripped.lstrip("，,。；;、:：.!?！？～~—- 　")
        if not stripped:
            return True
        stripped = re.sub(r"^(?:然后|并且|顺便|另外|再|接着|同时|以及|并)\s*", "", stripped)
        stripped = stripped.lstrip()
        if not stripped:
            return True
        lowered = stripped.lower()
        instruction_tokens = (
            "总结",
            "总结下",
            "总结一下",
            "概括",
            "概述",
            "翻译",
            "解释",
            "描述",
            "回答",
            "告诉",
            "提供",
            "输出",
            "生成",
            "写",
            "写一",
            "制作",
            "列出",
            "分析",
            "介绍",
            "整理",
            "归纳",
            "继续",
            "补充",
            "润色",
            "扩写",
            "续写",
            "改写",
            "总结这",
            "translate",
            "summarize",
            "summarise",
            "explain",
            "describe",
            "answer",
            "list",
            "write",
            "generate",
            "provide",
            "analyze",
            "analyse",
        )
        for token in instruction_tokens:
            token_lower = token.lower()
            if stripped.startswith(token) or lowered.startswith(token_lower):
                return True
        return False

    def _detect_language_family(self, text: str) -> str:
        if not text:
            return ""
        counters = {"zh": 0, "ja": 0, "ko": 0, "latin": 0}
        for ch in text:
            code = ord(ch)
            if 0x4E00 <= code <= 0x9FFF:
                counters["zh"] += 1
            elif 0x3040 <= code <= 0x30FF:
                counters["ja"] += 1
            elif 0xAC00 <= code <= 0xD7AF:
                counters["ko"] += 1
            elif (
                0x0041 <= code <= 0x005A
                or 0x0061 <= code <= 0x007A
                or 0x00C0 <= code <= 0x024F
            ):
                counters["latin"] += 1
        total = sum(counters.values())
        if not total:
            return ""
        winner, count = max(counters.items(), key=lambda kv: kv[1])
        return winner if count / total >= 0.4 else ""

    def _normalize_lang_family(self, code: str) -> str:
        if not code:
            return ""
        code_low = code.lower()
        if code_low.startswith("zh"):
            return "zh"
        if code_low.startswith("ja"):
            return "ja"
        if code_low.startswith("ko"):
            return "ko"
        if code_low.startswith("en") or code_low.startswith("de") or code_low.startswith("fr"):
            return "latin"
        return ""

    def _build_same_lang_response(self, source_text: str, family: str) -> str:
        responses = self.get_config("translation.same_language_responses", []) or []
        display_names = self.get_config("translation.language_display_names", {}) or {}
        lang_name = display_names.get(family, family or "原文")
        template = responses[0] if responses else "{source_text}"
        return template.format(lang_name=lang_name, source_text=source_text.strip())

    def _strip_reply_prefix(self, text: str) -> str:
        if not text:
            return ""
        # Patterns like "[回复 xxx]，说： 内容" 或 "xxx说： 内容"
        reply_match = re.search(r"]\s*，?\s*说[:：]\s*", text)
        if reply_match:
            return text[reply_match.end() :].lstrip()

        generic_match = re.search(r"说[:：]\s*", text)
        if generic_match and generic_match.start() < len(text) / 2:
            return text[generic_match.end() :].lstrip()

        return text

    def _match_language_alias_phrase(self, text: str) -> Optional[CommandMatch]:
        match = self._LANG_ALIAS_PREFIX_PATTERN.match(text)
        if not match:
            return None

        alias_token = match.group(1).strip()
        remainder = (match.group(2) or "").strip()
        lang_code = self._map_language_alias(alias_token)

        if not lang_code and re.fullmatch(r"[A-Za-z][\w-]+", alias_token):
            lang_code = alias_token

        return CommandMatch(triggered=True, target_lang=lang_code, inline_text=remainder)

    def _map_language_alias(self, token: str) -> Optional[str]:
        if not token:
            return None
        aliases = self._get_language_alias_map()
        normalized = token.strip().lower()
        return aliases.get(normalized)

    def _get_language_alias_map(self) -> dict:
        config_aliases = self.get_config("translation.language_aliases", {}) or {}
        normalized_cfg = {
            str(k).strip().lower(): str(v).strip()
            for k, v in config_aliases.items()
            if isinstance(k, str) and v
        }
        base_aliases = {k.lower(): v for k, v in DEFAULT_LANGUAGE_ALIASES.items()}
        base_aliases.update(normalized_cfg)
        return base_aliases

    def _resolve_reply_text(
        self, message: MaiMessages, debug_logging: bool = False
    ) -> Tuple[str, Optional[DatabaseMessages]]:
        reply_id = self._locate_reply_segment_id(message.message_segments or [])
        if not reply_id:
            if debug_logging:
                self.logger.debug("[Debug] 未检测到 reply 段，尝试从plain_text提取快照。")
            fallback = self._extract_reply_snapshot(getattr(message, "plain_text", ""))
            return fallback, None

        record = self._find_message_by_id(reply_id)
        if not record:
            if debug_logging:
                self.logger.debug("[Debug] 数据库未找到消息 %s，尝试plain_text快照。", reply_id)
            fallback = self._extract_reply_snapshot(getattr(message, "plain_text", ""))
            return fallback, None
        text = (record.processed_plain_text or record.display_message or "").strip()
        return text, record

    def _find_command_record(
        self, message: MaiMessages, command_text: str, debug_logging: bool = False
    ) -> Optional[DatabaseMessages]:
        stream_id = message.stream_id or ""
        if not stream_id or not command_text:
            return None

        user_id = str(message.message_base_info.get("user_id", "") or "")
        try:
            end_time = time.time() + 5
            start_time = end_time - self.get_config("translation.command_lookup_window_seconds", 300)
            records = message_api.get_messages_by_time_in_chat(
                chat_id=stream_id,
                start_time=start_time,
                end_time=end_time,
                limit=20,
                limit_mode="latest",
                filter_mai=False,
                filter_command=False,
            )
            normalized = self._strip_instruction_suffix(
                self._strip_reply_prefix(self._remove_at_mentions(command_text or ""))
            ).strip()
            for record in reversed(records):
                record_text = (record.processed_plain_text or "").strip()
                record_text = self._strip_instruction_suffix(
                    self._strip_reply_prefix(self._remove_at_mentions(record_text))
                ).strip()
                record_user = str(record.user_info.user_id or "")
                if normalized and record_text != normalized:
                    continue
                if user_id and record_user != user_id:
                    continue
                return record
        except Exception as exc:
            if debug_logging:
                self.logger.debug("[Debug] 查询触发消息失败: %s", exc)
        return None

    def _locate_reply_segment_id(self, segments: Iterable[Any]) -> Optional[str]:
        for seg in segments:
            seg_type = getattr(seg, "type", None)
            seg_data = getattr(seg, "data", None)
            if seg_type == "reply" and seg_data:
                return str(seg_data)
            if seg_type == "seglist" and isinstance(seg_data, list):
                nested = self._locate_reply_segment_id(seg_data)
                if nested:
                    return nested
        return None

    def _find_message_by_id(self, message_id: str) -> Optional[DatabaseMessages]:
        try:
            matches = find_messages({"message_id": message_id}, limit=1, limit_mode="latest")
            return matches[0] if matches else None
        except Exception as exc:
            self.logger.error("Failed to locate replied message %s: %s", message_id, exc)
            return None

    async def _translate(self, text: str, target_lang: str) -> Tuple[bool, str, str]:
        custom_cfg = self.get_config("translation.custom_api", {}) or {}
        if custom_cfg.get("enabled"):
            success, translated, model_name = await self._translate_via_custom_api(
                text=text,
                target_lang=target_lang,
                custom_cfg=custom_cfg,
            )
            if success and translated:
                return success, translated, model_name
            self.logger.warning("Custom translation API failed, falling back to llm_api")

        return await self._translate_via_llm_api(text, target_lang)

    async def _translate_via_custom_api(
        self,
        text: str,
        target_lang: str,
        custom_cfg: dict,
    ) -> Tuple[bool, str, str]:
        base_url = (custom_cfg.get("base_url") or "").strip()
        api_key = (custom_cfg.get("api_key") or "").strip()
        if not base_url or not api_key:
            self.logger.error("Custom translation API misconfigured: missing base_url or api_key")
            return False, "", ""
        if httpx is None:
            self.logger.error("Custom translation API requires httpx, but the package is not installed")
            return False, "", ""

        path = custom_cfg.get("path") or "/v1/chat/completions"
        if not path.startswith("/"):
            path = f"/{path}"
        url = f"{base_url.rstrip('/')}{path}"

        raw_models = custom_cfg.get("models") or []
        model_queue: List[str] = []
        if isinstance(raw_models, list):
            for entry in raw_models:
                candidate = str(entry or "").strip()
                if candidate:
                    model_queue.append(candidate)
        legacy_model = str(custom_cfg.get("model") or "").strip()
        if legacy_model:
            model_queue.append(legacy_model)
        if not model_queue:
            self.logger.error("Custom translation API misconfigured: missing model list")
            return False, "", ""

        system_prompt = custom_cfg.get(
            "system_prompt",
            "You are a precise translation engine that always answers in {target_lang}.",
        ).format(target_lang=target_lang)
        temperature = float(custom_cfg.get("temperature", self.get_config("translation.temperature", 0.3)))
        max_tokens = int(custom_cfg.get("max_tokens", self.get_config("translation.max_tokens", 512)))

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        timeout = float(custom_cfg.get("timeout_seconds", 30))
        last_error: Optional[Exception] = None
        for model_name in model_queue:
            payload = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": text},
                ],
                "temperature": temperature,
                "max_tokens": max_tokens,
            }
            try:
                async with httpx.AsyncClient(timeout=timeout) as client:
                    response = await client.post(url, json=payload, headers=headers)
                    response.raise_for_status()
            except Exception as exc:
                last_error = exc
                self.logger.error("Custom translation API request failed (%s): %s", model_name, exc)
                continue

            try:
                data = response.json()
                choices = data.get("choices") or []
                if choices and "message" in choices[0]:
                    content = choices[0]["message"].get("content", "")
                else:
                    content = data.get("text") or ""
                model_used = data.get("model") or model_name
                return True, content.strip(), model_used
            except Exception as exc:
                last_error = exc
                self.logger.error("Failed to parse custom translation response (%s): %s", model_name, exc)
                continue

        if last_error:
            self.logger.error("All custom translation models failed, last error: %s", last_error)
        return False, "", ""

    async def _translate_via_llm_api(self, text: str, target_lang: str) -> Tuple[bool, str, str]:
        models = llm_api.get_available_models()
        model_key = self.get_config("translation.model_key", "translator")
        fallback_key = self.get_config("translation.fallback_model_key", "replyer")

        model_cfg = models.get(model_key) or models.get(fallback_key)
        if not model_cfg:
            self.logger.error("No translation-capable model configured")
            return False, "", ""

        prompt_template = self.get_config(
            "translation.prompt_template",
            (
                "You are a precise translation engine. Translate the user input into {target_lang}."
                " Preserve meaning and tone, respond with translated text only.\n\n"
                "Content:\n{source_text}"
            ),
        )
        prompt = prompt_template.format(target_lang=target_lang, source_text=text)
        temperature = float(self.get_config("translation.temperature", 0.3))
        max_tokens = int(self.get_config("translation.max_tokens", 512))

        success, response, _reasoning, model_name = await llm_api.generate_with_model(
            prompt=prompt,
            model_config=model_cfg,
            request_type="plugin.translate",
            temperature=temperature,
            max_tokens=max_tokens,
        )
        return success, response.strip(), model_name


@register_plugin
class ReplyTranslatorPlugin(BasePlugin):
    """Plugin entry point."""

    plugin_name = "maimbot_reply_translator"
    enable_plugin = True
    config_file_name = "config.toml"
    dependencies: List[str] = []
    python_dependencies: List[str] = ["httpx>=0.25.0"]
    config_section_descriptions = {
        "plugin": "插件基础设置",
        "translation": "翻译行为与模型配置",
        "trigger": "命令触发词配置",
    }
    config_schema = {
        "plugin": {
            "enabled": ConfigField(type=bool, default=True, description="是否启用插件"),
            "config_version": ConfigField(type=str, default="0.1.0", description="配置文件版本"),
            "debug_logging": ConfigField(type=bool, default=False, description="是否输出调试日志"),
        },
        "translation": {
            "default_target_lang": ConfigField(type=str, default="zh-CN", description="默认翻译目标语言"),
            "model_key": ConfigField(type=str, default="translator", description="llm_api 中用于翻译的模型键"),
            "fallback_model_key": ConfigField(type=str, default="replyer", description="备用模型键"),
            "temperature": ConfigField(type=float, default=0.3, description="翻译请求温度"),
            "max_tokens": ConfigField(type=int, default=512, description="翻译回复最大token"),
            "prompt_template": ConfigField(
                type=str,
                default=(
                    "You are a precise translation engine. Translate the user input into {target_lang}."
                    " Preserve meaning and tone, respond with translated text only.\n\n"
                    "Content:\n{source_text}"
                ),
                description="翻译提示词模板，可使用 {target_lang} 与 {source_text}",
            ),
            "echo_original": ConfigField(type=bool, default=True, description="回复中是否附带原文预览"),
            "set_reply": ConfigField(type=bool, default=True, description="是否以回复的形式发送翻译结果"),
            "language_aliases": ConfigField(
                type=dict,
                default=DEFAULT_LANGUAGE_ALIASES,
                description="自然语言名称到语言代码的映射，用于识别“翻译成英语/日文”等命令",
            ),
            "same_language_responses": ConfigField(
                type=list,
                default=[
                    "这段本来就是{lang_name}嘛，原汁原味奉上：\n{source_text}",
                    "{lang_name}版本已就绪：\n{source_text}",
                ],
                description="当源/目标语言一致时的回复模板，字段包括 {lang_name}、{source_text}",
            ),
            "language_display_names": ConfigField(
                type=dict,
                default={
                    "zh": "中文",
                    "ja": "日文",
                    "ko": "韩文",
                    "latin": "英文",
                },
                description="语言家族到可读名称的映射，用于相同语言提示",
            ),
        },
        "trigger": {
            "keywords": ConfigField(
                type=list,
                default=["翻译一下", "翻译下", "翻译"],
                description="触发翻译的关键词列表（前缀匹配）",
            )
        },
    }

    def get_plugin_components(self):
        return [(ReplyTranslationEventHandler.get_handler_info(), ReplyTranslationEventHandler)]
