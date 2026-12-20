# -*- coding: utf-8 -*-
"""
新币雷达 V2.2 · 蹲新池版（云端·反刷量+链上核验）
============================================

V2.2 变更（2026-12-20 二次教训）：V2.1 首日推5币4归零后追查发现——免费聚合器
看不到 LP 锁仓/貔貅/黑名单，而这些链上数据能事前挡掉撤池盘。
推送前加链上安全核验：BSC 走 GoPlus，Solana 走 Rugcheck，
命中 LP 未锁/貔貅/黑名单/可增发/高税/高度控盘 → 拦截；查不到也拦截（宁缺毋滥）。
目标：挡掉撤池盘/貔貅盘/黑名单盘，大幅降低垃圾率（无法根治，币会不会涨无人能预测）。

V2.1 变更：首日推5币4归零，全是打金工作室批量狗盘。
新增反刷量硬过滤：靓号地址/同名多池/卖单硬门槛/流动性FDV门槛/卖压过滤。
宁可不推，也不推垃圾。

和旧版（追涨热度榜）的根本区别：
  旧版：从 DexScreener「热度提升榜」拉币 —— 涨起来才上榜，推给你时已经涨完了。
  新版：从 GeckoTerminal「新池流」拉币 —— 建池几十秒内就抓到，
        只挑「刚建池 + 有真实买盘在进 + 还没暴涨 + 流动性够」的币推给你，
        让你赶在启动早期自己判断、自己埋伏。

这是「提高抢到先手的概率」，不是「预测哪个一定暴涨」。
新池里绝大多数是垃圾币/貔貅盘，推送一律标注风险，绝不宣称稳赚。

边界（始终不变）：
  - 只读公开行情，不碰钱包、不读私钥、不签名、不下单、不自动交易。
  - 推送只是通知用户本人（Server酱），用户自己去欧易 App 判断和买入。
  - 不伪造报价、不谎称「已上欧易」。

模式：normal（默认，真实推送）/ --dry（只扫描不推送）/ --test（测推送通道）
仅用 Python 标准库。
"""

import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# =====================================================================
# 配置区
# =====================================================================
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
SEEN_FILE = os.path.join(BASE_DIR, "seen.json")       # 已成功推送的币（chain:address）
CLOCK_FILE = os.path.join(BASE_DIR, "clock.json")     # 每日额度 + 健康状态

# 数据源：GeckoTerminal 新池流（免费、无需 key、云端可访问，已实测）
GT_BASE = "https://api.geckoterminal.com/api/v2"
NEW_POOLS_URL = GT_BASE + "/networks/{net}/new_pools?include=base_token"
NETWORKS = ("solana", "bsc")                          # 两条链都实测能拿到秒级新池
CHAIN_LABEL = {"solana": "Solana", "bsc": "BSC"}

# 早期窗口：建池多久内算「早」
MAX_POOL_AGE_MIN = 15                 # 建池 ≤15 分钟才进入候选（越早越好）
CLOCK_SKEW_MIN = 3                    # 允许时钟误差

# 早期信号阈值：宁缺毋滥 —— 只推最强信号，每天可能推不满 5 条
MIN_BUYERS_M5 = 15                    # 5 分钟内独立买家 ≥15（众人拾柴，非少数地址拉盘）
MIN_BUYS_M5 = 20                      # 5 分钟内买入笔数 ≥20
MIN_VOL_M5_USD = 2000                 # 5 分钟成交额 ≥$2000（真金白银在进）
MIN_LIQ_USD = 3000                    # 池流动性 ≥$3000（排除死盘）
MAX_CHANGE_H1 = 150                   # 1h 涨幅 ≤150%；超过视为已经暴涨，不追
MIN_CHANGE_M5 = 3.0                   # 5 分钟涨幅 ≥3%（已启动但不过热）
MIN_BUY_RATIO_M5 = 0.55               # 5 分钟买盘占比 ≥55%（排除单边砸盘）

# 貔貅/归零基础风控（启发式，非 100%，推送里一律注明需自行核验）
MIN_SELLS_H1 = 1                      # 1h 内完全无卖单 → 疑似貔貅，标注高危
RISK_LIQ_HARD = 1500                  # 低于此流动性直接判高危

# ===== 反刷量硬过滤（2026-12-20 血泪教训：首日推5币4归零，全是打金工作室批量狗盘）=====
# 免费 new_pools 流 65% 是 CREATE2 批量靓号地址。以下为硬拦截，宁可不推也不推垃圾。
BLOCK_VANITY_ADDR = True              # 拦截靓号地址（ffff/7777/8888/9999/0000 等重复字符结尾）
VANITY_MIN_REPEAT = 3                 # 结尾连续 ≥3 个相同字符视为靓号（如 7777、fff）
BLOCK_DUP_SYMBOL = True               # 同名多池（复制盘）整组拦截：同一 symbol 出现 ≥2 个新池
MIN_SELLS_M5_HARD = 2                 # 5m 卖单 <2 → 疑似貔貅/只进不出，硬拦截
MAX_SELL_RATIO_M5 = 0.60              # 5m 卖单占比 >60% 硬拦截（出货盘）
MIN_HOLDERS_M5 = 15                   # 5m 独立交易者(buyers+sellers去重) 下限
MIN_LIQ_USD_HARD = 8000               # 流动性硬门槛从 3000 提到 8000（垃圾盘流动性普遍虚低）
MIN_FDV_USD = 20000                   # FDV 低于 $2 万的基本是空气盘

# ===== 链上安全核验（V2.2：挡掉撤池盘/貔貅盘/黑名单盘）=====
# 免费聚合器看不到 LP 锁仓/貔貅/黑名单，链上安全接口能查到。今天5币里温暖小、属龙宝宝
# 都是 LP 未锁（庄家随时撤池）+ 属龙宝宝带黑名单，链上数据能事前挡掉。
ONCHAIN_CHECK = True                  # 推送前查链上安全数据
ONCHAIN_FAIL_CLOSED = True            # 查不到/接口失败→拦截（宁缺毋滥，绝不带着未知风险推）
GOPLUS_EVM = "https://api.gopluslabs.io/api/v1/token_security/{chain_id}?contract_addresses={addr}"
RUGCHECK_SOL = "https://api.rugcheck.xyz/v1/tokens/{addr}/report"
EVM_CHAIN_ID = {"bsc": 56, "eth": 1, "polygon": 137, "base": 8453}
MAX_BUY_TAX = 0.10                    # 买入税 >10% 拦截（超过这个多是陷阱盘）
MAX_SELL_TAX = 0.12                   # 卖出税 >12% 拦截（卖不出去=变相貔貅）
MAX_OWNER_PERCENT = 10.0              # owner 持仓 >10% 拦截（可随时砸盘）
MAX_TOP_HOLDER_PCT = 60.0             # Solana 单一非项目方持仓 >60% 拦截（高度控盘）

# 推送额度
DAILY_PUSH_LIMIT = 5                  # 每日最多推 5 条（免费版节流）
MAX_PUSH_PER_RUN = 2                  # 单轮最多推 2 条（防刷屏）
CONSECUTIVE_FAIL_ALERT = 6            # 连续失败告警阈值（每 5 分钟一次 = 30 分钟）

HTTP_TIMEOUT = 15
HTTP_RETRIES = 2
UA = "Mozilla/5.0 (compatible; CoinRadarV2/1.0)"


# =====================================================================
# 基础设施
# =====================================================================
def beijing_now():
    return datetime.now(timezone(timedelta(hours=8)))


def utc_now():
    return datetime.now(timezone.utc)


def log(msg):
    print(f"[{beijing_now().strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def load_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        log(f"[状态] 读取 {os.path.basename(path)} 失败：{e}")
        return default


def save_json(path, data):
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True
    except Exception as e:
        log(f"[状态] 写入 {os.path.basename(path)} 失败：{e}")
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False


def http_get_json(url, timeout=HTTP_TIMEOUT, retries=HTTP_RETRIES):
    last = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            last = e
            if i < retries:
                time.sleep(1.5 * (i + 1))
    raise last


def send_serverchan(title, desp, log_fn):
    """Server酱微信推送。仅在调用方确认允许时才会走到这里（门禁在 main 里）。"""
    key = (os.environ.get("SERVERCHAN_SENDKEY") or "").strip()
    if not key:
        log_fn("[推送] 未配置 SERVERCHAN_SENDKEY")
        return False, "no_sendkey"
    try:
        data = urllib.parse.urlencode({"title": title, "desp": desp}).encode("utf-8")
        req = urllib.request.Request(
            f"https://sctapi.ftqq.com/{key}.send", data=data,
            headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
        ok, code, msg = parse_serverchan_response(raw)
        if not ok:
            log_fn(f"[推送] 服务端返回失败：code={code} msg={msg}")
        return ok, msg
    except Exception as e:
        log_fn(f"[推送] 异常：{e}")
        return False, f"exception:{e}"


def parse_serverchan_response(raw):
    try:
        code = raw.get("code")
        msg = raw.get("message") or ""
        if code == 0:
            return True, code, msg
        return False, code, msg
    except Exception as e:
        return False, None, f"parse:{e}"


# =====================================================================
# 工具
# =====================================================================
def fnum(v, default=0.0):
    try:
        if v is None:
            return default
        return float(v)
    except Exception:
        return default


def parse_created_at(s):
    """解析 GeckoTerminal pool_created_at（如 2026-12-19T16:22:53Z）→ UTC datetime。"""
    if not s:
        return None
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except Exception:
        return None


def age_minutes(dt):
    if dt is None:
        return None
    return (utc_now() - dt).total_seconds() / 60.0


def fmt_price(v):
    v = fnum(v)
    if v <= 0:
        return "-"
    if v >= 1:
        return f"${v:,.4f}".rstrip("0").rstrip(".")
    if v >= 0.0001:
        return f"${v:.6f}".rstrip("0").rstrip(".")
    return f"${v:.10f}".rstrip("0").rstrip(".")


def fmt_money(v):
    v = fnum(v)
    if v >= 1_000_000:
        return f"${v/1_000_000:.2f}M"
    if v >= 1_000:
        return f"${v/1_000:.1f}K"
    return f"${v:,.0f}"


def token_addr_from_id(rid):
    """'solana_3Tuga...' → '3Tuga...'；'bsc_0xabc' → '0xabc'。"""
    if not rid or "_" not in rid:
        return rid or ""
    return rid.split("_", 1)[1]


def make_key(net, addr):
    return f"{net}:{str(addr).lower()}"


def is_vanity_address(addr):
    """判断是否批量生成的靓号地址（打金工作室用 CREATE2 批量造的痕迹）。
    特征：地址末尾连续 N 个相同字符，如 ...7777 / ...ffff / ...8888。
    这是结构性硬特征，不依赖币名，工作室不重造地址就绕不过。"""
    import re
    a = str(addr).lower().replace("0x", "")
    # 结尾连续重复字符（solana base58 / bsc hex 通用）
    m = re.search(r"(.)\1{%d,}$" % (VANITY_MIN_REPEAT - 1), a)
    return bool(m)


# =====================================================================
# 链上安全核验（V2.2：用 GoPlus/Rugcheck 挡掉撤池盘/貔貅/黑名单）
# 只读公开安全接口，只做拦截判断，不碰钱包/私钥/签名/下单。
# 返回 (是否安全, 拦截理由列表, 链上摘要dict, 是否查到数据)
# =====================================================================
DEAD_ADDRS = ("0x000000000000000000000000000000000000dead",
              "0x0000000000000000000000000000000000000000")


def _lp_locked_evm(lp_holders):
    """判断 EVM 池的 LP 是否锁仓。任何占比>1%的 holder 未锁且非 dead 地址 → 视为未锁。"""
    try:
        for h in lp_holders or []:
            pct = fnum(h.get("percent"))
            addr = str(h.get("address") or "").lower()
            if pct <= 0.01:
                continue
            if addr in DEAD_ADDRS:
                continue  # dead 地址 = 永久锁仓
            if str(h.get("is_locked")) == "1":
                continue
            return False, f"LP 主要持有者 {addr[:10]} 未锁仓（占比 {pct*100:.1f}%）"
        return True, "LP 已锁仓或主要在 dead 地址"
    except Exception:
        return False, "LP 锁仓数据解析失败"


def check_onchain_evm(c):
    """BSC 等 EVM 链：GoPlus token_security。"""
    chain_id = EVM_CHAIN_ID.get(c["net"])
    if not chain_id:
        return True, [], {"note": "该链无对应链上核验，跳过"}, False
    url = GOPLUS_EVM.format(chain_id=chain_id, addr=c["address"])
    try:
        raw = http_get_json(url, timeout=12, retries=1)
    except Exception as e:
        return False, [f"链上核验接口失败：{str(e)[:60]}"], {}, False
    if str(raw.get("code")) != "1":
        return False, [f"链上核验返回异常 code={raw.get('code')}"], {}, False
    result = raw.get("result") or {}
    info = result.get(c["address"].lower()) or {}
    if not info:
        return False, ["链上核验无该币数据（新币未被索引，宁缺毋滥）"], {}, False

    blocks = []
    # 貔貅 / 黑名单 / 增发
    if str(info.get("is_honeypot")) == "1":
        blocks.append("GoPlus 判定为貔貅盘（买入无法卖出）")
    if str(info.get("is_blacklisted")) == "1":
        blocks.append("GoPlus 标记为黑名单代币")
    if str(info.get("is_mintable")) == "1":
        blocks.append("合约可增发（庄家可无限印币砸盘）")
    if str(info.get("cannot_sell_all")) == "1":
        blocks.append("无法全部卖出（变相貔貅）")
    if str(info.get("slippage_modifiable")) == "1":
        blocks.append("滑点可随意修改（可设 100% 税收割）")
    # 税率
    buy_tax = fnum(info.get("buy_tax")) * (100 if fnum(info.get("buy_tax")) <= 1 else 1)
    sell_tax = fnum(info.get("sell_tax")) * (100 if fnum(info.get("sell_tax")) <= 1 else 1)
    if buy_tax > MAX_BUY_TAX * 100:
        blocks.append(f"买入税 {buy_tax:.1f}% 过高")
    if sell_tax > MAX_SELL_TAX * 100:
        blocks.append(f"卖出税 {sell_tax:.1f}% 过高（卖出困难）")
    # owner 持仓
    owner_pct = fnum(info.get("owner_percent"))
    if owner_pct > MAX_OWNER_PERCENT:
        blocks.append(f"owner 持仓 {owner_pct:.1f}% 过高（可随时砸盘）")
    # LP 锁仓（决定性：今天的归零币都栽在这）
    locked, lock_desc = _lp_locked_evm(info.get("lp_holders"))
    if not locked:
        blocks.append(lock_desc)

    summary = {
        "source": "GoPlus",
        "honeypot": info.get("is_honeypot"),
        "blacklist": info.get("is_blacklisted"),
        "mintable": info.get("is_mintable"),
        "buy_tax": f"{buy_tax:.1f}%",
        "sell_tax": f"{sell_tax:.1f}%",
        "owner_pct": f"{owner_pct:.1f}%",
        "lp_lock": lock_desc,
        "open_source": info.get("is_open_source"),
    }
    return (len(blocks) == 0), blocks, summary, True


def check_onchain_sol(c):
    """Solana：Rugcheck report。"""
    url = RUGCHECK_SOL.format(addr=c["address"])
    try:
        raw = http_get_json(url, timeout=12, retries=1)
    except Exception as e:
        return False, [f"链上核验接口失败：{str(e)[:60]}"], {}, False
    if raw.get("error"):
        return False, [f"链上核验无数据：{str(raw.get('error'))[:50]}"], {}, False

    blocks = []
    token = raw.get("token") or {}
    # mint/freeze 权限未放弃 → 可增发/冻结
    if token.get("mintAuthority") is not None:
        blocks.append("铸币权限未放弃（可无限增发）")
    if token.get("freezeAuthority") is not None:
        blocks.append("冻结权限未放弃（可冻结你的持仓）")
    if raw.get("rugged") is True:
        blocks.append("Rugcheck 判定已跑路")
    # 元数据可改
    tmeta = raw.get("tokenMeta") or {}
    if tmeta.get("mutable") is True:
        blocks.append("代币元数据可修改（可改名冒充）")
    # 持仓集中度：排除项目方/AMM/locker 地址后，单一持有人 >60%
    top = raw.get("topHolders") or []
    known = raw.get("knownAccounts") or {}
    for h in top[:3]:
        pct = fnum(h.get("pct"))
        owner = str(h.get("owner") or "")
        acct_info = known.get(owner, {}) or {}
        acct_type = str(acct_info.get("type") or "")
        if acct_type in ("AMM", "LOCKER") or h.get("insider") is False and pct > 90:
            continue
        if pct > MAX_TOP_HOLDER_PCT:
            blocks.append(f"单一持有人 {pct:.0f}% 高度控盘")
            break
    # Rugcheck 高风险分（score_normalised 越高越危险，满分 1000）
    score = fnum(raw.get("score_normalised"))
    if score >= 500:
        blocks.append(f"Rugcheck 风险分 {score:.0f}/1000 过高")

    summary = {
        "source": "Rugcheck",
        "rug_score": f"{score:.0f}/1000",
        "rugged": raw.get("rugged"),
        "mint_authority": token.get("mintAuthority"),
        "freeze_authority": token.get("freezeAuthority"),
        "top_holder_pct": f"{fnum(top[0].get('pct')) if top else 0:.0f}%",
        "risks": [r.get("name") for r in (raw.get("risks") or [])][:5],
    }
    return (len(blocks) == 0), blocks, summary, True


def check_onchain(c):
    """统一入口：按链分流到 GoPlus/Rugcheck。"""
    if not ONCHAIN_CHECK:
        return True, [], {"note": "链上核验已关闭"}, False
    if c["net"] == "solana":
        return check_onchain_sol(c)
    return check_onchain_evm(c)


# =====================================================================
# 数据源：GeckoTerminal 新池流
# =====================================================================
def fetch_new_pools():
    """从两条链的新池流拉币，返回 (候选列表, 是否有任一源成功)。"""
    candidates = {}
    any_ok = False
    for net in NETWORKS:
        url = NEW_POOLS_URL.format(net=net)
        try:
            d = http_get_json(url)
            any_ok = True
        except Exception as e:
            log(f"[数据] {net} 新池流拉取失败：{e}")
            continue

        data = d.get("data") or [] if isinstance(d, dict) else []
        included = d.get("included") or [] if isinstance(d, dict) else []
        # included 里 token 的 id → 名称/符号
        token_meta = {}
        for inc in included:
            if inc.get("type") == "token":
                attrs = inc.get("attributes") or {}
                token_meta[inc.get("id")] = {
                    "symbol": attrs.get("symbol") or "?",
                    "name": attrs.get("name") or attrs.get("symbol") or "?",
                }
        log(f"[数据] {net} 新池 {len(data)} 条，token 元数据 {len(token_meta)} 条")

        for rec in data:
            attrs = rec.get("attributes") or {}
            rel = rec.get("relationships") or {}
            base = ((rel.get("base_token") or {}).get("data") or {})
            token_id = base.get("id") or ""
            addr = token_addr_from_id(token_id)
            if not addr:
                continue
            key = make_key(net, addr)
            if key in candidates:
                continue

            meta = token_meta.get(token_id, {})
            pc = attrs.get("price_change_percentage") or {}
            tx = attrs.get("transactions") or {}
            vol = attrs.get("volume_usd") or {}
            m5 = tx.get("m5") or {}
            h1 = tx.get("h1") or {}
            created = parse_created_at(attrs.get("pool_created_at"))
            age_m = age_minutes(created)

            candidates[key] = {
                "key": key,
                "net": net,
                "chain": CHAIN_LABEL.get(net, net),
                "address": addr,
                "symbol": meta.get("symbol") or "?",
                "name": meta.get("name") or "?",
                "price": attrs.get("base_token_price_usd") or "",
                "fdv": fnum(attrs.get("fdv_usd")),
                "liq": fnum(attrs.get("reserve_in_usd")),
                "created": created,
                "age_m": age_m,
                "chg_m5": fnum(pc.get("m5")),
                "chg_h1": fnum(pc.get("h1")),
                "vol_m5": fnum(vol.get("m5")),
                "vol_h1": fnum(vol.get("h1")),
                "buys_m5": int(m5.get("buys") or 0),
                "sells_m5": int(m5.get("sells") or 0),
                "buyers_m5": int(m5.get("buyers") or 0),
                "buys_h1": int(h1.get("buys") or 0),
                "sells_h1": int(h1.get("sells") or 0),
                "dex": (((rel.get("dex") or {}).get("data") or {}).get("id") or ""),
            }
    result = sorted(candidates.values(), key=lambda c: (c.get("age_m") if c.get("age_m") is not None else 9999))
    log(f"[数据] 汇总候选 {len(result)} 个（按建池时间升序）")
    return result, any_ok


# =====================================================================
# 筛选：早期信号 + 风控
# =====================================================================
def check_early_signal(c):
    """返回 (是否触发, 原因列表, 风险等级, 风险说明)。"""
    reasons = []
    risks = []

    # 1) 早期窗口
    age = c.get("age_m")
    if age is None:
        return False, ["无建池时间"], "UNKNOWN", ["建池时间缺失"]
    if age < -CLOCK_SKEW_MIN:
        return False, [f"建池时间异常（未来 {age:.1f} 分钟）"], "UNKNOWN", []
    if age > MAX_POOL_AGE_MIN + CLOCK_SKEW_MIN:
        return False, [f"建池 {age:.1f} 分钟，超出早期窗口"], "UNKNOWN", []

    # 1b) 反刷量硬过滤（2026-12-20 教训：首日5推4归零）
    if BLOCK_VANITY_ADDR and is_vanity_address(c["address"]):
        return False, [f"靓号地址 {c['address'][-6:]}（批量造盘特征，直接排除）"], "HIGH", ["批量靓号地址"]
    if c["liq"] < MIN_LIQ_USD_HARD:
        return False, [f"流动性 {fmt_money(c['liq'])}<{fmt_money(MIN_LIQ_USD_HARD)}（硬门槛，垃圾盘）"], "HIGH", ["流动性过低"]
    if c["fdv"] > 0 and c["fdv"] < MIN_FDV_USD:
        return False, [f"FDV {fmt_money(c['fdv'])}<{fmt_money(MIN_FDV_USD)}（空气盘）"], "HIGH", ["FDV过低"]
    if c["sells_m5"] < MIN_SELLS_M5_HARD:
        return False, [f"5m 卖单仅 {c['sells_m5']} 笔<{MIN_SELLS_M5_HARD}（疑似貔貅/只进不出）"], "HIGH", ["疑似貔貅"]
    total_tx_m5 = c["buys_m5"] + c["sells_m5"]
    if total_tx_m5 > 0:
        sell_ratio = c["sells_m5"] / total_tx_m5
        if sell_ratio > MAX_SELL_RATIO_M5:
            return False, [f"5m 卖单占比 {sell_ratio*100:.0f}%>{MAX_SELL_RATIO_M5*100:.0f}%（出货盘）"], "HIGH", ["卖压重"]

    # 2) 还没暴涨（防追高）
    if c["chg_h1"] > MAX_CHANGE_H1:
        return False, [f"1h 已涨 {c['chg_h1']:.0f}%（>{MAX_CHANGE_H1}%，不追高）"], "HIGH", ["已暴涨"]

    # 3) 早期买盘信号（多人、真实资金、刚开始启动）
    if c["buyers_m5"] < MIN_BUYERS_M5:
        return False, [f"5m 独立买家 {c['buyers_m5']}<{MIN_BUYERS_M5}"], "UNKNOWN", []
    if c["buys_m5"] < MIN_BUYS_M5:
        return False, [f"5m 买入 {c['buys_m5']} 笔<{MIN_BUYS_M5}"], "UNKNOWN", []
    if c["vol_m5"] < MIN_VOL_M5_USD:
        return False, [f"5m 成交额 {fmt_money(c['vol_m5'])}<{fmt_money(MIN_VOL_M5_USD)}"], "UNKNOWN", []
    if c["chg_m5"] < MIN_CHANGE_M5:
        return False, [f"5m 涨幅 {c['chg_m5']:.2f}%<{MIN_CHANGE_M5}%（还没启动）"], "UNKNOWN", []
    # 买盘占比：排除「买入笔数看着多、但卖压更重」的单边出货盘
    total_tx = c["buys_m5"] + c["sells_m5"]
    if total_tx > 0:
        buy_ratio = c["buys_m5"] / total_tx
        if buy_ratio < MIN_BUY_RATIO_M5:
            return False, [f"5m 买盘占比 {buy_ratio*100:.0f}%<{MIN_BUY_RATIO_M5*100:.0f}%（卖压重，疑似出货）"], "UNKNOWN", []

    # 4) 流动性底线
    if c["liq"] < MIN_LIQ_USD:
        return False, [f"流动性 {fmt_money(c['liq'])}<{fmt_money(MIN_LIQ_USD)}（死盘）"], "HIGH", ["流动性过低"]

    # 到这里 → 触发。整理理由
    reasons = [
        f"建池 {age:.1f} 分钟（早）",
        f"5m {c['buyers_m5']} 个买家买入 {c['buys_m5']} 笔",
        f"5m 成交额 {fmt_money(c['vol_m5'])}，涨幅 +{c['chg_m5']:.1f}%",
        f"1h 涨幅 +{c['chg_h1']:.1f}%（未暴涨）",
        f"池流动性 {fmt_money(c['liq'])}",
    ]

    # 5) 貔貅/归零启发式风控（只标注，不拦截——早信号本就高风险，交由用户判断）
    level = "MEDIUM"
    if c["sells_h1"] < MIN_SELLS_H1:
        risks.append("1h 内几乎无卖单，疑似貔貅盘（无法卖出风险极高）")
        level = "HIGH"
    if c["liq"] < RISK_LIQ_HARD * 2:
        risks.append("流动性偏低，价格极易剧烈波动或瞬间归零")
        level = "HIGH" if level != "HIGH" else level
    if c["buyers_m5"] <= 3:
        risks.append("买家数很少，可能是少数地址拉盘")
    risks.append("链上早期币无法 100% 识别貔貅/归零，务必在欧易 App 小额试买卖核验后再决定")

    return True, reasons, level, risks


def _format_onchain(oc):
    """把链上核验摘要格式化成推送里的可读文本。"""
    if not oc:
        return "- 未取得链上核验数据，请自行核验"
    src = oc.get("source", "?")
    if src == "GoPlus":
        return (f"- 数据源：GoPlus 链上安全\n"
                f"- 貔貅：{oc.get('honeypot')}　黑名单：{oc.get('blacklist')}　可增发：{oc.get('mintable')}\n"
                f"- 买入税：{oc.get('buy_tax')}　卖出税：{oc.get('sell_tax')}　owner持仓：{oc.get('owner_pct')}\n"
                f"- LP：{oc.get('lp_lock')}")
    if src == "Rugcheck":
        return (f"- 数据源：Rugcheck（已跑路：{oc.get('rugged')}）\n"
                f"- 风险分：{oc.get('rug_score')}　最大持有人：{oc.get('top_holder_pct')}\n"
                f"- 铸币权限：{oc.get('mint_authority')}　冻结权限：{oc.get('freeze_authority')}\n"
                f"- 风险项：{', '.join(oc.get('risks') or []) or '无'}")
    return f"- {oc.get('note', '链上核验已跳过')}"


def build_message(c, reasons, level, risks):
    title = f"🆕 早期新池 · {c['symbol']} · 建池{c['age_m']:.0f}分钟"
    risk_tag = {"HIGH": "⚠️ 高风险", "MEDIUM": "⚡ 中风险", "UNKNOWN": "❓ 未知风险"}.get(level, "❓ 风险未知")
    risk_lines = "\n".join(f"- {r}" for r in risks) or "- 无明显异常，但早期币仍需自行核验"
    reason_lines = "\n".join(f"- {r}" for r in reasons)
    desp = f"""> ## {risk_tag}｜这是「刚建池」的早期信号，不是买入建议
> 系统只做一件事：在币刚建池、有真实买盘进入时提醒你。
> **能不能买、会不会涨，请你自己在欧易 App 判断。绝不追高，绝不 all in。**

### 一、为什么推给你（早期信号）
{reason_lines}

### 二、币的基本信息
- **币名**：{c['name']}（{c['symbol']}）
- **链**：{c['chain']}　**DEX**：{c['dex'] or '未知'}
- **合约地址**：
  `{c['address']}`
- **建池**：约 {c['age_m']:.1f} 分钟前

### 三、当前数据（GeckoTerminal）
- **价格**：{fmt_price(c['price'])}
- **5m 涨跌**：+{c['chg_m5']:.2f}%　**1h 涨跌**：+{c['chg_h1']:.2f}%
- **5m 成交额**：{fmt_money(c['vol_m5'])}　**1h**：{fmt_money(c['vol_h1'])}
- **流动性**：{fmt_money(c['liq'])}　**FDV**：{fmt_money(c['fdv'])}

### 三·五、链上安全核验（已通过，但非绝对安全）
{_format_onchain(c.get('onchain'))}

### 四、风险提醒（必读）
{risk_lines}

### 五、你现在可以做什么
1. 复制上面的合约地址，到**欧易 App → 行情 → 链上/DEX → 兑换**里搜索。
2. 先**小额试买再试卖**，确认能买能卖（排除貔貅），再决定是否埋伏。
3. 这个币**未必已上欧易主站**，请以 App 实际搜索结果为准；本系统不谎称「已上欧易」。

[🔍 在 GeckoTerminal 查看该池](https://www.geckoterminal.com/{c['net']}/pools/{c['address']})
"""
    return title, desp


# =====================================================================
# 状态 / 额度 / 健康
# =====================================================================
def read_state():
    return load_json(CLOCK_FILE, {})


def write_field(field, value):
    c = read_state()
    c[field] = value
    return save_json(CLOCK_FILE, c)


def load_seen():
    d = load_json(SEEN_FILE, {})
    if isinstance(d, dict):
        keys = d.get("keys", [])
    elif isinstance(d, list):
        keys = d
    else:
        keys = []
    return set(str(x).lower() for x in keys if isinstance(x, str))


def save_seen(keys):
    return save_json(SEEN_FILE, {"keys": sorted(keys)})


def load_health():
    h = read_state().get("health", {})
    try:
        h["consecutive_fail"] = int(h.get("consecutive_fail", 0))
    except Exception:
        h["consecutive_fail"] = 0
    return h


def mark_run_failure(h, reason, mode):
    h["consecutive_fail"] += 1
    h["last_fail"] = beijing_now().strftime("%Y-%m-%d %H:%M:%S")
    h["last_reason"] = str(reason)[:200]
    write_field("health", h)
    # Dry 门禁：dry / 未知模式只本地记录，绝不真实发送
    if h["consecutive_fail"] >= CONSECUTIVE_FAIL_ALERT and not h.get("alerted") and mode == "normal":
        try:
            ok, _ = send_serverchan(
                "🚨 新币雷达异常",
                f"连续 {h['consecutive_fail']} 次运行失败。\n\n- 时间：{h['last_fail']}\n- 原因：{h['last_reason']}",
                log)
            if ok:
                h["alerted"] = True
                h["last_alert"] = h["last_fail"]
                write_field("health", h)
        except Exception as e:
            log(f"[健康] 告警发送异常（已隔离）：{e}")


def mark_run_success(h):
    if h.get("consecutive_fail") or h.get("alerted"):
        log(f"[健康] 运行恢复，清除此前 {h.get('consecutive_fail', 0)} 次失败")
    write_field("health", {
        "consecutive_fail": 0, "alerted": False,
        "last_ok": beijing_now().strftime("%Y-%m-%d %H:%M:%S"), "last_reason": "",
    })


def check_daily_limit():
    c = read_state()
    today = beijing_now().strftime("%Y-%m-%d")
    if c.get("date") != today:
        return 0, today
    try:
        return int(c.get("sent", 0)), today
    except Exception:
        return 0, today


# =====================================================================
# 主流程
# =====================================================================
def main():
    args = sys.argv[1:]
    mode = "dry" if "--dry" in args else ("test" if "--test" in args else "normal")
    log(f"=== 新币雷达 V2.2 · 反刷量+链上核验版启动（模式：{mode}）===")

    if mode == "test":
        ok, _ = send_serverchan("新币雷达V2·测试 ✅", "收到这条，说明微信推送通道正常。", log)
        log("测试完成：" + ("成功" if ok else "失败，请检查 SERVERCHAN_SENDKEY"))
        return

    h = load_health()
    try:
        candidates, any_ok = fetch_new_pools()
        if not any_ok:
            mark_run_failure(h, "两条链新池流均拉取失败", mode)
            log("[完成] 数据源全部失败")
            return

        seen = load_seen()
        sent_today, today = check_daily_limit()
        remain = max(0, DAILY_PUSH_LIMIT - sent_today)
        quota = min(MAX_PUSH_PER_RUN, remain)
        log(f"[额度] 今日已推 {sent_today}/{DAILY_PUSH_LIMIT}，本轮可推 {quota}")

        # 同名多池检测：同一 symbol 出现 ≥2 个新池 = 打金工作室批量复制盘，整组排除
        dup_symbols = {}
        if BLOCK_DUP_SYMBOL:
            for c in candidates:
                sym = str(c.get("symbol") or "?").strip()
                dup_symbols[sym] = dup_symbols.get(sym, 0) + 1
            dup_set = {s for s, n in dup_symbols.items() if n >= 2 and s != "?"}
            if dup_set:
                log(f"[反刷量] 同名多池(symbol) {len(dup_set)} 组：{', '.join(list(dup_set)[:8])}")

        fresh = []
        onchain_checked = 0
        onchain_blocked = 0
        for c in candidates:
            if c["key"] in seen:
                continue
            if BLOCK_DUP_SYMBOL and str(c.get("symbol") or "?").strip() in dup_set:
                continue
            fired, reasons, level, risks = check_early_signal(c)
            if not fired:
                continue
            # 过了本地硬过滤才查链上（省钱省时）。链上拦截 = 宁缺毋滥。
            onchain_checked += 1
            safe, blocks, oc_summary, got_data = check_onchain(c)
            if not safe:
                onchain_blocked += 1
                log(f"[链上] 拦截 {c['symbol']}（{c['chain']}）：{'；'.join(blocks[:3])}")
                continue
            c.update({"reasons": reasons, "level": level, "risks": risks,
                      "onchain": oc_summary, "got_data": got_data})
            fresh.append(c)
        log(f"[筛选] 候选 {len(candidates)} → 早期信号 {onchain_checked} → "
            f"链上拦截 {onchain_blocked} → 最终 {len(fresh)} 个")

        pushed = 0
        if mode == "dry":
            log("[试运行] 待推送：")
            for c in fresh[:10]:
                oc = c.get("onchain") or {}
                log(f"  {c['symbol']} | {c['chain']} | 建池{c['age_m']:.1f}m | "
                    f"5m额{fmt_money(c['vol_m5'])} | 5m涨+{c['chg_m5']:.1f}% | "
                    f"买盘{c['buyers_m5']}人 | 风险{c['level']} | "
                    f"链上[{oc.get('source','?')}:{oc.get('lp_lock') or oc.get('rug_score') or oc.get('note','')}] | "
                    f"{c['address'][:12]}…")
        else:
            for c in fresh[:quota]:
                title, desp = build_message(c, c["reasons"], c["level"], c["risks"])
                ok, why = send_serverchan(title, desp, log)
                if ok:
                    pushed += 1
                    seen.add(c["key"])
                    log(f"[推送] 已推 {c['symbol']}（{c['chain']}）")
                else:
                    log(f"[推送] {c['symbol']} 未成功（{why}），本条不去重，下轮重试")
                    break
            if pushed:
                save_seen(seen)
                write_field("sent", sent_today + pushed)
                write_field("date", today)

        mark_run_success(h)
        log(f"[完成] 本轮推送 {pushed} 条；累计已记 {len(seen)} 个币")
        for c in fresh[:quota if mode != 'dry' else 0]:
            log(f"  → {c['symbol']} {fmt_price(c['price'])} "
                f"合约 {c['address'][:12]}…（风险 {c['level']}）")
    except Exception as e:
        mark_run_failure(h, f"主流程未预期异常：{e}", mode)
        log(f"[隔离] 主流程异常已安全停止：{e}")


if __name__ == "__main__":
    main()
