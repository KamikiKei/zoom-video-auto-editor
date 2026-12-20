#!/usr/bin/env python3
"""
transcript (Zoom VTT のキュー列) から「登壇＋質疑応答だけを残す」ための
判定とカット候補検出を行うモジュール。

原則 (2026-12-14 ユーザー決定):
  アーカイブに残すのは登壇 (本題) と質疑応答の中身だけ。それ以外
  (挨拶・自己紹介・画面/音声確認・待機・段取り・締め・解散等) は切る。
  特にあたま (開始点) とおしり (終了点) の境界判定を本丸とする。

やること:
  1. 境界判定 (detect_boundaries): LLM が冒頭と末尾の文字起こしを読み、
     「ここからが本題」の開始キューと「ここまでが本題＋質疑応答」の
     終了キューを判定する。失敗時は呼び出し側のフォールバック
     (従来の開始点推定 / 録画末尾) を使う。
  2. 中身の候補検出 (detect_ranges): 次の4種類 (kind) を LLM で検出する。
       - trouble  : 配信・機材のトラブル対応、画面/音声確認、待機
       - logistics: 段取り・進行・案内 (時間確認、チャット指示、休憩等)
       - fumbling : 言い淀み、フィラーの連発、言い直し・自己修正
       - offtopic : 発表本題と関係ない雑談・内輪の連絡
     trouble / logistics は短くても積極的に拾い、fumbling は目立つもの
     だけ、offtopic は慎重に拾う。質疑応答の中身は候補にしない。
  3. フレーズ検出 (detect_phrases): 定型の確認・待機・段取りフレーズを
     キーワードで決定的に候補化する (API 不要)。LLM の気分や窓の成否に
     依存せず「画面見えてますか」「ちょっとお待ちください」等を拾う。

候補はあくまで提案で、最終判断は人間がエディタで行う
(基本設計のヒューマンインザループ)。実クライアントは Google Gemini API
(AI Studio、無料枠)。選定理由の詳細は docs/AI検出.md を参照。

使い方:
  client = get_client_from_env()          # キーが無ければ None
  bounds = detect_boundaries(cues, client, presenter_names=[...])
  candidates = detect_ranges(cues, client)  # cues は transcript.parse_transcript の戻り
  phrases = detect_phrases(cues)            # API不要
  merged = merge_candidates(candidates + phrases)

環境変数:
  GEMINI_API_KEY / GOOGLE_API_KEY : Gemini API キー
  GEMINI_MODEL                    : モデルID (既定 gemini-3-flash-preview)
  LLM_DETECT                      : "mock" でモック強制、"off" で無効化

依存は Python 標準ライブラリのみ (urllib / concurrent.futures)。
"""
import json
import os
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

API_BASE = "https://generativelanguage.googleapis.com/v1beta"
DEFAULT_MODEL = "gemini-3-flash-preview"
KINDS = ("trouble", "logistics", "fumbling", "offtopic")
KIND_LABELS = {
    "trouble": "配信・機材トラブル対応",
    "logistics": "段取り・進行",
    "fumbling": "言い淀み",
    "offtopic": "本題外",
}

SYSTEM_PROMPT = """あなたはオンラインセミナーの動画編集を支援するAIです。
アーカイブに残すのは登壇（本題）と質疑応答の中身だけです。
挨拶・自己紹介・画面/音声確認・待機・段取り・締め・解散など、それ以外は
カットの対象として扱ってください。"""

USER_TEMPLATE = """以下はセミナーの文字起こしです。各行が1キューで、[番号] 開始-終了(秒) 話者: テキスト の形式です。

{cues}

次の種類に当てはまる区間を、カット候補として返してください:
- trouble: 配信・機材のトラブル対応、画面/音声の確認、待機。
  例:「画面見えてますか」「聞こえますか」「ちょっとお待ちください」
  「少々お待ちください」「画面共有しますね」「映ってますか」
  「ミュートになってます」「音が出てません」「接続が切れました」
- logistics: 段取り・進行・案内。
  例:「あと何分ですか」「残り時間の都合で」「チャットに書いてください」
  「アンケートお願いします」「休憩します」「次回のご案内です」
  「質問がある方は挙手をお願いします」(質疑応答への移行の段取り自体)
- fumbling: 言い淀み、フィラー (えーと、あのー等) の連発、言い直し・
  自己修正、同じ内容の単なる繰り返しで、実質的に進んでいない区間
- offtopic: 発表の本題と関係ない雑談・脱線・内輪の連絡・参加者個人への呼びかけ

守ること:
- trouble と logistics は、1キューだけの短い発話でも積極的に拾うこと。
  登壇者が流れの中でさらっと言う確認・段取りも対象。
- fumbling は目立つものだけ。offtopic は慎重に。
  この2種は迷ったら候補にしない。
- 発表内容そのもの、内容を考えるための短い間、通常の言い回しは候補にしない。
- 質疑応答の中身 (参加者の質問と登壇者の回答) は候補にしない。
  質疑応答への移行や進行の段取りだけ logistics として拾う。
- 区間はキュー番号 (start_cue, end_cue) で指定し、理由を日本語で短く書く。
- confidence は 0.0〜1.0 で、確信度が高いほど大きくする。

出力は指定されたJSON形式のみとし、説明文は付けないでください。"""

HEAD_TEMPLATE = """以下はセミナー録画の冒頭部分の文字起こしです。各行が1キューで、[番号] 開始-終了(秒) 話者: テキスト の形式です。
登壇者: {presenters}

{cues}

アーカイブに残すのは登壇（本題）と質疑応答の中身だけです。
冒頭にある運営の紹介、挨拶、自己紹介、画面/音声確認
(「画面見えてますか」「聞こえますか」等)、待機
(「ちょっとお待ちください」等)、画面共有の段取り、雑談は、
開始点より前として切ります。

「ここからが本題」の開始キュー番号 (cue) を1つ返してください。
- 本題の宣言 (「本日は○○について話します」等) は本題の開始として残す。
- 挨拶と本題宣言が同じキューに入っている場合は、そのキューを開始にする。
- 本題を食い過ぎないこと: 隣接キューで迷ったら早い側 (本題を残す側) を選ぶ。
  ただし挨拶・確認・待機・段取りだけのキューは確実に開始点の外へ出す。
- 理由を日本語で短く書き、confidence は 0.0〜1.0 で返す。

出力は指定されたJSON形式のみとし、説明文は付けないでください。"""

TAIL_TEMPLATE = """以下はセミナー録画の末尾部分の文字起こしです。各行が1キューで、[番号] 開始-終了(秒) 話者: テキスト の形式です。
登壇者: {presenters}

{cues}

アーカイブに残すのは登壇（本題）と質疑応答の中身だけです。
質疑応答 (参加者の質問と登壇者の回答) は最後まで残します。
その後の締めの挨拶 (「ありがとうございました」「以上です」等)、
次回案内、アンケート案内、解散の段取り (「退出して大丈夫です」等)、
終了後の雑談は、終了点より後として切ります。

「ここまでが本題＋質疑応答」の終了キュー番号 (cue) を1つ返してください。
- 質疑応答の最後の回答は残す。締めの挨拶だけのキューは終了点の外へ出す。
- 本題を食い過ぎないこと: 隣接キューで迷ったら遅い側 (本題を残す側) を選ぶ。
  ただし締め・次回案内・解散段取りだけのキューは確実に終了点の外へ出す。
- 理由を日本語で短く書き、confidence は 0.0〜1.0 で返す。

出力は指定されたJSON形式のみとし、説明文は付けないでください。"""

# Gemini の structured output (responseSchema) で JSON 形状を強制する
RESPONSE_SCHEMA = {
    "type": "ARRAY",
    "items": {
        "type": "OBJECT",
        "properties": {
            "start_cue": {"type": "INTEGER"},
            "end_cue": {"type": "INTEGER"},
            "kind": {"type": "STRING", "enum": list(KINDS)},
            "reason": {"type": "STRING"},
            "confidence": {"type": "NUMBER"},
        },
        "required": ["start_cue", "end_cue", "kind", "reason"],
    },
}

BOUNDARY_SCHEMA = {
    "type": "OBJECT",
    "properties": {
        "cue": {"type": "INTEGER"},
        "reason": {"type": "STRING"},
        "confidence": {"type": "NUMBER"},
    },
    "required": ["cue", "reason"],
}


def format_cues(cues) -> str:
    """キュー列をプロンプト用の番号付きテキストにする。
    cues の各要素は {"index", "start", "end", "speaker", "text"} を持つこと。"""
    lines = []
    for c in cues:
        sp = c.get("speaker") or "話者不明"
        lines.append(f"[{c['index']}] {c['start']:.1f}-{c['end']:.1f} {sp}: {c['text']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# フレーズ検出 (決定的・API不要)
# ---------------------------------------------------------------------------
# 定型の確認・待機・段取りフレーズ。LLM 検出の取りこぼし (保守的な判定や
# 窓のタイムアウト) を補うため、本番経路でも常に走らせる。
# パターンは正規表現。誤爆しやすいものは文脈語を付けて絞る。
_PHRASE_RULES = (
    ("trouble", (
        r"画面(が)?見えて(ます|います)か", r"画面(が)?見えますか",
        r"画面(が)?映って(ます|います)か", r"画面(が)?映って(い)?(ます|る)",
        r"見えて(ます|います)(か|でしょうか)", r"見えますか",
        r"聞こえて(ます|います)(か|でしょうか)", r"聞こえますか",
        r"音声(は|が)?聞こえ", r"音(は|が)?聞こえ",
        r"聞こえ(て)?(い)?ません", r"見え(て)?(い)?ません",
        r"(ちょっと|少々|少し)お待ちください", r"お待ちください",
        r"(ちょっと|少し)待ってください", r"共有できて(ます|います)か",
        r"お待ちを(お願い|ください)", r"待ってください(ね)?[。、]",
        r"画面(を)?共有します", r"画面共有(を)?(します|始めます|開始)",
        r"共有しますね", r"映って(ます|います)か",
        r"ミュートになって", r"ミュート(を)?解除",
        r"音(が)?出て(い)?(ません|ない)", r"音声(が)?出て(い)?(ません|ない)",
        r"接続(が)?切れ", r"切れてしまい", r"固まって(ます|います|しま)",
        r"フリーズ", r"再接続", r"入り直し(ます|て)",
        r"音声(は)?大丈夫(です)?か", r"画面(は)?大丈夫(です)?か",
        r"トラブル(が|で|のため)",
    )),
    ("logistics", (
        r"チャットに(書いて|質問|投稿)", r"チャットで質問",
        r"アンケート(に|を)?(ご協力|お願い|答えて|回答)",
        r"リアクションを(お願い|ください)",
        r"あと何分", r"残り時間(の|が|は)", r"時間の都合",
        r"巻きで(いき|進め|お願い)",
        r"休憩(します|を取ります|に入ります|時間です)",
        r"次回(の)?(ご案内|日程|開催)", r"次回は.{0,20}(開催|日程|connpass)",
        r"connpass", r"退出して(大丈夫|ください|いただ)",
        r"質問(が|の)ある方は", r"挙手をお願い", r"手を挙げて(ください|いただ)",
        r"質疑応答(の時間|に移り|に入り|へ移り)",
        r"段取り(の確認|を説明|ですが)",
    )),
)
_PHRASE_COMPILED = tuple(
    (kind, tuple(re.compile(p, re.IGNORECASE) for p in pats))
    for kind, pats in _PHRASE_RULES
)


def _phrase_hit(text):
    """テキストが定型フレーズに当たれば (kind, 一致文字列) を返す。"""
    normalized = re.sub(r"[\s　]+", "", text or "")
    for kind, pats in _PHRASE_COMPILED:
        for pat in pats:
            m = pat.search(normalized)
            if m:
                return kind, m.group(0)
    return None


def detect_phrases(cues):
    """定型フレーズを含むキューをカット候補にする (source="phrase")。

    本題を含む長いキューを丸ごと切らないよう、対象は短めのキュー
    (120文字以内かつ60秒以内) に限る。長いキューの文脈判断は LLM 側に任せる。
    """
    out = []
    for c in cues or []:
        text = c.get("text") or ""
        if len(text) > 120 or float(c["end"]) - float(c["start"]) > 60:
            continue
        hit = _phrase_hit(text)
        if hit is None:
            continue
        kind, matched = hit
        out.append({
            "start": round(float(c["start"]), 3),
            "end": round(float(c["end"]), 3),
            "kind": kind,
            "source": "phrase",
            "reason": f"定型フレーズ「{matched}」を含む{KIND_LABELS[kind]}の発話",
            "confidence": 0.95 if kind == "trouble" else 0.9,
        })
    return _merge(out)


class LLMResponseError(ValueError):
    """LLM 応答が使えない形だった (JSON解釈不能・テキスト無し等)。

    応答の乱れは一過性のことが多く、同じ問い合わせのリトライで
    直る見込みがあるため、リトライ対象として扱う。境界判定が
    これで即失敗し終了点が録画末尾のままになった事例
    (2026-12-21 実素材) への対策。"""


# ---------------------------------------------------------------------------
# リトライ (タイムアウト / 429 / 5xx / ネットワークエラー / 応答の乱れ)
# ---------------------------------------------------------------------------
def _is_retryable(exc) -> bool:
    if isinstance(exc, LLMResponseError):
        return True
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code == 429 or exc.code >= 500
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    if isinstance(exc, urllib.error.URLError):
        return True
    return False


def _call_with_retry(fn, retries=2, backoff=1.0, label="AI検出"):
    """fn() を呼び、リトライ可能な失敗なら指数バックオフで再試行する。

    戻り値は (結果, 試行回数)。リトライ上限まで失敗したら最後の例外を投げる。
    """
    attempt = 0
    while True:
        attempt += 1
        try:
            return fn(), attempt
        except Exception as e:  # noqa: BLE001
            if attempt > retries or not _is_retryable(e):
                raise
            wait = backoff * (2 ** (attempt - 1))
            print(f"{label}: 失敗したため再試行します "
                  f"({attempt}/{retries + 1} 回目、{wait:.0f}秒待機): "
                  f"{str(e)[:80]}", flush=True)
            if wait > 0:
                time.sleep(wait)


# ---------------------------------------------------------------------------
# 実クライアント: Google Gemini API (AI Studio)
# ---------------------------------------------------------------------------
class GeminiClient:
    """Gemini API を urllib で直接叩くクライアント。スレッド安全 (状態を持たない)。"""

    name = "gemini"

    def __init__(self, api_key=None, model=None, timeout=120):
        self.api_key = api_key or os.environ.get("GEMINI_API_KEY") \
            or os.environ.get("GOOGLE_API_KEY")
        if not self.api_key:
            raise ValueError("GEMINI_API_KEY (または GOOGLE_API_KEY) が未設定です")
        self.model = model or os.environ.get("GEMINI_MODEL") or DEFAULT_MODEL
        self.timeout = timeout

    def _generate(self, prompt, schema, max_output_tokens=8192):
        body = {
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.2,
                "maxOutputTokens": max_output_tokens,
                # structured output: JSON モード + スキーマで形状を強制
                "responseMimeType": "application/json",
                "responseSchema": schema,
            },
        }
        url = f"{API_BASE}/models/{self.model}:generateContent"
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "x-goog-api-key": self.api_key,
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        text = ""
        for cand in data.get("candidates") or []:
            for part in (cand.get("content") or {}).get("parts") or []:
                if "text" in part:
                    text += part["text"]
        if not text:
            raise LLMResponseError("Gemini API の応答にテキストがありません")
        return text

    def detect_window(self, cues):
        """1つの時間窓のキュー列を受け取り、生の検出項目リストを返す。
        検証は detect_ranges 側で行うので、ここでは JSON をそのまま返す。"""
        prompt = USER_TEMPLATE.format(cues=format_cues(cues))
        return _extract_json_array(self._generate(prompt, RESPONSE_SCHEMA))

    def detect_boundary(self, cues, side, presenter_names=None):
        """冒頭 (side="head") / 末尾 (side="tail") の境界キューを判定する。

        戻り値は生の dict {"cue", "reason", "confidence"}。検証は
        detect_boundaries 側で行う。
        """
        template = HEAD_TEMPLATE if side == "head" else TAIL_TEMPLATE
        prompt = template.format(
            cues=format_cues(cues),
            presenters="、".join(presenter_names or []) or "不明")
        # 答えは小さい JSON 1つ。出力上限を絞って長考による
        # タイムアウト (2026-12-14 あたま判定で発生) を抑える。
        # 1024 では応答が途中で切れて JSON 解釈に失敗した疑いがある
        # (2026-12-21 おしり判定) ため、長考を許さない範囲で 2048。
        return _extract_json_object(
            self._generate(prompt, BOUNDARY_SCHEMA, max_output_tokens=2048))


def _repair_truncated_json(text: str):
    """途中で切れた JSON の修復候補を返す (直らなければ None)。

    出力上限で応答が切れると、文字列の途中や閉じ括弧の欠けた形で
    返る。開いている文字列・括弧を閉じ、末尾の不完全な要素
    (カンマや `"key":` で終わる形) を落として解釈を試みる。
    境界判定のように答えの要 (cue) が前半にある場合はこれで拾える。"""
    s = text.strip()
    # コードフェンスの残骸を落とす
    s = re.sub(r"^```(?:json)?\s*", "", s)
    s = re.sub(r"\s*```$", "", s)
    start = min((i for i in (s.find("{"), s.find("[")) if i >= 0),
                default=-1)
    if start < 0:
        return None
    s = s[start:]
    for _ in range(4):
        # 文字列の内外と括弧の対応を走査する
        stack = []
        in_str = False
        esc = False
        for ch in s:
            if in_str:
                if esc:
                    esc = False
                elif ch == "\\":
                    esc = True
                elif ch == '"':
                    in_str = False
            elif ch == '"':
                in_str = True
            elif ch in "{[":
                stack.append("}" if ch == "{" else "]")
            elif ch in "}]" and stack and stack[-1] == ch:
                stack.pop()
        cand = s + ('"' if in_str else "") + "".join(reversed(stack))
        try:
            return json.loads(cand)
        except json.JSONDecodeError:
            pass
        # 末尾の不完全な要素を落として再試行
        trimmed = re.sub(r',\s*"(?:[^"\\]|\\.)*"\s*:\s*$', "", s)
        trimmed = re.sub(r",\s*$", "", trimmed)
        if trimmed == s:
            return None
        s = trimmed
    return None


def _loads_tolerant(text: str, opener: str):
    """応答テキストから JSON 値を寛容に取り出す。失敗したら None。

    そのまま → 先頭の { / [ から raw_decode (後ろの説明文を無視)
    → 途中で切れた JSON の修復、の順に試す。"""
    text = (text or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    idx = text.find(opener)
    if idx >= 0:
        try:
            v, _ = json.JSONDecoder().raw_decode(text[idx:])
            return v
        except json.JSONDecodeError:
            pass
    return _repair_truncated_json(text)


def _extract_json_array(text: str):
    """応答テキストから JSON 配列を取り出す (コードフェンス等の混入や
    途中切れに耐える)。解釈できなければ LLMResponseError (リトライ対象)。"""
    v = _loads_tolerant(text, "[")
    if isinstance(v, list):
        return v
    raise LLMResponseError(
        "Gemini API の応答を JSON 配列として解釈できませんでした")


def _extract_json_object(text: str):
    """応答テキストから JSON オブジェクトを取り出す (混入・途中切れに
    耐える)。最後の手段として、境界判定の要である cue だけでも
    正規表現で拾う。解釈できなければ LLMResponseError (リトライ対象)。"""
    v = _loads_tolerant(text, "{")
    if isinstance(v, dict):
        return v
    m = re.search(r'"cue"\s*:\s*(\d+)', text or "")
    if m:
        out = {"cue": int(m.group(1)), "reason": "", "confidence": 0.5}
        mc = re.search(r'"confidence"\s*:\s*([\d.]+)', text)
        if mc:
            try:
                out["confidence"] = float(mc.group(1))
            except ValueError:
                pass
        return out
    raise LLMResponseError(
        "Gemini API の応答を JSON オブジェクトとして解釈できませんでした")


# ---------------------------------------------------------------------------
# モッククライアント (テスト・デモ用、決定的)
# ---------------------------------------------------------------------------
# 冒頭で開始点の外へ出す発話 (挨拶・自己紹介) と、末尾で終了点の外へ出す
# 発話 (締め・次回案内・解散) のパターン。モック境界判定で使う。
_GREETING_PATTERNS = (
    re.compile(r"よろしくお願い(します|いたします)"),
    re.compile(r"(と申します|と申しており|所属(の|して)|から来ました)"),
    re.compile(r"ご紹介(いただき|ありがとう)"),
    re.compile(r"^(はい[、,]?)?(ありがとうございます|どうも)[。．]?$"),
)
_TOPIC_PATTERNS = (
    re.compile(r"(本日|今日)は.{0,40}(について|を|の話|テーマ)"),
    re.compile(r"(テーマ|タイトル)は"),
    re.compile(r"結論から"),
)
_CLOSING_PATTERNS = (
    re.compile(r"ありがとうございました"),
    re.compile(r"ご清聴"),
    re.compile(r"以上(です|で終わり|をもちまして|となります)"),
    re.compile(r"発表を終わり"),
    re.compile(r"お疲れ様でした"),
    re.compile(r"次回(の)?(ご案内|日程|開催)"),
    re.compile(r"退出して"),
    re.compile(r"アンケート(に|を)?(ご協力|お願い)"),
)
_OPS_NAME_HINTS = ("運営", "ホスト", "司会", "主催", "事務局", "スタッフ",
                   "コミュニティ", "host", "Host", "HOST", "MC")


class MockLLMClient:
    """キーワードベースの決定的な疑似検出。APIキーなしでテストを通すため。"""

    name = "mock"

    _FUMBLE = ("言い直し", "言い直します", "えーと", "えっと", "あのー", "そのー")
    _OFFTOPIC = ("余談", "雑談ですが")
    _FILLERS = ("えー", "あー", "えっと", "あのー", "えーと")

    def detect_window(self, cues):
        items = []
        for c in cues:
            text = c.get("text") or ""
            hit = self._classify(text)
            if hit is None:
                continue
            kind, reason, conf = hit
            items.append({"start_cue": c["index"], "end_cue": c["index"],
                          "kind": kind, "reason": reason, "confidence": conf})
        return items

    def _classify(self, text):
        hit = _phrase_hit(text)
        if hit is not None:
            kind, matched = hit
            return (kind,
                    f"「{matched}」を含む{KIND_LABELS[kind]}の発話 (モック検出)",
                    0.85)
        n_filler = sum(text.count(f) for f in self._FILLERS)
        for w in self._FUMBLE:
            if w in text:
                return ("fumbling", f"「{w}」を含む言い淀み・言い直し (モック検出)", 0.7)
        if n_filler >= 3:
            return ("fumbling", "フィラーが連発している (モック検出)", 0.6)
        for w in self._OFFTOPIC:
            if w in text:
                return ("offtopic", f"「{w}」を含む本題外の発話 (モック検出)", 0.6)
        return None

    def detect_boundary(self, cues, side, presenter_names=None):
        """決定的な境界判定: 挨拶・確認・段取り・締めを読み飛ばす。"""
        presenters = set(presenter_names or [])
        if side == "head":
            for c in cues:
                text = (c.get("text") or "").strip()
                if presenters and c.get("speaker") not in presenters:
                    continue
                if any(p.search(text) for p in _TOPIC_PATTERNS):
                    return {"cue": c["index"],
                            "reason": "本題の宣言から開始 (モック判定)",
                            "confidence": 0.85}
                if _phrase_hit(text) is not None:
                    continue
                if any(p.search(text) for p in _GREETING_PATTERNS):
                    continue
                if len(text) < 4:
                    continue
                return {"cue": c["index"],
                        "reason": "挨拶・確認・段取りを過ぎた最初の本題発話 (モック判定)",
                        "confidence": 0.75}
            return {"cue": cues[0]["index"] if cues else 0,
                    "reason": "本題開始を特定できず冒頭を採用 (モック判定)",
                    "confidence": 0.3}
        # tail: 締め・次回案内・解散・運営の発話を後ろから読み飛ばす。
        # 質疑応答 (参加者の質問・登壇者の回答) は残す。
        for c in reversed(cues):
            text = (c.get("text") or "").strip()
            speaker = c.get("speaker") or ""
            if any(h in speaker for h in _OPS_NAME_HINTS):
                continue
            if _phrase_hit(text) is not None:
                continue
            if any(p.search(text) for p in _CLOSING_PATTERNS):
                continue
            if len(text) < 4:
                continue
            return {"cue": c["index"],
                    "reason": "締め・案内・解散を除いた最後の本題/質疑応答発話 (モック判定)",
                    "confidence": 0.75}
        return {"cue": cues[-1]["index"] if cues else 0,
                "reason": "本題終了を特定できず末尾を採用 (モック判定)",
                "confidence": 0.3}


# ---------------------------------------------------------------------------
# 環境変数からのクライアント選択
# ---------------------------------------------------------------------------
def get_client_from_env(demo: bool = False):
    """環境変数からクライアントを選ぶ。使えない場合は None (=検出スキップ)。

    - LLM_DETECT=mock → MockLLMClient (テスト・デモ用)
    - LLM_DETECT=off  → None
    - GEMINI_API_KEY / GOOGLE_API_KEY があれば GeminiClient
    - デモモードでキーが無い場合は MockLLMClient (候補が付くところまで通すため)
    """
    mode = os.environ.get("LLM_DETECT", "").strip().lower()
    if mode == "mock":
        return MockLLMClient()
    if mode == "off":
        return None
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if key:
        return GeminiClient(api_key=key)
    if demo:
        return MockLLMClient()
    return None


# ---------------------------------------------------------------------------
# 境界判定 (あたま / おしり)
# ---------------------------------------------------------------------------
def detect_boundaries(cues, client, presenter_names=None,
                      hint_start=None, hint_end=None,
                      head_sec: float = 900.0, tail_sec: float = 1200.0,
                      retries: int = 2, retry_backoff: float = 2.0,
                      stats: dict = None):
    """冒頭と末尾の境界キューを LLM に判定させる。

    冒頭は最初の約15分 (hint_start があればその5分先まで、最大30分)、
    末尾は最後の約20分を渡す。2つの判定は並列に呼び、タイムアウト/429 は
    リトライする。片側が失敗してももう片側は活かす。

    戻り値: {"start": {...}|None, "end": {...}|None}
      start: {"cue", "start", "speaker", "reason", "confidence", "source"}
      end:   {"cue", "end", "speaker", "reason", "confidence", "source"}
    採用するかどうか (確信度・移動量の上限等) は呼び出し側が判断する。
    stats dict が渡されれば head/tail の成否を書き込む。
    """
    if not cues:
        return {"start": None, "end": None}
    indexed = [dict(c, index=i) for i, c in enumerate(cues)]
    by_index = {c["index"]: c for c in indexed}
    first_start = float(indexed[0]["start"])
    last_end = max(float(c["end"]) for c in indexed)

    head_limit = first_start + head_sec
    if hint_start is not None:
        head_limit = max(head_limit, float(hint_start) + 300.0)
    head_limit = min(head_limit, first_start + 1800.0)
    head_cues = [c for c in indexed if float(c["start"]) < head_limit] \
        or indexed[:1]

    tail_limit = last_end - tail_sec
    if hint_end is not None and float(hint_end) < last_end:
        tail_limit = min(tail_limit, float(hint_end) - 300.0)
    tail_cues = [c for c in indexed if float(c["end"]) > tail_limit] \
        or indexed[-1:]

    def _boundary_call(side, cs):
        """通常形でリトライし、尽きたら軽量形で最後に1回だけ叩く。

        同じ形のリトライは同じタイムアウトを繰り返しやすい
        (2026-12-14 あたま判定)。軽量形は範囲を境界の近くに絞り、
        各キューのテキストを160文字に切り詰めたもので、境界の
        判断には要旨で足りる。フォールバック (従来推定) よりは
        境界に近い判定が取れる見込みで、最後の手段として使う。
        戻り値は (生の判定, 軽量形で成功したか)。
        """
        try:
            raw, _attempts = _call_with_retry(
                lambda: client.detect_boundary(cs, side, presenter_names),
                retries, retry_backoff, f"境界判定({side})")
            return raw, False
        except Exception as e:  # noqa: BLE001
            if not _is_retryable(e):
                raise
            if side == "head":
                limit = float(hint_start) + 180.0 if hint_start is not None \
                    else first_start + 600.0
                narrowed = [c for c in cs if float(c["start"]) <= limit]
            else:
                narrowed = [c for c in cs
                            if float(c["end"]) >= last_end - 600.0]
            light = [dict(c, text=(c.get("text") or "")[:160])
                     for c in (narrowed or cs)]
            if light == cs:
                raise
            print(f"境界判定({side}): 軽量形 (範囲を絞りテキスト切り詰め) で"
                  f"最後に1回試します", flush=True)
            raw = client.detect_boundary(light, side, presenter_names)
            return raw, True

    jobs = {"head": head_cues, "tail": tail_cues}
    results = {}
    errors = {}
    degraded = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {
            pool.submit(_boundary_call, side, cs): side
            for side, cs in jobs.items()
        }
        for fut in as_completed(futures):
            side = futures[fut]
            try:
                raw, was_degraded = fut.result()
                results[side] = raw
                if was_degraded:
                    degraded.append(side)
            except Exception as e:  # noqa: BLE001 - 片側の失敗は吸収する
                errors[side] = e
                print(f"境界判定({side}) は失敗しました: {str(e)[:100]}",
                      flush=True)
    if stats is not None:
        stats["head_ok"] = "head" in results
        stats["tail_ok"] = "tail" in results
        if degraded:
            stats["degraded"] = sorted(degraded)
        if errors:
            stats["errors"] = {s: str(e)[:200] for s, e in errors.items()}

    def _validate(side, window):
        raw = results.get(side)
        if not isinstance(raw, dict):
            return None
        try:
            cue_idx = int(raw["cue"])
        except (KeyError, TypeError, ValueError):
            return None
        if cue_idx not in {c["index"] for c in window}:
            return None
        cue = by_index[cue_idx]
        try:
            conf = float(raw.get("confidence", 0.5))
        except (TypeError, ValueError):
            conf = 0.5
        conf = min(1.0, max(0.0, conf))
        out = {
            "cue": cue_idx,
            "speaker": cue.get("speaker"),
            "reason": str(raw.get("reason") or "")[:200],
            "confidence": conf,
            "source": "llm-boundary",
        }
        if side == "head":
            out["start"] = round(float(cue["start"]), 3)
        else:
            out["end"] = round(float(cue["end"]), 3)
        return out

    return {"start": _validate("head", head_cues),
            "end": _validate("tail", tail_cues)}


# ---------------------------------------------------------------------------
# 時間窓分割 + 検証 + マージ
# ---------------------------------------------------------------------------
def _windows(cues, window_sec: float, overlap_sec: float):
    """キューの index 範囲 [(start_idx, end_idx), ...] を返す。
    各窓は window_sec 秒を目安に切り、overlap_sec 秒ぶん重ねる。"""
    n = len(cues)
    wins = []
    i = 0
    while i < n:
        start_t = cues[i]["start"]
        j = i
        while j < n and cues[j]["start"] < start_t + window_sec:
            j += 1
        wins.append((i, j))
        if j >= n:
            break
        limit = start_t + window_sec - overlap_sec
        k = i + 1
        while k < n and cues[k]["start"] < limit:
            k += 1
        i = max(k, i + 1)
    return wins


def _validate_items(items, by_index):
    """生の検出項目を検証し、候補 dict のリストにする。不正な項目は捨てる。"""
    out = []
    for it in items or []:
        if not isinstance(it, dict):
            continue
        kind = it.get("kind")
        if kind not in KINDS:
            continue
        try:
            si, ei = int(it["start_cue"]), int(it["end_cue"])
        except (KeyError, TypeError, ValueError):
            continue
        if si not in by_index or ei not in by_index or ei < si:
            continue
        try:
            conf = float(it.get("confidence", 0.5))
        except (TypeError, ValueError):
            conf = 0.5
        conf = min(1.0, max(0.0, conf))
        out.append({
            "start": round(float(by_index[si]["start"]), 3),
            "end": round(float(by_index[ei]["end"]), 3),
            "kind": kind,
            "source": "llm",
            "reason": str(it.get("reason") or "")[:200],
            "confidence": conf,
        })
    return out


def _merge(cands):
    """同種で重なる/隣接する候補をまとめる (窓の重なりによる重複排除)。

    マージ後の source / reason は確信度が高い側のものを残す。
    """
    merged = []
    for c in sorted(cands, key=lambda x: (x["start"], x["end"])):
        if (merged and c["kind"] == merged[-1]["kind"]
                and c["start"] - merged[-1]["end"] < 1.0):
            m = merged[-1]
            m["end"] = max(m["end"], c["end"])
            if c["confidence"] > m["confidence"]:
                m["confidence"] = c["confidence"]
                m["reason"] = c["reason"]
                m["source"] = c["source"]
        else:
            merged.append(dict(c))
    return merged


def merge_candidates(cands):
    """出所の違う候補 (llm / phrase 等) を重複排除してまとめる。

    同種の近接候補は _merge で連結し、さらに別種でも短い側の半分以上が
    重なる候補は確信度が高い方だけを残す (フレーズ検出と LLM 検出が
    同じ区間を二重に候補化しないため)。
    """
    merged = _merge(list(cands or []))
    kept = []
    for c in sorted(merged, key=lambda x: -x["confidence"]):
        dup = False
        for k in kept:
            overlap = min(c["end"], k["end"]) - max(c["start"], k["start"])
            shorter = min(c["end"] - c["start"], k["end"] - k["start"])
            if shorter > 0 and overlap >= 0.5 * shorter:
                dup = True
                break
        if not dup:
            kept.append(c)
    return sorted(kept, key=lambda x: (x["start"], x["end"]))


def detect_ranges(cues, client, window_sec: float = 600.0,
                  overlap_sec: float = 60.0, stats: dict = None,
                  max_workers: int = 4, retries: int = 2,
                  retry_backoff: float = 2.0):
    """キュー列全体に対して LLM 検出し、カット候補 dict のリストを返す。

    cues は transcript.parse_transcript の戻り (start/end/speaker/text)。
    戻り値の各要素は {"start", "end", "kind", "source": "llm",
    "reason", "confidence"} で、enabled は呼び出し側が付ける。

    窓 (window) ごとに並列に問い合わせ、タイムアウト/429/5xx は
    バックオフ付きでリトライする。1つの窓が最終的に失敗しても
    その窓だけをスキップして残りの窓の候補は活かす。全窓が失敗した場合
    のみ、最初の例外を伝播する (呼び出し側で status 化)。
    stats dict が渡されれば windows_total / windows_ok / windows_failed /
    window_retries / partial (一部失敗したか) を書き込む。
    """
    indexed = [dict(c, index=i) for i, c in enumerate(cues)]
    by_index = {c["index"]: c for c in indexed}
    wins = _windows(indexed, window_sec, overlap_sec)
    results = {}   # window index -> 生の検出項目
    failures = {}  # window index -> 例外
    total_attempts = 0
    if wins:
        workers = max(1, min(max_workers, len(wins)))
        print(f"AI検出: {len(wins)} 窓を並列 {workers} で問い合わせます…",
              flush=True)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(
                    _call_with_retry,
                    lambda a=a, b=b: client.detect_window(indexed[a:b]),
                    retries, retry_backoff,
                    f"AI検出 窓{wi}"): wi
                for wi, (a, b) in enumerate(wins, 1)
            }
            for fut in as_completed(futures):
                wi = futures[fut]
                try:
                    items, attempts = fut.result()
                    results[wi] = items
                    total_attempts += attempts
                    print(f"AI検出: 窓 {wi}/{len(wins)} 完了", flush=True)
                except Exception as e:  # noqa: BLE001 - 窓単位で失敗を吸収する
                    failures[wi] = e
                    print(f"AI検出: 窓 {wi}/{len(wins)} は失敗したため"
                          f"スキップします: {str(e)[:100]}", flush=True)
    found = []
    for wi in sorted(results):
        found.extend(_validate_items(results[wi], by_index))
    if stats is not None:
        stats["windows_total"] = len(wins)
        stats["windows_ok"] = len(wins) - len(failures)
        stats["windows_failed"] = len(failures)
        stats["window_retries"] = max(0, total_attempts - len(results))
        stats["partial"] = bool(failures) and len(failures) < len(wins)
    if wins and len(failures) == len(wins):
        # 全窓失敗は検出自体の失敗として従来通り例外を伝播する
        raise failures[min(failures)]
    merged = _merge(found)
    if failures:
        print(f"AI検出: 一部の窓が失敗しました"
              f"（{len(wins) - len(failures)}/{len(wins)} 窓成功、"
              f"候補 {len(merged)} 件）", flush=True)
    else:
        print(f"AI検出: 完了しました（候補 {len(merged)} 件）", flush=True)
    return merged
