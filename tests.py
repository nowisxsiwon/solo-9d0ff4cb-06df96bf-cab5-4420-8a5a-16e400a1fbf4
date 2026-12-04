"""自测：回收中改写、空间不足拒绝、重启续跑等关键路径。

运行：python -m unittest -v tests.py
（无需外部依赖，Flask 不可用时自动降级为直接测存储层）
"""
import os
import sqlite3
import tempfile
import unittest

try:
    from flask import Flask  # noqa: F401
    HAVE_FLASK = True
except ImportError:  # 极简环境下仍可验证存储层逻辑
    HAVE_FLASK = False

from storage import (
    BLOCK_COUNT,
    FREE,
    FREE_FLOOR,
    INVALID,
    LPN_COUNT,
    PAGES_PER_BLOCK,
    TOTAL_PAGES,
    VALID,
    FlashError,
    FlashStorage,
)


class StorageCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "test.db")
        self.st = FlashStorage(self.db)

    def tearDown(self):
        self.st.close()
        self.tmp.cleanup()

    def _page(self, ppn):
        return self.st.conn.execute(
            "SELECT * FROM pages WHERE ppn=?", (ppn,)
        ).fetchone()

    def _state(self):
        return self.st.state()

    def _finish_gc(self):
        """把当前回收流程走完（最多一个块的页数 + 选块一步）。"""
        steps = []
        for _ in range(PAGES_PER_BLOCK + 1):
            r = self.st.gc_step()
            steps.append(r)
            if r.get("action") == "erased" or r.get("action") == "idle_no_candidate":
                break
        return steps

    # 1. 初始几何 ----------------------------------------------------------
    def test_01_initial_geometry(self):
        s = self._state()
        self.assertEqual(len(s["blocks"]), BLOCK_COUNT)
        self.assertEqual(s["stats"]["free_pages"], TOTAL_PAGES)
        self.assertEqual(s["stats"]["host_writes"], 0)
        self.assertEqual(s["stats"]["relocation_writes"], 0)
        self.assertEqual(s["stats"]["total_erases"], 0)
        self.assertFalse(s["gc"]["active"])
        for ppn in range(TOTAL_PAGES):
            self.assertEqual(self._page(ppn)["state"], FREE)

    # 2. 写入 out-of-place 更新、读回最近成功内容 ---------------------------
    def test_02_write_invalidate_and_read(self):
        self.st.write_host(0, "hello")
        self.assertEqual(self._page(0)["state"], VALID)
        info = self.st.write_host(0, "world")
        self.assertEqual(info["old_ppn"], 0)
        self.assertEqual(self._page(0)["state"], INVALID)  # 旧页失效
        self.assertEqual(self._page(info["ppn"])["state"], VALID)
        r = self.st.read_page(0)
        self.assertEqual(r["content"], "world")           # 读回最近成功写入
        self.assertEqual(r["ppn"], info["ppn"])
        self.assertEqual(self._state()["stats"]["host_writes"], 2)

    # 3. 平时 4 空白页底线：触及底线拒绝、原值保留 --------------------------
    def test_03_free_floor_rejection_preserves_value(self):
        # 20 次写：16 次首写 + 4 次改写，写完剩 24-20 = 4 个空白页
        for lpn in range(LPN_COUNT):
            self.st.write_host(lpn, f"v{lpn}")
        for lpn in range(4):
            self.st.write_host(lpn, f"u{lpn}")
        self.assertEqual(self._state()["stats"]["free_pages"], FREE_FLOOR)
        with self.assertRaises(FlashError) as ctx:
            self.st.write_host(5, "should-fail")
        self.assertIn("至少保留", str(ctx.exception))
        # 原值保留，统计不增
        self.assertEqual(self.st.read_page(5)["content"], "v5")
        self.assertEqual(self._state()["stats"]["host_writes"], 20)
        self.assertEqual(self._state()["stats"]["free_pages"], FREE_FLOOR)

    # 4. 样例2：混合块回收，搬迁 2 页后才允许擦除 ---------------------------
    def test_04_gc_relocation_then_erase(self):
        self.st.seed_demo_2()
        s = self._state()
        # B0: PPN0/1 INVALID, PPN2/3 VALID(LPN2,LPN3)
        self.assertEqual(self._page(0)["state"], INVALID)
        self.assertEqual(self._page(1)["state"], INVALID)
        self.assertEqual(self._page(2)["state"], VALID)
        self.assertEqual(self._page(3)["state"], VALID)
        self.assertEqual(s["stats"]["free_pages"], 6)

        r1 = self.st.gc_step()  # 选块 + 处理 offset0（失效页跳过）
        self.assertTrue(self._state()["gc"]["active"])
        self.assertEqual(r1["block_id"], 0)
        self.assertEqual(r1["action"], "skipped_invalid")

        r2 = self.st.gc_step()  # offset1 失效页跳过
        self.assertEqual(r2["action"], "skipped_invalid")

        r3 = self.st.gc_step()  # offset2 有效页 LPN2 搬迁
        self.assertEqual(r3["action"], "relocated")
        self.assertEqual(r3["lpn"], 2)
        self.assertNotEqual(self.st.read_page(2)["ppn"], 2)
        self.assertEqual(self.st.read_page(2)["content"], "v2")
        self.assertEqual(self._page(2)["state"], INVALID)

        r4 = self.st.gc_step()  # offset3 有效页 LPN3 搬迁
        self.assertEqual(r4["action"], "relocated")
        r5 = self.st.gc_step()  # 4 页处理完毕，块内无有效页，擦除
        self.assertEqual(r5["action"], "erased")
        self.assertEqual(r5["erases"], 1)
        for ppn in range(4):
            self.assertEqual(self._page(ppn)["state"], FREE)
        s = self._state()
        self.assertFalse(s["gc"]["active"])
        self.assertEqual(s["stats"]["relocation_writes"], 2)
        self.assertEqual(s["blocks"][0]["erases"], 1)
        # 搬迁后逻辑读仍然正确
        for lpn in range(LPN_COUNT):
            self.assertEqual(self.st.read_page(lpn)["content"],
                             "v0-new" if lpn == 0 else
                             "v1-new" if lpn == 1 else f"v{lpn}")

    # 5. 回收中改写：保证迁完的写受理，不能保证的拒绝并保留原值 -------------
    def test_05_write_during_gc_admission(self):
        self.st.seed_demo_2()
        self.st.gc_step()  # 选 B0，跳过 PPN0
        self.st.gc_step()  # 跳过 PPN1
        self.st.gc_step()  # 搬迁 LPN2 (PPN2 -> 块外)
        # 此刻 B0 只剩 LPN3(PPN3) 一个有效页；块外空白页从 8 降到 6
        s = self._state()
        self.assertEqual(s["gc"]["block_id"], 0)

        # 把块外空白页消耗到只剩 1 个（块外共 6 个空白页，写 5 次）
        targets = [l for l in range(LPN_COUNT)
                   if l not in (3,)]  # LPN3 的有效页在回收块内，先避开
        used = 0
        for lpn in targets:
            if len(self.st._free_pages(exclude_block=0)) <= 1:
                break
            self.st.write_host(lpn, f"tight-{lpn}")
            used += 1
        self.assertEqual(len(self.st._free_pages(exclude_block=0)), 1)

        before = self.st.read_page(5)
        # 外部 LPN 的写：需求 = 剩余有效1 + 新写1 = 2 > 空白1 => 拒绝
        with self.assertRaises(FlashError) as ctx:
            self.st.write_host(5, "must-be-rejected")
        self.assertIn("空间不足", str(ctx.exception))
        self.assertEqual(self.st.read_page(5), before)  # 原值保留

        # 回收块内 LPN3 的写：旧页即剩余的那 1 个有效页，需求 = 1，受理
        info = self.st.write_host(3, "lpn3-rewrite")
        self.assertEqual(info["accepted"], True)
        self.assertEqual(self.st.read_page(3)["content"], "lpn3-rewrite")
        self.assertEqual(self._page(3)["state"], INVALID)
        # B0 已无有效页：处理完 offset3（失效跳过），再一步擦除
        r = self.st.gc_step()
        self.assertEqual(r["action"], "skipped_invalid")
        r = self.st.gc_step()
        self.assertEqual(r["action"], "erased")

    # 6. 回收中所有落点都在回收块之外 --------------------------------------
    def test_06_writes_never_land_in_reclaim_block(self):
        self.st.seed_demo_2()
        self.st.gc_step()
        reclaim = self._state()["gc"]["block_id"]
        info = self.st.write_host(8, "outside-only")
        self.assertNotEqual(info["block_id"], reclaim)
        # 搬迁落点同样在块外
        r = self.st.gc_step()  # skip PPN1
        r = self.st.gc_step()  # relocate LPN2
        self.assertEqual(r["action"], "relocated")
        self.assertNotEqual(r["new_ppn"] // PAGES_PER_BLOCK, reclaim)

    # 7. 重启续跑：重新打开同一个 DB，回收状态保留并可继续 ------------------
    def test_07_resume_after_restart(self):
        self.st.seed_demo_2()
        self.st.gc_step()  # 选 B0
        self.st.gc_step()  # 跳过 PPN1
        self.st.gc_step()  # 搬迁 LPN2
        gc_before = self._state()["gc"]
        rel_before = self._state()["stats"]["relocation_writes"]
        host_before = self._state()["stats"]["host_writes"]
        self.st.close()

        st2 = FlashStorage(self.db)  # 模拟进程重启
        try:
            s2 = st2.state()
            self.assertTrue(s2["gc"]["active"])
            self.assertEqual(s2["gc"]["block_id"], gc_before["block_id"])
            self.assertEqual(s2["gc"]["next_off"], gc_before["next_off"])
            self.assertEqual(s2["stats"]["relocation_writes"], rel_before)
            self.assertEqual(s2["stats"]["host_writes"], host_before)
            r = st2.gc_step()  # offset3：搬迁 LPN3
            self.assertEqual(r["action"], "relocated")
            self.assertEqual(r["lpn"], 3)
            r = st2.gc_step()  # 哨兵步骤：无有效页，擦除
            self.assertEqual(r["action"], "erased")
            self.assertEqual(st2.read_page(2)["content"], "v2")
            self.assertEqual(st2.read_page(3)["content"], "v3")
        finally:
            st2.close()

    # 8. 选块策略：失效页最多优先，同数取最小块号；无候选时空转 ------------
    def test_08_block_selection_policy(self):
        self.st.seed_demo_1()  # B0/B1 各 4 个失效页
        r = self.st.gc_step()
        self.assertEqual(r["block_id"], 0)
        self._finish_gc()
        r = self.st.gc_step()
        self.assertEqual(r["block_id"], 1)
        self._finish_gc()
        r = self.st.gc_step()
        self.assertEqual(r["action"], "idle_no_candidate")

    # 9. 擦除次数按块累计，擦除后空白页可重新分配 ---------------------------
    def test_09_erase_counts_and_page_reuse(self):
        self.st.seed_demo_1()
        self._finish_gc()  # 擦 B0
        self._finish_gc()  # 擦 B1
        s = self._state()
        self.assertEqual(s["blocks"][0]["erases"], 1)
        self.assertEqual(s["blocks"][1]["erases"], 1)
        self.assertEqual(s["stats"]["total_erases"], 2)
        # 低号空白页优先复用：再次写入应落回 PPN0
        info = self.st.write_host(0, "reuse-test")
        self.assertEqual(info["ppn"], 0)
        self.assertEqual(self.st.read_page(0)["content"], "reuse-test")

    # 10. 无失效页时不能回收；未写入逻辑页读取报错 --------------------------
    def test_10_edge_cases(self):
        self.st.write_host(0, "x")
        r = self.st.gc_step()
        self.assertEqual(r["action"], "idle_no_candidate")
        with self.assertRaises(FlashError):
            self.st.read_page(15)
        with self.assertRaises(FlashError):
            self.st.write_host(99, "bad-lpn")
        with self.assertRaises(FlashError):
            self.st.write_host(0, "   ")

    # 11. 空间压力下端到端：拒绝 -> 回收腾出空间 -> 重新可写 ----------------
    def test_11_pressure_then_gc_frees_space(self):
        for lpn in range(LPN_COUNT):
            self.st.write_host(lpn, f"v{lpn}")
        for lpn in range(4):
            self.st.write_host(lpn, f"u{lpn}")  # 4 空白页，B0 全失效
        with self.assertRaises(FlashError):
            self.st.write_host(10, "blocked")
        self._finish_gc()  # B0 全失效，无搬迁直接擦除，回到 8 空白页
        self.assertEqual(self._state()["stats"]["free_pages"], 8)
        info = self.st.write_host(10, "now-ok")
        self.assertTrue(info["accepted"])
        self.assertEqual(self.st.read_page(10)["content"], "now-ok")

    # ---- 映射丢失与在线重建 ----------------------------------------------
    def _assert_one_to_one(self):
        """最终不变量：映射与当前 VALID 物理页一一对应。"""
        c = self.st.conn
        valid = {
            r["ppn"]: r["lpn"]
            for r in c.execute(
                "SELECT ppn, lpn FROM pages WHERE state=?", (VALID,)
            ).fetchall()
        }
        mappings = {
            r["lpn"]: r["ppn"]
            for r in c.execute("SELECT lpn, ppn FROM mappings").fetchall()
        }
        # 每个 VALID 页恰有一条映射指向它
        self.assertEqual(set(mappings.values()), set(valid.keys()))
        # 每条映射的页标签就是该 LPN
        for lpn, ppn in mappings.items():
            self.assertEqual(valid[ppn], lpn)
        return valid, mappings

    def _recover_all(self):
        """把重建流程走完（6 次扫描 + 1 次收尾校验）。"""
        actions = []
        for _ in range(BLOCK_COUNT + 1):
            r = self.st.recovery_step()
            actions.append(r["action"])
            if r["action"] == "recovered":
                return r, actions
        self.fail("重建未在预期步数内完成")

    # 12. 清空映射后物理页保留，未扫到的逻辑页经标签读出最近值 ---------------
    def test_12_lose_mappings_tag_reads(self):
        self.st.seed_demo_2()
        info = self.st.lose_mappings()
        self.assertEqual(info["lost_mappings"], LPN_COUNT)
        s = self._state()
        self.assertTrue(s["recovery"]["active"])
        self.assertEqual(s["recovery"]["next_block"], 0)
        self.assertEqual(s["recovery"]["mapping_count"], 0)
        # 物理页状态完全没动
        self.assertEqual(self._page(2)["state"], VALID)
        self.assertEqual(self._page(0)["state"], INVALID)
        # 16 个已写逻辑页全部能读，来源标 TAG，值是最近成功写入的值
        for lpn in range(LPN_COUNT):
            r = self.st.read_page(lpn)
            self.assertEqual(r["source"], "TAG")
            expected = (
                "v0-new" if lpn == 0 else
                "v1-new" if lpn == 1 else f"v{lpn}"
            )
            self.assertEqual(r["content"], expected)
        # 未写入过的 LPN 在映射丢失后仍读不到（没有任何 VALID 标签页）
        self.st.reset()
        self.st.write_host(0, "only-lpn0")
        self.st.lose_mappings()
        with self.assertRaises(FlashError):
            self.st.read_page(15)

    # 13. 每次推进只扫一个未扫描块；来源从 TAG 转 MAPPING；收尾一一对应 ------
    def test_13_one_block_per_step_and_sources(self):
        self.st.seed_demo_2()
        self.st.lose_mappings()
        scanned = []
        for i in range(BLOCK_COUNT):
            r = self.st.recovery_step()
            self.assertEqual(r["action"], "scanned")
            self.assertEqual(r["block_id"], i)       # 严格按 B0..B5
            self.assertEqual(r["scanned_blocks"], i + 1)
            scanned.append(i)
            # 已扫块在状态里标记
            self.assertTrue(self._state()["blocks"][i]["recovered_scanned"])
        # 重新走一遍干净流程验证来源切换
        self.st.reset()
        self.st.seed_demo_2()
        self.st.lose_mappings()
        self.st.recovery_step()  # 扫 B0：LPN2、LPN3 的映射被重建
        self.assertEqual(self.st.read_page(2)["source"], "MAPPING")
        self.assertEqual(self.st.read_page(3)["source"], "MAPPING")
        self.assertEqual(self.st.read_page(10)["source"], "TAG")
        r, _ = self._recover_all()
        self.assertEqual(r["action"], "recovered")
        self.assertEqual(r["mapping_count"], r["valid_page_count"])
        for lpn in range(LPN_COUNT):
            rr = self.st.read_page(lpn)
            self.assertEqual(rr["source"], "MAPPING")
        self._assert_one_to_one()
        self.assertFalse(self._state()["recovery"]["active"])

    # 14. 重建期间主机改写：未扫块里的旧页失效，新值可读且最终一致 -----------
    def test_14_host_write_during_recovery(self):
        self.st.seed_demo_2()
        self.st.lose_mappings()
        self.st.recovery_step()  # B0
        self.st.recovery_step()  # B1（LPN10 在 B2，尚未扫到）
        self.assertEqual(self.st.read_page(10)["source"], "TAG")
        info = self.st.write_host(10, "rewritten-mid-recovery")
        self.assertTrue(info["accepted"])
        self.assertEqual(self._page(info["old_ppn"])["state"], INVALID)
        # 新写直接补回 LPN10 的映射，读来源变为 MAPPING
        r = self.st.read_page(10)
        self.assertEqual(r["source"], "MAPPING")
        self.assertEqual(r["ppn"], info["ppn"])
        self.assertEqual(r["content"], "rewritten-mid-recovery")
        r, _ = self._recover_all()
        self.assertEqual(r["action"], "recovered")
        self.assertEqual(self.st.read_page(10)["content"],
                         "rewritten-mid-recovery")
        self._assert_one_to_one()

    # 15. 重建期间推进 GC（搬迁+擦除），收尾校验仍通过 ----------------------
    def test_15_gc_during_recovery(self):
        self.st.seed_demo_2()
        self.st.lose_mappings()
        # 先回收 B0：LPN2/LPN3 搬迁时 upsert 映射，B0 随后整块擦除
        self._finish_gc()
        self.assertEqual(self._state()["blocks"][0]["erases"], 1)
        # 搬迁产生的映射可读
        self.assertEqual(self.st.read_page(2)["source"], "MAPPING")
        self.assertEqual(self.st.read_page(2)["content"], "v2")
        # 再逐块重建：B0 已擦除（全 FREE，重建 0 条），其余块照常扫描
        r, actions = self._recover_all()
        self.assertEqual(r["action"], "recovered")
        self.assertIn("recovered", actions)
        for lpn in range(LPN_COUNT):
            self.assertEqual(
                self.st.read_page(lpn)["content"],
                "v0-new" if lpn == 0 else
                "v1-new" if lpn == 1 else f"v{lpn}",
            )
        self._assert_one_to_one()

    # 16. 重建进度持久化：重启后从下一个未扫描块接着扫 ----------------------
    def test_16_recovery_resume_after_restart(self):
        self.st.seed_demo_2()
        self.st.lose_mappings()
        for _ in range(3):  # 扫完 B0/B1/B2
            self.st.recovery_step()
        before = self._state()["recovery"]
        self.assertEqual(before["next_block"], 3)
        self.st.close()

        st2 = FlashStorage(self.db)
        try:
            s2 = st2.state()
            self.assertTrue(s2["recovery"]["active"])
            self.assertEqual(s2["recovery"]["next_block"], 3)
            for i in range(3, BLOCK_COUNT):
                r = st2.recovery_step()
                self.assertEqual(r["block_id"], i)
            r = st2.recovery_step()  # 收尾校验
            self.assertEqual(r["action"], "recovered")
            self.assertEqual(st2.read_page(7)["content"], "v7")
            # 直接对重开的实例校验一一对应
            c = st2.conn
            valid_ppns = {
                row[0]
                for row in c.execute(
                    "SELECT ppn FROM pages WHERE state=?", (VALID,)
                )
            }
            map_ppns = {row[0] for row in c.execute("SELECT ppn FROM mappings")}
            self.assertEqual(valid_ppns, map_ppns)
        finally:
            st2.close()

    # 17. 压力交错：重建/主机写/GC 交替直到完成，映射始终收敛到有效页 --------
    def test_17_interleaved_stress_converges(self):
        self.st.seed_demo_2()
        expected = {
            l: ("v0-new" if l == 0 else "v1-new" if l == 1 else f"v{l}")
            for l in range(LPN_COUNT)
        }
        self.st.lose_mappings()
        n = 0
        while self._state()["recovery"]["active"]:
            n += 1
            self.st.recovery_step()
            # 每次扫描后穿插主机写（可能被空间准入拒绝，拒绝则期望值不变）
            lpn = n % LPN_COUNT
            try:
                content = f"stress-{n}"
                self.st.write_host(lpn, content)
                expected[lpn] = content
            except FlashError:
                pass
            # 有失效块就顺手推进一次 GC
            cand = self.st.conn.execute(
                "SELECT block_id FROM pages WHERE state=? "
                "GROUP BY block_id HAVING COUNT(*)>0 LIMIT 1",
                (INVALID,),
            ).fetchone()
            if cand is not None:
                try:
                    self.st.gc_step()
                except FlashError:
                    pass
            self.assertLess(n, 200)
        # 全部逻辑页读值 == 最近一次成功写入的值
        for lpn, content in expected.items():
            self.assertEqual(self.st.read_page(lpn)["content"], content)
        self._assert_one_to_one()

    # 18. 空闲时重建空转；重复清空可重新触发 --------------------------------
    def test_18_idle_and_relose(self):
        self.st.seed_demo_2()
        r = self.st.recovery_step()
        self.assertEqual(r["action"], "idle_not_needed")
        self.st.lose_mappings()
        self.st.recovery_step()
        self.assertTrue(self._state()["recovery"]["active"])
        # 再次清空：进度归零重来
        info = self.st.lose_mappings()
        self.assertEqual(info["next_block"], 0)
        self.assertEqual(self._state()["recovery"]["next_block"], 0)
        self._recover_all()
        self._assert_one_to_one()

    # 19. 旧版数据库（无 recovery_status 表/状态行）打开即自动迁移 -----------
    def test_19_legacy_db_migration(self):
        self.st.seed_demo_2()
        self.st.close()
        c = sqlite3.connect(self.db)
        c.execute("DROP TABLE recovery_status")
        c.execute("DELETE FROM mappings")  # 模拟旧库恰好没有映射行
        c.commit()
        c.close()
        st2 = FlashStorage(self.db)  # 重新打开应自动补表补行
        try:
            row = st2.conn.execute(
                "SELECT active, next_block FROM recovery_status WHERE id=1"
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(tuple(row), (0, 0))
            # 物理数据仍在，标签读可用
            r = st2.read_page(2)
            self.assertEqual(r["source"], "TAG")
            self.assertEqual(r["content"], "v2")
            st2.lose_mappings()  # 在迁移后的旧库上触发故障与重建
            r, _ = self._recover_all_with(st2)
            self.assertEqual(r["action"], "recovered")
        finally:
            st2.close()

    @staticmethod
    def _recover_all_with(storage):
        actions = []
        for _ in range(BLOCK_COUNT + 1):
            r = storage.recovery_step()
            actions.append(r["action"])
            if r["action"] == "recovered":
                return r, actions
        raise AssertionError("重建未在预期步数内完成")


@unittest.skipUnless(HAVE_FLASK, "环境未安装 Flask，跳过 HTTP 层测试")
class HttpCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, "http.db")
        from app import create_app

        self.app = create_app(self.db)
        self.client = self.app.test_client()

    def tearDown(self):
        self.app.extensions["storage"].close()
        self.tmp.cleanup()

    def test_http_write_read_gc_and_reject(self):
        r = self.client.post("/write", data={"lpn": "0", "content": "web-hello"})
        self.assertEqual(r.status_code, 302)
        r = self.client.post("/read", data={"lpn": "0"})
        self.assertEqual(r.status_code, 302)
        # JSON API 路径
        r = self.client.post(
            "/write",
            data={"lpn": "0", "content": "web-world"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
        r = self.client.get("/api/state")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.get_json()["state"]["stats"]["host_writes"], 2)
        # 演练样例 + 回收 API
        r = self.client.post("/demo/2", headers={"Accept": "application/json"})
        self.assertEqual(r.status_code, 200)
        for _ in range(7):
            r = self.client.post("/gc", headers={"Accept": "application/json"})
            self.assertEqual(r.status_code, 200)
            if r.get_json()["info"].get("action") == "erased":
                break
        else:
            self.fail("回收未在预期步数内擦除")
        s = self.client.get("/api/state").get_json()["state"]
        self.assertFalse(s["gc"]["active"])
        self.assertEqual(s["stats"]["relocation_writes"], 2)
        # 拒绝写入返回 409
        for lpn in range(LPN_COUNT):
            self.client.post("/write", data={"lpn": str(lpn), "content": "x"})
        for lpn in range(4):
            self.client.post("/write", data={"lpn": str(lpn), "content": "y"})
        r = self.client.post(
            "/write",
            data={"lpn": "5", "content": "no-room"},
            headers={"Accept": "application/json"},
        )
        self.assertEqual(r.status_code, 409)
        self.assertFalse(r.get_json()["ok"])

    def test_http_index_renders(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("虚拟闪存卷", r.get_data(as_text=True))

    def test_http_recovery_lose_scan_and_tag_read(self):
        H = {"Accept": "application/json"}
        r = self.client.post("/demo/2", headers=H)
        self.assertEqual(r.status_code, 200)
        # 模拟映射丢失
        r = self.client.post("/recover/lose", headers=H)
        self.assertEqual(r.status_code, 200)
        self.assertTrue(r.get_json()["ok"])
        s = self.client.get("/api/state").get_json()["state"]
        self.assertTrue(s["recovery"]["active"])
        self.assertEqual(s["recovery"]["mapping_count"], 0)
        # 未扫到的逻辑页读来源为 TAG，值仍是最近写入值
        r = self.client.post("/read", data={"lpn": "10"}, headers=H)
        body = r.get_json()
        self.assertEqual(body["result"]["source"], "TAG")
        self.assertEqual(body["result"]["content"], "v10")
        self.assertIn("物理页标签", body["message"])
        # 重建期间照常主机写
        r = self.client.post(
            "/write", data={"lpn": "10", "content": "http-rewrite"}, headers=H
        )
        self.assertEqual(r.status_code, 200)
        # 推完 6 个块 + 收尾校验
        for _ in range(BLOCK_COUNT + 1):
            r = self.client.post("/recover/step", headers=H)
            self.assertEqual(r.status_code, 200)
            if r.get_json()["info"].get("action") == "recovered":
                break
        else:
            self.fail("重建未在预期步数内完成")
        s = self.client.get("/api/state").get_json()["state"]
        self.assertFalse(s["recovery"]["active"])
        r = self.client.post("/read", data={"lpn": "10"}, headers=H)
        body = r.get_json()
        self.assertEqual(body["result"]["source"], "MAPPING")
        self.assertEqual(body["result"]["content"], "http-rewrite")
        # 首页在重建场景下能正常渲染
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200)
        self.assertIn("映射", r.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
