# -*- coding: utf-8 -*-
"""v5.2 本地单测（全部 mock，不发网络/不真推）：python test_v52_local.py"""
import os
import sys
import json
import time
import shutil
import tempfile

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE)
import v5_radar as V

TMP = tempfile.mkdtemp(prefix="v52test_")
V.STATE_FILE = os.path.join(TMP, "v4_seen.json")
V.STATUS_FILE = os.path.join(TMP, "v4_radar_status.json")
V.LOG_FILE = os.path.join(TMP, "v4_push_log.jsonl")
V.FOLLOW_LOG = os.path.join(TMP, "v5_follow.jsonl")
V.SHADOW_LOG = os.path.join(TMP, "v5_shadow.jsonl")
V.SHADOW_FOLLOW = os.path.join(TMP, "v5_shadow_follow.jsonl")
V.SELF_MCAP5_FILE = os.path.join(TMP, "self_mcap5.jsonl")
V.SELF_GRAD_FILE = os.path.join(TMP, "self_grad.jsonl")

T0 = time.time()
CLOCK = {"t": T0}
_real_time = time.time


class FakeTime:
    @staticmethod
    def time():
        return CLOCK["t"]

    @staticmethod
    def sleep(x):
        pass


V.time = FakeTime

MINT_A = "A" * 32
MINT_B = "B" * 32
MINT_C = "C" * 32
CALLS = {"push": 0, "now": 0}
LAUNCHES = []


def fake_http(url, timeout=15, tries=2, quiet=False):
    if "launches/since" in url:
        return {"columns": ["mint", "created", "deployer_launches_before", "bundle_supply_share", "source"],
                "launches": LAUNCHES, "next_since": None, "more": False}
    if "/now/" in url:
        CALLS["now"] += 1
        m = url.split("/now/")[1].split(".json")[0]
        if m == MINT_A:
            if CLOCK["t"] < T0 + 100:      # 15分档
                return {"market_cap_usd": 2000, "curve_progress": 0.4,
                        "holders": {"count": 40}, "volume": {"traders": 25, "trades": 60,
                        "two_sided_volume_share": 0.6, "two_sided_wallet_share": 0.5}, "flow": {"5m": {"buyers": 12, "net_usd": 120}}}
            if CLOCK["t"] < T0 + 400:      # 20分档 → 1.5x 止盈
                return {"market_cap_usd": 3000, "holders": {"count": 50},
                        "volume": {"traders": 40, "trades": 90}, "flow": {}}
            return {"market_cap_usd": 2500, "holders": {"count": 45}, "volume": {}, "flow": {}}
        if m == MINT_B:
            return {"market_cap_usd": 1600, "holders": {"count": 25},
                    "volume": {"traders": 25, "trades": 50, "two_sided_volume_share": 0.5, "two_sided_wallet_share": 0.4},
                    "flow": {"5m": {"buyers": 5, "net_usd": 10}}}
        if m == MINT_C:
            return {"market_cap_usd": 1500, "holders": {"count": 20},
                    "volume": {"traders": 5, "trades": 10, "two_sided_volume_share": 0.5, "two_sided_wallet_share": 0.4}, "flow": {}}
    if "/coin?" in url:
        return {"coins": [{"symbol": "AAA"}]}
    return None


def fake_push(title, desp, _print, lane="v5", dry=False):
    CALLS["push"] += 1
    CALLS["last_title"] = title
    CALLS["last_desp"] = desp
    return True, "mock", "ok"


V.http_get = fake_http
V.push_notify = fake_push


def make_watch():
    """40分钟内、已过 5/10 分档（快照预置），created=T0-900 让本轮正好判 15 分档。"""
    st = {"_v5": True, "since": int(T0) - 100, "watch": {}, "follow": {}, "day": V.today_cn(),
          "pushed_today": 0, "pass_today": 0, "judged_today": 0, "shadow_pass_today": 0, "conf_today": 0}
    created = int(T0 - 900)
    snaps = {
        "5": {"age_s": 300.0, "mcap": 1500, "holders": 8, "traders": 5, "v2s": 0.5, "v2w": 0.4},
        "10": {"age_s": 600.0, "mcap": 1500, "prog": 0.3, "holders": 20, "traders": 20,
               "v2s": 0.6, "v2w": 0.5, "trades": 45, "buyers5": 10, "net5": 100},
    }
    for m, dep in ((MINT_A, 5), (MINT_B, 5), (MINT_C, 5)):
        w = {"created": created, "snaps": json.loads(json.dumps(snaps)), "dep_lb": dep}
        if m == MINT_C:
            w["snaps"]["10"]["traders"] = 5   # 交易人数不足 → 本轮让粗筛当场淘汰
        else:
            w["pre_done"] = True
            w["pre"] = True
            w["pre_why"] = []
        st["watch"][m] = w
    return st


def reset(tmp):
    if os.path.exists(V.STATE_FILE):
        os.remove(V.STATE_FILE)


def run(mode_arg):
    sys.argv = ["v5_radar.py", mode_arg]
    V.main()


def test_units():
    ok, fails, m5 = V.judge_pre(MINT_A, {"dep_lb": 5}, {"mcap": 1500}, {"mcap": 1500, "holders": 20, "traders": 20, "v2s": 0.5, "v2w": 0.4})
    assert ok, fails
    ok, fails, _ = V.judge_pre(MINT_A, {"dep_lb": 5}, {"mcap": 1500}, {"mcap": 1500, "holders": 20, "traders": 5, "v2s": 0.5, "v2w": 0.4})
    assert not ok and any("交易人数" in x for x in fails)
    ok, fails, _ = V.judge_pre(MINT_A, {"dep_lb": 60}, {"mcap": 1500}, {"mcap": 1500, "holders": 20, "traders": 20, "v2s": 0.5, "v2w": 0.4})
    assert not ok and any("流水线" in x for x in fails)
    ok, fails, _ = V.judge_pre(MINT_A, {"dep_lb": 5}, {"mcap": 500}, {"mcap": 1500, "holders": 20, "traders": 20, "v2s": 0.5, "v2w": 0.4})
    assert not ok and any("第5分市值" in x for x in fails)
    ok, fails, _ = V.judge_pre(MINT_A, {"dep_lb": 5}, {"mcap": 1500}, {"mcap": 1500, "holders": 20, "traders": 20, "v2s": 0.99, "v2w": 0.4})
    assert not ok and any("对倒" in x for x in fails)
    ok, fails = V.judge_conf({"mcap": 1500, "holders": 20}, {"mcap": 2000, "holders": 40})
    assert ok, fails
    ok, fails = V.judge_conf({"mcap": 1500, "holders": 20}, {"mcap": 1400, "holders": 40})
    assert not ok and any("15分市值" in x for x in fails)
    ok, fails = V.judge_conf({"mcap": 1500, "holders": 20}, {"mcap": 1500, "holders": 25})
    assert not ok and any("15分持有人" in x for x in fails)
    print("PASS units")


def test_shadow_flow():
    reset(TMP)
    for f in (V.SHADOW_LOG, V.SHADOW_FOLLOW, V.LOG_FILE, V.FOLLOW_LOG):
        if os.path.exists(f):
            os.remove(f)
    json.dump(make_watch(), open(V.STATE_FILE, "w", encoding="utf-8"))
    CLOCK["t"] = T0
    CALLS["push"] = 0
    run("--shadow")
    # A 确认通过 → shadow 事件 + follow 记录；B/C 不通过
    lines = [json.loads(l) for l in open(V.SHADOW_LOG, encoding="utf-8")]
    confs = [x for x in lines if x["kind"] == "confirm"]
    assert len(confs) == 1 and confs[0]["mint"] == MINT_A and confs[0]["confirm"] is True, confs
    assert not os.path.exists(V.LOG_FILE), "影子模式不应写 v4_push_log"
    assert CALLS["push"] == 0, "影子模式不应调用 push_notify"
    st = json.load(open(V.STATE_FILE, encoding="utf-8"))
    assert MINT_A in st["follow"] and st["follow"][MINT_A]["mcap15"] == 2000
    # 20分档：A 市值 3000 = 1.5x → take 退出
    CLOCK["t"] = T0 + 300
    run("--shadow")
    st = json.load(open(V.STATE_FILE, encoding="utf-8"))
    ex = st["follow"][MINT_A]["exit"]
    assert ex and ex["reason"] == "take" and ex["age_s"] == 1200, ex
    exl = [json.loads(l) for l in open(V.SHADOW_LOG, encoding="utf-8") if json.loads(l)["kind"] == "exit"]
    assert exl and exl[0]["exit_reason"] == "take"
    sf = [json.loads(l) for l in open(V.SHADOW_FOLLOW, encoding="utf-8")]
    assert any(x["mint"] == MINT_A and x["follow_age_s"] == 1200 for x in sf), sf
    print("PASS shadow flow")


def test_live_flow():
    reset(TMP)
    for f in (V.SHADOW_LOG, V.SHADOW_FOLLOW, V.LOG_FILE, V.FOLLOW_LOG, V.STATUS_FILE):
        if os.path.exists(f):
            os.remove(f)
    json.dump(make_watch(), open(V.STATE_FILE, "w", encoding="utf-8"))
    CLOCK["t"] = T0
    CALLS["push"] = 0
    os.environ.pop("V5_PUSH_ENABLED", None)
    run("--live")   # 无开关 → 自动降级影子
    assert CALLS["push"] == 0, "未开 V5_PUSH_ENABLED 不应真推"
    st = json.load(open(V.STATUS_FILE, encoding="utf-8"))
    assert st["mode"] == "shadow"
    # 重置后开开关
    reset(TMP)
    for f in (V.SHADOW_LOG, V.SHADOW_FOLLOW, V.LOG_FILE, V.STATUS_FILE):
        if os.path.exists(f):
            os.remove(f)
    json.dump(make_watch(), open(V.STATE_FILE, "w", encoding="utf-8"))
    os.environ["V5_PUSH_ENABLED"] = "1"
    run("--live")
    assert CALLS["push"] == 1, "应真推 1 条"
    recs = [json.loads(l) for l in open(V.LOG_FILE, encoding="utf-8")]
    assert len(recs) == 1 and recs[0]["rules_version"] == V.VERSION and recs[0]["price_basis"] == "v5_mcap15"
    assert "退出纪律" in CALLS["last_desp"] and "-20%" in CALLS["last_desp"]
    st = json.load(open(V.STATUS_FILE, encoding="utf-8"))
    assert st["mode"] == "live" and st["paused"] is False
    os.environ.pop("V5_PUSH_ENABLED", None)
    print("PASS live flow")


def test_breaker():
    with open(V.FOLLOW_LOG, "w", encoding="utf-8") as fp:
        for i in range(50):
            fp.write(json.dumps({"mint": "X%d" % i, "follow_age_s": 3600, "mcap": 500, "mcap15": 1000, "rules_version": V.VERSION, "ts_epoch": int(T0)}) + "\n")
    b = V.evaluate_breaker("live")
    assert b["on"] is True and b["n"] == 50, b
    b2 = V.evaluate_breaker("shadow")
    assert b2["on"] is False
    print("PASS breaker")


def test_report():
    sys.path.insert(0, BASE)
    import v5_daily_report as R
    now_ep = int(time.time())
    slog = os.path.join(TMP, "rep_shadow.jsonl")
    sfol = os.path.join(TMP, "rep_shadow_follow.jsonl")
    with open(slog, "w", encoding="utf-8") as fp:
        fp.write(json.dumps({"kind": "confirm", "src": "shadow", "mint": MINT_A, "confirm": True, "ts_epoch": now_ep}) + "\n")
    with open(sfol, "w", encoding="utf-8") as fp:
        fp.write(json.dumps({"kind": "followup", "src": "shadow", "mint": MINT_A, "follow_age_s": 1200,
                             "mcap": 3000, "mcap15": 2000, "mult": 1.5, "ts_epoch": now_ep}) + "\n")
    R.SHADOW_LOG, R.SHADOW_FOLLOW = slog, sfol
    R.FOLLOW_LOG, R.PUSH_LOG = os.path.join(TMP, "none1.jsonl"), os.path.join(TMP, "none2.jsonl")
    R.STATUS_FILE, R.OUT_FILE = V.STATUS_FILE, os.path.join(TMP, "v5_daily_report.json")
    R.main()
    rep = json.load(open(R.OUT_FILE, encoding="utf-8"))
    assert rep["shadow"]["confirm_pass"] == 1 and rep["shadow"]["decided"] == 1, rep["shadow"]
    assert rep["shadow"]["take"] == 1 and abs(rep["shadow"]["avg_mult"] - 1.5) < 1e-6, rep["shadow"]
    print("PASS report", json.dumps(rep["shadow"], ensure_ascii=False))


if __name__ == "__main__":
    try:
        test_units()
        test_shadow_flow()
        test_live_flow()
        test_breaker()
        test_report()
        print("ALL PASS")
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
