#!/usr/bin/env python3
"""演练样例脚本：通过 HTTP 驱动 Web 服务跑完整回收流程。

用法：
  1. 先启动服务：docker compose up --build   （或 python app.py）
  2. python demo.py            # 样例 1：全失效块，零搬迁回收
  3. python demo.py --case 2   # 样例 2：混合块，逐页搬迁后擦除
  4. python demo.py --case 3   # 映射丢失在线重建（标签读 + 重建中读写/GC 交错）
  5. python demo.py --case 2 --stop-after 3   # 演示中途停掉进程再重启续跑

重启续跑演练（手动）：
  python demo.py --case 2 --stop-after 3
  # 重启：docker compose restart（或重新 python app.py，data/flash.db 保留）
  python demo.py --resume

映射重建重启续扫演练：
  python demo.py --case 3 --stop-after 3
  docker compose restart
  python demo.py --case 3 --resume
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

BASE = os.environ.get("FLASH_BASE", "http://127.0.0.1:5000")


def call(path: str, data: dict | None = None) -> dict:
    req = urllib.request.Request(
        BASE + path,
        data=urllib.parse.urlencode(data).encode() if data else None,
        headers={"Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode())


def state() -> dict:
    with urllib.request.urlopen(BASE + "/api/state", timeout=10) as resp:
        return json.loads(resp.read().decode())["state"]


def show(s: dict) -> None:
    gc = s["gc"]
    gc_text = (
        f"回收中 B{gc['block_id']} 下一位置#{gc['next_off']}"
        if gc["active"] else "回收空闲"
    )
    rec = s["recovery"]
    rec_text = (
        f"重建中 已扫{rec['scanned_blocks']}/{rec['total_blocks']}"
        f" 映射{rec['mapping_count']}条"
        if rec["active"] else f"重建空闲(映射{rec['mapping_count']}条)"
    )
    print(
        f"  主机写={s['stats']['host_writes']} 搬迁写={s['stats']['relocation_writes']} "
        f"总擦除={s['stats']['total_erases']} 空白页={s['stats']['free_pages']} "
        f"(块外 {s['stats']['free_pages_outside_reclaim']}) | {gc_text} | {rec_text}"
    )
    for b in s["blocks"]:
        cells = []
        for p in b["pages"]:
            if p["state"] == "VALID":
                cells.append(f"P{p['ppn']}=V(L{p['lpn']})")
            else:
                cells.append(f"P{p['ppn']}={p['state'][0]}")
        flag = " ✓已扫" if rec["active"] and b["recovered_scanned"] else ""
        print(f"    B{b['block_id']}(擦{b['erases']}{flag}): " + " ".join(cells))


def run_case(case: int, stop_after: int | None) -> None:
    print(f"== 载入演练样例 {case} ==")
    call(f"/demo/{case}")
    show(state())
    print("== 逐页推进回收（每次点击只处理一个物理页） ==")
    for i in range(6):
        if stop_after is not None and i >= stop_after:
            print(f"-- 已推进 {stop_after} 步，现在重启服务后执行 python demo.py --resume --case {case}")
            return
        r = call("/gc")
        info = r.get("info", {})
        print(f"  步骤{i + 1}: {info.get('message', r.get('error'))}")
        show(state())
        if info.get("action") in ("erased", "idle_no_candidate"):
            break

    if case == 2:
        print("== 额外演示：改写一个逻辑页，观察旧页失效、新页落到别处 ==")
        r = call("/write", {"lpn": "2", "content": "after-gc"})
        print("  " + (r.get("message") or r.get("error")))
        show(state())


def resume(case: int) -> None:
    print("== 重启后续跑：当前持久化状态 ==")
    show(state())
    for i in range(6):
        r = call("/gc")
        info = r.get("info", {})
        print(f"  续跑步骤: {info.get('message', r.get('error'))}")
        show(state())
        if info.get("action") in ("erased", "idle_no_candidate"):
            break
    print("== 校验逻辑页内容仍可读 ==")
    s = state()
    for l in s["lpns"]:
        if l["content"] is not None:
            print(f"  LPN{l['lpn']} @ P{l['ppn']}: {l['content']}")


def run_case_3(stop_after: int | None) -> None:
    """映射丢失在线重建：标签读、重建中读写/GC 交错、重启续扫。"""
    print("== 载入演练样例 2 作为数据底座（16 个逻辑页均已写入） ==")
    call("/demo/2")
    print("== 清空映射，模拟逻辑页映射表故障 ==")
    r = call("/recover/lose")
    print("  " + r.get("message", r.get("error", "")))
    show(state())
    print("== 映射全丢但数据可读：读 LPN10（尚未扫到，应走物理页标签） ==")
    r = call("/read", {"lpn": "10"})
    print("  " + r.get("message", r.get("error", "")))
    print("== 逐块重建，两步之间照常主机写与回收推进 ==")
    for i in range(7):  # 6 次扫描 + 1 次收尾校验
        if stop_after is not None and i >= stop_after:
            print(f"-- 已推进 {stop_after} 步重建，重启服务后执行 "
                  f"python demo.py --case 3 --resume 可接着扫")
            return
        r = call("/recover/step")
        info = r.get("info", {})
        print(f"  重建步骤{i + 1}: {info.get('message', r.get('error'))}")
        # 第 2 次扫描后主机改写一个尚未扫到的 LPN（LPN10 位于 B2）
        if i == 1:
            w = call("/write", {"lpn": "10", "content": "rewritten-during-recovery"})
            print("  交错主机写: " + (w.get("message") or w.get("error", "")))
            rr = call("/read", {"lpn": "10"})
            print("  立刻读回: " + rr.get("message", rr.get("error", "")))
        # 第 3 次扫描后推进一次回收（若有失效块）
        if i == 2:
            g = call("/gc")
            print("  交错回收: " + (g.get("info", {}).get("message", g.get("error", ""))))
        show(state())
        if info.get("action") == "recovered":
            break
    print("== 重建完成：抽查读来源与最近值 ==")
    for lpn in ("2", "10", "15"):
        r = call("/read", {"lpn": lpn})
        print("  " + r.get("message", r.get("error", "")))


def resume_recovery() -> None:
    print("== 重启后续扫：当前持久化状态 ==")
    show(state())
    for i in range(7):
        r = call("/recover/step")
        info = r.get("info", {})
        print(f"  续扫步骤: {info.get('message', r.get('error'))}")
        show(state())
        if info.get("action") in ("recovered", "idle_not_needed"):
            break
    print("== 校验全部逻辑页读值与来源 ==")
    s = state()
    for l in s["lpns"]:
        if l["content"] is not None:
            print(f"  LPN{l['lpn']} @ P{l['ppn']} [{l['source']}]: {l['content']}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--case", type=int, choices=(1, 2, 3), default=1)
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--stop-after", type=int, default=None)
    args = ap.parse_args()
    try:
        if args.resume:
            if args.case == 3:
                resume_recovery()
            else:
                resume(args.case)
        elif args.case == 3:
            run_case_3(args.stop_after)
        else:
            run_case(args.case, args.stop_after)
    except urllib.error.URLError:
        print(f"无法连接 {BASE}，请先启动服务（docker compose up --build 或 python app.py）")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
