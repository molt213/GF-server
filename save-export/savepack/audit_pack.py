#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""审计一个 .gfsave.zip：导出者自己的数据有没有漏进包里。

用法：
    python tools/savepack/audit_pack.py <pack.zip> [--strict] [--json]

四类检查
--------
1. 账号私有键：按 PRIVATE_KEYS（34 键）逐键看值。空（{} / [] / 0 / ""）算干净。
   两个例外（不是「留空」，而是「必须有且自洽」）：
     * `dorm_build_coin_current_room` —— "1"（默认宿舍房号）算干净；
     * `furniture_with_user_info` / `furniture_id_seq` —— **不清**（要继承
       导出者的家具与摆放），判的是结构自洽：非空、seq == max(行 id)、
       每行 furniture_id 都在本号 collect 图鉴里，见 check_furniture。
       它们也不能为空：空表会让 handlers._ensure_furniture 生成 2544 行
       默认家具并覆盖 collect / dorm_score（handlers.py:541-586）。
2. 实例 id 引用：递归扫 l1，报出 gun_with_user_id / sangvis_with_user_id /
   squad_with_user_id、equips.equip1|2|3、squad_skill_slot.*.id 的出现位置与值。
   **排除** furniture_with_user_info 行内的 id / furniture_id —— 那是家具实例，
   本来就该有。分级按「这处 id 是不是导出者漏下来的」：
     * 落在账号私有键子树内（equip_preset_info / sangvis_preset_info /
       squad_skill_slot …）→ high，因为那些键本该被清空；
     * 落在本号自己的数据表内（equip_with_user_info / user_friend_info /
       sangvis_team_with_user_info …）→ 不计入发现，只汇总成 observations。
       这些实例 id 属于目标号自己，normalize 已把行级 user_id 对齐；
       把它们报成问题会让正确的净包永远过不了。
3. 凭据字段：user_info.open_id / sign / app_guard_id 非空即报。
4. 好友列表：包内 data/friends.json 行数 > 0 → 只记 info，不报错
   （用户已决定导出包保留好友）。

退出码
------
0  没有 high 级发现（或未开 --strict，只做报告）
1  --strict 且存在 high 级发现
2  读包失败（文件不存在 / 坏 zip / l1 不是合法 JSON）

清单来源：任务给出的处置表展开后的 24 个键名（家具 2 + 预设/技能槽 3 +
灰域 8 + 战令 3 + 兵棋 3 + 宿舍 3 + 咖啡店 1 + 黑卡 1）+ 复核补入的 8 个键
（运行时写入：sangvis_duplicate_win / _build_pending / _equip_build_pending /
_fairy_build_pending；账号级活动/收归进度：event_prize_got /
event_score_prize_got / sangvis_exchange_with_user / sangvis_gasha_with_user）
+ 本地移植账本 2 键（quest_progress / battle_exp_log，2026-12-15）
= 34 键，与 savepack/official.py 的 EXPORT_EMPTY_VALUES（32 项）
+ 家具两键一致；RUNTIME_INJECTED_KEYS 是运行时写入那 4 键的事实记录。
本文件刻意不 import savepack：直接 `python tools/savepack/audit_pack.py`
运行时没有包上下文，自包含才跑得起来。
"""
from __future__ import annotations

import argparse
import json
import sys
import zipfile
from pathlib import Path

L1_PATH = "content/player/l1.json"
FRIENDS_PATH = "data/friends.json"

# 24 个账号私有键：导出时必须是空结构（键名不能删）。
PRIVATE_KEYS = (
    # 1) 家具：按目标号自己的 furniture_collect_info 重建
    "furniture_with_user_info",
    "furniture_id_seq",
    # 2) 预设 / 技能槽：内含 gun_with_user_id / sangvis_with_user_id /
    #    equips.equipN 这类实例 id，normalize 碰不到
    "equip_preset_info",
    "sangvis_preset_info",
    "squad_skill_slot",
    # 3) 灰域 8 键：必须整体清空（三个核心键任意一个空都会触发重建）
    "daily_cycle",
    "daily_map_with_user_info",
    "daily_status_with_user_info",
    "daily_map_route_with_user_info",
    "daily_point_claimed",
    "daily_first_clear",
    "daily_exmission_log",
    "daily_event_state",
    # 4) 战令（类型约束：with_user 必须 list、pt_base 必须 dict）
    "battlepass_with_user",
    "battlepass_pt_item",
    "battlepass_pt_base",
    # 5) 兵棋（服务端会补默认 8 人 / 100 票）
    "chess_team",
    "chess_gasha_acquired",
    "chess_ticket_daily",
    # 6) 宿舍（含「复核房A」「复核B313」测试残留）
    "dorm_spare_info",
    "dorm_build_coin",
    "dorm_build_coin_current_room",
    # 7) 咖啡店：comic 1-4 / pv 1-2 是导出者的解锁进度
    "coffeeshop_unlocked",
    # 8) 黑卡：to_private 强制清零
    "blackcard_granted",
    # 9) 运行时写入的键（模板里本来就是空的，静态看模板看不出污染）：
    #    导出链路 EXTRA_PULLS / to_local_from_responses / derive_local 会
    #    把导出者的值填进来。清单见 official.py:465-476 与
    #    RUNTIME_INJECTED_KEYS（official.py:488-493）。
    "sangvis_duplicate_win",     # Sangvis/duplicateIndex → 导出者胜场
    "_build_pending",            # derive_local ← develop_act_info
    "_equip_build_pending",      # derive_local ← develop_equip_act_info
    "_fairy_build_pending",      # derive_local ← develop_fairy_act_info
    # 10) 账号级活动/收归进度（2026-11-18 独立复核揪出）：
    #     不在官方 83 键基线（Index/index 不带）、不在 EXTRA_PULLS 写入路径，
    #     从官方账号导出时恒空；但只要导出源是本地移植包，导出者的领奖/抽卡
    #     状态就会原样落到导入者身上。实测 save-2184747 四键全非空。
    "event_prize_got",           # 已领 prizeId（handlers.py:13079 下发）
    "event_score_prize_got",     # 战斗积分奖防重（handlers.py:19938）
    "sangvis_exchange_with_user",  # 内核商店兑换次数（handlers.py:7841）
    "sangvis_gasha_with_user",     # 铁血捕获池状态（handlers.py:6796）
    # 11) 本地移植账本键（2026-12-15 补齐到 34 键，与当前存档键集一致）：
    "quest_progress",            # 任务进度 + 每周活跃度账本
    "battle_exp_log",            # 战斗逐场经验幂等标记
)

# 唯一允许保持非空的例外：默认宿舍房号。
ALLOWED_NONEMPTY = {"dorm_build_coin_current_room": ("1", 1)}

# 家具两键不走「留空」判定，走「与本号 collect 重建结果一致」判定。
FURNITURE_KEYS = ("furniture_with_user_info", "furniture_id_seq")

# 私有键集合：落在这些键子树内的实例 id 才算「导出者漏下来的」。
PRIVATE_KEY_SET = frozenset(PRIVATE_KEYS)

# 指向「某号的人形 / 妖精 / 梯队实例」的字段名。
INSTANCE_FIELDS = ("gun_with_user_id", "sangvis_with_user_id",
                   "squad_with_user_id")
EQUIP_FIELDS = ("equip1", "equip2", "equip3")
CREDENTIAL_FIELDS = ("open_id", "sign", "app_guard_id")

# 家具行内这两个键是家具实例本身，属于正常数据，必须排除。
FURNITURE_ROOT = "furniture_with_user_info"
FURNITURE_OWN_FIELDS = ("id", "furniture_id")

CATEGORY_TITLES = {
    "structure": "包结构",
    "private_key": "账号私有键非空",
    "instance_id": "实例 id 引用",
    "credential": "凭据字段",
    "friends": "好友列表",
}
CATEGORY_ORDER = ("structure", "private_key", "instance_id", "credential",
                  "friends")


# ------------------------------------------------------------------ 基础工具
def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001  （非 tty 流可能不支持）
            pass


def _is_blank(value) -> bool:
    """空值判定：None / "" / 0 / False / {} / []。"""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, bool):
        return not value
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, (list, dict)):
        return len(value) == 0
    return False


def _brief(value) -> str:
    """容器的简短表示（不把 3205 行家具倒进报告）。"""
    if isinstance(value, list):
        return "list %d 项" % len(value)
    if isinstance(value, dict):
        return "dict %d 项" % len(value)
    return json.dumps(value, ensure_ascii=False)


def _value_for_report(value):
    """标量保留原值，容器换成简短字符串。"""
    if isinstance(value, (list, dict)):
        return _brief(value)
    return value


def _finding(level, category, location, value, detail="") -> dict:
    return {
        "level": level,
        "category": category,
        "location": location,
        "value": _value_for_report(value),
        "detail": detail,
    }


def _render_path(segs) -> str:
    """('equip_preset_info', 0, 'equips', 'equip1') → equip_preset_info[0].equips.equip1"""
    out = ""
    for seg in segs:
        if isinstance(seg, int):
            out += "[%d]" % seg
        else:
            out += ("." if out else "") + str(seg)
    return out


# ------------------------------------------------------------------ 1) 私有键
def _as_int(value):
    """尽量取整数；取不到返回 None（0 与 None 要区分开）。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if text.lstrip("-").isdigit():
            return int(text)
    return None


def check_furniture(l1: dict) -> list:
    """家具两键：**不清**（要继承），判的是「结构自洽」。

    2026-11-18 定案（真实包实测）：`furniture_collect_info` 是**种类图鉴**
    （每种 1 行、只有 furniture_id，某号 889 种），`furniture_with_user_info`
    是**每一件实例**（同款可多件、每行带 dorm/x/y，同一号 2980 件、单款最多
    48 件、560 件已摆放）。所以「必须等于 collect 重建结果」是错的判据 ——
    按那种口径重建会把 2980 件砍成 889 件、并把摆放全抹成收纳库。

    现在判四件事：
      1. 存在且是 list；
      2. 非空（空表会让服务端 `_ensure_furniture` 生成 2544 行默认家具并覆盖
         collect / dorm_score；只有本号 collect 也为空才允许空）；
      3. `furniture_id_seq` == max(行 id)（服务端按它续编新实例，不匹配会撞 id）；
      4. 每行的 furniture_id 都能在本号 collect 图鉴里找到。
    """
    findings = []
    collect = l1.get("furniture_collect_info")
    collect_ids = set()
    if isinstance(collect, list):
        for row in collect:
            if isinstance(row, dict) and row.get("furniture_id") is not None:
                collect_ids.add(str(row["furniture_id"]))

    rows = l1.get(FURNITURE_ROOT)
    max_id = 0
    unknown = []
    if FURNITURE_ROOT not in l1:
        findings.append(_finding(
            "info", "private_key", "l1#%s" % FURNITURE_ROOT, None,
            "键缺失（无法判断结构是否自洽）"))
    elif not isinstance(rows, list):
        findings.append(_finding(
            "high", "private_key", "l1#%s" % FURNITURE_ROOT, rows,
            "类型不是 list"))
    elif not rows:
        if collect_ids:
            findings.append(_finding(
                "high", "private_key", "l1#%s" % FURNITURE_ROOT, rows,
                "空表但本号 collect 有 %d 种：服务端会生成 2544 行默认家具并"
                "覆盖 furniture_collect_info / dorm_score_info"
                % len(collect_ids)))
        else:
            findings.append(_finding(
                "info", "private_key", "l1#%s" % FURNITURE_ROOT, rows,
                "空表且本号 collect 也为空：允许（服务端按新号初始化）"))
    else:
        for row in rows:
            if not isinstance(row, dict):
                continue
            n = _as_int(row.get("id"))
            if n is not None:
                max_id = max(max_id, n)
            fid = row.get("furniture_id")
            if collect_ids and fid is not None and str(fid) not in collect_ids:
                unknown.append(str(fid))
        if unknown:
            uniq = sorted(set(unknown))
            findings.append(_finding(
                "high", "private_key", "l1#%s" % FURNITURE_ROOT,
                "list %d 项" % len(rows),
                "有 %d 件的 furniture_id 不在本号 collect 图鉴里：%s"
                % (len(uniq), ", ".join(uniq[:8]))))

    if "furniture_id_seq" not in l1:
        findings.append(_finding(
            "info", "private_key", "l1#furniture_id_seq", None,
            "键缺失（无法判断是否与 max(id) 自洽）"))
    else:
        seq = l1["furniture_id_seq"]
        seq_num = _as_int(seq)
        if seq_num is None:
            findings.append(_finding(
                "high", "private_key", "l1#furniture_id_seq", seq,
                "不是整数（应为 max(家具行 id)）"))
        elif isinstance(rows, list) and rows and seq_num != max_id:
            findings.append(_finding(
                "high", "private_key", "l1#furniture_id_seq", seq,
                "应为 max(家具行 id)=%d，实际 %s：服务端续编新家具会撞 id"
                % (max_id, seq_num)))
    return findings


def check_private_keys(l1: dict) -> list:
    findings = check_furniture(l1)
    for key in PRIVATE_KEYS:
        if key in FURNITURE_KEYS:
            continue                  # 已由 check_furniture 判定
        if key not in l1:
            # 缺键不等于脏，但服务端按这些键读数据，缺了要让人看见。
            findings.append(_finding(
                "info", "private_key", "l1#%s" % key, None,
                "键缺失（无法判断是否干净；导出流程的模板打底应保证它存在）"))
            continue
        value = l1[key]
        if _is_blank(value):
            continue
        allowed = ALLOWED_NONEMPTY.get(key)
        if allowed is not None and value in allowed:
            continue
        detail = ""
        if key == "blackcard_granted":
            detail = "黑卡赠送标记非 0：新号导入后拿不到首登黑卡"
        findings.append(_finding("high", "private_key", "l1#%s" % key,
                                 value, detail))
    return findings


# ------------------------------------------------------------------ 2) 实例 id
def _add_instance(segs, value, findings, detail) -> None:
    loc = _render_path(segs)
    if _is_blank(value):
        # 0 / "" 是空槽，不是引用；记 info 便于排查，但不阻断。
        findings.append(_finding("info", "instance_id", loc, value,
                                 detail + "（空槽）"))
        return
    findings.append(_finding("high", "instance_id", loc, value, detail))


def _check_field(segs, key, value, findings, sink) -> None:
    # 家具行内的 id / furniture_id 是家具实例，本来就该有 —— 排除。
    if segs and segs[0] == FURNITURE_ROOT and key in FURNITURE_OWN_FIELDS:
        return
    if key in INSTANCE_FIELDS:
        _emit(segs, value, findings, sink,
              "%s 指向某号的人形/妖精/梯队实例" % key)
        return
    if key in EQUIP_FIELDS and len(segs) >= 2 and segs[-2] == "equips":
        _emit(segs, value, findings, sink, "equips.%s 是装备实例 id" % key)
        return
    if key == "id" and segs and segs[0] == "squad_skill_slot":
        _emit(segs, value, findings, sink, "squad_skill_slot 的 id 是人形实例 id")


def _emit(segs, value, findings, sink, detail) -> None:
    """私有键子树内 → high；本号自身数据表内 → 只进 observations。"""
    root = segs[0] if segs else ""
    if root in PRIVATE_KEY_SET:
        _add_instance(segs, value, findings, detail)
        return
    if _is_blank(value):
        return
    sink.append({"location": _render_path(segs), "value": value,
                 "root": root, "detail": detail})


def _walk(node, segs, findings, sink) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            child = segs + (key,)
            _check_field(child, key, value, findings, sink)
            _walk(value, child, findings, sink)
    elif isinstance(node, list):
        for idx, value in enumerate(node):
            _walk(value, segs + (idx,), findings, sink)


def check_instances(l1: dict) -> tuple:
    """返回 (findings, observations)。

    observations 是本号自己数据表里的实例 id 引用（正常数据），
    只汇总计数供人核对，不算问题。
    """
    findings = []
    sink = []
    _walk(l1, (), findings, sink)

    observations = {}
    for item in sink:
        entry = observations.setdefault(item["root"], {"count": 0,
                                                       "fields": set()})
        entry["count"] += 1
        entry["fields"].add(item["location"].rsplit(".", 1)[-1]
                            .split("[")[0])
    summary = [{"root": root, "count": v["count"],
                "fields": sorted(v["fields"])}
               for root, v in sorted(observations.items())]
    return findings, summary


# ------------------------------------------------------------------ 3) 凭据
def check_credentials(l1: dict) -> list:
    findings = []
    ui = l1.get("user_info")
    if not isinstance(ui, dict):
        findings.append(_finding("high", "credential", "l1#user_info", None,
                                 "user_info 缺失或不是对象"))
        return findings
    for key in CREDENTIAL_FIELDS:
        value = ui.get(key)
        if _is_blank(value):
            continue
        findings.append(_finding(
            "high", "credential", "user_info.%s" % key, value,
            "导出者账号的凭据样式字段非空（服务端不读，但会带出账号痕迹）"))
    return findings


# ------------------------------------------------------------------ 4) 好友
def check_friends(members: dict) -> list:
    data = members.get(FRIENDS_PATH)
    if data is None:
        return []
    try:
        obj = json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return [_finding("info", "friends", FRIENDS_PATH, None,
                         "data/friends.json 存在但不是合法 JSON")]
    rows = len(obj) if isinstance(obj, (list, dict)) else 0
    if rows <= 0:
        return []
    return [_finding("info", "friends", FRIENDS_PATH, rows,
                     "好友 %d 行：按用户决定保留，不算问题" % rows)]


# ------------------------------------------------------------------ 读包
def read_members(zip_path) -> dict:
    """成员名 → 字节。只读，不做契约白名单（审计要看到一切）。"""
    path = Path(zip_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError("存档包不存在：%s" % path)
    members = {}
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            name = info.filename.replace("\\", "/")
            if name.startswith("/") or ".." in name.split("/"):
                raise ValueError("zip 内出现可疑路径：%r" % info.filename)
            members[name] = zf.read(info)
    return members


def audit(zip_path) -> dict:
    members = read_members(zip_path)
    findings = []
    observations = []
    l1 = None
    l1_error = None

    if L1_PATH not in members:
        findings.append(_finding("high", "structure", L1_PATH, None,
                                 "包内缺 l1，无法审计账号数据"))
    else:
        try:
            l1 = json.loads(members[L1_PATH].decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            l1_error = "l1 不是合法 JSON：%s" % exc
        else:
            if not isinstance(l1, dict):
                l1_error = "l1 不是对象（%s）" % type(l1).__name__
                l1 = None

    if l1 is not None:
        findings.extend(check_private_keys(l1))
        inst_findings, observations = check_instances(l1)
        findings.extend(inst_findings)
        findings.extend(check_credentials(l1))
    elif l1_error:
        findings.append(_finding("high", "structure", L1_PATH, None, l1_error))

    findings.extend(check_friends(members))

    high = sum(1 for f in findings if f["level"] == "high")
    info = sum(1 for f in findings if f["level"] == "info")
    ui = (l1 or {}).get("user_info") if isinstance(l1, dict) else None
    return {
        "pack": str(Path(zip_path).expanduser().resolve()),
        "members": sorted(members),
        "member_count": len(members),
        "uid": str(ui.get("id")) if isinstance(ui, dict) and ui.get("id") else None,
        "name": ui.get("name") if isinstance(ui, dict) else None,
        "l1_key_count": len(l1) if isinstance(l1, dict) else None,
        "findings": findings,
        "observations": observations,
        "counts": {"high": high, "info": info},
        "ok": high == 0,
    }


# ------------------------------------------------------------------ 输出
def _print_human(report: dict) -> None:
    print("GF 存档包审计")
    print("  包：%s" % report["pack"])
    print("  成员 %d 个：%s"
          % (report["member_count"], ", ".join(report["members"])))
    if report.get("uid") or report.get("name"):
        print("  l1：uid=%s name=%s 键=%s"
              % (report.get("uid"), report.get("name"),
                 report.get("l1_key_count")))
    print()

    grouped = {}
    for f in report["findings"]:
        grouped.setdefault(f["category"], []).append(f)

    for category in CATEGORY_ORDER:
        items = grouped.get(category)
        if not items:
            continue
        print("[%s] %s —— %d 条"
              % ("HIGH" if any(i["level"] == "high" for i in items) else "INFO",
                 CATEGORY_TITLES.get(category, category), len(items)))
        for item in items:
            value = item.get("value")
            if isinstance(value, str):
                shown = json.dumps(value, ensure_ascii=False)
            elif value is None:
                shown = "-"
            else:
                shown = json.dumps(value, ensure_ascii=False)
            print("  [%s] %s = %s"
                  % (item["level"].upper(), item["location"], shown))
            if item.get("detail"):
                print("         %s" % item["detail"])
        print()

    counts = report["counts"]
    print("合计：high %d，info %d" % (counts["high"], counts["info"]))
    if report.get("observations"):
        print()
        print("[正常数据] 本号自身数据表里的实例 id 引用（不算问题，仅供参考）")
        for row in report["observations"]:
            print("  %-30s %4d 处  %s"
                  % (row["root"], row["count"], ", ".join(row["fields"])))
    print()
    if counts["high"]:
        print("结论：不通过 —— 有 %d 个 high 级发现" % counts["high"])
    else:
        print("结论：干净 —— 没有账号私有数据漏进包里")


def main(argv=None) -> int:
    _utf8_stdio()
    parser = argparse.ArgumentParser(
        prog="audit_pack",
        description="审计 .gfsave.zip 是否带出导出者的私有键 / 实例 id / 凭据")
    parser.add_argument("pack", help="存档包路径（save-<uid>-<yyyymmdd>.gfsave.zip）")
    parser.add_argument("--strict", action="store_true",
                        help="有任一 high 级发现时退出码 1")
    parser.add_argument("--json", action="store_true",
                        help="输出机器可读 JSON")
    args = parser.parse_args(argv)

    try:
        report = audit(args.pack)
    except FileNotFoundError as exc:
        print("[错误] %s" % exc, file=sys.stderr)
        return 2
    except zipfile.BadZipFile as exc:
        print("[错误] 不是有效的 zip（或 CRC 已损坏）：%s —— %s"
              % (args.pack, exc), file=sys.stderr)
        return 2
    except ValueError as exc:
        print("[错误] %s" % exc, file=sys.stderr)
        return 2
    except OSError as exc:
        print("[错误] 读包失败：%s" % exc, file=sys.stderr)
        return 2

    report["strict"] = bool(args.strict)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        _print_human(report)

    if args.strict and report["counts"]["high"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
