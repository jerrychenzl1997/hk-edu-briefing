import os
import re
import json
import time
import asyncio
import datetime
import difflib
import requests
import pytz
import markdown
import edge_tts
from google import genai
try:
    import zhconv
except ImportError:
    zhconv = None

HKT = pytz.timezone('Asia/Hong_Kong')
NOW_HKT = datetime.datetime.now(HKT)
TODAY_STR = NOW_HKT.strftime("%Y年%m月%d日")
UPDATE_TIME_STR = NOW_HKT.strftime("%H:%M")
WEEKDAY_CN = "星期" + "一二三四五六日"[NOW_HKT.weekday()]

GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.8-flash").strip()
GEMINI_FALLBACK_MODELS = [
    m.strip() for m in os.environ.get(
        "GEMINI_FALLBACK_MODELS",
        "gemini-3.5-flash-lite,gemini-3.8-flash-lite,gemini-3.8-pro"
    ).split(",") if m.strip()
]
PUSHPLUS_TOKEN = os.environ.get("PUSHPLUS_TOKEN", "").strip()
GITHUB_REPOSITORY = os.environ.get("GITHUB_REPOSITORY", "").strip()

# ---- 簡繁字庫（TTS 用）----------------------------------------------------------------
# 站內 HTML 簡繁切換用的自建字庫 zh.js（_mk_zhjs.py 生成：單字 2730 組、語料回歸差異 0 處），
# 其單字默認值取自 zhconv —— 兩邊同源同標準。TTS 繁→簡轉換用 zhconv，頁面與音頻字形一致。
ZHJS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "zh.js")


def load_zhjs_reverse_map(path=ZHJS_PATH):
    """解析 zh.js 的 S（簡）/T（繁）單字表，構建繁→簡反查表（2715 條唯一鍵）。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            js = f.read()
        S = re.search(r'var S = "([^"]*)"', js).group(1)
        T = re.search(r'var T = "([^"]*)"', js).group(1)
        rev = {}
        for s_ch, t_ch in zip(S, T):
            rev.setdefault(t_ch, s_ch)
        return rev, len(S)
    except Exception as ex:
        print(f"[WARN] zh.js 加載失敗（僅影響審計，不影響合成）：{ex}")
        return None, 0


ZHJS_REV, ZHJS_PAIRS = load_zhjs_reverse_map()


def to_simplified(trad_text):
    """繁→簡（zhconv，詞組級上下文轉換）。zhconv 不可用時原樣返回並告警。"""
    if zhconv is None:
        print("[WARN] zhconv 未安裝，語音文本保持繁體（pip install zhconv）")
        return trad_text
    return zhconv.convert(trad_text, "zh-hans")


def zhjs_audit(trad_text, simp_text, log_path="zhjs_audit.log"):
    """逐段審計 zhconv 繁→簡轉換結果與站內 zh.js 字庫的差異，寫入日誌。
    詞組級上下文修正如「乾隆」不轉「干隆」屬預期，只上報不改寫。"""
    if not ZHJS_REV or zhconv is None:
        return
    diffs = []
    for para in trad_text.split("\n"):
        if not para.strip():
            continue
        conv = zhconv.convert(para, "zh-hans")
        char_map = "".join(ZHJS_REV.get(ch, ch) for ch in para)
        if conv == char_map:
            continue
        sm = difflib.SequenceMatcher(None, char_map, conv)
        for tag, i1, i2, j1, j2 in sm.get_opcodes():
            if tag == "equal":
                continue
            ctx_l = char_map[max(0, i1 - 6):i1]
            ctx_r = char_map[i2:i2 + 6]
            diffs.append(
                f"段落「{para[:18]}…」片段：字庫單字[{char_map[i1:i2]}] vs zhconv[{conv[j1:j2]}]"
                f"（上下文 …{ctx_l}|{ctx_r}…）"
            )
    stamp = datetime.datetime.now(HKT).strftime("%Y-%m-%d %H:%M:%S")
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(f"[{stamp}] TTS 簡繁審計：zh.js {ZHJS_PAIRS} 組單字（反查 {len(ZHJS_REV)} 條），差異 {len(diffs)} 處\n")
        for d in diffs:
            f.write(f"  - {d}\n")
    print(f"[INFO] zh.js 簡繁審計：差異 {len(diffs)} 處（詞組級上下文修正屬預期，僅上報，詳見 {log_path}）")


def get_pages_url():
    if "/" in GITHUB_REPOSITORY:
        owner, repo = GITHUB_REPOSITORY.split("/", 1)
        return f"https://{owner.lower()}.github.io/{repo}/"
    return ""


def load_json_safe(filepath, default_val):
    if os.path.exists(filepath):
        try:
            with open(filepath, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return default_val


# 句尾來源標註（可被反引號包裹），後方不緊跟 "(" 即不是 markdown 超連結
SOURCE_TAG_RE = re.compile(r'\s*`?\[([^[\]`]+)\]`?(?!\()')


def format_briefing_text(md_text):
    """簡報輸出排版優化（寫檔/轉 TTS/推送前統一執行）：
    1) 刪除每條新聞句尾的 `[媒體名、媒體名]` 來源標註（markdown 超連結 `[文字](網址)` 不受影響）；
    2) 「相關連結」行統一為：`[媒體名A](連結A) ｜ [媒體名B](連結B)`——保留可點擊的超連結，
       但鏈接文字只顯示媒體名（去括號、去「原文連結」字樣，渲染後不顯示網址）。"""
    out_lines = []
    for ln in md_text.split("\n"):
        if "相關連結" in ln:
            pairs = []  # (媒體名, 連結)
            for text, url in re.findall(r'\[([^\]]+)\]\((https?://[^)]*)\)', ln):
                t = text.strip()
                if t in ("原文", "原文連結"):
                    continue
                m = re.match(r'^原文連結[（(]([^）)]+)[）)]$', t)
                n = m.group(1).strip() if m else t
                if n:
                    pairs.append((n, url))
            if pairs:
                head = re.split(r'[：:]', ln, maxsplit=1)[0].rstrip()
                out_lines.append(f"{head}：" + " ｜ ".join(f"[{n}]({u})" for n, u in pairs))
            else:
                # 無有效連結（如僅有 [原文]）→ 整行刪除
                pass
            continue
        # 刪除句尾 `[媒體名]` 來源標註
        ln = SOURCE_TAG_RE.sub(
            lambda m: "" if ("http" not in m.group(1) and len(m.group(1).strip()) < 60) else m.group(0),
            ln,
        )
        # 清理刪除標註後留下的「空格＋標點」
        ln = re.sub(r'[ \t]+([。，、；：？！。」』）])', r'\1', ln)
        out_lines.append(ln)
    return "\n".join(out_lines)


def generate_briefing_with_gemini(news_list, history_events):
    if not GEMINI_API_KEY:
        raise ValueError("缺少環境變量 GEMINI_API_KEY")

    client = genai.Client(api_key=GEMINI_API_KEY)

    prompt = f"""
你是一位資深的香港教育政策分析師與新聞總編輯。請根據以下過去 24 小時採集到的香港教育新聞、連登社區討論以及 Facebook 核心教育專頁貼文，為用戶撰寫一份精煉、專業、易於在手機閱讀與語音播報的《香港教育新聞早報》（日期：{TODAY_STR}）。

【昨日/近期持續追蹤事件參考】：
{json.dumps(history_events, ensure_ascii=False, indent=2)}

【今日採集原始數據（共 {len(news_list)} 條）】：
{json.dumps(news_list, ensure_ascii=False, indent=2)}

【編審與排版鐵律】：
0. **日期與星期（嚴格遵從，禁止自行推算）**：今天是 {TODAY_STR}（{WEEKDAY_CN}），全部以香港時間為準。簡報頭部「發佈日期」必須嚴格寫作「發佈日期：{TODAY_STR}（{WEEKDAY_CN}）」，嚴禁自行推算或修改星期與日期。
1. **高度去重與合併**：多間傳媒報導同一件事時，必須合併為一條。報導媒體名稱一律只寫在該條新聞末尾的「相關連結」行；正文句子後面**嚴禁**附帶 `[媒體名]` 或 `[媒體名、媒體名]` 式來源標註。
2. **連續報導事件自動標記規則**：
   - 對比【昨日/近期持續追蹤事件參考】與今日新聞：
   - 若某事件已**連續 2 天出現，且今日有 ≥3 篇報導**，請在該條新聞標題前加上 **`【跟進】`** 標籤。
   - 若某事件已**連續 3 天或以上持續報導**，請在該條新聞標題前加上 **`【重大事件持續追蹤】`** 標籤，並深度梳理事件演變脈絡。
3. **結構清晰（使用 Markdown 格式，默認繁體中文）**：
   - **📌 今日教育頭條（2-3條）**：最重磅的政策變動（教育局、考評局、DSE、八大動態、殺校縮班、愛國主義教育、鄧飛議員動態等），每條給出「核心事實 + 影響解讀」。
   - **📱 社交平台核心信源與深度輿情（FB / 連登 LIHKG）**：
     * 總結「教育刺針」、「蔡若蓮局長」、「鄧飛議員」等 Facebook 核心專頁的最新發聲與互動熱度（讚好/留言數）。
     * 若今日觸發了「重大事件社交輿情深挖」，請重點剖析網民、家長與前線教師的真實情緒傾向與爭議焦點。
     * 歸納連登校園台/吹水台的熱門教育話題。
   - **🏫 基礎教育與學界動態**：中小學、幼稚園、家校、學童身心健康等新聞。
   - **🎓 高等教育與大專資訊**：八大院校、自資院校、科研、留學香港等動態。
   - **🌐 國際媒體看香港教育**：數據中 cat 為「國際媒體」的條目（BBC、CNN、聯合早報、CNA、Reuters、Guardian 等對香港教育的報導）。
     * 處理方式：保留英文原題（或聯合早報中文原題），隨後以中文撰寫 1～2 句核心要點與視角解讀（該媒體的報導角度與本地媒體有何不同）。
     * 標註格式示例：`**International Perspective｜BBC：Hong Kong to restructure primary education**（BBC 從國民教育角度解讀小學課程重構…）[原文](連結)`
     * 若同一事件本地媒體已報導，在此板塊僅保留「國際視角差異」的補充解讀，避免重複敘述事實。今日無國際報導時註明「今日國際媒體暫無香港教育相關報導」。
4. **相關連結格式（嚴格遵守）**：每條新聞末尾以一行「相關連結」列出信源，媒體名做成 Markdown 超連結（點擊可跳原文），但**鏈接文字只寫媒體名**：不寫「原文連結」字樣、不加括號，媒體名之間用「｜」分隔（渲染後只顯示媒體名，不顯示網址）：
   * 單一來源：`[香港電台RTHK](連結)`
   * 多個來源：`[香港電台RTHK](連結A) ｜ [香港01](連結B) ｜ [信報網站](連結C)`
   * 行首可沿用項目符號與粗體（如 `* **相關連結**：…`），冒號後只允許「[媒體名](連結)」與「｜」。
5. **語言風格**：使用流暢、道地的香港書面繁體中文，語氣客觀專業，總字數控制在 1600～2400 字之間。
6. **嚴禁編造**：僅基於提供的數據進行歸納，若某個板塊今日無相關數據，可簡短註明「今日暫無重大新增動態」。
7. **地域限定**：純外國教育新聞（如韓國、日本、台灣、歐美等地院校動態、外國高考政策，且與香港無直接關聯）一律不收，不納入簡報。（註：國際主流媒體針對**香港教育事件**的報導屬「🌐 國際媒體看香港教育」板塊，不受此條限制，必須保留。）

【系統內部追蹤數據輸出要求（極重要）】：
在整份 Markdown 簡報的最末尾，請務必附上一段標準 JSON 代碼塊（用 ```json 和 ``` 包裹），提取今日最值得跨日追蹤的 2～4 個核心事件關鍵詞（每個詞組 2～6 個字），供明日爬蟲系統自動判斷是否觸發深度輿情追蹤。格式嚴格如下：
```json
{{
  "hot_keywords": ["關鍵詞1", "關鍵詞2"]
}}
```

"""

    response = None
    last_error = None

    # Build candidate model list: primary -> curated fallbacks -> auto-discovered text models
    candidates = [GEMINI_MODEL] + [m for m in GEMINI_FALLBACK_MODELS if m != GEMINI_MODEL]
    exclude_markers = ("image", "embedding", "tts", "audio", "live", "veo", "imagen", "gemma", "thinking", "banana")
    try:
        discovered = []
        for m in client.models.list():
            name = (getattr(m, "name", "") or "").split("/")[-1]
            actions = str(getattr(m, "supported_actions", "") or "").lower()
            low = name.lower()
            if not name or name in candidates:
                continue
            if any(b in low for b in exclude_markers):
                continue
            if "generatecontent" in actions and ("flash" in low or "pro" in low):
                discovered.append(name)
        candidates.extend(discovered)
    except Exception as ex:
        print(f"[WARN] Gemini model discovery failed: {ex}")

    candidates = candidates[:8]
    print(f"[INFO] Gemini candidate models: {candidates}")

    for model_name in candidates:
        for attempt in range(3):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )
                print(f"[INFO] Gemini generation succeeded with model: {model_name}")
                break
            except Exception as ex:
                last_error = ex
                err_str = str(ex)
                # genai SDK 的錯誤字符串以狀態碼開頭（如 "404 NOT_FOUND. {...}"）
                code_match = re.match(r'\s*(\d{3})', err_str)
                code = code_match.group(1) if code_match else ""
                # 404 (model unavailable) / 429 (quota exhausted) -> skip to next model immediately
                if code in ("404", "429"):
                    print(f"[WARN] Model {model_name} unusable ({code}); skipping to next candidate.")
                    break
                wait_sec = 90 * (attempt + 1)
                print(f"[WARN] Model {model_name} attempt {attempt + 1} failed: {err_str[:300]}. Retrying in {wait_sec}s...")
                if attempt < 2:
                    time.sleep(wait_sec)
        if response is not None:
            break

    if response is None:
        raise last_error
    full_text = response.text

    hot_keywords = []
    json_match = re.search(r'```json\s*(\{.*?\})\s*```', full_text, re.DOTALL)
    if json_match:
        try:
            parsed = json.loads(json_match.group(1))
            hot_keywords = parsed.get("hot_keywords", [])
        except Exception:
            pass
        clean_briefing = full_text[:json_match.start()].strip()
    else:
        clean_briefing = full_text.strip()

    return clean_briefing, hot_keywords


def clean_markdown_for_tts(md_text):
    """將簡報 Markdown 轉為口播稿：
    1. 刪除頭部說明（標題/發佈日期/主編），從第一個內容板塊開始；
    2. 正文中「據XX報導」式來源標註全部移除，改為整條新聞播報完後一次性說明來源；
    3. 頭條編號後停頓約 0.3 秒（逗號），標題內中日文字間的空格停頓約 0.3 秒（逗號）。
    edge-tts 不支援 SSML 停頓標籤，停頓一律用標點近似實現。"""
    lines = md_text.split("\n")

    # --- 1. 去除頭部說明文字 ---
    start_idx = 0
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s.startswith("###") or s.startswith("📌") or "📌" in s:
            start_idx = i
            break
    body_lines = lines[start_idx:]

    # --- 2. 按空行/分隔線分塊（一塊 = 一條完整新聞或一個板塊小項） ---
    blocks, cur = [], []
    for ln in body_lines:
        if ln.strip() in ("", "---"):
            if cur:
                blocks.append(cur)
                cur = []
            continue
        cur.append(ln)
    if cur:
        blocks.append(cur)

    out_parts = []
    for blk in blocks:
        # 相關連結／原文連結行：提取其中的媒體名作為來源，然後整行移除（不朗讀，避免與「本條消息來源」重複）
        block_sources = []
        kept_lines = []
        for ln in blk:
            if "相關連結" in ln:
                # 「相關連結」行不朗讀，但提取媒體名作為本條新聞的播報來源
                # 兼容兩種格式：純文字（相關連結：A｜B）與舊 markdown 連結格式
                names = []
                if "](http" in ln:
                    for link_text in re.findall(r'\[([^\]]+)\]\(https?://[^)]+\)', ln):
                        m = re.search(r'[（(]([^）)]+)[）)]', link_text)
                        name = m.group(1).strip() if m else link_text.strip()
                        if name and name not in ("原文連結", "原文"):
                            names.append(name)
                else:
                    tail = re.split(r'[：:]', ln, maxsplit=1)[-1]
                    names = [x.strip(' `*（）()　\t') for x in tail.split("｜")]
                for name in names:
                    if name and name not in block_sources:
                        block_sources.append(name)
                continue  # 該行不進入口播稿
            if ("原文連結" in ln) and "](http" in ln:
                for link_text in re.findall(r'\[([^\]]+)\]\(https?://[^)]+\)', ln):
                    m = re.search(r'[（(]([^）)]+)[）)]', link_text)
                    name = m.group(1).strip() if m else link_text.strip()
                    if name and name not in ("原文連結", "原文") and name not in block_sources:
                        block_sources.append(name)
                continue  # 該行不進入口播稿
            kept_lines.append(ln)
        blk = kept_lines
        text = "\n".join(blk)

        # 先移除連結，避免把連結文字誤當來源
        text = re.sub(r'\[原文\]\(https?://[^)]+\)', '', text)
        text = re.sub(r'\[([^]]+)\]\(https?://[^)]+\)', r'\1', text)
        text = re.sub(r'https?://\S+', '', text)

        # 收集塊內所有來源標註（`[來源]` 或 [來源]），隨後從正文中刪除
        sources = re.findall(r'`?\[([^]]+)\]`?', text)
        text = re.sub(r'`?\[([^]]+)\]`?', '', text)
        for s in block_sources:
            sources.append(s)

        # 編號後停頓約 0.3 秒：「1. 標題」→「1，標題」（兼容「#### 1. 標題」等 Markdown 標題前綴）
        text = re.sub(r'(?m)^(\s*#+\s*|\s*)(\d+)[\.、．]\s*', r'\1\2，', text)

        # 符號清理（emoji、Markdown 標記、反引號等）——直接刪除不留空格，
        # 避免殘留空格被下一條規則轉成長停頓、把詞語硬切成兩段
        text = re.sub(r'[📌📱🏫🎓🌐📰🎙*#>`\-_|\uFE0F]', '', text)

        # 標題內中日文字間的空格 → 短停頓（逗號，約 0.3 秒）。
        # 不再用「……」：省略號在 edge-tts 中是硬韻律邊界，會把詞語拆成兩段朗讀；
        # 逗號停頓較短且韻律連貫。僅處理漢字/中文括引號/數字兩側的空格，避免破壞英文單詞間空格
        text = re.sub(r'(?<=[\u4e00-\u9fff」』）】\d])\s+(?=[\u4e00-\u9fff「『（【\d])', '，', text)

        # 壓縮多餘空白
        text = re.sub(r'[ \t]{2,}', ' ', text)
        text = re.sub(r'\n{2,}', '\n', text)
        # 標點前殘留空格清理（如「姿態 。」→「姿態。」），避免 TTS 出現不自然斷句
        text = re.sub(r'[ \t]+([。！？；，）」』])', r'\1', text)
        text = text.strip()

        # 整條新聞播報完，一次性說明來源
        if sources:
            uniq = []
            for grp in sources:
                for part in re.split(r'[、,，/]', grp):
                    p = part.strip()
                    if not p or p == "原文":
                        continue
                    # 智能去重：與已有名稱互為包含（如「橙新聞」vs「橙新聞 - 鄧飛觀點」）則跳過
                    if any(p in q or q in p for q in uniq):
                        continue
                    uniq.append(p)
            if uniq:
                if text.endswith("。"):
                    text = text[:-1]
                text += "。本條消息來源：" + "、".join(uniq) + "。"

        if text:
            out_parts.append(text)

    text = "\n".join(out_parts)
    text = f"各位早上好，現在為您播報 {TODAY_STR} 的香港教育新聞早報。\n\n" + text
    text += "\n\n以上是今日香港教育新聞早報的全部內容，感謝您的收聽，祝您有愉快的一天。"
    return text.strip()


async def generate_tts_audio_async(speech_text, output_mp3="latest_briefing.mp3"):
    communicate = edge_tts.Communicate(speech_text, voice="zh-CN-XiaoxiaoNeural", rate="+5%")
    await communicate.save(output_mp3)


def build_mobile_html(briefing_md, total_items_count):
    body_html = markdown.markdown(
        briefing_md,
        extensions=['extra', 'nl2br', 'sane_lists']
    )
    body_html = body_html.replace('<a href="', '<a target="_blank" rel="noopener noreferrer" href="')

    html_template = f"""<!DOCTYPE html>

<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=5.0" />
  <title>香港教育新聞早報 · {TODAY_STR}</title>
  <style>
    :root {{
      --bg-color: #f6f7f9;
      --card-bg: #ffffff;
      --text-primary: #1a1d20;
      --text-secondary: #5a626a;
      --accent-color: #0f62fe;
      --accent-soft: #e8f0fe;
      --border-color: #e5e8eb;
      --base-font-size: 17px;
    }}
    [data-theme="dark"] {{
      --bg-color: #121417;
      --card-bg: #1c1f24;
      --text-primary: #e8eaed;
      --text-secondary: #9aa0a6;
      --accent-color: #6ea8fe;
      --accent-soft: #1e2a3a;
      --border-color: #2d3239;
    }}
    * {{ box-sizing: border-box; -webkit-tap-highlight-color: transparent; }}
    body {{
      margin: 0; padding: 0;
      background-color: var(--bg-color);
      color: var(--text-primary);
      font-family: -apple-system, BlinkMacSystemFont, "PingFang HK", "PingFang TC", "Microsoft JhengHei", sans-serif;
      font-size: var(--base-font-size);
      line-height: 1.75;
      transition: background-color 0.25s ease, color 0.25s ease;
    }}
    .top-toolbar {{
      position: sticky; top: 0; z-index: 100;
      background-color: var(--card-bg);
      border-bottom: 1px solid var(--border-color);
      padding: 10px 14px;
      display: flex; justify-content: space-between; align-items: center; gap: 8px;
    }}
    .toolbar-group {{ display: flex; align-items: center; gap: 6px; }}
    .btn-ctrl {{
      background: var(--bg-color); color: var(--text-primary);
      border: 1px solid var(--border-color); border-radius: 8px;
      padding: 6px 11px; font-size: 14px; font-weight: 600; cursor: pointer;
    }}
    .container {{ max-width: 720px; margin: 0 auto; padding: 16px 14px 48px; }}
    .header-card, .audio-card, .content-card {{
      background: var(--card-bg); border-radius: 16px; padding: 18px;
      margin-bottom: 14px; border: 1px solid var(--border-color);
    }}
    .header-title {{ margin: 0 0 6px 0; font-size: 1.45em; font-weight: 800; line-height: 1.3; }}
    .header-meta {{ font-size: 0.82em; color: var(--text-secondary); display: flex; flex-wrap: wrap; gap: 10px; }}
    .audio-label {{ font-size: 0.85em; font-weight: 700; color: var(--accent-color); display: flex; justify-content: space-between; margin-bottom: 8px; }}
    audio {{ width: 100%; height: 40px; border-radius: 8px; }}
    .content-card h1, .content-card h2, .content-card h3 {{
      margin-top: 1.4em; margin-bottom: 0.6em; line-height: 1.4;
      border-bottom: 1px solid var(--border-color); padding-bottom: 6px;
    }}
    .content-card h2:first-child, .content-card h3:first-child {{ margin-top: 0; }}
    .content-card ul, .content-card ol {{ padding-left: 1.25em; }}
    .content-card li {{ margin-bottom: 0.85em; }}
    .content-card a {{
      color: var(--accent-color); text-decoration: none; font-weight: 600;
      padding: 1px 6px; background: var(--accent-soft); border-radius: 6px; font-size: 0.88em;
    }}
    .footer {{ text-align: center; font-size: 0.8em; color: var(--text-secondary); margin-top: 24px; }}
  </style>
</head>
<body>
  <div class="top-toolbar">
    <div class="toolbar-group">
      <button class="btn-ctrl" onclick="changeFontSize(-2)">A-</button>
      <button class="btn-ctrl" onclick="resetFontSize()">標準</button>
      <button class="btn-ctrl" onclick="changeFontSize(2)">A+</button>
    </div>
    <div class="toolbar-group">
      <button class="btn-ctrl" id="themeToggle" onclick="toggleTheme()">🌙 深色</button>
    </div>
  </div>
  <div class="container">
    <div class="header-card">
      <h1 class="header-title">📰 香港教育新聞早報</h1>
      <div class="header-meta">
        📅 {TODAY_STR}
        ⏰ {UPDATE_TIME_STR} 更新
        📊 篩選自 {total_items_count} 條原始資訊
      </div>
    </div>
    <div class="audio-card">
      <div class="audio-label">
        🎧 普通話語音早報（微軟 AI 播報）
        曉曉女聲
      </div>
      <audio controls preload="none">
        <source src="latest_briefing.mp3?t={int(NOW_HKT.timestamp())}" type="audio/mpeg">
      </audio>
    </div>
    <main class="content-card">{body_html}</main>
    <div class="footer">全自動雲端生成 · 數據每日歸檔並滾動保留 30 天</div>
  </div>
  <script>
    let currentSize = parseInt(localStorage.getItem('edu_briefing_font_size')) || 17;
    function applyFontSize(size) {{
      currentSize = Math.min(26, Math.max(13, size));
      document.documentElement.style.setProperty('--base-font-size', currentSize + 'px');
      localStorage.setItem('edu_briefing_font_size', currentSize);
    }}
    function changeFontSize(delta) {{ applyFontSize(currentSize + delta); }}
    function resetFontSize() {{ applyFontSize(17); }}
    applyFontSize(currentSize);

    const themeBtn = document.getElementById('themeToggle');
    function applyTheme(theme) {{
      document.documentElement.setAttribute('data-theme', theme);
      localStorage.setItem('edu_briefing_theme', theme);
      themeBtn.textContent = theme === 'dark' ? '☀️ 淺色' : '🌙 深色';
    }}
    function toggleTheme() {{
      const curr = document.documentElement.getAttribute('data-theme');
      applyTheme(curr === 'dark' ? 'light' : 'dark');
    }}
    const savedTheme = localStorage.getItem('edu_briefing_theme');
    if (savedTheme) {{ applyTheme(savedTheme); }}
    else if (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) {{ applyTheme('dark'); }}

  </script>
</body>
</html>"""
    with open("index.html", "w", encoding="utf-8") as f:
        f.write(html_template)


def update_event_tracker(briefing_md, hot_keywords, old_tracker):
    new_entry = {
        "date": TODAY_STR,
        "hot_keywords": hot_keywords,
        "summary": briefing_md[:800]
    }
    tracker = old_tracker if isinstance(old_tracker, list) else []
    tracker.append(new_entry)
    return tracker[-3:]


# PushPlus 服务端限制：转成 HTML 后内容不能超过 2 万字。
# 简报里的 Google News 跳转链接很长，markdown 转 HTML 时每个链接会膨胀
# （href 属性 + 链接文字各出现一次），所以按「估算 HTML 后长度」做安全截断。
PUSHPLUS_HTML_LIMIT = 19000  # 留 1000 字安全余量


def _estimate_html_length(md_text):
    """粗略估算 markdown 渲染成 HTML 后的长度（链接膨胀是主因）。"""
    total = len(md_text)
    for u in re.findall(r'https?://[^)\s]+', md_text):
        total += len('<a target="_blank" rel="noopener noreferrer" href="') + len(u) + len('"></a>')
    return total


def push_to_wechat(title, markdown_content):
    if not PUSHPLUS_TOKEN:
        print("[INFO] 未配置 PUSHPLUS_TOKEN，跳過微信推送。")
        return

    pages_url = get_pages_url()
    header_banner = ""
    if pages_url:
        header_banner = (
            f"> 🎧 **聽語音播報 / 手機深淺色與大字體閱讀**：\n"
            f"> 👉 [點擊打開手機端語音早報網頁]({pages_url})\n\n---\n\n"
        )

    content = header_banner + markdown_content

    # 內容超限保護：按段落逐塊累加、用「估算 HTML 長度」精確截斷（鏈接在 HTML 中會膨脹，
    # 單純按 markdown 字符數截斷會仍然超限），並附上完整版網頁連結。
    if _estimate_html_length(content) > PUSHPLUS_HTML_LIMIT:
        pages_hint = pages_url or '(無網頁連結)'
        notice = (
            f"\n\n---\n\n⚠️ 今日簡報內容較長，超過微信推送 2 萬字上限，此處僅保留前半部分。\n"
            f"🎧 完整版（全文 + 語音播報）請點擊：{pages_hint}"
        )
        body_limit = PUSHPLUS_HTML_LIMIT - _estimate_html_length(notice)

        blocks = content.split("\n\n")
        kept = []
        for blk in blocks:
            candidate = kept + [blk]
            if _estimate_html_length("\n\n".join(candidate)) > body_limit:
                break
            kept.append(blk)

        if kept:
            body = "\n\n".join(kept)
        else:
            # 極端情況：第一個段落本身就超限，按字符硬切（不影響正常簡報）
            body = content[:body_limit]
        content = body.rstrip() + notice
        print(f"[WARN] 推送內容超過 HTML {PUSHPLUS_HTML_LIMIT} 字上限，已截斷（完整版在網頁）")

    url = "http://www.pushplus.plus/send"
    payload = {
        "token": PUSHPLUS_TOKEN,
        "title": title,
        "content": content,
        "template": "markdown",
        "topic": os.environ.get("PUSHPLUS_TOPIC", "hk-edu-briefing-Git").strip()
    }

    # 失敗自動重試一次（臨時風控/網絡抖動），最終失敗則拋錯讓 GitHub Actions 顯紅
    last_err = None
    for attempt in range(2):
        try:
            resp = requests.post(url, json=payload, timeout=20)
            print(f"PushPlus 推送結果：{resp.text}")
            result = resp.json()
            if result.get("code") == 200:
                return
            last_err = RuntimeError(f"PushPlus 推送失敗: {resp.text[:300]}")
            print(f"[WARN] PushPlus 返回非 200（第 {attempt + 1} 次），30 秒後重試...")
        except RuntimeError as ex:
            last_err = ex
        except Exception as ex:
            last_err = ex
            print(f"[WARN] PushPlus 請求異常（第 {attempt + 1} 次）: {ex}")
        if attempt < 1:
            time.sleep(30)

    raise last_err if last_err else RuntimeError("PushPlus 推送失敗（未知原因）")


def main():
    raw_payload = load_json_safe("latest_edu_raw.json", {})
    news_list = raw_payload.get("items", []) if isinstance(raw_payload, dict) else []
    history_events = load_json_safe("event_tracker.json", [])

    if not news_list:
        briefing_md = f"### 📰 香港教育新聞早報（{TODAY_STR}）\n\n今日過去 24 小時內暫未採集到符合條件的教育新聞。"
        hot_keywords = []
    else:
        briefing_md, hot_keywords = generate_briefing_with_gemini(news_list, history_events)
        # 輸出排版優化：刪除句尾來源標註、統一「相關連結」行格式
        briefing_md = format_briefing_text(briefing_md)

    with open("latest_briefing.md", "w", encoding="utf-8") as f:
        f.write(briefing_md)

    try:
        speech_text_trad = clean_markdown_for_tts(briefing_md)
        # 繁→簡後再合成語音：普通話 TTS（zh-CN-XiaoxiaoNeural）對簡體文本發音更準確，
        # 轉換用 zhconv，與站內 zh.js 字庫同源同標準，並逐段審計差異寫入日誌
        speech_text_simp = to_simplified(speech_text_trad)
        zhjs_audit(speech_text_trad, speech_text_simp)
        asyncio.run(generate_tts_audio_async(speech_text_simp, "latest_briefing.mp3"))
    except Exception as ex:
        print(f"[WARN] TTS error: {ex}")

    build_mobile_html(briefing_md, len(news_list))

    updated_tracker = update_event_tracker(briefing_md, hot_keywords, history_events)
    with open("event_tracker.json", "w", encoding="utf-8") as f:
        json.dump(updated_tracker, f, ensure_ascii=False, indent=2)

    push_to_wechat(f"📰 GitHub每日香港教育简报 ({TODAY_STR})", briefing_md)
    print("All tasks finished successfully.")


if __name__ == "__main__":
    main()
