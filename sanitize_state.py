"""状态回写前的疑似密钥过滤，防止 GitHub Push Protection(GH013) 挡掉整个状态提交。

只处理状态/存档文件（json / jsonl），不碰任何代码文件、不改筛选规则、不删推送记录。
原理：GitHub 会把某些长随机串误判成密钥，一旦某次提交的新增行命中，整个 push 被拒，
导致自记价、心跳、去重记录全部回写失败。这里在 git add 之前把命中的串替换成
REDACTED_BY_RADAR，保留 JSON 结构合法，其余内容原样提交。

用法：python sanitize_state.py --main   （radar.yml 回写前）
      python sanitize_state.py --fast   （push_fastcheck.yml 回写前）
"""
import json
import os
import re
import sys

BASE = os.path.dirname(os.path.abspath(__file__))

MAIN_FILES = [
    "heartbeat.json", "seen.json", "clock.json", "okx_seen.json", "watchlist.json",
    "trend_seen.json", "trend_count.json", "trend_watch.json", "trend_exited.json",
    "push_log.jsonl", "early_state.json", "early_watch.json", "early_seen.json",
    "early_count.json", "breakout_state.json", "breakout_watch.json",
    "breakout_seen.json", "breakout_count.json", "steady_state.json",
    "steady_watch.json", "steady_seen.json", "steady_count.json",
    "steady_rise_dry.jsonl", "ignition_state.json", "ignition_watch.json",
    "ignition_seen.json", "ignition_count.json", "ignition_push_log.jsonl",
    "ignition_fast_state.json", "ignition_fast_watch.json",
    "ignition_fast_heartbeat.json", "slow_grind_state.json", "slow_grind_eval.json",
    "slow_grind_seen.json", "slow_grind_count.json", "slow_grind_lookup.json",
    "slow_grind_push_log.jsonl", "cold_ticket_state.json", "cold_ticket_eval.json",
    "cold_ticket_seen.json", "cold_ticket_count.json", "cold_ticket_push_log.jsonl",
    "radar_metrics.json", "pump_state.json", "pump_seen.json", "wash_state.json",
    "wash_samples.jsonl", "observe_state.json", "observe_samples.jsonl",
    "v4_push_log.jsonl", "v4_seen.json", "v4_mcap5_snap.json", "v4_radar_status.json",
    "self_mcap5_state.json", "self_mcap5_status.json", "data_warehouse/self_mcap5.jsonl",
    "self_mcap5_p5_compare_state.json", "self_mcap5_p5_compare_status.json",
    "data_warehouse/self_mcap5_p5_compare.jsonl",
    "self_grad_state.json", "self_grad_status.json", "data_warehouse/self_grad.jsonl",
    "push_aftercheck_state.json", "data_warehouse/push_aftercheck.jsonl",
    "user_watch.json", "user_watch_log.jsonl", "user_watch_status.json",
    "user_watch_push_log.jsonl",
    "v6_state.json", "v6_status.json", "v6_log.jsonl", "v6_push_log.jsonl",
    "v6_path.jsonl",
]

FAST_FILES = [
    "push_fastcheck_state.json", "data_warehouse/push_fastcheck.jsonl",
]

# 命中即替换为占位符；正则只描述格式，不包含任何真实凭据
PATTERNS = [
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"github_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"sk[-_](?:live|test|proj)?[-_]?[A-Za-z0-9_-]{20,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"AIza[0-9A-Za-z_-]{30,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"SCT[A-Za-z0-9]{20,}"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]{20,}"),
    re.compile(r"(?i)(?:x-api-key|api[_-]?key|sendkey|access[_-]?token|auth[_-]?token)"
               r"([\"'\s:=]{1,6})[A-Za-z0-9._-]{16,}"),
]
PLACEHOLDER = "REDACTED_BY_RADAR"


def clean_line(line):
    out = line
    hit = 0
    for p in PATTERNS:
        out, n = p.subn(PLACEHOLDER, out)
        hit += n
    return out, hit


def keep_valid_json(raw, is_jsonl):
    """确认清理后仍是合法 JSON；不合法则整行丢弃（仅 jsonl），避免写坏状态文件。"""
    try:
        json.loads(raw)
        return raw
    except Exception:
        if is_jsonl:
            return None
        return raw


def main():
    mode = "--fast" if "--fast" in sys.argv else "--main"
    files = FAST_FILES if mode == "--fast" else MAIN_FILES
    touched = 0
    dropped = 0
    for rel in files:
        path = os.path.join(BASE, rel)
        if not os.path.exists(path):
            continue
        try:
            raw = open(path, encoding="utf-8").read()
        except Exception as e:
            print("[sanitize] 读失败 %s: %s" % (rel, str(e)[:80]), flush=True)
            continue
        is_jsonl = rel.endswith(".jsonl")
        lines = raw.splitlines(keepends=True)
        new_lines = []
        hit_count = 0
        for ln in lines:
            cleaned, n = clean_line(ln)
            hit_count += n
            if n:
                checked = keep_valid_json(cleaned.rstrip("\r\n"), is_jsonl)
                if checked is None:
                    dropped += 1
                    continue
                cleaned = checked + ("\n" if ln.endswith("\n") else "")
            new_lines.append(cleaned)
        if hit_count:
            open(path, "w", encoding="utf-8", newline="").write("".join(new_lines))
            touched += 1
            print("[sanitize] %s 脱敏 %d 处" % (rel, hit_count), flush=True)
    print("[sanitize][%s] 检查 %d 个文件，脱敏 %d 个，丢弃坏行 %d 行" % (
        mode, len(files), touched, dropped), flush=True)


if __name__ == "__main__":
    main()
