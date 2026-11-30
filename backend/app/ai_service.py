import re
import json
import httpx
from typing import Optional, List, Dict, Any
from app.models import AISettings
from app.config import get_settings

def clean_json_string(text: str) -> str:
    """清理 AI 回傳的思考標籤、Markdown 程式碼區塊標記，提取純 JSON 候選內容"""
    if not text:
        return ""
    text = text.strip()
    # 移除常見推理/思考模型的思考標籤 (DeepSeek-R1 / Qwen 3 / Gemma 4 等)
    text = re.sub(r"<think>[\s\S]*?</think>", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"<thought>[\s\S]*?</thought>", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"<reasoning>[\s\S]*?</reasoning>", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"<\|channel>thought[\s\S]*?<channel\|>", "", text, flags=re.IGNORECASE).strip()
    text = re.sub(r"<\|thought\|>[\s\S]*?<\|thought\|>", "", text, flags=re.IGNORECASE).strip()

    # 若思考標籤未閉合（例如被截斷或模型忘記關閉），但後方仍含有 JSON 物件
    if re.match(r"^<(?:think|thought|reasoning|\|thought\|)>", text, flags=re.IGNORECASE):
        brace_idx = text.find("{")
        if brace_idx != -1:
            text = text[brace_idx:].strip()

    # 提取 Markdown 程式碼區塊（若有多個區塊，優先挑選含 story_continuation 或最後一個 JSON 區塊）
    code_blocks = re.findall(r"```(?:json)?\s*([\s\S]*?)\s*```", text, flags=re.IGNORECASE)
    if code_blocks:
        for blk in reversed(code_blocks):
            b = blk.strip()
            if '"story_continuation"' in b or (b.startswith("{") and b.endswith("}")) or (b.startswith("[") and b.endswith("]")):
                return b
        return code_blocks[-1].strip()

    # 處理未閉合的 Markdown 程式碼區塊（例如因 max_tokens 截斷缺少結尾 ```）
    unclosed_fence = re.match(r"^```(?:json)?\s*([\s\S]+)$", text, flags=re.IGNORECASE)
    if unclosed_fence:
        return unclosed_fence.group(1).strip()

    return text


def _sanitize_invalid_json_escapes(text: str) -> str:
    r"""
    修復本機 LLM 常見的無效 JSON 跳脫字元（如 Markdown 斜體 \*、\'、\_ 等），
    避免 json.loads 因 Invalid \escape 直接報錯。
    """
    if not text:
        return ""
    # 常見 Markdown 跳脫直接還原為原字元（保留星號斜體美觀）
    fixed = text.replace(r'\*', '*').replace(r"\'", "'").replace(r'\_', '_').replace(r'\~', '~')
    # 其餘任何不屬於合法 JSON 跳脫 (\" \\ \/ \b \f \n \r \t \uXXXX) 的單一反斜線，改為雙反斜線
    fixed = re.sub(r'(?<!\\)\\(?!(?:["\\/bfnrt]|u[0-9a-fA-F]{4}))', r'\\\\', fixed)
    return fixed


def repair_json_string(candidate: str) -> str:
    """嘗試修復常見的無效 JSON 格式（如無效跳脫、尾隨逗號、未閉合字串/括號等截斷情況）"""
    if not candidate:
        return ""
    # 0. 修復無效反斜線跳脫（如 \*、\' 等）
    fixed = _sanitize_invalid_json_escapes(candidate)

    # 1. 移除尾隨逗號：例如 {"a": 1,} -> {"a": 1} 或 [1, 2,] -> [1, 2]
    fixed = re.sub(r',\s*([\]}])', r'\1', fixed)
    
    # 2. 檢測並補齊未閉合的引號與括號（因截斷引發的語法破損）
    in_string = False
    escape = False
    open_braces = 0
    open_brackets = 0
    for char in fixed:
        if escape:
            escape = False
            continue
        if char == '\\':
            escape = True
            continue
        if char == '"':
            in_string = not in_string
        elif not in_string:
            if char == '{':
                open_braces += 1
            elif char == '}':
                open_braces = max(0, open_braces - 1)
            elif char == '[':
                open_brackets += 1
            elif char == ']':
                open_brackets = max(0, open_brackets - 1)
    
    # 若在字串中中斷，補齊雙引號
    if in_string:
        fixed += '"'
    # 補齊中括號
    while open_brackets > 0:
        fixed += ']'
        open_brackets -= 1
    # 補齊大括號
    while open_braces > 0:
        fixed += '}'
        open_braces -= 1
        
    return fixed


def _unescape_extracted_text(val: str) -> str:
    """將正則救援提取出的字串內容還原換行、引號與斜體跳脫"""
    if not val:
        return ""
    val = val.replace(r'\n', '\n').replace(r'\r', '').replace(r'\t', '\t')
    val = val.replace(r'\"', '"').replace(r"\'", "'").replace(r'\*', '*').replace(r'\_', '_')
    val = val.replace(r'\\', '\\')
    return val.strip()


def extract_game_turn_fallback(text: str) -> Optional[Dict[str, Any]]:
    """
    終極救援提取器：當 JSON 語法嚴重破損、包含未轉義雙引號/無效跳脫字元或截斷時，
    用強健正則直接救援出核心劇情、選項與數值狀態。
    """
    if not text or not text.strip():
        return None
        
    result: Dict[str, Any] = {}
    
    # 1. 提取 story_continuation（相容常見別名，容忍內文含有未轉義 ASCII 雙引號或省略逗號）
    next_keys = r'(?:choices|options|status_summary|updated_player_stats|stats_changes|player_stats|round)'
    story_match = re.search(
        rf'"(?:story_continuation|story|narrative|story_text|content|plot|劇情|正文)"\s*:\s*"([\s\S]*?)(?="\s*,?\s*"{next_keys}"\s*:|"\s*}}|$)',
        text
    )
    if story_match:
        result["story_continuation"] = _unescape_extracted_text(story_match.group(1))
    elif "story_continuation" in text:
        # 極端截斷：找不到後續引號或標籤，取 story_continuation 後方所有文字
        after_key = text.split("story_continuation", 1)[1]
        m = re.search(r':\s*"?([\s\S]*?)(?="?\s*,?\s*"?(?:choices|options)|$)', after_key)
        if m:
            clean_val = m.group(1).strip('"\n\r ')
            result["story_continuation"] = _unescape_extracted_text(clean_val)

    # 2. 提取 choices
    choices = []
    choices_block_match = re.search(r'"(?:choices|options)"\s*:\s*\[([\s\S]*?)(?:\]|$)', text)
    if choices_block_match:
        choices_block = choices_block_match.group(1)
        # 優先嘗試將 choices 區塊直接當作 JSON 陣列解析（因為大多數時候 choices 區塊本身是合法 JSON）
        try:
            parsed_choices = json.loads(repair_json_string(f"[{choices_block}]"), strict=False)
            if isinstance(parsed_choices, list):
                for idx, opt in enumerate(parsed_choices, 1):
                    if isinstance(opt, dict) and opt.get("text"):
                        choices.append({
                            "id": str(opt.get("id") or f"opt-{idx}"),
                            "text": str(opt.get("text")).strip(),
                            "hint": str(opt.get("hint") or "").strip()
                        })
                    elif isinstance(opt, str) and opt.strip():
                        choices.append({
                            "id": f"opt-{idx}",
                            "text": opt.strip(),
                            "hint": ""
                        })
        except Exception:
            pass

        if not choices:
            opt_matches = re.findall(
                r'"text"\s*:\s*"([\s\S]*?)"(?:\s*,\s*"hint"\s*:\s*"([\s\S]*?)")?(?=\s*\}|\s*,)',
                choices_block
            )
            if opt_matches:
                for idx, (t, h) in enumerate(opt_matches, 1):
                    choices.append({
                        "id": f"opt-{idx}",
                        "text": _unescape_extracted_text(t),
                        "hint": _unescape_extracted_text(h) if h else ""
                    })
            else:
                str_options = re.findall(r'"([^"\n\r]{4,80})"', choices_block)
                for idx, opt_str in enumerate(str_options[:5], 1):
                    if opt_str not in ["choices", "options", "story_continuation", "status_summary", "updated_player_stats", "stats_changes", "id", "text", "hint"]:
                        choices.append({
                            "id": f"opt-{idx}",
                            "text": opt_str.strip(),
                            "hint": ""
                        })
    if choices:
        result["choices"] = choices

    # 3. 提取 updated_player_stats（同時支援字串或巢狀物件格式）
    stats_str_match = re.search(r'"updated_player_stats"\s*:\s*"([\s\S]*?)(?="\s*,?\s*"\w+"\s*:|"\s*}|$)', text)
    if stats_str_match:
        result["updated_player_stats"] = _unescape_extracted_text(stats_str_match.group(1))
    else:
        stats_obj_match = re.search(r'"updated_player_stats"\s*:\s*(\{[\s\S]*?\})', text)
        if stats_obj_match:
            try:
                stats_obj = json.loads(repair_json_string(stats_obj_match.group(1)), strict=False)
                if isinstance(stats_obj, dict):
                    result["updated_player_stats"] = "\n".join(f"{k}：{v}" for k, v in stats_obj.items())
            except Exception:
                pass

    # 4. 提取 stats_changes
    changes_match = re.search(r'"stats_changes"\s*:\s*"([\s\S]*?)(?="\s*,?\s*"\w+"\s*:|"\s*}|$)', text)
    if changes_match:
        result["stats_changes"] = _unescape_extracted_text(changes_match.group(1))

    # 5. 提取 status_summary
    summary_match = re.search(r'"status_summary"\s*:\s*"([\s\S]*?)(?="\s*,?\s*"\w+"\s*:|"\s*}|$)', text)
    if summary_match:
        result["status_summary"] = _unescape_extracted_text(summary_match.group(1))

    # 若成功提取到了 story_continuation，代表救援成功！
    if result.get("story_continuation"):
        return result
        
    return None


def extract_json_data(text: str, expected_type: Optional[str] = None) -> Any:
    r"""
    超強多層容錯的 JSON 提取器，支援：
    - 思考標籤 (<think>/<thought>/<|channel>thought) 與 Markdown 區塊清理
    - 無效跳脫字元修復 (\*、\' 等) 與控制字元換行 (strict=False)
    - 物件優先保護（避免外層 JSON 破損時誤把內層 choices 陣列當作頂層回傳）
    - 截斷補齊與遊戲回合專用正則救援
    """
    if not text or not text.strip():
        raise Exception("AI 模型回傳內容為空白")
        
    text = text.strip()
    cleaned = clean_json_string(text)
    
    # 策略 1：直接以 strict=False 解析（含無效跳脫修復）
    for target in [cleaned, _sanitize_invalid_json_escapes(cleaned), text, _sanitize_invalid_json_escapes(text)]:
        if not target:
            continue
        try:
            res = json.loads(target, strict=False)
            if isinstance(res, (dict, list)):
                if expected_type == "object" and isinstance(res, list):
                    continue
                return res
        except Exception:
            pass

    # 策略 2 & 3：依據最外層括號位置，智慧優先嘗試物件或列表
    left_brace = cleaned.find('{')
    right_brace = cleaned.rfind('}')
    left_bracket = cleaned.find('[')
    right_bracket = cleaned.rfind(']')

    try_object_first = True
    if expected_type == "list":
        try_object_first = False
    elif expected_type == "object":
        try_object_first = True
    elif left_bracket != -1 and (left_brace == -1 or left_bracket < left_brace):
        try_object_first = False

    def try_parse_object():
        if left_brace != -1:
            candidate = cleaned[left_brace:right_brace+1] if right_brace > left_brace else cleaned[left_brace:]
            for t in [candidate, _sanitize_invalid_json_escapes(candidate), repair_json_string(candidate)]:
                try:
                    res = json.loads(t, strict=False)
                    if isinstance(res, dict):
                        return res
                except Exception:
                    pass
        return None

    def try_parse_list():
        if left_bracket != -1:
            candidate = cleaned[left_bracket:right_bracket+1] if right_bracket > left_bracket else cleaned[left_bracket:]
            for t in [candidate, _sanitize_invalid_json_escapes(candidate), repair_json_string(candidate)]:
                try:
                    res = json.loads(t, strict=False)
                    if isinstance(res, list):
                        return res
                except Exception:
                    pass
        return None

    parsed = None
    if try_object_first:
        parsed = try_parse_object()
        # ★ 關鍵防護：若外層明顯是物件（{ 在 [ 之前，或呼叫方明確要求 object），
        # 切勿直接退回 try_parse_list() 誤抓裡面的 "choices": [...] 陣列！
        # 應優先啟動遊戲回合正則救援器，再視情況嘗試 list。
        if parsed is None:
            fallback_data = extract_game_turn_fallback(cleaned) or extract_game_turn_fallback(text)
            if fallback_data:
                return fallback_data
            if expected_type != "object" and (left_brace == -1 or (left_bracket != -1 and left_bracket < left_brace)):
                parsed = try_parse_list()
    else:
        parsed = try_parse_list() or try_parse_object()

    if parsed is not None:
        return parsed

    # 策略 4：針對遊戲回合與劇情生成的強健正則語意救援
    fallback_data = extract_game_turn_fallback(cleaned) or extract_game_turn_fallback(text)
    if fallback_data:
        return fallback_data

    # 策略 5：若全文為不含 JSON 結構的小說純文字正文（長度 > 20），直接救援為劇情正文
    plain_candidate = cleaned or text
    if not plain_candidate.startswith('{') and len(plain_candidate) > 20 and '"story_continuation"' not in plain_candidate:
        return {
            "story_continuation": plain_candidate.strip(),
            "choices": []
        }

    # 若歷經所有策略依然無法提取，丟出乾淨易懂的錯誤訊息
    preview = plain_candidate[:150] + ("..." if len(plain_candidate) > 150 else "")
    raise Exception(f"AI 回應格式未能成功轉換為 JSON。原始文字開頭：{preview}")

class AIService:
    @staticmethod
    async def call_llm(
        system_prompt: str,
        user_prompt: str,
        settings: Optional[AISettings] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None
    ) -> str:
        """統一的 LLM 呼叫入口，支援 OpenAI, Gemini, Claude, Ollama/Custom"""
        cfg = settings or get_settings()
        temp = temperature if temperature is not None else cfg.temperature
        tokens = max_tokens if max_tokens is not None else cfg.max_tokens

        provider = (cfg.provider or "openai").lower()

        if provider == "gemini":
            return await AIService._call_gemini(cfg, system_prompt, user_prompt, temp, tokens)
        elif provider == "claude":
            return await AIService._call_claude(cfg, system_prompt, user_prompt, temp, tokens)
        else:
            # openai or custom / ollama
            return await AIService._call_openai_compatible(cfg, system_prompt, user_prompt, temp, tokens)

    @staticmethod
    async def call_llm_stream(
        system_prompt: str,
        user_prompt: str,
        settings: Optional[AISettings] = None,
        temperature: Optional[float] = None,
        max_tokens: Optional[int] = None
    ):
        """統一的 LLM 串流產生器，支援 OpenAI, Gemini, Claude, Ollama/Custom"""
        cfg = settings or get_settings()
        temp = temperature if temperature is not None else cfg.temperature
        tokens = max_tokens if max_tokens is not None else cfg.max_tokens

        provider = (cfg.provider or "openai").lower()

        if provider == "gemini":
            async for chunk in AIService._stream_gemini(cfg, system_prompt, user_prompt, temp, tokens):
                yield chunk
        elif provider == "claude":
            async for chunk in AIService._stream_claude(cfg, system_prompt, user_prompt, temp, tokens):
                yield chunk
        else:
            async for chunk in AIService._stream_openai_compatible(cfg, system_prompt, user_prompt, temp, tokens):
                yield chunk

    @staticmethod
    async def _stream_openai_compatible(
        cfg: AISettings,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int
    ):
        provider = (cfg.provider or "openai").lower()
        base_url = (cfg.base_url or "").strip().rstrip("/")
        if not base_url:
            base_url = "https://openrouter.ai/api/v1" if provider == "openrouter" else "https://api.openai.com/v1"
        endpoint = f"{base_url}/chat/completions"
        headers = {"Content-Type": "application/json"}
        if cfg.api_key:
            headers["Authorization"] = f"Bearer {cfg.api_key}"
        if provider == "openrouter" or "openrouter.ai" in base_url:
            headers["HTTP-Referer"] = "http://localhost:5173"
            headers["X-Title"] = "KongGuLi Novel Generator"

        model = cfg.model.strip()
        if not model:
            model = "anthropic/claude-3.5-sonnet" if provider == "openrouter" else "gpt-4o"
        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True
        }

        yielded_chars_count = 0
        reasoning_chars_count = 0
        content_filter_triggered = False
        is_local = provider == "custom" or "127.0.0.1" in base_url or "localhost" in base_url
        req_timeout = httpx.Timeout(300.0, connect=15.0) if is_local else httpx.Timeout(120.0, connect=15.0)

        async with httpx.AsyncClient(timeout=req_timeout) as client:
            async with client.stream("POST", endpoint, headers=headers, json=payload) as resp:
                if resp.status_code != 200:
                    err = await resp.aread()
                    err_msg = err.decode('utf-8', errors='ignore')
                    if any(k in err_msg.lower() for k in ("context length", "n_ctx", "n_keep")):
                        raise Exception(f"【本機模型上下文長度不足 (Context Length Exceeded)】目前提示詞長度已超過 LM Studio 載入模型的 Context Length 上限。請在 LM Studio 載入設定中將 Context Length 調高（建議 8192 或以上）後重新載入模型。原始訊息：{err_msg[:260]}")
                    raise Exception(f"AI API 請求失敗 (HTTP {resp.status_code}): {err_msg}")
                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line:
                        continue
                    if line.startswith("data: "):
                        data_str = line[6:].strip()
                        if data_str == "[DONE]":
                            break
                        try:
                            chunk = json.loads(data_str)
                            choices = chunk.get("choices", [])
                            if choices:
                                choice = choices[0]
                                finish_reason = choice.get("finish_reason")
                                if finish_reason == "content_filter":
                                    content_filter_triggered = True

                                delta = choice.get("delta", {})
                                content = delta.get("content")
                                if content:
                                    yielded_chars_count += len(content)
                                    yield content
                                else:
                                    r_chunk = delta.get("reasoning_content") or delta.get("reasoning")
                                    if r_chunk:
                                        reasoning_chars_count += len(r_chunk)
                        except Exception:
                            pass

        if content_filter_triggered:
            raise Exception("【AI 拒絕回答】內容觸發了模型的安全審查過濾機制 (content_filter)，請調整章節設定或敏感描寫後重試。")

        if yielded_chars_count == 0:
            if reasoning_chars_count > 0:
                raise Exception(f"【思考推理耗盡輸出額度】模型 ({model}) 產生了 {reasoning_chars_count} 字的思考內容 (reasoning_content)，但未輸出最終正文。建議：於設定調高 Max Tokens，或在 LM Studio 中關閉該模型的思考/Thinking 模式。")
            raise Exception(f"【AI 回傳空白】AI 模型 ({model}) 請求成功但未輸出任何文字內容 (產出字數為 0)。請檢查模型名稱是否正確，或嘗試換用其他模型。")

    @staticmethod
    async def _stream_gemini(
        cfg: AISettings,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int
    ):
        if not cfg.api_key:
            raise Exception("請先在設定中填寫 Google Gemini 的 API Key")
        model = cfg.model.strip() or "gemini-2.5-flash"
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse&key={cfg.api_key}"
        payload: Dict[str, Any] = {
            "contents": [{"parts": [{"text": user_prompt}]}],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens
            }
        }
        if system_prompt:
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}

        yielded_chars_count = 0
        refusal_reason = None

        async with httpx.AsyncClient(timeout=120.0) as client:
            async with client.stream("POST", endpoint, json=payload) as resp:
                if resp.status_code != 200:
                    err = await resp.aread()
                    err_msg = err.decode('utf-8', errors='ignore')
                    raise Exception(f"Gemini API 請求失敗 (HTTP {resp.status_code}): {err_msg}")
                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line:
                        continue
                    if line.startswith("data: "):
                        data_str = line[6:].strip()
                        try:
                            chunk = json.loads(data_str)
                        except Exception:
                            continue

                        # 檢查提示詞層級阻擋 (promptFeedback)
                        prompt_feedback = chunk.get("promptFeedback", {})
                        block_reason = prompt_feedback.get("blockReason")
                        if block_reason:
                            safety_ratings = prompt_feedback.get("safetyRatings", [])
                            raise Exception(f"【AI 拒絕回答】提示詞觸發 Gemini 安全過濾審查機制 (blockReason: {block_reason})。詳細評級: {safety_ratings}")

                        candidates = chunk.get("candidates", [])
                        if candidates:
                            cand = candidates[0]
                            finish_reason = cand.get("finishReason")
                            if finish_reason and finish_reason not in ("STOP", "MAX_TOKENS", None):
                                refusal_reason = finish_reason

                            parts = cand.get("content", {}).get("parts", [])
                            for p in parts:
                                text = p.get("text")
                                if text:
                                    yielded_chars_count += len(text)
                                    yield text

        if refusal_reason:
            if yielded_chars_count == 0:
                raise Exception(f"【AI 拒絕回答】Gemini 模型 ({model}) 觸發了安全策略審查，拒絕產出正文 (finishReason: {refusal_reason})。建議：調整小說情節、衝突或敏感描寫，或於設定中切換其他模型重試。")
            else:
                raise Exception(f"【AI 生成中途被阻斷】Gemini 觸發了安全策略 (finishReason: {refusal_reason})，已為您保留前面生成的 {yielded_chars_count} 字。")

        if yielded_chars_count == 0:
            raise Exception(f"【AI 回傳空白】Gemini 模型 ({model}) 呼叫成功但未輸出任何文字內容 (產出字數為 0)。可能原因：該模型版本在當前提示詞結構下未產出正文，建議切換為 gemini-2.5-flash 或 gemini-2.5-pro 重新嘗試。")

    @staticmethod
    async def _stream_claude(
        cfg: AISettings,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int
    ):
        if not cfg.api_key:
            raise Exception("請先在設定中填寫 Anthropic Claude 的 API Key")
        model = cfg.model.strip() or "claude-3-5-sonnet-20241022"
        endpoint = "https://api.anthropic.com/v1/messages"
        headers = {
            "x-api-key": cfg.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json"
        }
        payload = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
            "stream": True
        }

        yielded_chars_count = 0
        refusal_detected = False

        async with httpx.AsyncClient(timeout=120.0) as client:
            async with client.stream("POST", endpoint, headers=headers, json=payload) as resp:
                if resp.status_code != 200:
                    err = await resp.aread()
                    err_msg = err.decode('utf-8', errors='ignore')
                    raise Exception(f"Claude API 請求失敗 (HTTP {resp.status_code}): {err_msg}")
                async for line in resp.aiter_lines():
                    line = line.strip()
                    if not line:
                        continue
                    if line.startswith("data: "):
                        data_str = line[6:].strip()
                        try:
                            chunk = json.loads(data_str)
                            event_type = chunk.get("type")
                            if event_type == "content_block_delta":
                                delta_text = chunk.get("delta", {}).get("text")
                                if delta_text:
                                    yielded_chars_count += len(delta_text)
                                    yield delta_text
                            elif event_type == "message_delta":
                                delta = chunk.get("delta", {})
                                if delta.get("stop_reason") == "refusal":
                                    refusal_detected = True
                            elif event_type == "error":
                                raise Exception(f"Claude 串流錯誤: {chunk.get('error')}")
                        except Exception as parse_err:
                            if "Claude 串流錯誤" in str(parse_err):
                                raise parse_err

        if refusal_detected:
            raise Exception("【AI 拒絕回答】Claude 偵測到敏感內容拒絕生成 (stop_reason: refusal)。")

        if yielded_chars_count == 0:
            raise Exception(f"【AI 回傳空白】Claude 模型 ({model}) 未輸出任何文字內容 (產出字數為 0)。")


    @staticmethod
    async def _call_openai_compatible(
        cfg: AISettings,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int
    ) -> str:
        provider = (cfg.provider or "openai").lower()
        base_url = (cfg.base_url or "").strip().rstrip("/")
        if not base_url:
            base_url = "https://openrouter.ai/api/v1" if provider == "openrouter" else "https://api.openai.com/v1"
        
        endpoint = f"{base_url}/chat/completions"
        headers = {
            "Content-Type": "application/json"
        }
        if cfg.api_key:
            headers["Authorization"] = f"Bearer {cfg.api_key}"
        if provider == "openrouter" or "openrouter.ai" in base_url:
            headers["HTTP-Referer"] = "http://localhost:5173"
            headers["X-Title"] = "KongGuLi Novel Generator"

        model = cfg.model.strip()
        if not model:
            model = "anthropic/claude-3.5-sonnet" if provider == "openrouter" else "gpt-4o"

        payload = {
            "model": model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt}
            ],
            "temperature": temperature,
            "max_tokens": max_tokens
        }

        is_local = provider == "custom" or "127.0.0.1" in base_url or "localhost" in base_url
        req_timeout = httpx.Timeout(300.0, connect=15.0) if is_local else httpx.Timeout(120.0, connect=15.0)

        async with httpx.AsyncClient(timeout=req_timeout) as client:
            resp = await client.post(endpoint, headers=headers, json=payload)
            if resp.status_code != 200:
                err_text = resp.text
                if any(k in err_text.lower() for k in ("context length", "n_ctx", "n_keep")):
                    raise Exception(f"【本機模型上下文長度不足 (Context Length Exceeded)】提示詞長度已超過 LM Studio 載入模型的 Context Length 上限。請在 LM Studio 載入設定中調高 Context Length（建議 8192 或以上）後重新載入模型。原始訊息：{err_text[:260]}")
                raise Exception(f"AI API 請求失敗 (HTTP {resp.status_code}): {err_text}")
            data = resp.json()
            choices = data.get("choices", [])
            if not choices:
                raise Exception(f"【AI 回傳異常】未收到任何生成選項: {data}")
            
            choice = choices[0]
            finish_reason = choice.get("finish_reason")
            if finish_reason == "content_filter":
                raise Exception("【AI 拒絕回答】觸發內容安全過濾機制 (content_filter)。請調整設定或描述後重試。")

            message = choice.get("message", {}) or {}
            content = message.get("content") or ""
            reasoning = message.get("reasoning_content") or message.get("reasoning") or ""

            if not content or not content.strip():
                # 本機思考型模型（如 Gemma 4 / Qwen 3 / DeepSeek-R1）在 LM Studio 有時會將 JSON 或全文留在 reasoning_content
                if reasoning and reasoning.strip():
                    if '"story_continuation"' in reasoning or ('{' in reasoning and '}' in reasoning):
                        return reasoning
                    if finish_reason == "length":
                        raise Exception(
                            f"【思考過程耗盡輸出額度】本機模型 ({model}) 將全部 {max_tokens} tokens 用於內部思考 (reasoning_content，共 {len(reasoning)} 字)，尚未產出最終正文。"
                            "建議：1) 在設定中調高 Max Tokens；2) 或於 LM Studio 中關閉該模型的 Thinking / 思考模式。"
                        )
                    return reasoning
                raise Exception(f"【AI 回傳空白】AI 模型 ({model}) 回傳了空白內容。")
            return content

    @staticmethod
    async def _call_gemini(
        cfg: AISettings,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int
    ) -> str:
        if not cfg.api_key:
            raise Exception("請先在設定中填寫 Google Gemini 的 API Key")
        
        model = cfg.model.strip() or "gemini-2.5-flash"
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={cfg.api_key}"
        
        payload: Dict[str, Any] = {
            "contents": [
                {
                    "parts": [{"text": user_prompt}]
                }
            ],
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens
            }
        }
        if system_prompt:
            payload["systemInstruction"] = {
                "parts": [{"text": system_prompt}]
            }

        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(endpoint, json=payload)
            if resp.status_code != 200:
                raise Exception(f"Gemini API 請求失敗 (HTTP {resp.status_code}): {resp.text}")
            data = resp.json()

            # 檢查提示詞層級阻擋 (promptFeedback)
            prompt_feedback = data.get("promptFeedback", {})
            block_reason = prompt_feedback.get("blockReason")
            if block_reason:
                safety_ratings = prompt_feedback.get("safetyRatings", [])
                raise Exception(f"【AI 拒絕回答】提示詞觸發 Gemini 安全審查機制 (blockReason: {block_reason})。評級: {safety_ratings}")

            candidates = data.get("candidates", [])
            if not candidates:
                raise Exception(f"【AI 回傳異常】Gemini 未回傳任何候選內容。原始回應: {data}")

            cand = candidates[0]
            finish_reason = cand.get("finishReason")
            if finish_reason and finish_reason not in ("STOP", "MAX_TOKENS", None):
                raise Exception(f"【AI 拒絕回答】Gemini 因安全或過濾機制停止生成 (finishReason: {finish_reason})")

            try:
                parts = cand["content"]["parts"]
                text = "".join(p.get("text", "") for p in parts)
                if not text or not text.strip():
                    raise Exception(f"【AI 回傳空白】Gemini 模型 ({model}) 回傳了空白文字。")
                return text
            except (KeyError, IndexError):
                raise Exception(f"【AI 回傳格式異常】無法自 Gemini 回應中提取正文文字: {cand}")

    @staticmethod
    async def _call_claude(
        cfg: AISettings,
        system_prompt: str,
        user_prompt: str,
        temperature: float,
        max_tokens: int
    ) -> str:
        if not cfg.api_key:
            raise Exception("請先在設定中填寫 Anthropic Claude 的 API Key")

        model = cfg.model.strip() or "claude-3-5-sonnet-20241022"
        endpoint = "https://api.anthropic.com/v1/messages"
        headers = {
            "x-api-key": cfg.api_key,
            "anthropic-version": "2023-06-01",
            "content-type": "application/json"
        }
        payload = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "system": system_prompt,
            "messages": [
                {"role": "user", "content": user_prompt}
            ]
        }

        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(endpoint, headers=headers, json=payload)
            if resp.status_code != 200:
                raise Exception(f"Claude API 請求失敗 (HTTP {resp.status_code}): {resp.text}")
            data = resp.json()
            if data.get("stop_reason") == "refusal":
                raise Exception("【AI 拒絕回答】Claude 偵測到敏感內容拒絕生成 (stop_reason: refusal)。")
            try:
                parts = data.get("content", [])
                text = "".join(p.get("text", "") for p in parts if p.get("type") == "text")
                if not text or not text.strip():
                    raise Exception(f"【AI 回傳空白】Claude 模型 ({model}) 回傳了空白文字。")
                return text
            except (KeyError, IndexError):
                raise Exception(f"無法解析 Claude 回應: {data}")

    @staticmethod
    async def fetch_models(settings: Optional[AISettings] = None) -> List[str]:
        """自動根據 API Key 與平台獲取遠端或本地支援的模型清單"""
        cfg = settings or get_settings()
        provider = (cfg.provider or "openai").lower()

        if provider == "gemini":
            return await AIService._fetch_gemini_models(cfg)
        elif provider == "claude":
            return await AIService._fetch_claude_models(cfg)
        elif provider == "openrouter":
            return await AIService._fetch_openrouter_models(cfg)
        else:
            return await AIService._fetch_openai_models(cfg)

    @staticmethod
    async def _fetch_openai_models(cfg: AISettings) -> List[str]:
        base_url = (cfg.base_url or "").strip().rstrip("/")
        if not base_url:
            base_url = "https://api.openai.com/v1"
        endpoint = f"{base_url}/models"
        headers = {}
        if cfg.api_key:
            headers["Authorization"] = f"Bearer {cfg.api_key}"

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(endpoint, headers=headers)
                if resp.status_code != 200:
                    return ["gpt-4o", "gpt-4o-mini", "o1-mini", "gpt-4-turbo", "gpt-3.5-turbo"]
                data = resp.json()
                raw_models = [item["id"] for item in data.get("data", [])]
                
                # 若為官方 OpenAI，過濾非對話/非寫作模型 (如語音、繪圖、向量嵌入)
                if "openai.com" in base_url:
                    ignored_keywords = ["whisper", "tts", "embedding", "dall-e", "moderation", "davinci", "babbage"]
                    filtered = [
                        m for m in raw_models
                        if not any(k in m.lower() for k in ignored_keywords)
                    ]
                    # 依熱門程度偏好排序
                    priority = ["gpt-4o", "gpt-4o-mini", "o1-mini", "o1-preview", "gpt-4-turbo"]
                    sorted_models = sorted(
                        filtered,
                        key=lambda x: (0, priority.index(x)) if x in priority else (1, x)
                    )
                    return sorted_models if sorted_models else raw_models
                
                return sorted_models if 'sorted_models' in locals() and sorted_models else raw_models
        except Exception:
            return ["gpt-4o", "gpt-4o-mini", "o1-mini"]

    @staticmethod
    async def _fetch_gemini_models(cfg: AISettings) -> List[str]:
        if not cfg.api_key:
            return ["gemini-2.5-flash", "gemini-1.5-pro", "gemini-1.5-flash"]
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models?key={cfg.api_key}"
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(endpoint)
                if resp.status_code != 200:
                    return ["gemini-2.5-flash", "gemini-1.5-pro", "gemini-1.5-flash"]
                data = resp.json()
                models = []
                for item in data.get("models", []):
                    # 只取支援內容生成的模型
                    methods = item.get("supportedGenerationMethods", [])
                    if "generateContent" in methods:
                        name = item.get("name", "").replace("models/", "")
                        # 排除非文本模型如 embedding/aqa 等
                        if not any(k in name for k in ["embedding", "aqa", "imagen", "text-embedding"]):
                            models.append(name)
                
                # 排序讓 flash/pro 新版排前
                preferred = ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-1.5-pro", "gemini-1.5-flash"]
                sorted_models = sorted(
                    models,
                    key=lambda x: (0, preferred.index(x)) if x in preferred else (1, x)
                )
                return sorted_models if sorted_models else ["gemini-2.5-flash", "gemini-1.5-pro", "gemini-1.5-flash"]
        except Exception:
            return ["gemini-2.5-flash", "gemini-1.5-pro", "gemini-1.5-flash"]

    @staticmethod
    async def _fetch_claude_models(cfg: AISettings) -> List[str]:
        default_claude = [
            "claude-3-5-sonnet-20241022",
            "claude-3-5-haiku-20241022",
            "claude-3-opus-20240229",
            "claude-3-sonnet-20240229",
            "claude-3-haiku-20240307"
        ]
        if not cfg.api_key:
            return default_claude
        endpoint = "https://api.anthropic.com/v1/models"
        headers = {
            "x-api-key": cfg.api_key,
            "anthropic-version": "2023-06-01"
        }
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.get(endpoint, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    models = [item["id"] for item in data.get("data", [])]
                    if models:
                        return models
        except Exception:
            pass
        return default_claude

    @staticmethod
    async def _fetch_openrouter_models(cfg: AISettings) -> List[str]:
        default_openrouter = [
            "anthropic/claude-3.5-sonnet",
            "deepseek/deepseek-chat",
            "deepseek/deepseek-r1",
            "google/gemini-2.5-flash",
            "google/gemini-2.5-pro",
            "openai/gpt-4o",
            "openai/gpt-4o-mini",
            "meta-llama/llama-3.3-70b-instruct",
            "mistralai/mistral-large-2411",
            "qwen/qwen-2.5-72b-instruct"
        ]
        endpoint = "https://openrouter.ai/api/v1/models"
        headers = {
            "HTTP-Referer": "http://localhost:5173",
            "X-Title": "KongGuLi Novel Generator"
        }
        if cfg.api_key:
            headers["Authorization"] = f"Bearer {cfg.api_key}"

        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.get(endpoint, headers=headers)
                if resp.status_code == 200:
                    data = resp.json()
                    raw_models = [item["id"] for item in data.get("data", []) if "id" in item]
                    if raw_models:
                        # 依熱門模型優先置頂
                        preferred_prefixes = [
                            "anthropic/claude-3.5-sonnet",
                            "deepseek/deepseek-chat",
                            "deepseek/deepseek-r1",
                            "google/gemini-2.5-flash",
                            "google/gemini-2.5-pro",
                            "openai/gpt-4o",
                            "openai/gpt-4o-mini",
                            "meta-llama/llama-3.3-70b-instruct"
                        ]
                        def sort_key(m: str):
                            for idx, prefix in enumerate(preferred_prefixes):
                                if m == prefix or m.startswith(prefix):
                                    return (0, idx, m)
                            return (1, 0, m)

                        sorted_models = sorted(raw_models, key=sort_key)
                        return sorted_models
        except Exception as e:
            print(f"Error fetching OpenRouter models: {e}")
        return default_openrouter

    @staticmethod
    async def test_connection(settings: AISettings) -> dict:
        """測試 API Key 與連線狀態，並自動獲取可用模型清單"""
        try:
            res = await AIService.call_llm(
                system_prompt="你是一位簡答助理。",
                user_prompt="請回覆『連線成功』四個字。",
                settings=settings,
                max_tokens=20
            )
            # 自動獲取該提供者旗下的模型清單
            models = await AIService.fetch_models(settings)
            return {
                "success": True, 
                "message": f"連線測試成功！AI 回應: {res.strip()}",
                "models": models
            }
        except Exception as e:
            return {"success": False, "error": str(e), "models": []}
