#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
HyperTessera 线下结算程序 · 通用版 v1.7.1 (Python)
---------------------------------------------------------------
通用结算引擎：三个 FIFO 队列（申购 deposit / 赎回 redeem / LP）+
结算日净额轧差（Day 7n+7 45 分钟窗口，规则见《運營流程2.docx》）。

本脚本不含任何业务数据 —— 数据一律从输入文件 / 标准输入读入：

  python3 settlement_sim.py --input scenario.json          # 跑给定场景
  python3 settlement_sim.py --input - < scenario.json      # 从 stdin 读
  python3 settlement_sim.py --config cfg.json --input s.json --out result.json
  python3 settlement_sim.py --demo                         # 内置演示场景

输入 JSON 结构（顶层可选 config 覆盖默认参数）：
  {
    "config": { "subscriptionCap": 1000000, "cashApy": 0.08,
                "lpApyInput": null,            // LP 年化手动覆盖；null=公式20插值（推荐）
                "lpMinApy": 0.085,             // LP 最小年化（文档 Cell C28）
                "poolReserveStart": 20000, "initialAssets": 0,
                "initialHoldings": {"G01": 200000},   // 期初份额台账（赎回校验用）
                "finalPeriod": 52, "notePrincipal": 40000, "noteApy": 0.145,
                "baseRewardStart": 774.5358323550631,  // ΣT1..51=41,000（Excel G7 全精度）
                "feeCT": 0.0004120849857266398,        // 平台费（Excel F66 全精度：13 次增发×到期NAV 1.08=5,800 精确）
                "capBasis": "aum" },                   // AUM 超限告警口径：aum=对齐链上projectedAUM；principal=本金口径（上限随NAV放大）
    "periods": [
      {
        "deposits": [{"user":"A01","amount":400000,"day":2}],   # 申购（USDT）
        "redeems":  [{"user":"G01","shares":200000,"day":3}],   # 赎回（份额）
        "lpSubs":   [{"user":"I01","amount":100000,"day":6}],   # LP 认购（USDT）
        "cancels":  [{"queue":"deposit","user":"B01","day":4}], # 开放期取消（打墓碑；可选 "id":"申购-3" 精确指定，对齐链上 cancelRequest(requestId)）
        "topUp":    0,                                          # 本期底层回款（18:30）
        "lpApyInput": 0.15,                                     # 可选：按周期覆盖全局 LP 实际年化
      }
    ]
  }
规则说明（与链上语义对齐）：
 1) FIFO 严格序：所有队列不许跳单（LP 第一笔放不下即停，本人及之后全部顺延，对齐 OutOfOrderDequeue）
 2) 取消打墓碑：位置保留、跳过；赎回取消会归还已锁定份额；可选 id 精确指定请求（v1.7.1，
    对齐链上 cancelRequest(requestId)），未给 id 按用户匹配、部分兑付单自动顺延到下一笔可取消单
 3) 申购受理（v1.7，对齐链上 partial settlement 分支 feat/client-fixes-202608）：
    容量 = 当期待付赎回总额（含历史 Queue）；FIFO 逐单整单受理；末单部分受理+余量同批即时退款（出队不跨期）；
    容量耗尽后其余单不触达留队下期；无净申购结余、不新增底层资产投资。capBasis 仅决定结算后 AUM 超限告警口径
 4) LP 原子单：整笔成交或整笔顺延，不拆单
 5) 赎回校验：按份额台账校验余额，请求即锁定（对齐 requestRedeem 的 _transferShares），防重复赎回
 6) LP 奖励：lpApyInput 双向钳制到文档参数域 [lpMinApy, max Yield] 并告警（v1.6.2 起低于最小年化也钳制，杜绝负奖励）
 7) day 约定：申购/赎回/取消 1~6（第 7 天为结算日），LP 认购 1~7（结算日 19:05 截止）
 8) Unified Pool 定位（运营文档口径）：池子只累积底层回款（topUp），每周唯一流出 = LP 现金奖励；
    不参与每周申赎兑付；Day 364 终局兑付（Cash 全额 + Note 本息 + 留存奖励 + 欠付），并做偿付能力检查
 9) 每周兑付流动性 = 受理申购 + LP 成交（公式14：净赎回额 = max(赎回 − 今期认购, 0)）；
    不足部分进历史 Queue 等下期，池子不救；受理申购 ≤ 当期待付赎回 → 兑付后无净申购结余
10) 赎回部分兑付（v1.7，对齐链上 remainingShares）：流动性耗尽的边界单按剩余流动性部分兑付，
    已付份额销毁、剩余留队首（可多次部分兑付直至全清才出队）；全部结清前不可领取；已部分兑付的单不可取消
11) LP 资金入账：LP 成交金额计入 AUM、按成交单给持有人记 Cash Token 份额（19:40 派发后可赎回）；
    边缘：LP 原子单未凑齐需求时赎回留队、LP 资金先行入池，结算末实际 AUM 可能超 cap（已加 ⚠️ 告警）
12) AUM 重估：每期按 NAV 重估 totalAssets（对齐"存量份额 × NAV"定义与链上 snap.totalAssets 随增值增长）；回款=投资变现，AUM 中性
13) 奖励现金流：LP 现金奖励从 Unified Pool 实付（不足记欠付，次期 19:40 旧账优先补还，Day 364 兜底）；
    Note 奖励留存池内（天然 earmark，无建仓划转）；奖励预算来源=累计回款+初始储备（终态覆盖检查）
14) 预算边界：基础奖励表只排 T1..T51（Σ=41,000）；到期期（n=finalPeriod）基础奖励归零，剩余滚存归入 Note 留存
15) 清盘周：finalPeriod 期（Day 358~364）拒收新申购与 LP 认购（文档最后认购窗口为 T51/Day 357）
16) 容差一致性：LP 覆盖判定与赎回兑付判定统一 0.01 USDT 容差（分位舍入灰尘不造成判定分裂）
17) 平台费（Appendix B）：feeCT=0.041208498573%（Excel F66 全精度），每 28 天（n%4==0）按当日总份额增发 fee 份额记入平台持有人（纯稀释，AUM 不变）；
    基数 = 流通份额 + 锁定赎回份额（锁仓未销毁仍属总供应，防增发日前锁仓逃费）；
    Day 364 平台份额与 Cash 份额一起从池子兑付；feeNT=0（Note 不增发）；标准场景（Cash 100 万）下兑付额精确 = 5,800
18) AUM 超限告警（v1.6.2）：仅在有赎回留队（真实积压）时按 ⚠️ 告警；无积压的 AUM>cap 多为满募后 NAV 增值所致，降级为 ℹ️ 提示，不再误报
依赖：仅 Python 标准库。
"""

import argparse
import json
import os
import sys

# ---------------------------------------------------------------
# 默认参数（可用 --config 或输入文件内 config 覆盖）
# ---------------------------------------------------------------
DEFAULTS = {
    "subscriptionCap": 1_000_000,   # 产品总募集上限（USDT，累计 AUM 口径，非单期）
    "cashApy": 0.08,                # Cash 年化 8%（NAV 日复利）
    "lpApyInput": None,             # 本期 LP 实际年化覆盖值；None=按文档公式20插值（推荐）
    "lpMinApy": 0.085,              # LP 年化最小收益 8.5%（文档输入参数 Cell C28）
    "poolReserveStart": 20_000,     # Day 0 初始池现金储备（文档：(Cash+Note)×1.92% ≈ 20,000）
    "finalPeriod": 52,              # 终局兑付所在期（Day 364 = 第 52 期）
    "notePrincipal": 40_000,        # Note 档本金（文档：Cash:Note = 25:1）
    "noteApy": 0.145,               # Note 档年化 14.5%
    "initialAssets": 0,             # 期初累计总资产 AUM（存量份额 × NAV，对应链上 snap.totalAssets）
    "initialHoldings": {},          # 期初用户份额台账 {user: shares}（赎回余额校验用）
    "baseRewardStart": 774.5358323550631,  # Appendix A 基础奖励 T1（Excel G7 全精度；ΣT1..51=41,000；T_n 按公式28等比 ×(1+cashApy)^(7/364)）
    "feeCT": 0.0004120849857266398,  # 平台费率（Excel F66 全精度；公式49 反解：13 次复利增发×到期NAV(1.08)=5,800 精确；feeNT=0，Note 不增发）
    "feeEveryPeriods": 4,           # 每 4 期（28 天）增发一次：Day 28/56/.../364 共 13 次
    "capBasis": "aum",              # AUM 超限告警口径（仅告警，不再拦截申购）：aum=对齐链上 projectedAUM；principal=本金口径（上限=cap×NAV）
    "platformName": "__platform__", # 平台 fee 份额持有人（双下划线前缀避免与真实用户名碰撞）
}

# ---------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------
def fmt(n):
    return f"{n:,.2f}"

def line(s=""):
    print(s)

def hr():
    line("─" * 72)

def nav_at(apy, day):
    return (1 + apy) ** (day / 364)   # 文档公式6/Excel T列：NAV_t = (1+年化)^(t/364)

# ---------------------------------------------------------------
# FIFO 队列（链上 Queue.sol 语义：FIFO + 墓碑取消 + 不许跳序）
# ---------------------------------------------------------------
class FifoQueue:
    def __init__(self, name):
        self.name = name
        self.items = []      # list of dict: {id, user, amount|shares, day, tombstone}
        self.seq = 0

    def enqueue(self, **entry):
        self.seq += 1
        e = {"id": f"{self.name.upper()}-{self.seq}", "tombstone": False, **entry}
        self.items.append(e)
        return e

    def cancel_by_user(self, user):
        for e in self.items:
            if not e["tombstone"] and e["user"] == user:
                e["tombstone"] = True
                return e
        return None

    def active(self):
        return [e for e in self.items if not e["tombstone"]]

    def remove(self, ids):
        self.items = [e for e in self.items if e["id"] not in ids]

    def show(self, tag):
        act = self.active()
        line(f"    [{tag}] {self.name} 队列（有效 {len(act)} 笔）")
        for e in self.items:
            desc = f"{fmt(e['amount'])} USDT" if "amount" in e else f"{fmt(e['shares'])} 份"
            mark = "✕ 已取消(墓碑)" if e["tombstone"] else ""
            line(f"      {e['id']}  {str(e['user']).ljust(8)} {desc.ljust(18)} {mark}")

# ---------------------------------------------------------------
# 状态
# ---------------------------------------------------------------
def make_state(config):
    return {
        "depositQ": FifoQueue("申购"),
        "redeemQ": FifoQueue("赎回"),     # 跨周期常驻：未付清留队首 = "历史 Queue"
        "lpQ": FifoQueue("LP"),           # 跨周期常驻：未成交留队 = "顺延下期"
        "poolCash": config["poolReserveStart"],
        "totalAssets": config.get("initialAssets", 0),   # 累计总资产 AUM（链上 snap.totalAssets 语义；每期按 NAV 重估）
        "lastNav": 1.0,                                 # 上次结算 NAV（重估基准）
        "noteRewardRetained": 0.0,
        "rewardCarryover": 0.0,
        "rewardPaidTotal": 0.0,     # 累计已实付 LP 现金奖励
        "noteRewardPaidTotal": 0.0, # 终局已兑付的 Note 留存奖励（覆盖检查用）
        "rewardArrears": 0.0,       # 池内现金不足时的欠付奖励（下期补）
        "topUpTotal": 0.0,          # 累计底层回款（奖励预算的资金来源）
        "shares": dict(config.get("initialHoldings", {})),  # 用户份额台账（期初由 initialHoldings 提供；铸造累加、兑付扣减）
    }

# ---------------------------------------------------------------
# 开放期操作（Day 7n+1 ~ 7n+6 全天候）
# ---------------------------------------------------------------
def _check_gt0(entry, field, label):
    if entry.get(field) is None or entry.get(field) <= 0:
        raise SystemExit(f"输入错误：{label} {entry.get('user')} 的 {field} 必须为正数（实际 {entry.get(field)}）")

def apply_open_ops(state, config, period, n):
    if n > config.get("finalPeriod", 52):
        line(f"  ✕ 产品已于第 {config.get('finalPeriod', 52)} 期（Day 364）到期关闭，本期所有申赎/LP 操作拒绝受理")
        return
    day_base = 7 * (n - 1)  # 第 n 期开放期 = Day 7(n-1)+1 ~ +6
    # 约定：申购/赎回/取消限 1~6 天（第 7 天为结算日，18:45 锁定时点在结算流程内）；
    #       LP 认购限 1~7 天（运营文档：结算日 19:05 才截止 LP 认购）。越界直接拒绝。
    winding_down = (n == config.get("finalPeriod", 52))
    for d in period.get("deposits", []):
        _check_gt0(d, "amount", "申购")
        if winding_down:
            line(f"  ✕ 拒绝：{d['user']} 申购 {fmt(d['amount'])}（清盘周不再接受新申购——文档最后一个认购窗口为 T51/Day 357）")
            continue
        if not (1 <= d.get("day", 0) <= 6):
            line(f"  ✕ 拒绝：{d['user']} 申购 day={d.get('day')} 超出范围 1~6（第 7 天为结算日）")
            continue
        e = state["depositQ"].enqueue(user=d["user"], amount=d["amount"], day=day_base + d["day"])
        line(f"  Day {e['day']}  {e['user']} 申购 {fmt(e['amount'])} USDT → {e['id']}（Pending 排队）")
    for r in period.get("redeems", []):
        _check_gt0(r, "shares", "赎回")
        if not (1 <= r.get("day", 0) <= 6):
            line(f"  ✕ 拒绝：{r['user']} 赎回 day={r.get('day')} 超出范围 1~6")
            continue
        held = state["shares"].get(r["user"], 0.0)
        if r["shares"] > held:
            line(f"  ✕ 拒绝：{r['user']} 赎回 {fmt(r['shares'])} 份超过持有 {fmt(held)} 份（链上 requestRedeem 锁份额时余额不足即 revert）")
            continue
        e = state["redeemQ"].enqueue(user=r["user"], shares=r["shares"], day=day_base + r["day"])
        state["shares"][r["user"]] = held - r["shares"]   # 请求即锁定份额（防同一份额重复赎回）
        line(f"  Day {e['day']}  {e['user']} 赎回 {fmt(e['shares'])} 份 → {e['id']}（Pending 排队，份额已锁定）")
    for l in period.get("lpSubs", []):
        _check_gt0(l, "amount", "LP 认购")
        if winding_down:
            line(f"  ✕ 拒绝：{l['user']} LP 认购 {fmt(l['amount'])}（清盘周不再接受 LP 认购——到期期无奖励预算，认购无激励）")
            continue
        if not (1 <= l.get("day", 0) <= 7):
            line(f"  ✕ 拒绝：{l['user']} LP 认购 day={l.get('day')} 超出范围 1~7（结算日 19:05 截止）")
            continue
        e = state["lpQ"].enqueue(user=l["user"], amount=l["amount"], day=day_base + l["day"])
        line(f"  Day {e['day']}  {e['user']} LP 认购 {fmt(e['amount'])} USDT → {e['id']}（Pending 排队）")
    for c in period.get("cancels", []):
        if c.get("queue") not in ("deposit", "redeem", "lp"):
            raise SystemExit(f"输入错误：cancels.queue 必须是 deposit/redeem/lp（实际 {c.get('queue')}）")
        if c.get("day") is None:
            raise SystemExit(f"输入错误：cancels 缺少 day 字段（{c.get('user')}）")
        if not (1 <= c["day"] <= 6):
            line(f"  ✕ 拒绝：{c['user']} 取消 day={c['day']} 超出范围 1~6（取消仅限开放期）")
            continue
        q = state["redeemQ"] if c["queue"] == "redeem" else state["lpQ"] if c["queue"] == "lp" else state["depositQ"]
        verb = "赎回" if c["queue"] == "redeem" else "LP 认购" if c["queue"] == "lp" else "申购"
        # v1.7.1：可选 id 精确指定请求（对齐链上 cancelRequest(requestId)，BaseVault.sol:494）；
        # 未给 id 时按用户匹配首笔有效单——若该单已部分兑付（不可取消），顺延到本人下一笔可取消单
        if c.get("id") is not None:
            target = next((e for e in q.items if not e["tombstone"] and e["id"] == c["id"]), None)
            if target is None:
                line(f"  ✕ 拒绝：取消{verb} {c['id']} 未找到有效请求（链上 RequestNotFound）")
                continue
            if c.get("user") is not None and target["user"] != c["user"]:
                line(f"  ✕ 拒绝：{c['id']} 属于 {target['user']}，{c['user']} 无权取消（链上 _checkOwnerOrOperator）")
                continue
        else:
            target = next((e for e in q.items if not e["tombstone"] and e["user"] == c["user"]), None)
            if target is not None and c["queue"] == "redeem" and target.get("partial"):
                nxt = next((e for e in q.items if not e["tombstone"] and e["user"] == c["user"] and not e.get("partial")), None)
                if nxt is not None:
                    line(f"  → {c['user']} 首笔赎回单 {target['id']} 已部分兑付不可取消，顺延取消下一笔 {nxt['id']}（链上按 requestId 取消，本引擎按用户近似的兜底）")
                    target = nxt
        if target is None:
            line(f"  ✕ 拒绝：{c['user']} 在{verb}队列无有效请求可取消（链上 RequestNotFound）")
            continue
        if c["queue"] == "redeem" and target.get("partial"):
            # v1.7（对齐链上 5ae7b9f / BaseVault.sol:494 remainingShares != shares → CancelNotAllowed）：
            # 已部分兑付的赎回，剩余份额不可取消（已付部分已销毁/记提，金库只代持 remainingShares，取消会泄漏份额）
            line(f"  ✕ 拒绝：{c['user']} 的赎回单 {target['id']} 已部分兑付，剩余 {fmt(target['shares'])} 份不可取消（链上 CancelNotAllowed）")
            continue
        target["tombstone"] = True
        if "shares" in target:   # 取消赎回 → 归还已锁定的份额
            state["shares"][target["user"]] = state["shares"].get(target["user"], 0.0) + target["shares"]
        line(f"  Day {day_base + c['day']}  {target['id']} {target['user']} 取消{verb} → 队列位置打墓碑（{'份额已归还' if 'shares' in target else '不动他人顺序'}）")
    if period.get("topUp"):
        if period["topUp"] <= 0:
            raise SystemExit(f"输入错误：topUp 必须为正数（实际 {period['topUp']}）")
        state["poolCash"] += period["topUp"]
        state["topUpTotal"] += period["topUp"]
        line(f"  Day {7 * n} 18:30  底层资产本息回款 {fmt(period['topUp'])} → Unified Pool（池余额 {fmt(state['poolCash'])}）")

# ---------------------------------------------------------------
# Day 364 终局兑付 —— Unified Pool 的唯一大额流出
# ---------------------------------------------------------------
def final_redemption(state, config, nav):
    hr()
    line("■ Day 364 终局兑付（到期日：Cash 全额 + Note 本息 + 留存奖励 + 欠付，全部从 Unified Pool 支付）")
    hr()
    backlog = state["redeemQ"].active()
    backlog_value = sum(r["shares"] * nav for r in backlog)
    float_shares = sum(state["shares"].values())
    cash_payout = float_shares * nav + backlog_value
    note_payout = config["notePrincipal"] * (1 + config["noteApy"]) + state["noteRewardRetained"]
    arrears = state["rewardArrears"]
    total = cash_payout + note_payout + arrears
    platform_shares = state["shares"].get(config["platformName"], 0.0)
    platform_payout = platform_shares * nav
    line(f"  Cash 兑付 {fmt(cash_payout)}（流通 {fmt(float_shares)} 份 × NAV {nav:.6f}"
         f"{f' + 历史 Queue {fmt(backlog_value)}' if backlog else ''}）")
    if platform_shares > 0:
        line(f"  其中平台费兑付 {fmt(platform_payout)}（feeCT 复利增发 {fmt(platform_shares)} 份；标准场景校准 5,800）")
    line(f"  Note 兑付 {fmt(note_payout)}（本息 {fmt(config['notePrincipal'] * (1 + config['noteApy']))} + 留存奖励 {fmt(state['noteRewardRetained'])}）")
    if arrears > 0:
        line(f"  补付欠付 LP 奖励 {fmt(arrears)}")
    line(f"  应付合计 {fmt(total)} / Unified Pool 余额 {fmt(state['poolCash'])}")
    if state["poolCash"] >= total:
        state["poolCash"] = round(state["poolCash"] - total, 6)
        line(f"  ✓ 全额兑付完成，池内剩余 {fmt(state['poolCash'])}（标准场景下应接近 0——平台费已通过 fee 份额建模并兑付）")
    else:
        line(f"  ⚠️ 兑付缺口 {fmt(total - state['poolCash'])}：底层回款不足以覆盖到期兑付（产品偿付风险！）")
        state["poolCash"] = 0.0
    state["noteRewardPaidTotal"] += state["noteRewardRetained"]   # 记录终局兑付的 Note 奖励（覆盖检查用）
    # 终局清队列：赎回单已随终局兑付结清（不移除会留队重复计价/双花）；未成交 LP 单到期释放
    state["redeemQ"].remove({r["id"] for r in backlog})
    lp_left = state["lpQ"].active()
    if lp_left:
        line(f"  到期释放未成交 LP 单 {len(lp_left)} 笔（{fmt(sum(e['amount'] for e in lp_left))} USDT，原子单不再顺延）")
        state["lpQ"].remove({e["id"] for e in lp_left})
    dep_left = state["depositQ"].active()
    if dep_left:
        line(f"  到期退回未受理申购 {len(dep_left)} 笔（{fmt(sum(e['amount'] for e in dep_left))} USDT）")
        state["depositQ"].remove({e["id"] for e in dep_left})
    state["shares"] = {}
    state["totalAssets"] = 0.0
    state["noteRewardRetained"] = 0.0
    state["rewardArrears"] = 0.0
    line("")

# ---------------------------------------------------------------
# 结算日（Day 7n+7）主流程 —— 返回本期结算摘要
# ---------------------------------------------------------------
def settle_cycle(state, config, n, period=None):
    day = 7 * n
    nav = nav_at(config["cashApy"], day)
    # R2: 每期按 NAV 重估 AUM（投资增值入账；与 回款=投资变现 的 AUM 中性处理一致）
    state["totalAssets"] = round(state["totalAssets"] * (nav / state["lastNav"]), 6)
    state["lastNav"] = nav
    hr()
    line(f"■ 第 {n} 期结算日（Day 7n+7 = 第 {day} 天）  当前 NAV = {nav:.6f}")
    hr()
    line("09:30  NAV 更新（模拟：NAV 由参数推导，跳过链上 ±20% 偏差校验 / 新鲜度检查）")
    if n % config["feeEveryPeriods"] == 0:
        # 文档 Appendix B：每 28 天（Day 28/56/.../364 共 13 次）按当日 Token 总NAV×feeCT 增发平台费份额
        # 机制：fee 份额 = 当日总份额 × feeCT（份额基数含已增发部分 → 复利序列，对齐公式47/Excel F68:H81）
        # 基数口径：流通份额 + 锁定赎回份额（赎回锁仓后份额押在金库、未销毁，仍属总供应——否则增发日前锁仓可逃费）
        fee_base = sum(state["shares"].values()) + sum(r["shares"] for r in state["redeemQ"].active())
        fee_shares = fee_base * config["feeCT"]
        state["shares"][config["platformName"]] = state["shares"].get(config["platformName"], 0.0) + fee_shares
        line(f"        10:00  平台费增发：feeCT {config['feeCT'] * 100:.4f}% × 当日总份额 {fmt(fee_base)}（含锁定赎回）= 增发 {fmt(fee_shares)} 份（纯稀释，AUM 不变；累计平台份额 {fmt(state['shares'][config['platformName']])}）")
    line("18:45  申赎截止，锁定窗口（startCycleCalculation → CALCULATING）")
    line("        day 约定：本期只接受 day 1~6 的申赎（day 7 视为已过 18:45，直接拒绝而非顺延）；申购受理容量 = 当期待付赎回总额")

    # 先算本期赎回待付总额（含历史 Queue 积压）——v1.7 起它就是申购受理容量（产品规则 2026-08）
    redeem_active = state["redeemQ"].active()
    redeem_total = sum(r["shares"] * nav for r in redeem_active)
    aum_before = state["totalAssets"]

    cap_basis = config.get("capBasis", "aum")
    if cap_basis not in ("aum", "principal"):
        raise SystemExit(f"输入错误：capBasis 必须是 aum/principal（实际 {cap_basis!r}）")
    cap_limit = config["subscriptionCap"] if cap_basis == "aum" else config["subscriptionCap"] * nav

    # 申购受理（v1.7，对齐链上 partial settlement 分支 feat/client-fixes-202608 / BaseVault._processDeposits）：
    # 容量 = 当期待付赎回总额；FIFO 逐单整单受理；容量边界的末单部分受理、余量同批即时退款（出队不跨期）；
    # 容量耗尽后其余单本期不触达、留队下期（可在开放期取消）。无净申购结余、不新增底层资产投资。
    deposit_capacity = redeem_total
    accepted_deposits = []   # [{"entry", "amount"（受理额）, "refund"（即时退款）}]
    deposit_total = 0.0
    for d in state["depositQ"].active():
        room = deposit_capacity - deposit_total
        if room <= 0.01:
            break   # 容量耗尽：本人及之后全部不触达，留队（对齐链上"未进批次的单保持 PENDING"）
        if d["amount"] <= room + 0.01:   # 0.01 容差内视为整单装入
            accepted_deposits.append({"entry": d, "amount": d["amount"], "refund": 0.0})
            deposit_total += d["amount"]
            state["depositQ"].remove({d["id"]})
        else:
            take, refund = room, d["amount"] - room
            accepted_deposits.append({"entry": d, "amount": take, "refund": refund})
            deposit_total += take
            state["depositQ"].remove({d["id"]})
            line(f"        ◐ 部分受理：{d['id']} {d['user']} 受理 {fmt(take)} USDT / 同批即时退款 {fmt(refund)} USDT"
                 f"（触及容量上限 {fmt(deposit_capacity)} = 当期待付赎回；出队不跨期，对齐链上 _processDeposits 退款路径）")
            break
    untouched = len(state["depositQ"].active())
    if untouched:
        line(f"        → {untouched} 笔申购本期未触达（受理容量已用完），留队下期（开放期可取消；链上语义：未进批次的单保持 PENDING）")

    net_gap = max(0.0, redeem_total - deposit_total)   # 文档公式14：净赎回额 = max(赎回 − 今期认购, 0)
    line(f"        期初累计 AUM {fmt(aum_before)} / 赎回待付 {fmt(redeem_total)}（=受理容量）/ 申购受理 {fmt(deposit_total)}"
         f" → 净赎回额(公式14) {fmt(net_gap)}；AUM 上限 {fmt(cap_limit)}（{cap_basis} 口径，仅作结算后校验）")

    cash_total_nav = aum_before + deposit_total   # Cash Token 总NAV值（结算口径：期初重估 AUM + 本期受理申购）
    base_reward = config["baseRewardStart"] * (1 + config["cashApy"]) ** (7 * (n - 1) / 364)  # 文档公式28（等比）
    if n == config.get("finalPeriod", 52):
        # 文档 Appendix A 奖励表只排 T1..T51（第 7~357 天，Σ=41,000）；Day 364 是到期日，无 T52 基础奖励
        base_reward = 0.0
        if state["rewardCarryover"] > 0:   # 剩余滚存归入 Note 留存（文档口径：Note 到期拿 41,000 − ΣLP 已分配）
            line(f"        到期收尾：滚存奖励 {fmt(state['rewardCarryover'])} 归入 Note 留存（随 Day 364 一次性分配）")
            state["noteRewardRetained"] += state["rewardCarryover"]
            state["rewardCarryover"] = 0.0
    lp_max_reward = base_reward + state["rewardCarryover"]
    lp_max_apy = config["cashApy"] + (lp_max_reward / cash_total_nav) * 365 / 8 if cash_total_nav > 0 else config["cashApy"]
    line(f"18:55  计算 LP max Yield：基础奖励 T{n} = {fmt(base_reward)} + 上期滚存 {fmt(state['rewardCarryover'])} = {fmt(lp_max_reward)}")
    line(f"        LP 最大年化（公式17）= {config['cashApy'] * 100:.1f}% + {fmt(lp_max_reward)}/{fmt(cash_total_nav)}×365/8 = {lp_max_apy * 100:.2f}%")

    lp_demand = max(0.0, redeem_total - deposit_total)  # 文档口径：LP 认购额 = 每期净赎回额（池子不参与）
    line(f"19:05  LP 认购截止，FIFO 结算（本期 LP 需求 = {fmt(lp_demand)}）")
    lp_accepted, lp_deferred = [], []
    lp_accepted_total = 0.0
    demand_left = lp_demand
    lp_all = state["lpQ"].active()
    for idx, e in enumerate(lp_all):
        if demand_left > 0 and e["amount"] <= demand_left:
            lp_accepted.append(e)
            lp_accepted_total += e["amount"]
            demand_left -= e["amount"]
            line(f"        ✓ 成交：{e['id']} {e['user']} {fmt(e['amount'])} USDT → 铸造第 {n} 期 LP Token")
        else:
            rest = lp_all[idx:]
            lp_deferred.extend(rest)   # 记录"本人及之后全部"，JSON 输出不失真
            line(f"        → 顺延下期：{e['id']} {e['user']} {fmt(e['amount'])} USDT（原子单不拆；FIFO 不许跳单，本人及之后共 {len(rest)} 笔全部留队，对齐链上 OutOfOrderDequeue）")
            break
    state["lpQ"].remove({e["id"] for e in lp_accepted})

    lp_apy_override = period.get("lpApyInput") if period else None
    if lp_apy_override is None:
        lp_apy_override = config.get("lpApyInput")
    if lp_apy_override is not None:
        lp_apy = lp_apy_override   # 运营手动覆盖（文档参数域：[lpMinApy, max Yield]）
    elif cash_total_nav > 0:
        # 文档公式20：LP 本期年化 = 最小年化 + (最大年化 − 最小年化) × LP认购额/Cash总NAV值
        lp_apy = config["lpMinApy"] + (lp_max_apy - config["lpMinApy"]) * min(1.0, lp_accepted_total / cash_total_nav)
    else:
        lp_apy = config["lpMinApy"]
    # v1.6.2：手动覆盖双向钳制到文档参数域 [lpMinApy, lp_max_apy]（Cell C28 最小年化 / 公式17 最大年化）；
    # 公式20 插值天然落在该区间（到期期 max<min 的退化情形由下方 lp_reward 双边界兜底归零，不刷屏告警）
    if lp_apy_override is not None:
        if lp_apy > lp_max_apy:
            line(f"        ⚠️ LP 年化输入 {lp_apy * 100:.2f}% 高于 max Yield {lp_max_apy * 100:.2f}%：按 max Yield 钳制")
            lp_apy = lp_max_apy
        elif lp_apy < config["lpMinApy"]:
            line(f"        ⚠️ LP 年化输入 {lp_apy * 100:.2f}% 低于最小年化 {config['lpMinApy'] * 100:.1f}%（Cell C28 参数域下界）：按最小年化钳制")
            lp_apy = config["lpMinApy"]
    # 文档公式22：LP 奖励 = Cash总NAV值 × (LP本期年化 − Cash实际年化) × (7+1)/365
    lp_reward = cash_total_nav * (lp_apy - config["cashApy"]) * 8 / 365 if lp_accepted_total > 0 else 0.0
    lp_reward = min(max(0.0, lp_reward), lp_max_reward)   # 双边界兜底（年化已钳制，正常为恒等；防浮点灰尘）
    lp_covers_all = lp_accepted_total >= lp_demand - 0.01   # 容差 0.01 USDT：分位舍入误差不改变"覆盖"判定（文档口径 LP认购额=净赎回额）
    note_reward = max(0.0, lp_max_reward - lp_reward) if lp_covers_all else 0.0
    state["rewardCarryover"] = 0.0 if lp_covers_all else max(0.0, lp_max_reward - lp_reward)
    src = "手动覆盖" if lp_apy_override is not None else "公式20插值"
    line(f"19:10  LP 本期年化 {lp_apy * 100:.2f}%（{src}）→ LP 现金奖励 {fmt(lp_reward)}（公式22：总NAV×(年化−8%)×8/365）")
    line(f"        LP {'可覆盖全部净赎回' if lp_covers_all else '未覆盖全部净赎回'} → Note 分配 {fmt(note_reward)}，滚存下期 {fmt(state['rewardCarryover'])}")

    line(f"19:15  LP 认购资金 {fmt(lp_accepted_total)} 划入 Vault（LiquidityBridge → Cash Vault）")
    liquidity = deposit_total + lp_accepted_total   # 文档口径：每周兑付只用 申购轧差+LP，Unified Pool 不参与
    line("19:25  优先出清历史 Queue（严格 FIFO，不许跳序 OutOfOrderDequeue）")
    line("19:30  当期结算与 Token 铸销（Settlement.submitBatch + settle + completeCycle 原子）")
    line(f"        可用流动性 = 新申购 {fmt(deposit_total)} + LP {fmt(lp_accepted_total)} = {fmt(liquidity)}（Unified Pool 不参与每周兑付，不足部分进 Queue 等下期）")
    paid, unpaid = [], []
    for idx, r in enumerate(redeem_active):
        v = r["shares"] * nav
        if liquidity >= v - 0.01:   # 0.01 USDT 容差：与 LP 覆盖判定一致，分位舍入灰尘不卡单
            liquidity -= v
            paid.append({"id": r["id"], "user": r["user"], "shares": r["shares"], "value": v, "cleared": True})
            line(f"        ✓ 兑付：{r['id']} {r['user']} {fmt(r['shares'])} 份 → {fmt(v)} USDT（销毁 Cash Token，全清出队）")
            state["redeemQ"].remove({r["id"]})
        elif liquidity > 0.01:
            # v1.7（对齐链上 remainingShares）：边界单部分兑付——已付部分销份额，剩余留队首，全部结清前不可领取
            pay, take_shares = liquidity, liquidity / nav
            r["shares"] -= take_shares
            r["partial"] = True   # 已部分兑付：剩余份额不可取消（链上 CancelNotAllowed）
            paid.append({"id": r["id"], "user": r["user"], "shares": take_shares, "value": pay, "cleared": False})
            line(f"        ◐ 部分兑付：{r['id']} {r['user']} 本期兑付 {fmt(pay)} USDT（销毁 {fmt(take_shares)} 份；"
                 f"剩余 {fmt(r['shares'])} 份留队首下期再付，全部结清前不可领取，对齐链上 remainingShares/claimRedeem）")
            liquidity = 0.0
            unpaid.append({"id": r["id"], "user": r["user"], "shares": r["shares"], "value": r["shares"] * nav})
            rest = redeem_active[idx + 1:]
            unpaid.extend({"id": x["id"], "user": x["user"], "shares": x["shares"], "value": x["shares"] * nav} for x in rest)
            if rest:
                line(f"        ✗ 流动性耗尽：{r['id']} 之后共 {len(rest)} 笔全部留队（FIFO 不许跳序 OutOfOrderDequeue）→ 下期\"历史 Queue\"")
            break
        else:
            rest = redeem_active[idx:]
            unpaid.extend({"id": x["id"], "user": x["user"], "shares": x["shares"], "value": x["shares"] * nav} for x in rest)
            line(f"        ✗ 流动性不足，停付：{r['id']} {r['user']} 需 {fmt(v)}（FIFO 不许跳序，本人及之后共 {len(rest)} 笔全部留队 → 成为下期\"历史 Queue\"）")
            break
    # 累计 AUM 台账：受理申购增加、已兑付赎回减少（对齐链上 snap.totalAssets 演进）
    paid_value = sum(p["value"] for p in paid)
    state["totalAssets"] = round(max(0.0, state["totalAssets"] + deposit_total - paid_value), 6)
    # 份额台账：请求时已锁定，兑付（含部分兑付）即销毁已付部分（无额外扣减）；部分兑付后剩余份额保持锁定且不可取消

    # 受理的申购单按结算价铸造份额（链上由 settle() 按 settleAmount 铸造；部分受理单只铸受理部分）
    for d in accepted_deposits:
        sh = d["amount"] / nav
        state["shares"][d["entry"]["user"]] = state["shares"].get(d["entry"]["user"], 0.0) + sh
        tag = f"（部分受理，另退 {fmt(d['refund'])}）" if d["refund"] > 0 else ""
        line(f"        铸造：{d['entry']['user']} 获得 {fmt(sh)} 份 Cash Token（按结算价 {nav:.6f}）{tag}")
    if lp_accepted_total > 0:
        state["totalAssets"] = round(state["totalAssets"] + lp_accepted_total, 6)   # LP 资金入池 → AUM 增加（对齐链上 bridgeDeposit 先行入池）
        for e in lp_accepted:                       # 按成交单给 LP 持有人记 Cash Token 份额（19:40 派发后可赎回）
            state["shares"][e["user"]] = state["shares"].get(e["user"], 0.0) + e["amount"] / nav
        line(f"        铸造：LP Vault 获得等值 Cash Token（{fmt(lp_accepted_total / nav)} 份），AUM +{fmt(lp_accepted_total)}，19:40 分发给 LP 持有人（如需变现，持有人自行走 Cash Vault 赎回路径）")

    line("19:40  奖励分配（LP 现金奖励从 Unified Pool 实付 —— 池子每周唯一流出）")
    if state["rewardArrears"] > 0:   # 旧账优先：先补还往期欠付的 LP 奖励
        repay = min(state["poolCash"], state["rewardArrears"])
        state["poolCash"] = round(state["poolCash"] - repay, 6)
        state["rewardArrears"] = round(state["rewardArrears"] - repay, 6)
        state["rewardPaidTotal"] += repay
        line(f"        补还往期欠付 LP 奖励 {fmt(repay)}" + (f"，仍欠 {fmt(state['rewardArrears'])}" if state["rewardArrears"] > 0 else "（已结清）"))
    if lp_accepted_total > 0:
        reward_paid = min(state["poolCash"], lp_reward)
        if reward_paid < lp_reward:
            state["rewardArrears"] += lp_reward - reward_paid
            line(f"        ⚠️ 池内现金不足支付 LP 奖励：实付 {fmt(reward_paid)}，欠付 {fmt(lp_reward - reward_paid)}（下期 19:40 优先补还）")
        state["poolCash"] = round(state["poolCash"] - reward_paid, 6)
        state["rewardPaidTotal"] += reward_paid
        line(f"        LP 持有人：现金奖励 {fmt(reward_paid)}（Unified Pool 实付，池余额 {fmt(state['poolCash'])}）+ 转换后的 Cash Token 已派发到钱包（想赎回须自行下单）")
    if note_reward > 0:
        state["noteRewardRetained"] += note_reward
        line(f"        Note 持有人：奖励 {fmt(note_reward)} 不直接分配，留存 Unified Pool（累计 {fmt(state['noteRewardRetained'])}，Day 364 连本息一次性分配）")

    # 19:45（产品规则 2026-08）：受理申购 ≤ 当期待付赎回、LP ≤ 净赎回额 → 兑付后理论上无净申购结余，
    # 不新增底层资产投资（v1.7 起移除建仓划转分支）；池子只累积底层回款（topUp），每周唯一流出是 LP 奖励
    if liquidity > 0.01:
        line(f"        ℹ️ 兑付后残余流动性 {fmt(liquidity)}（分位舍入灰尘，不建仓、不进池，留存 Vault 现金）")
    if len(state["redeemQ"].active()) > 0:
        line("        尚有未付清赎回（含部分兑付剩余）→ 历史 Queue 等下期申购+LP 兑付，Unified Pool 不动用")
    # AUM>cap 区分原因：有赎回留队（真实积压）才 ⚠️ 告警；无积压多为满募后 NAV 增值顶破 cap（aum 口径预期现象），ℹ️ 提示
    # 注：aum 口径下 totalAssets > cap 时链上 settle() 的 projectedAUM 校验会 revert（SubscriptionCapExceeded）——⚠️ 即批次不可上链信号
    if state["totalAssets"] > cap_limit:
        if len(state["redeemQ"].active()) > 0:
            line(f"        ⚠️ 实际 AUM {fmt(state['totalAssets'])} 超过上限 {fmt(cap_limit)}：存在未付清赎回留队（历史 Queue）且 LP 未完全承接，"
                 f"aum 口径下该批次链上将 revert SubscriptionCapExceeded，请运营复核")
        else:
            line(f"        ℹ️ AUM {fmt(state['totalAssets'])} 高于上限 {fmt(cap_limit)}：无赎回留队，系满募后 NAV 增值顶破 cap（{cap_basis} 口径下的预期现象，非结算异常）")
    line(f"19:45  累计总资产 AUM = {fmt(state['totalAssets'])} / Unified Pool 余额 = {fmt(state['poolCash'])}（cycle 完成 → ACCEPTING，进入第 {n + 1} 期）")
    line("")
    if n == config.get("finalPeriod", 52):
        final_redemption(state, config, nav)

    return {
        "n": n, "day": day, "nav": nav,
        "depositTotal": deposit_total,
        "refunded": [d["entry"]["id"] for d in accepted_deposits if d["refund"] > 0],
        # 链下计算输出，对齐链上 RequestSettlement{requestId, settleAmount} 形状（可直接喂 SettlementOperator）：
        # 申购 settleAmount 单位=USDT（受理额，refund=即时退款）；赎回 settleAmount 单位=份额（本期兑付份额）
        "depositSettlements": [{"requestId": d["entry"]["id"], "user": d["entry"]["user"],
                                "settleAmount": round(d["amount"], 2), "refund": round(d["refund"], 2)}
                               for d in accepted_deposits],
        "redeemSettlements": [{"requestId": p["id"], "user": p["user"],
                               "settleAmount": round(p["shares"], 2), "assetsOut": round(p["value"], 2),
                               "fullyCleared": p["cleared"]} for p in paid],
        "redeemTotal": redeem_total,
        "netRedeem": net_gap,   # 净赎回额（赎回总额 − 申购受理，文档公式14）
        "lpDemand": lp_demand,
        "lpAcceptedTotal": lp_accepted_total,
        "lpDeferred": [e["id"] for e in lp_deferred],
        "lpReward": lp_reward,
        "noteReward": note_reward,
        "rewardCarryover": state["rewardCarryover"],
        "weeklyLiquidity": deposit_total + lp_accepted_total,   # 每周兑付流动性（申购+LP，不含池子）
        "liquidityAfter": liquidity,
        "paid": [{"id": p["id"], "user": p["user"], "value": round(p["value"], 2)} for p in paid],
        "unpaid": [{"id": u["id"], "user": u["user"], "shares": round(u["shares"], 2), "value": round(u["value"], 2)} for u in unpaid],
        "poolCash": state["poolCash"],
        "noteRewardRetained": state["noteRewardRetained"],
    }

# ---------------------------------------------------------------
# 数据装载 & 主流程
# ---------------------------------------------------------------
def load_json(ref):
    if ref == "-":
        return json.load(sys.stdin)
    try:
        with open(ref, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        raise SystemExit(f"输入文件不存在：{ref}（如需传 JSON 原文请改用 stdin 管道）")
    except json.JSONDecodeError as e:
        raise SystemExit(f"输入文件 JSON 解析失败：{ref}（{e}）")

def main():
    p = argparse.ArgumentParser(description="HyperTessera 线下结算程序（通用版）")
    p.add_argument("--input", help="场景数据：JSON 文件路径，或 - 表示标准输入")
    p.add_argument("--config", help="覆盖默认参数的 JSON 文件路径")
    p.add_argument("--out", help="结算结果 JSON 输出路径")
    p.add_argument("--demo", action="store_true", help="运行内置演示场景（demo_input.json）")
    args = p.parse_args()

    if not args.input and not args.demo:
        p.print_help()
        return

    config = {**DEFAULTS}
    if args.config:
        config.update(load_json(args.config))

    if args.input:
        input_data = load_json(args.input)
    else:
        demo_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "demo_input.json")
        with open(demo_path, encoding="utf-8") as f:
            input_data = json.load(f)
    if isinstance(input_data.get("config"), dict):
        config.update(input_data["config"])
    periods = input_data.get("periods")
    if not periods:
        raise SystemExit("输入数据缺少 periods（或为空）：至少需要一个周期")
    holdings = config.get("initialHoldings", {})
    if holdings:
        total_hold = sum(holdings.values())
        aum0 = config.get("initialAssets", 0)
        if aum0 == 0:
            line("⚠️ 提示：initialHoldings 已设置但 initialAssets=0，AUM 与份额台账口径可能不一致（生产需一致）")
        else:
            ratio = total_hold / aum0
            if ratio > 1.05 or ratio < 0.95:
                line(f"⚠️ 提示：份额台账 Σ{fmt(total_hold)} 与期初 AUM {fmt(aum0)} 偏差 {abs(ratio - 1) * 100:.1f}%（按 NAV=1 近似比较；生产需一致，演示可接受）")

    line("═" * 72)
    line(f"HyperTessera 线下结算程序（通用版 · Python）· 共 {len(periods)} 个周期")
    _lp_desc = f"{config['lpApyInput'] * 100:.1f}%（手动）" if config.get("lpApyInput") is not None else "公式20插值（自动）"
    line(f"参数：募集上限 {fmt(config['subscriptionCap'])} / Cash 年化 {config['cashApy'] * 100:.1f}% / "
         f"初始池内现金 {fmt(config['poolReserveStart'])} / LP 年化 {_lp_desc}")
    line("═" * 72)

    state = make_state(config)
    summaries = []
    for i, period in enumerate(periods):
        if i + 1 > config.get("finalPeriod", 52):
            line(f"\n【第 {i + 1} 期】✕ 产品已于第 {config.get('finalPeriod', 52)} 期（Day 364）到期关闭，本期跳过（不结算、不计奖励）")
            continue
        line(f"\n【第 {i + 1} 期 · 开放期】")
        apply_open_ops(state, config, period, i + 1)
        summaries.append(settle_cycle(state, config, i + 1, period))

    hr()
    line("■ 终态")
    hr()
    state["depositQ"].show("终态")
    state["redeemQ"].show("终态")
    state["lpQ"].show("终态")
    line(f"    Unified Pool 余额：{fmt(state['poolCash'])}")
    line(f"    累计总资产 AUM：{fmt(state['totalAssets'])}")
    line(f"    LP 奖励已实付（poolCash 扣账）：{fmt(state['rewardPaidTotal'])}；欠付：{fmt(state['rewardArrears'])}")
    reward_spent = state["rewardPaidTotal"] + state["noteRewardRetained"] + state["noteRewardPaidTotal"]
    reward_source = state["topUpTotal"] + config["poolReserveStart"]   # 奖励资金来源 = 累计回款 + 初始储备
    if reward_source < reward_spent:
        line(f"    ⚠️ 累计奖励支出 {fmt(reward_spent)} 超过资金来源 {fmt(reward_source)}（累计回款 {fmt(state['topUpTotal'])} + 初始储备 {fmt(config['poolReserveStart'])}）——奖励预算来源需运营确认")
    else:
        line(f"    奖励资金覆盖：资金来源 {fmt(reward_source)}（回款 {fmt(state['topUpTotal'])} + 初始储备 {fmt(config['poolReserveStart'])}）≥ 累计奖励支出 {fmt(reward_spent)} ✓")
    holding_str = "、".join(f"{u}:{fmt(v)}" for u, v in sorted(state["shares"].items()) if v > 0) or "空"
    line(f"    份额台账（持有>0）：{holding_str}")
    line(f"    Note 奖励留存（Pool 内，Day 364 分配）：{fmt(state['noteRewardRetained'])}")
    line(f"    未分配奖励滚存：{fmt(state['rewardCarryover'])}")

    if args.out:
        result = {
            "config": config,
            "periods": summaries,
            "finalState": {
                "poolCash": state["poolCash"],
                "totalAssets": state["totalAssets"],
                "noteRewardRetained": state["noteRewardRetained"],
                "rewardCarryover": state["rewardCarryover"],
                "redeemBacklog": [{"id": r["id"], "user": r["user"], "shares": r["shares"]} for r in state["redeemQ"].active()],
                "lpDeferred": [{"id": e["id"], "user": e["user"], "amount": e["amount"]} for e in state["lpQ"].active()],
            },
        }
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        line(f"\n结算结果已写入：{args.out}")

if __name__ == "__main__":
    main()
