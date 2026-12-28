# -*- coding: utf-8 -*-
"""新币雷达 v4.7 规则单一真源（2026-12-28 用户拍板：按自有真实数据升级，云端只用这一套）

今天定好的全部内容，一次性写清楚：
  1. 交易所：只有欧易（OKX）。历史无「当时欧易能不能搜到」记录，故用 5分钟市值>=1万美元
     作「欧易可搜代理」打标签，不硬卡（硬卡会漏掉 99/105 的百倍币），不登录 OKX、不交易。
  2. 推送挡位：全开（快线/中间档/慢线全部放开，不设分数门槛、不设每日条数上限）。
  3. 生死关（只拦客观致命风险）：非同秒买光(same_second==0) + 5分钟市值<=100万美元。
  4. 实时全字段打分：v3 出生8组三目标概率分作底座 + 全部免费字段「有则加分、缺不扣不拦」，
     付费字段一概不碰；分数用于排序/参考，不作为推送硬门槛（挡位全开）。
  5. 今天新定的「涨跌筛亏关」（推送后决定要不要买，只用推送那一刻已知信息）：
     A档主推：毕业耗时 300秒~86400秒（5分钟~24小时） 且 推送价<=22000U。
     200~300秒为灰区：仍推送，但标「灰区·降仓/人工看」（兜住 sol、Gem 两个百倍币）。
     缺毕业耗时：按「缺则不扣不拦」放行，标「缺毕业耗时·未判」。
     说明：毕业耗时=graduated_at-created，推送正是由毕业触发，推送时已确定，零未来数据；
     但只适用于「收到推送后买卖」，不适用于「出生时选币」。

  6. 2026-12-26 用户拍板（小本金稳字优先，宁可漏大牛也要少亏）：
     账户总本金仅 20U，单笔实投 5U；在 A 档之后再叠一道事前硬筛：
     推送价<=8000U 且 毕业耗时<=7200秒(2小时)，缺毕业耗时也拦。
     10天551币实测：该档真路径胜率 69.3%->83.8%、跌破7成 31.4%->21.8%、
     最长连亏 5->4 笔、每笔均赚 +0.73U->+1.46U；代价是漏掉 226 个>=3倍、42 个>=10倍。
     历史里程碑常量 STAKE_U=10 保留给旧账本对比，USER_STAKE_U=5 为当前实盘下注口径。

  7. 2026-12-26 用户马上实盘充钱，再叠一道「前10秒买家>=5」（缺也拦）：
     10天已存真价、扣往返3%+每笔0.2U后：179币78.8% -> 162币83.3%，
     净赚几乎不变(+1206.2U -> +1202.5U)，最长连亏 4->2 笔，本金最大回撤 14.9U->5.5U；
     前后5天分别 82.3%/84.3%，稳定。相对v4.3少接17币（其中12个后来峰值>=3倍，
     但10分钟内未兑现、10分钟末反而亏）。不采用小额止盈刷胜率（会把总赚砍掉九成）。

  8. 2026-12-26 用户拍板升 v4.5（今天真金白银开跑，求稳优先）：
     把小本金硬筛的毕业上限从 7200秒(2小时) 收紧到 1800秒(30分钟)。
     10天162币、按「收到推送晚2分钟才按真价买到、第10分末卖」的实测：
     v4.4 胜率77.8%、每笔均+3.29U、连亏3、净+533.7U；
     v4.5(毕业<=30分) 胜率84.6%、每笔均+4.52U、连亏2、10/10天赚钱、最差一天+18.1U、净+470.6U。
     代价：接单数 162->104，漏掉部分后来大涨的慢毕业币；毕业<=15分样本仅40且出现9/10天，不采用。

  9. 2026-12-27 用户拍板升 v4.6（按 A 档，实盘 3 笔全塌后纠偏）：
     把 v4.5 的三道关反过来改——事前专挑「低捆绑、冷启动、慢毕业」，
     不碰「高捆绑+头10秒一堆人秒冲+快毕业」的砸盘盘：
     推送价<=8000U 且 毕业 300秒~86400秒(5分钟~24小时) 且
     捆绑占比<=0.20 且 头10秒买家<=20人（缺项也拦）。
     依据：12-27 全天 133 个有自记真价的毕业币，v4.5 放行 14 币 0 涨、
     13 币跌超7成(92.9%)；新关按 A 档今天中 3 币、抓到 ELFP 1.92 倍，
     今天 5 个好币(18.1x/15.4x/4.55x/3.68x/1.92x)的捆绑全部<=0.34、
     头10秒买家 1~19 人。E盘 5803 老币大样本同向：v4.5 这类 69.3% 塌池、
     中位只剩 2.4%；低捆绑+少买家降到 39.3% 塌池、中位 32.7%。
     同时如实留痕：v4.5 依据的「10天104笔84.6%胜率」来源清单 1527 币中
     1341 币(88%)是「后来涨过一倍」才收进去的，属幸存者偏差，不能证明规则有效。

 10. 2026-12-28 用户拍板升 v4.7（自有 563 个真毕业币、294 个可算结局后纠偏）：
     查出 v4.6 「捆绑<=0.20」专杀大牛、不挡垃圾：12 个真买得进的 >=2 倍大牛里
     10 个死在这道关，而放行垃圾率只从 74% 降到 67%、归零率 50%->47%。
     真实结局中「大牛 vs 垃圾」捆绑中位数 0.432 vs 0.434 几乎完全一致，
     冲高口径（毕业后10分内>=2倍）在 10~30 分全档「捆绑<=0.20」为 0 个机会。
     同口径 5/10/15 分三档对照后，v4.7 改为：
       推送价<=1万U（原8千，小幅放宽）且 毕业 5分钟~24小时（不变）且
       前10秒买家 3~20人（新增下限3、上限20不变）且【彻底撤掉捆绑硬关】。
     10 分档对照：放行 64->52，留 >=2倍 5/17->6/17、>=5倍 3/7->4/7，
     垃圾率 67%->60%、归零 47%->37%、好/垃 0.12->0.19、中位剩值 0.013->0.042；
     5 分档（最接近线上第5分价）归零 58%->47%、中位 0.004->0.014，好币召回不降。
     15 分档放行 55->44、留 >=2倍 5/16->6/16、垃圾率 62%->55%、好/垃 0.15->0.25。
     即「放得更少、抓得更多、垃圾更少」，符合 20U 本金每笔 5U 少亏优先。

用户已于 2026-12-24 同意：本文件随 v4.2 一起上云端作唯一推送规则真源；不登录 OKX、不交易、不碰付费字段，Key 只走环境变量不落盘。
"""
import math

VERSION = "v4.7-20261228"

# 1) 生死关
MAX_MCAP5 = 1_000_000.0

# 2) 欧易可搜代理（只打标签，不硬卡）
OKX_PROXY_MCAP5 = 10_000.0

# 5) 涨跌筛亏关（A档）
GRAD_MIN_S = 300.0            # 5分钟
GRAD_MAX_S = 86_400.0         # 24小时
GRAY_MIN_S = 200.0            # 200~300秒灰区，不砍死
MAX_PUSH_PRICE = 22_000.0     # 推送价上限

# 小本金硬筛（2026-12-28 v4.7 用户拍板按真数据升级：所有放行币必须同时满足，事前字段可判）
HARD_SCREEN_ENABLED = True
HARD_MAX_PUSH_PRICE = 10_000.0   # 第5分推送价 ≤1万U（v4.7 从8千小幅放宽，起步便宜才有空间）
HARD_MIN_GRAD_S = 300.0          # 毕业耗时 ≥5分钟（防瞬拉出货，不变）
HARD_MAX_GRAD_S = 86_400.0       # 毕业耗时 ≤24小时（慢毕业才出大牛，不变）
HARD_MAX_BUNDLE = None           # v4.7 撤掉捆绑硬关：真数据证明对好坏几乎无区分力，专杀大牛
HARD_MIN_BUYERS = 3.0            # 前10秒买家 ≥3人（v4.7 新增下限，太少不出大牛）
HARD_MAX_BUYERS = 20.0           # 前10秒买家 ≤20人（挡机器人秒冲，不变）

# 收益口径：STAKE_U 等为历史10U里程碑账本常量（保留以便对照）；
# USER_STAKE_U 为 2026-12-26 起用户实盘单笔下注（20U总本金）。
STAKE_U = 10.0
USER_STAKE_U = 5.0
MILE_3X_U = 15.0   # >=3倍 +15U（历史10U口径）
MILE_2X_U = 5.0    # 2~3倍 +5U
MILE_LOSS_U = -10.0  # <2倍 -10U


def f(v):
    try:
        if v is None or v == "": return None
        x = float(v)
        return None if math.isnan(x) else x
    except Exception:
        return None


def gate_alive(mcap5, same_second):
    """生死关：非同秒买光 + 有5分市值且<=100万；其余全放（挡位全开）。"""
    m = f(mcap5)
    return int(same_second or 0) == 0 and m is not None and m <= MAX_MCAP5


def okx_proxy(mcap5):
    """欧易可搜代理标签，不参与硬筛。"""
    m = f(mcap5)
    return m is not None and m >= OKX_PROXY_MCAP5


def buy_filter(grad_s, mcap5):
    """今天新定的涨跌筛亏A档。返回 (decision, gray, reasons)
    decision: 'A档保留' / 'A档筛掉' / '缺数据放行'
    gray: 是否落在 200~300秒灰区
    """
    g = f(grad_s); m = f(mcap5)
    reasons = []
    if g is None:
        return "缺数据放行", False, ["缺毕业耗时·未判"]
    if g < GRAY_MIN_S:
        reasons.append("毕业<200秒(瞬拉出货)")
    elif g < GRAD_MIN_S:
        reasons.append("毕业200~300秒(灰区)")
    elif g > GRAD_MAX_S:
        reasons.append("毕业>24小时(僵尸盘)")
    if m is not None and m > MAX_PUSH_PRICE:
        reasons.append("推送价>2.2万(太贵)")
    gray = (GRAY_MIN_S <= g < GRAD_MIN_S)
    if gray:
        return "灰区推送", True, reasons
    return ("A档保留" if not reasons else "A档筛掉"), False, reasons


# v4.2 全方位深挖后的精细排除层（零百倍误伤，104/104 全保）
FINE_CUT_ENABLED = True
GRAY_KEEP_LOW = (4000.0, 0.15)                 # 灰区白名单A：低价冷启动(sol类，百倍温床)
GRAY_KEEP_TPL = (30000.0, 45000.0, 0.40, 0.70, 30.0)  # 灰区白名单B：模板盘例外(Gem类)
HI_PRICE_LO, HI_PRICE_HI, HI_BUYERS = 15000.0, 22000.0, 45.0


def fine_cut(grad_s, mcap5, bundle, buyers):
    """在 A 档通过之后再精细排除两块「高亏、几乎无大牛」的角落。
    ① 灰区200~300秒模板盘：除「低价冷启动」与「模板盘例外」白名单外全砍；
    ② 推送价1.5万~2.2万 且 前10秒买家>=45：实测258币亏40.7%、0百倍。
    只用推送那一刻已知字段；缺字段不硬砍。
    """
    if not FINE_CUT_ENABLED:
        return False, []
    g = f(grad_s); m = f(mcap5); b = f(bundle); n = f(buyers)
    reasons = []
    if g is not None and GRAY_MIN_S <= g < GRAD_MIN_S:
        keep_low = (m is not None and b is not None and m < GRAY_KEEP_LOW[0] and b < GRAY_KEEP_LOW[1])
        lo, hi, blo, bhi, min_n = GRAY_KEEP_TPL
        keep_tpl = (m is not None and b is not None and n is not None and
                    lo < m < hi and blo <= b <= bhi and n >= min_n)
        if not (keep_low or keep_tpl):
            reasons.append("灰区模板盘(200~300秒高亏)")
    if (m is not None and HI_PRICE_LO <= m <= HI_PRICE_HI and
            n is not None and n >= HI_BUYERS):
        reasons.append("1.5~2.2万且买家>=45(接力弱)")
    return len(reasons) > 0, reasons


def small_cap_gate(grad_s, mcap5, bundle=None, buyers=None):
    """2026-12-28 v4.7 小本金硬筛：推送价<=1万U 且 毕业5分钟~24小时 且
    前10秒买家3~20人，缺项也拦；捆绑占比 v4.7 起不再硬卡（保留入参兼容旧调用）。
    只用事前已知字段；宁可漏大牛也要少亏。
    """
    if not HARD_SCREEN_ENABLED:
        return False, []
    g = f(grad_s); m = f(mcap5); b = f(buyers)
    reasons = []
    if m is None or m > HARD_MAX_PUSH_PRICE:
        reasons.append("v4.7硬筛·推送价>1万(或无价)")
    if g is None or g <= 0:
        reasons.append("v4.7硬筛·缺毕业耗时")
    elif g < HARD_MIN_GRAD_S:
        reasons.append("v4.7硬筛·毕业<5分钟(瞬拉出货)")
    elif g > HARD_MAX_GRAD_S:
        reasons.append("v4.7硬筛·毕业>24小时")
    if b is None:
        reasons.append("v4.7硬筛·缺前10秒买家数")
    elif b < HARD_MIN_BUYERS:
        reasons.append("v4.7硬筛·前10秒买家<3人(过冷不出大牛)")
    elif b > HARD_MAX_BUYERS:
        reasons.append("v4.7硬筛·前10秒买家>20人(秒冲过热)")
    return len(reasons) > 0, reasons


def push_decision(mcap5, same_second, grad_s, bundle=None, buyers=None):
    """最终能不能推送：生死关 -> A档筛亏关 -> v4.2精细排除 -> v4.7小本金硬筛。"""
    m = f(mcap5)
    if not gate_alive(m, same_second):
        if int(same_second or 0) == 1:
            return "不推送", False, ["生死关·一秒买光"]
        if m is None:
            return "无数据", False, ["无5分市值数据·未参与回放"]
        return "不推送", False, ["生死关·市值>100万"]
    dec, gray, reasons = buy_filter(grad_s, m)
    if dec == "A档筛掉":
        return "不推送", False, reasons
    cut, fine_reasons = fine_cut(grad_s, m, bundle, buyers)
    if cut:
        return "不推送", False, reasons + fine_reasons
    hard, hard_reasons = small_cap_gate(grad_s, m, bundle, buyers)
    if hard:
        return "不推送", False, reasons + hard_reasons
    return "推送", gray, reasons


def pnl_of(peak_mult, entry_mult=None):
    """里程碑止盈口径的10U收益。entry_mult=None 表示按推送价买；否则按抬高后的倍数买。"""
    pm = f(peak_mult)
    if pm is None: return None
    if entry_mult is not None and entry_mult > 0:
        pm = pm / entry_mult
    if pm >= 3.0: return MILE_3X_U
    if pm >= 2.0: return MILE_2X_U
    return MILE_LOSS_U


def peak_pnl_of(peak_mult, entry_mult=None):
    """卖首日最高点口径的10U收益（开天眼上限，按定义不会亏）。"""
    pm = f(peak_mult)
    if pm is None: return None
    if entry_mult is not None and entry_mult > 0:
        pm = pm / entry_mult
    return STAKE_U * (pm - 1.0)
