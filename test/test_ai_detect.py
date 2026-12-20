#!/usr/bin/env python3
"""AI検出 (llm_detect) とデフォルト保持ポリシー (edit._policy_candidates)
のテスト。APIキーは使わず、モックとフェイクHTTPで全て回す。

実行: python3 test/test_ai_detect.py
"""
import io
import json
import os
import subprocess
import sys
import threading
import urllib.error
import tempfile
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

import llm_detect  # noqa: E402
import edit as edit_mod  # noqa: E402
from transcript import build_result, parse_transcript  # noqa: E402

FAILED = []


def check(label, cond, extra=""):
    if cond:
        print(f"OK   {label}")
    else:
        print(f"FAIL {label} {extra}")
        FAILED.append(label)


VTT = """WEBVTT

1
00:00:00.000 --> 00:00:03.000
運営: それでは本日の登壇者をご紹介します。

2
00:00:03.000 --> 00:00:10.000
登壇者: はい、よろしくお願いします。本日はRAGの評価について話します。

3
00:00:10.000 --> 00:00:13.000
運営: ここで次回日程の連絡です。

4
00:00:13.000 --> 00:00:16.000
参加者A: すみません、質問があります。

5
00:00:16.000 --> 00:00:20.000
登壇者: あれ、聞こえますか。少々お待ちください。
"""


def test_mock_detection():
    cues = parse_transcript(_write_vtt(VTT))
    found = llm_detect.detect_ranges(cues, llm_detect.MockLLMClient())
    kinds = {(c["start"], c["kind"]) for c in found}
    check("mock: トラブル発話 (聞こえますか) が trouble 候補になる",
          (16.0, "trouble") in kinds, str(found))
    check("mock: 通常の発表発話は候補にならない",
          all(c["start"] != 3.0 for c in found), str(found))
    check("mock: 候補に source=llm と reason が付く",
          all(c["source"] == "llm" and c["reason"] for c in found))


def test_mock_fumbling():
    vtt = """WEBVTT

1
00:00:00.000 --> 00:00:06.000
登壇者: えーと、えーと、あのー、まず、えーと、話します。

2
00:00:06.000 --> 00:00:10.000
登壇者: すみません、言い直します。結論から話します。
"""
    cues = parse_transcript(_write_vtt(vtt))
    found = llm_detect.detect_ranges(cues, llm_detect.MockLLMClient())
    kinds = {c["kind"] for c in found}
    # 2キューとも fumbling で、隣接しているため1区間にマージされる
    check("mock: フィラー連発と言い直しが fumbling 候補になる",
          kinds == {"fumbling"} and len(found) == 1
          and found[0]["start"] == 0.0 and found[0]["end"] == 10.0, str(found))


def test_windowing_and_merge():
    # 12秒間隔 x 200キュー = 2400秒。窓 (600秒) は複数に分かれる
    cues = []
    for i in range(200):
        cues.append({"start": i * 12.0, "end": i * 12.0 + 5.0,
                     "speaker": "登壇者", "text": "発表の内容です。"})
    # 重なり領域 (複数窓にまたがる位置) にトラブル発話を1つ置く。
    # 同じキューが2つの窓で検出されても、候補は1つにマージされるはず
    cues[49]["text"] = "聞こえますか。"

    class CountingMock(llm_detect.MockLLMClient):
        def __init__(self):
            self.windows = 0
            self.lock = threading.Lock()

        def detect_window(self, w):
            with self.lock:
                self.windows += 1
            return super().detect_window(w)

    client = CountingMock()
    found = llm_detect.detect_ranges(cues, client, window_sec=600, overlap_sec=60)
    check("windowing: 長い transcript は複数窓に分割される",
          client.windows >= 3, f"windows={client.windows}")
    trouble = [c for c in found if c["kind"] == "trouble"]
    check("windowing: 重なり領域の検出がマージされ重複しない",
          len(trouble) == 1 and trouble[0]["start"] == 49 * 12.0
          and trouble[0]["end"] == 49 * 12.0 + 5.0, str(trouble))


def test_gemini_client_with_fake_http():
    captured = {}

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            payload = {"candidates": [{"content": {"parts": [{"text": json.dumps([
                {"start_cue": 0, "end_cue": 0, "kind": "trouble",
                 "reason": "音声確認", "confidence": 0.9},
                {"start_cue": 1, "end_cue": 1, "kind": "unknown-kind",
                 "reason": "不正な種別", "confidence": 0.5},
                {"start_cue": 99, "end_cue": 99, "kind": "trouble",
                 "reason": "範囲外", "confidence": 0.5},
            ])}]}}]}
            return json.dumps(payload).encode("utf-8")

    def fake_urlopen(req, timeout=None):
        captured["url"] = req.full_url
        captured["key"] = req.headers.get("X-goog-api-key")
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return FakeResp()

    orig = urllib.request.urlopen
    urllib.request.urlopen = fake_urlopen
    try:
        client = llm_detect.GeminiClient(api_key="test-key", model="gemini-test")
        cues = [{"start": 0.0, "end": 3.0, "speaker": "運営", "text": "聞こえますか"},
                {"start": 3.0, "end": 6.0, "speaker": "登壇者", "text": "発表です"}]
        found = llm_detect.detect_ranges(cues, client)
    finally:
        urllib.request.urlopen = orig
    check("gemini: エンドポイントとモデルがURLに入る",
          "generativelanguage.googleapis.com" in captured["url"]
          and "gemini-test" in captured["url"], captured.get("url", ""))
    check("gemini: APIキーがヘッダで送られる", captured.get("key") == "test-key")
    gen = captured["body"]["generationConfig"]
    check("gemini: structured output (JSONモード+スキーマ) を使う",
          gen.get("responseMimeType") == "application/json"
          and gen.get("responseSchema", {}).get("type") == "ARRAY")
    check("gemini: 不正な項目 (種別・範囲外) は検証で落ちる",
          len(found) == 1 and found[0]["kind"] == "trouble"
          and found[0]["start"] == 0.0, str(found))


def test_env_client_selection():
    env = dict(os.environ)
    try:
        for k in ("GEMINI_API_KEY", "GOOGLE_API_KEY", "LLM_DETECT"):
            os.environ.pop(k, None)
        check("env: キー無し・非デモでは None (スキップ)",
              llm_detect.get_client_from_env() is None)
        check("env: デモではモックになる",
              isinstance(llm_detect.get_client_from_env(demo=True),
                         llm_detect.MockLLMClient))
        os.environ["LLM_DETECT"] = "mock"
        check("env: LLM_DETECT=mock でモック",
              isinstance(llm_detect.get_client_from_env(),
                         llm_detect.MockLLMClient))
        os.environ["LLM_DETECT"] = "off"
        check("env: LLM_DETECT=off で無効化",
              llm_detect.get_client_from_env() is None)
        os.environ.pop("LLM_DETECT")
        os.environ["GEMINI_API_KEY"] = "dummy"
        check("env: GEMINI_API_KEY があれば GeminiClient",
              isinstance(llm_detect.get_client_from_env(),
                         llm_detect.GeminiClient))
    finally:
        os.environ.clear()
        os.environ.update(env)


def _write_vtt(text):
    f = tempfile.NamedTemporaryFile(
        "w", suffix=".vtt", delete=False, encoding="utf-8")
    f.write(text)
    f.close()
    return Path(f.name)


def test_policy_candidates():
    cues = parse_transcript(_write_vtt(VTT))
    result = build_result(cues)
    check("policy: 登壇者推定は紹介パターンから登壇者 (index 1)",
          result.get("presenter_guess") == 1, str(result.get("presenter_guess")))
    cands = edit_mod._policy_candidates(result, cues, [1], 3.0, 20.0)
    by_src = {c["source"]: c for c in cands}
    check("policy: 運営の区間が source=ops の候補になる",
          "ops" in by_src and by_src["ops"]["start"] == 10.0
          and by_src["ops"]["end"] == 13.0, str(cands))
    check("policy: 参加者は source=other の候補になる",
          "other" in by_src and by_src["other"]["start"] == 13.0, str(cands))
    check("policy: 候補に reason が付く",
          all(c["reason"] for c in cands))
    check("policy: 登壇者が未確定なら候補は出ない",
          edit_mod._policy_candidates(result, cues, [], 0.0, 20.0) == [])


def _make_video(work: Path):
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error",
         "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=20",
         "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=20",
         "-c:v", "libx264", "-crf", "23", "-preset", "veryfast",
         "-pix_fmt", "yuv420p", "-c:a", "aac", str(work / "plain.mp4")],
        check=True)


def test_compute_plan_integration():
    work = Path(tempfile.mkdtemp())
    _make_video(work)
    vtt = _write_vtt(VTT)
    thumb = BASE / "test" / "thumb.png"
    cfg = {"intro_sec": 2, "outro_sec": 2, "dissolve": 0.5}

    plan = edit_mod.compute_plan(work / "plain.mp4", cfg, transcript_path=vtt,
                                 thumb=thumb,
                                 llm_client=llm_detect.MockLLMClient())
    srcs = {c["source"] for c in plan["silence"]["candidates"]}
    check("plan: ops / other / phrase の候補が最初から入る (llmと重複排除)",
          {"ops", "other", "phrase"} <= srcs, str(srcs))
    check("plan: 境界判定でおしり (トラブル発話) が終了点の外に出る",
          plan["end"] == 16.0 and plan["end_source"] == "llm-boundary"
          and plan["boundary"]["end"]["applied"] is True,
          str(plan["boundary"]))
    check("plan: 境界判定の開始点は本題宣言の頭",
          plan["trim_start"] == 3.0
          and plan["boundary"]["start"]["applied"] is True,
          str(plan["boundary"]))
    check("plan: llm_detection が ok で件数つき",
          plan["llm_detection"]["status"] == "ok"
          and plan["llm_detection"]["count"] >= 1, str(plan["llm_detection"]))
    check("plan: 保持は登壇者の発表区間のみ",
          plan["silence"]["keeps"] == [[3.0, 10.0]], str(plan["silence"]["keeps"]))
    check("plan: 想定尺は保持7秒ベース (2+7+2-1.0=10.0)",
          plan["expected_duration"] == 10.0, str(plan["expected_duration"]))
    check("plan: keep_policy が記録される",
          plan["keep_policy"] == {"keep_presenters_only": True, "applied": True},
          str(plan["keep_policy"]))

    # 候補を無効化すると保持に戻る (エディタのタップ切替 = disabled_cuts)
    cfg2 = {**cfg, "disabled_cuts": [[10, 13], [16, 20]]}
    plan2 = edit_mod.compute_plan(work / "plain.mp4", cfg2, transcript_path=vtt,
                                  thumb=thumb,
                                  llm_client=llm_detect.MockLLMClient())
    dis = {c["source"] for c in plan2["silence"]["candidates"] if not c["enabled"]}
    check("plan: disabled_cuts で ops と phrase の候補が無効化される",
          {"ops", "phrase"} <= dis, str(plan2["silence"]["candidates"]))
    check("plan: 無効化した区間は保持に戻る (境界の外は戻らない)",
          plan2["silence"]["keeps"] == [[3.0, 13.0]],
          str(plan2["silence"]["keeps"]))

    # ポリシー無効化フラグ
    cfg3 = {**cfg, "keep_presenters_only": False}
    plan3 = edit_mod.compute_plan(work / "plain.mp4", cfg3, transcript_path=vtt,
                                  thumb=thumb)
    srcs3 = {c["source"] for c in plan3["silence"]["candidates"]}
    check("plan: keep_presenters_only=False でポリシー候補は出ない",
          not ({"ops", "other"} & srcs3), str(srcs3))
    check("plan: クライアント未指定なら llm_detection は skipped",
          plan3["llm_detection"]["status"] == "skipped",
          str(plan3["llm_detection"]))
    check("plan: LLMなしでもフレーズ検出は走る",
          "phrase" in srcs3
          and plan3["silence"]["keeps"] == [[3.0, 10.0], [13.0, 16.0]],
          str(plan3["silence"]["keeps"]))

    # LLMが失敗しても plan は作れる
    class BrokenClient:
        name = "broken"

        def detect_window(self, cues):
            raise RuntimeError("API down")

    plan4 = edit_mod.compute_plan(work / "plain.mp4", cfg, transcript_path=vtt,
                                  thumb=thumb, llm_client=BrokenClient())
    check("plan: LLM失敗時は status=failed で plan は作られる",
          plan4["llm_detection"]["status"] == "failed"
          and "API down" in plan4["llm_detection"]["detail"],
          str(plan4["llm_detection"]))


def test_partial_window_failure():
    # 3窓に分かれる transcript で、窓2だけがタイムアウトするケース。
    # 失敗した窓はスキップされ、成功した窓の候補は活きること。
    cues = []
    for i in range(200):
        cues.append({"start": i * 12.0, "end": i * 12.0 + 5.0,
                     "speaker": "登壇者", "text": "発表の内容です。"})
    cues[10]["text"] = "聞こえますか。"    # 窓1のトラブル発話
    cues[150]["text"] = "聞こえますか。"   # 窓3のトラブル発話

    class FlakyClient(llm_detect.MockLLMClient):
        name = "flaky"

        def __init__(self):
            self.windows = 0
            self.lock = threading.Lock()

        def detect_window(self, w):
            with self.lock:
                self.windows += 1
            # 窓3 (先頭キュー index 90) だけ決定的に失敗させる
            # (RuntimeError はリトライ対象外。リトライは別テストで検証)
            if w and w[0]["index"] == 90:
                raise RuntimeError("window down")
            return super().detect_window(w)

    client = FlakyClient()
    stats = {}
    found = llm_detect.detect_ranges(cues, client, window_sec=600,
                                     overlap_sec=60, stats=stats)
    check("partial: 一部窓の失敗でも detect_ranges は例外を投げない",
          client.windows >= 3, f"windows={client.windows}")
    check("partial: stats に窓の成否が記録される",
          stats.get("windows_total", 0) >= 3
          and stats.get("windows_failed") == 1
          and stats.get("partial") is True, str(stats))
    trouble = [c for c in found if c["kind"] == "trouble"]
    check("partial: 成功した窓 (1と3) の候補は活きる",
          len(trouble) == 2, str(trouble))

    # 全窓失敗なら従来通り例外が伝播する
    class AllBrokenClient:
        name = "all-broken"

        def detect_window(self, w):
            raise RuntimeError("API down")

    raised = False
    try:
        llm_detect.detect_ranges(cues, AllBrokenClient(),
                                 window_sec=600, overlap_sec=60)
    except RuntimeError:
        raised = True
    check("partial: 全窓失敗なら例外が伝播する", raised)

    # plan 側: 部分失敗でも status=ok で、detail に「N窓中M窓成功」が残る
    work = Path(tempfile.mkdtemp())
    _make_video(work)
    lines = ["WEBVTT", ""]
    for i in range(200):
        s, e = i * 12.0, i * 12.0 + 5.0

        def ts(sec):
            return (f"{int(sec // 3600):02d}:{int(sec // 60) % 60:02d}:"
                    f"{sec % 60:06.3f}")

        lines += [str(i + 1), f"{ts(s)} --> {ts(e)}",
                  f"登壇者: 発表の内容です。", ""]
    long_vtt = _write_vtt("\n".join(lines))
    plan = edit_mod.compute_plan(
        work / "plain.mp4", {"intro_sec": 2, "outro_sec": 2, "dissolve": 0.5},
        transcript_path=long_vtt, thumb=BASE / "test" / "thumb.png",
        llm_client=FlakyClient())
    det = plan["llm_detection"]
    check("partial: plan の llm_detection は ok のまま",
          det["status"] == "ok", str(det))
    check("partial: plan の detail に窓の成功数が残る",
          "窓中" in det.get("detail", "") and "窓成功" in det.get("detail", ""),
          str(det))



def test_phrase_detection():
    cues = [
        {"start": 0.0, "end": 3.0, "speaker": "登壇者",
         "text": "画面見えてますか。"},
        {"start": 3.0, "end": 6.0, "speaker": "登壇者",
         "text": "ちょっとお待ちください。"},
        {"start": 6.0, "end": 9.0, "speaker": "運営",
         "text": "質問はチャットに書いてください。"},
        {"start": 9.0, "end": 15.0, "speaker": "登壇者",
         "text": "次回は評価手法の詳細について話します。"},
        {"start": 15.0, "end": 21.0, "speaker": "登壇者",
         "text": "本日はRAGの評価について話します。"},
    ]
    found = llm_detect.detect_phrases(cues)
    by_start = {c["start"]: c for c in found}
    check("phrase: 画面確認が trouble 候補になる",
          by_start.get(0.0, {}).get("kind") == "trouble"
          and by_start[0.0]["source"] == "phrase", str(found))
    check("phrase: 待機フレーズも trouble 候補に含まれる (隣接マージ)",
          by_start.get(0.0, {}).get("end") == 6.0, str(found))
    check("phrase: チャット指示が logistics 候補になる",
          by_start.get(6.0, {}).get("kind") == "logistics", str(found))
    check("phrase: 本題の発話 (次回は〜について) は候補にならない",
          9.0 not in by_start and 15.0 not in by_start, str(found))

    # LLM候補と重なるフレーズ候補は重複排除される
    llm = [{"start": 0.0, "end": 3.0, "kind": "trouble", "source": "llm",
            "reason": "画面確認", "confidence": 0.8}]
    merged = llm_detect.merge_candidates(found + llm)
    at0 = [c for c in merged if c["start"] == 0.0]
    check("phrase: LLM候補との重複は1つにまとまる",
          len(at0) == 1 and at0[0]["source"] == "phrase", str(merged))


def test_boundary_mock():
    cues = [
        {"start": 0.0, "end": 5.0, "speaker": "運営",
         "text": "それでは本日の登壇者をご紹介します。"},
        {"start": 5.0, "end": 8.0, "speaker": "登壇者",
         "text": "よろしくお願いします。"},
        {"start": 8.0, "end": 11.0, "speaker": "登壇者",
         "text": "画面見えてますか。"},
        {"start": 11.0, "end": 16.0, "speaker": "登壇者",
         "text": "○○大学の山田と申します。"},
        {"start": 16.0, "end": 24.0, "speaker": "登壇者",
         "text": "本日はRAGの評価について話します。"},
        {"start": 24.0, "end": 60.0, "speaker": "登壇者",
         "text": "まず評価指標の定義から説明します。"},
        {"start": 60.0, "end": 66.0, "speaker": "参加者A",
         "text": "すみません、質問があります。指標の閾値はどう決めますか。"},
        {"start": 66.0, "end": 80.0, "speaker": "登壇者",
         "text": "閾値は検証データの分布から決めます。"},
        {"start": 80.0, "end": 85.0, "speaker": "運営",
         "text": "次回のご案内です。connpassをご覧ください。"},
        {"start": 85.0, "end": 88.0, "speaker": "登壇者",
         "text": "ありがとうございました。"},
    ]
    bounds = llm_detect.detect_boundaries(
        cues, llm_detect.MockLLMClient(), presenter_names=["登壇者"],
        hint_start=5.0, hint_end=88.0, retry_backoff=0)
    check("boundary: あたまは挨拶・確認・自己紹介を過ぎた本題宣言",
          bounds["start"] is not None and bounds["start"]["start"] == 16.0,
          str(bounds))
    check("boundary: おしりは質疑応答の最後の回答まで (締め・案内は外)",
          bounds["end"] is not None and bounds["end"]["end"] == 80.0,
          str(bounds))


def test_parallel_and_retry():
    # 4窓に分かれる transcript。バリアで「並列に呼ばれている」ことを検証し、
    # 各窓の初回はタイムアウト/429で失敗させてリトライで直ることも見る
    cues = []
    for i in range(200):
        cues.append({"start": i * 12.0, "end": i * 12.0 + 5.0,
                     "speaker": "登壇者", "text": "発表の内容です。"})
    cues[10]["text"] = "聞こえますか。"

    class RetryClient(llm_detect.MockLLMClient):
        name = "retry"

        def __init__(self):
            self.attempts = {}
            self.lock = threading.Lock()
            self.barrier = threading.Barrier(4)
            self.arrivals = 0

        def detect_window(self, w):
            key = w[0]["index"]
            with self.lock:
                self.attempts[key] = self.attempts.get(key, 0) + 1
                n = self.attempts[key]
            if n == 1:
                # 最初の4窓が同時に走っていないとバリアで詰まる (並列の検証)。
                # 5窓目はワーカーが空いてから走るのでバリア対象外
                with self.lock:
                    self.arrivals += 1
                    arrival = self.arrivals
                if arrival <= 4:
                    self.barrier.wait(timeout=10)
                if key % 2 == 0:
                    raise TimeoutError("read timeout")
                raise urllib.error.HTTPError(
                    "https://example.invalid", 429, "Too Many Requests",
                    None, None)
            return super().detect_window(w)

    client = RetryClient()
    stats = {}
    found = llm_detect.detect_ranges(cues, client, window_sec=600,
                                     overlap_sec=60, stats=stats,
                                     max_workers=4, retry_backoff=0)
    check("parallel: 窓が並列に呼ばれ、全窓がリトライで成功する",
          stats.get("windows_failed") == 0
          and stats.get("windows_ok") == stats.get("windows_total")
          and stats.get("window_retries", 0) >= 4, str(stats))
    check("parallel: リトライ後も候補が取れる",
          any(c["kind"] == "trouble" and c["start"] == 120.0
              for c in found), str(found))

    # リトライ対象外のエラーは再試行しない
    class NoRetryClient(llm_detect.MockLLMClient):
        name = "no-retry"

        def __init__(self):
            self.calls = 0
            self.lock = threading.Lock()

        def detect_window(self, w):
            with self.lock:
                self.calls += 1
            raise ValueError("bad request")

    client2 = NoRetryClient()
    raised = False
    try:
        llm_detect.detect_ranges(cues[:10], client2, retry_backoff=0)
    except ValueError:
        raised = True
    check("retry: 対象外エラーは再試行せず伝播する",
          raised and client2.calls == 1, f"calls={client2.calls}")


def test_gemini_boundary_fake_http():
    captured = {}

    class FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            payload = {"candidates": [{"content": {"parts": [{"text": json.dumps(
                {"cue": 2, "reason": "本題宣言", "confidence": 0.9})} ]}}]}
            return json.dumps(payload).encode("utf-8")

    def fake_urlopen(req, timeout=None):
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return FakeResp()

    orig = urllib.request.urlopen
    urllib.request.urlopen = fake_urlopen
    try:
        client = llm_detect.GeminiClient(api_key="test-key", model="gemini-test")
        cues = [
            {"start": 0.0, "end": 3.0, "speaker": "運営", "text": "ご紹介します。"},
            {"start": 3.0, "end": 6.0, "speaker": "登壇者",
             "text": "画面見えてますか。"},
            {"start": 6.0, "end": 12.0, "speaker": "登壇者",
             "text": "本日はRAGの評価について話します。"},
        ]
        bounds = llm_detect.detect_boundaries(
            cues, client, presenter_names=["登壇者"], retry_backoff=0)
    finally:
        urllib.request.urlopen = orig
    prompt = captured["body"]["contents"][0]["parts"][0]["text"]
    check("gemini-boundary: 境界キューが検証を通って返る",
          bounds["start"] is not None and bounds["start"]["start"] == 6.0,
          str(bounds))
    check("gemini-boundary: プロンプトに原則と具体例が入る",
          "画面見えてますか" in prompt and "本題" in prompt, prompt[:200])
    gen = captured["body"]["generationConfig"]
    check("gemini-boundary: structured output (オブジェクト) を使う",
          gen.get("responseSchema", {}).get("type") == "OBJECT")
    check("gemini-boundary: 出力上限を絞って長考タイムアウトを抑える",
          gen.get("maxOutputTokens") == 2048, str(gen.get("maxOutputTokens")))


def test_boundary_degraded_retry():
    # 通常形 (長いテキスト) ではタイムアウトし、軽量形でだけ通るクライアント。
    # あたま判定が同じ形のリトライで尽きても、軽量形で回収できることを見る
    cues = [
        {"start": 0.0, "end": 5.0, "speaker": "運営",
         "text": "ご紹介します。" + "あ" * 300},
        {"start": 5.0, "end": 8.0, "speaker": "登壇者",
         "text": "よろしくお願いします。" + "い" * 300},
        {"start": 8.0, "end": 16.0, "speaker": "登壇者",
         "text": "本日はRAGの評価について話します。" + "う" * 300},
        {"start": 16.0, "end": 80.0, "speaker": "登壇者",
         "text": "まず評価指標の定義から説明します。" + "え" * 300},
        {"start": 80.0, "end": 85.0, "speaker": "登壇者",
         "text": "ありがとうございました。"},
    ]

    class FlakyHeadClient(llm_detect.MockLLMClient):
        name = "flaky-head"

        def detect_boundary(self, cs, side, presenter_names=None):
            if side == "head" and any(len(c.get("text") or "") > 160
                                      for c in cs):
                raise TimeoutError("read timeout")
            return super().detect_boundary(cs, side, presenter_names)

    stats = {}
    bounds = llm_detect.detect_boundaries(
        cues, FlakyHeadClient(), presenter_names=["登壇者"],
        hint_start=5.0, hint_end=85.0, retry_backoff=0, stats=stats)
    check("boundary-degraded: あたまは軽量形で回収できる",
          bounds["start"] is not None and bounds["start"]["start"] == 8.0,
          str(bounds))
    check("boundary-degraded: 軽量形を使ったことが stats に残る",
          stats.get("degraded") == ["head"], str(stats))


def test_json_tolerance_and_retry():
    # 回帰防止: おしり境界判定の応答が JSON として解釈できず即失敗し、
    # 終了点が録画末尾のままになった (2026-12-21 実素材)。
    # 寛容パース (混入・途中切れの修復・cue救済) と、解釈失敗の
    # リトライ対象化を確認する。
    ex = llm_detect._extract_json_object
    check("json: コードフェンス混入",
          ex('```json\n{"cue": 3, "reason": "本題", "confidence": 0.9}\n```')
          ["cue"] == 3)
    check("json: 前後の説明文混入",
          ex('判定結果です。{"cue": 4, "reason": "x"} 以上です。')["cue"] == 4)
    check("json: reason の途中で切れた応答を修復",
          ex('{"cue": 5, "reason": "質疑応答の最後の回答が含まれるため、こ')
          ["cue"] == 5)
    check("json: cue 直後で切れた応答を修復",
          ex('{"cue": 6, "reason":')["cue"] == 6)
    check("json: 修復不能でも cue だけ救済",
          ex('{"cue": 7, "reason": "引用符"が壊れた", "confidence": 0.8}')
          ["cue"] == 7)
    raised = False
    try:
        ex("判定できませんでした")
    except llm_detect.LLMResponseError:
        raised = True
    check("json: 解釈不能は LLMResponseError (リトライ対象)",
          raised and llm_detect._is_retryable(
              llm_detect.LLMResponseError("x")))
    arr = llm_detect._extract_json_array(
        '[{"start_cue": 1, "end_cue": 2, "kind": "trouble",'
        ' "reason": "確認", "confidence": 0.9}, {"start_cue": 3,')
    check("json: 配列の途中切れでも完全な要素は残る",
          len(arr) >= 1 and arr[0]["start_cue"] == 1, str(arr))

    # 境界判定: 初回だけ JSON 解釈失敗 → リトライで回復する
    cues = [
        {"start": 0.0, "end": 5.0, "speaker": "運営",
         "text": "ご紹介します。"},
        {"start": 5.0, "end": 16.0, "speaker": "登壇者",
         "text": "本日はRAGの評価について話します。"},
        {"start": 16.0, "end": 80.0, "speaker": "登壇者",
         "text": "まず評価指標の定義から説明します。"},
        {"start": 80.0, "end": 85.0, "speaker": "登壇者",
         "text": "ありがとうございました。"},
    ]

    class GarbledTailClient(llm_detect.MockLLMClient):
        name = "garbled-tail"

        def __init__(self):
            self.tail_calls = 0
            self.lock = threading.Lock()

        def detect_boundary(self, cs, side, presenter_names=None):
            if side == "tail":
                with self.lock:
                    self.tail_calls += 1
                    n = self.tail_calls
                if n == 1:
                    raise llm_detect.LLMResponseError(
                        "Gemini API の応答を JSON オブジェクトとして"
                        "解釈できませんでした")
            return super().detect_boundary(cs, side, presenter_names)

    client = GarbledTailClient()
    stats = {}
    bounds = llm_detect.detect_boundaries(
        cues, client, presenter_names=["登壇者"],
        hint_start=5.0, hint_end=85.0, retry_backoff=0, stats=stats)
    check("boundary-retry: JSON解釈失敗はリトライで回復する",
          bounds["end"] is not None and client.tail_calls == 2
          and stats.get("tail_ok") is True,
          f"bounds={bounds} calls={client.tail_calls} stats={stats}")


def test_prompt_design():
    t = llm_detect.USER_TEMPLATE
    check("prompt: 具体例が明記されている",
          all(w in t for w in ("画面見えてますか", "ちょっとお待ちください",
                               "チャットに書いてください", "休憩します")))
    check("prompt: trouble/logistics は短くても拾う bias",
          "短い発話でも積極的に拾う" in t)
    check("prompt: 質疑応答の中身は候補にしない",
          "質疑応答の中身" in t and "候補にしない" in t)
    check("prompt: logistics が分類にある", "logistics" in llm_detect.KINDS)


def main():
    test_mock_detection()
    test_mock_fumbling()
    test_windowing_and_merge()
    test_gemini_client_with_fake_http()
    test_env_client_selection()
    test_policy_candidates()
    test_compute_plan_integration()
    test_partial_window_failure()
    test_phrase_detection()
    test_boundary_mock()
    test_parallel_and_retry()
    test_gemini_boundary_fake_http()
    test_boundary_degraded_retry()
    test_json_tolerance_and_retry()
    test_prompt_design()
    if FAILED:
        print(f"\nAI DETECT TEST FAILED: {FAILED}")
        return 1
    print("\nAI DETECT TEST OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
