#!/usr/bin/env python3
"""デコード距離 (ffmpeg 6.x の無界キュー対策) の構造回帰テスト。

背景: ffmpeg 6.x の CLI は、xfade を含むグラフで2番目の区間の先頭
フレームが到着するまでデコーダを止めず、デコード済みフレームを
無界キューに溜め続ける。溜まる量はデコード距離 (先行区間の長さ +
区間間のギャップ) に比例し、1080p25 で約78MB/秒〜。LLM カット由来の
スリバー区間 (1.2秒未満) が長い登壇者区間に合体した plan で、距離が
数分級になり Colab (ffmpeg 6.1.1) のメモリを使い切って SIGKILL
された (2026-12-06)。

このテストは実描画をモックし、_build_main_cut_smart / _build_unified
が _render_chain2 へ渡す (inputs, segments, ds) を捕捉して、全 atom の
デコード距離が _DECODE_DISTANCE_MAX 以内であること、および trans
atom が区間ごとに入力を分けていることを構造的に検証する。
実行: python3 test/test_decode_distance.py
"""
import importlib.util
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("edit", ROOT / "edit.py")
edit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(edit)

CAP = edit._DECODE_DISTANCE_MAX
FPS = 25.0


class Recorder:
    """_render_chain2 / _run_ffmpeg / probe を差し替えて atom を捕捉する。"""

    def __init__(self):
        self.atoms = []

    def __enter__(self):
        self._orig_chain2 = edit._render_chain2
        self._orig_run = edit._run_ffmpeg
        self._orig_probe = edit.probe
        rec = self

        def fake_chain2(inputs, segments, ds, *a, **kw):
            rec.atoms.append({
                "inputs": inputs,
                "segments": [tuple(s) for s in segments],
                "ds": list(ds or []),
            })

        edit._render_chain2 = fake_chain2
        edit._run_ffmpeg = lambda *a, **kw: None
        edit.probe = lambda p: {"format": {"duration": 1.0}, "streams": []}
        return self

    def __exit__(self, *exc):
        edit._render_chain2 = self._orig_chain2
        edit._run_ffmpeg = self._orig_run
        edit.probe = self._orig_probe
        return False


def atom_distance(atom):
    """atom のデコード距離: xfade がある場合、2番目以降の区間の
    その入力内での開始位置 (ローカル時刻) の最大値。concat や
    単独区間の atom は 0 (出力が止まらないため溜まらない)。"""
    if not atom["ds"] or len(atom["segments"]) < 2:
        return 0.0
    return max(seg[1] for seg in atom["segments"][1:])


def check_atoms(atoms, label):
    assert atoms, f"{label}: atom が生成されていない"
    for i, atom in enumerate(atoms):
        # 空・逆転した区間は trim が0フレームになり ffmpeg が
        # "Could not open encoder before EOF" で落ちる (2026-12-21)
        for seg in atom["segments"]:
            assert seg[2] - seg[1] > 0, (
                f"{label}: atom {i} に空・逆転した区間がある: {seg}")
        d = atom_distance(atom)
        assert d <= CAP + 1e-6, (
            f"{label}: atom {i} のデコード距離 {d:.2f}s が上限 "
            f"{CAP}s を超過 (segments={atom['segments']})")
    print(f"OK   {label}: {len(atoms)} atoms, "
          f"max distance {max(atom_distance(a) for a in atoms):.2f}s")


def check_bodies(keeps, dissolve, label):
    joins, _ = edit._join_plan(keeps, dissolve, FPS)
    db = [0.0] + [d for d, _ in joins] + [0.0]
    frame = 1.0 / FPS
    min_body = edit._min_body(FPS)
    for i, (a, b) in enumerate(keeps):
        body = (b - a) - db[i] - db[i + 1]
        assert body > 0, f"{label}: 区間 {i} の本体が {body:.3f}s"
        if (b - a) >= min_body + 2 * frame:
            assert body >= min_body - 1e-9, (
                f"{label}: 区間 {i} (長さ {b - a:.2f}s) の本体 "
                f"{body:.3f}s が下限 {min_body}s 未満")
    print(f"OK   {label}: 全区間の本体を保証")


def run_smart(keeps, dissolve=0.8):
    joins, main_len = edit._join_plan(keeps, dissolve, FPS)
    with tempfile.TemporaryDirectory() as td:
        with Recorder() as rec:
            edit._build_main_cut_smart(
                Path("/nonexistent/input.mp4"), keeps, joins,
                1920, 1080, FPS, Path(td) / "out.mkv",
                18, "fast", None, main_len, workdir=Path(td))
    return rec.atoms


def run_unified(keeps, dissolve=0.8):
    plan = {
        "video": {"path": "/nonexistent/input.mp4", "duration": 3600.0,
                  "width": 1920, "height": 1080, "fps": FPS,
                  "has_audio": True},
        "silence": {"keeps": [list(k) for k in keeps]},
        "expected_duration": 100.0,
    }
    cfg = {"dissolve": dissolve, "intro_sec": 3.0, "outro_sec": 3.0}
    with tempfile.TemporaryDirectory() as td:
        with Recorder() as rec:
            edit._build_unified(plan, ROOT / "test" / "thumb.png",
                                Path(td) / "out.mp4", cfg,
                                ["-c:v", "libx264"], None, Path(td))
    return rec.atoms


def run_main_cut(keeps, dissolve=0.8):
    """従来方式の本編カット (フォールバック経路) を Recorder で捕捉する。"""
    with tempfile.TemporaryDirectory() as td:
        with Recorder() as rec:
            edit._build_main_cut(
                Path("/nonexistent/input.mp4"), keeps,
                1920, 1080, FPS, Path(td) / "out.mp4",
                18, "fast", None, 300.0, dissolve=dissolve,
                workdir=Path(td))
    return rec.atoms


def trans_atoms(atoms):
    """2区間 + xfade の atom (= つなぎ目断片) だけを返す。"""
    return [a for a in atoms if a["ds"] and len(a["segments"]) == 2]


def main():
    # --- _join_plan の本体保証 ---
    check_bodies([(0, 120), (120.4, 120.9), (121.3, 300)], 0.8,
                 "join_plan: 長い区間 + 0.5sスリバー")
    check_bodies([(0, 46.2), (46.6, 47.0), (47.4, 120)], 0.8,
                 "join_plan: 0.38sスリバー")
    check_bodies([(0, 0.6), (1.0, 50), (55, 90)], 0.8,
                 "join_plan: 先頭スリバー")
    check_bodies([(0, 10), (12, 30), (35, 60)], 0.8,
                 "join_plan: 通常ケース")

    # --- 本編カット (smart): スリバーが長い区間に合体しないこと ---
    keeps = [(0, 120), (120.4, 120.9), (121.3, 300)]
    check_atoms(run_smart(keeps), "smart: 長い区間 + スリバー")

    # --- 本編カット (smart): 長いギャップの trans が入力分割される ---
    keeps = [(0, 30), (400, 430), (460, 520)]
    atoms = run_smart(keeps)
    check_atoms(atoms, "smart: 370sギャップ")
    tr = trans_atoms(atoms)
    assert tr, "smart: trans atom が無い"
    for a in tr:
        assert len(a["inputs"]) == 2, (
            f"smart: trans atom の入力が分割されていない: {a['inputs']}")
    print(f"OK   smart: trans atom {len(tr)} 件すべて入力分割")

    # --- 統合方式: スリバー + 長い区間 ---
    keeps = [(0, 120), (120.4, 120.9), (121.3, 300)]
    check_atoms(run_unified(keeps), "unified: 長い区間 + スリバー")

    # --- 統合方式: 長いギャップの trans が入力分割される ---
    keeps = [(0, 30), (400, 430), (460, 520)]
    atoms = run_unified(keeps)
    check_atoms(atoms, "unified: 370sギャップ")
    tr = trans_atoms(atoms)
    assert tr, "unified: trans atom が無い"
    for a in tr:
        # 素材↔本編のつなぎ目も含め、2区間の atom は区間ごとに入力が
        # 分かれていること (同一入力の共有はデコード距離を生む)
        assert len(a["inputs"]) == 2, (
            f"unified: trans atom の入力が分割されていない: {a['inputs']}")
    print(f"OK   unified: trans atom {len(tr)} 件すべて入力分割")

    # --- 空・極短の保持区間 (2026-12-21 実素材の回帰) ---
    # 候補境界の近接で生じた数ms級スリバーや、plan の丸めで長さ0に
    # なった区間が混ざると、atom の区間が空になって ffmpeg が
    # "Could not open encoder before EOF" で落ちた。あわせて端の
    # 保持区間がディゾルブより短いと統合方式が使えず従来方式に
    # フォールバックしていた。どちらも落ちずに描けることを見る。
    dirty = [(0.0, 0.5), (10.0, 60.0), (60.2, 60.21), (61.0, 61.0),
             (62.0, 120.0), (130.0, 130.3)]
    clean = edit._sanitize_keeps(dirty, FPS)
    assert clean == [(0.0, 0.5), (10.0, 60.0), (62.0, 120.0),
                     (130.0, 130.3)], clean
    print("OK   sanitize: 空・極短区間を除外し端の短区間は残す")
    assert edit._sanitize_keeps([(5.0, 5.0), (9.0, 8.0)], FPS) == []
    assert edit._sanitize_keeps([(0.0, 0.05), (10.0, 10.08)], FPS) == \
        [(10.0, 10.08)]
    assert edit._sanitize_keeps([(0.0, 10.0), (9.0, 20.0)], FPS) == \
        [(0.0, 20.0)]
    print("OK   sanitize: 全滅時は最長1区間、重なりは併合")

    # 統合方式: 端がディゾルブより短くてもフォールバックせず描ける
    check_atoms(run_unified(dirty),
                "unified: 端の短区間 + 極短・空区間")
    # 従来方式 (フォールバック先) でも極短・空区間で落ちない
    check_atoms(run_main_cut(dirty),
                "legacy main-cut: 端の短区間 + 極短・空区間")
    # 保持区間1個だけ・ディゾルブより短い場合も統合方式で描ける
    check_atoms(run_unified([(10.0, 10.5)]),
                "unified: 短い保持区間1個だけ")

    # _render_chain2 自体も空区間を落として描く (最後の防御)
    captured = {}
    orig_run = edit._run_ffmpeg
    edit._run_ffmpeg = lambda cmd, *a, **kw: captured.update(cmd=cmd)
    try:
        edit._render_chain2(
            [{"kind": "file", "path": Path("/nonexistent/input.mp4"),
              "audio": True, "seek": 0.0}],
            [(0, 0.0, 10.0), (0, 10.0, 10.0), (0, 20.0, 30.0)],
            [0.8, 0.8], 320, 180, FPS, Path("/tmp/out.mp4"),
            ["-c:v", "libx264"], None, 19.2)
    finally:
        edit._run_ffmpeg = orig_run
    fc = captured["cmd"][captured["cmd"].index("-filter_complex") + 1]
    assert "[v1]" in fc and "[v2]" not in fc, fc
    print("OK   chain2: 空区間を落として残りを xfade 接続")

    print("DECODE-DISTANCE OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
