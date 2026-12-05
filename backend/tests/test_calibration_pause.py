"""校准撤回暂停、读数状态流转与恢复补判的契约测试。

覆盖业务要点：
- 只能对已撤回校准按设备 + 时段登记暂停凭据，重复登记被拒绝；
- 暂停只作用于对应设备与受影响时段，另一台检定有效设备的读数继续确认；
- 暂停期间采集端继续收原始值，新读数自动挂账且原始值随时可取回；
- 生效暂停阻断读数确认，被撤校准不能作为当前依据向下游交付；
- 恢复后无有效校准则读数交回待复核；新校准补判成功后只保留一份最终结果（幂等）；
- 补判失败不吞掉待确认读数，可换有效校准重试；
- 已对外确认 / 已归集的记录保留原校准编号且不被翻案。
"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

# 在导入 app 之前指向隔离库，保证模块级 store 单例与暂停库都落在临时目录。
_TEMP = tempfile.mkdtemp()
os.environ["WORKBENCH_DB"] = str(Path(_TEMP) / "workbench.sqlite3")
os.environ["CALIBRATION_PAUSE_DB"] = str(Path(_TEMP) / "pause.sqlite3")

from fastapi import HTTPException  # noqa: E402

from app import calibration_pause as cp  # noqa: E402
from app.services import service_for  # noqa: E402
from app.store import store  # noqa: E402


class CalibrationPauseTests(unittest.TestCase):
    def setUp(self):
        # 每个用例清空临时库中的业务表，重新播种示例数据。
        for module in ("calibration", "raw_reading"):
            with store.edit(module):
                store.rows(module).clear()
        with cp.database() as conn:
            for table in ("pauses", "pause_readings", "readjudications"):
                conn.execute(f"DELETE FROM {table}")
        self.calibration = service_for("calibration")
        self.raw_reading = service_for("raw_reading")

    def _calibration(self, sensor: str, coefficient: str, code: str):
        entry, _ = self.calibration.create_entry({
            "传感器编号": sensor, "校准方法": "标准法", "校准系数": coefficient,
            "校准日期": "2026-11-01", "登记编号": code,
        })
        confirmed, _ = self.calibration.run_action(entry["id"], "登记校准")
        self.assertEqual(confirmed["status"], "已确认")
        return entry["id"]

    def _reading(self, sensor: str, moment: str, value: str, code: str | None = None):
        entry, missing = self.raw_reading.create_entry({
            "传感器编号": sensor, "采集时刻": moment, "数值": value,
            "单位": "mm", "登记编号": code,
        })
        self.assertFalse(missing)
        return entry

    def _withdraw(self, calibration_id: int):
        withdrawn, _ = self.calibration.run_action(calibration_id, "撤回记录")
        self.assertEqual(withdrawn["status"], "已撤回")

    def _issue_pause(self, calibration_id: int, sensor: str):
        return cp.issue_pause(cp.PauseIssue(**{
            "校准编号": calibration_id,
            "传感器编号": sensor,
            "影响起始时刻": "2026-11-10T00:00",
            "影响结束时刻": "2026-11-10T23:59",
        }))

    def test_pause_requires_withdrawn_calibration_and_matching_sensor(self):
        calibration_id = self._calibration("DEV-A", "2", "CAL-A1")
        with self.assertRaises(HTTPException) as error:
            self._issue_pause(calibration_id, "DEV-A")
        self.assertEqual(error.exception.status_code, 409)

        self._withdraw(calibration_id)
        with self.assertRaises(HTTPException) as error:
            self._issue_pause(calibration_id, "DEV-OTHER")
        self.assertEqual(error.exception.status_code, 409)

        pause = self._issue_pause(calibration_id, "DEV-A")
        self.assertEqual(pause["状态"], "生效中")
        self.assertEqual(pause["暂停凭据编号"], "PAUS-0001")
        # 同一被撤校准不能重复登记生效凭据。
        with self.assertRaises(HTTPException) as error:
            self._issue_pause(calibration_id, "DEV-A")
        self.assertEqual(error.exception.status_code, 409)

    def test_pause_scopes_only_affected_device_and_window(self):
        cal_a = self._calibration("DEV-A", "2", "CAL-A1")
        cal_b = self._calibration("DEV-B", "3", "CAL-B1")
        r61 = self._reading("DEV-A", "2026-11-10T08:00", "10", "R61")
        r_other = self._reading("DEV-B", "2026-11-10T08:05", "4", "R62")
        r_outside = self._reading("DEV-A", "2026-11-12T08:00", "5")
        self._withdraw(cal_a)

        pause = self._issue_pause(cal_a, "DEV-A")
        self.assertEqual(pause["受影响读数编号"], [r61["id"]])

        affected = store.find("raw_reading", r61["id"])
        self.assertEqual(affected["status"], "暂停确认")
        self.assertEqual(affected["暂停凭据编号"], pause["暂停凭据编号"])
        self.assertEqual(affected["原校准编号"], "CAL-A1")
        # 另一台检定有效的设备、窗口外读数均不受影响。
        self.assertEqual(store.find("raw_reading", r_other["id"])["status"], "草稿")
        self.assertEqual(store.find("raw_reading", r_outside["id"])["status"], "草稿")
        # 有效设备继续确认。
        confirmed, message = self.raw_reading.run_action(r_other["id"], "提交确认")
        self.assertIsNotNone(confirmed, message)
        self.assertEqual(confirmed["status"], "待确认")
        self.assertEqual(cal_b, store.find("calibration", cal_b)["id"])

    def test_collection_continues_and_raw_values_remain_retrievable(self):
        cal_a = self._calibration("DEV-A", "2", "CAL-A1")
        r61 = self._reading("DEV-A", "2026-11-10T08:00", "10", "R61")
        self._withdraw(cal_a)
        pause = self._issue_pause(cal_a, "DEV-A")

        # 暂停期间新原始值照常登记并自动挂账，绝不拒收。
        late = self._reading("DEV-A", "2026-11-10T09:00", "12")
        self.assertEqual(late["status"], "暂停确认")
        self.assertEqual(late["暂停凭据编号"], pause["暂停凭据编号"])
        self.assertEqual(late["原校准编号"], "CAL-A1")

        view = cp.pause_readings(pause["id"])
        self.assertEqual(view["可补判数量"], 2)
        self.assertEqual(
            {item["读数编号"] for item in view["读数"]}, {r61["id"], late["id"]})
        self.assertEqual(
            {item["原始值"] for item in view["读数"]}, {"10", "12"})
        self.assertTrue(all(item["可补判"] for item in view["读数"]))

    def test_active_pause_blocks_confirmation_and_delivery_basis(self):
        cal_a = self._calibration("DEV-A", "2", "CAL-A1")
        r61 = self._reading("DEV-A", "2026-11-10T08:00", "10", "R61")
        self._withdraw(cal_a)
        pause = self._issue_pause(cal_a, "DEV-A")

        for action in ("提交确认", "持久化读数"):
            entry, message = self.raw_reading.run_action(r61["id"], action)
            self.assertIsNone(entry)
            self.assertIn(pause["暂停凭据编号"], message)
        # 被阻断后读数仍是暂停确认、未向下游交付。
        self.assertEqual(store.find("raw_reading", r61["id"])["status"], "暂停确认")

    def test_resume_holds_readings_until_new_calibration_arrives(self):
        cal_a = self._calibration("DEV-A", "2", "CAL-A1")
        r61 = self._reading("DEV-A", "2026-11-10T08:00", "10", "R61")
        self._withdraw(cal_a)
        pause = self._issue_pause(cal_a, "DEV-A")

        resumed = cp.resume_pause(pause["id"], cp.ResumeRequest())
        self.assertEqual(resumed["状态"], "已恢复")
        self.assertEqual(store.find("raw_reading", r61["id"])["status"], "待复核")

        # 无有效校准时确认仍被挡，读数留给新校准补判，不拿被撤校准交付。
        entry, message = self.raw_reading.run_action(r61["id"], "提交确认")
        self.assertIsNone(entry)
        self.assertIn("待复核", message)
        with self.assertRaises(HTTPException) as error:
            cp.resume_pause(pause["id"], cp.ResumeRequest())
        self.assertEqual(error.exception.status_code, 409)

    def test_readjudication_succeeds_and_is_idempotent_with_single_final_result(self):
        cal_a = self._calibration("DEV-A", "2", "CAL-A1")
        r61 = self._reading("DEV-A", "2026-11-10T08:00", "10", "R61")
        late = self._reading("DEV-A", "2026-11-10T09:00", "12")
        self._withdraw(cal_a)
        pause = self._issue_pause(cal_a, "DEV-A")
        cp.resume_pause(pause["id"], cp.ResumeRequest())

        new_cal = self._calibration("DEV-A", "1.5", "CAL-A2")
        # 刚撤的校准不能当补判依据。
        with self.assertRaises(HTTPException) as error:
            cp.readjudicate(pause["id"],
                            cp.ReadjudicateRequest(**{"新校准编号": cal_a}))
        self.assertEqual(error.exception.status_code, 409)

        result = cp.readjudicate(
            pause["id"], cp.ReadjudicateRequest(**{"新校准编号": new_cal}))
        values = {item["reading_id"]: item["calibrated_value"]
                  for item in result["补判结果"]}
        self.assertEqual(values[r61["id"]], "15")
        self.assertEqual(values[late["id"]], "18")

        decided = store.find("raw_reading", r61["id"])
        self.assertEqual(decided["status"], "已确认")
        self.assertEqual(decided["校准编号"], "CAL-A2")
        self.assertEqual(decided["校准后数值"], "15")
        # 已对外确认的记录仍带原校准编号。
        self.assertEqual(decided["原校准编号"], "CAL-A1")

        # 重复恢复同一校准只给一份最终结果。
        repeated = cp.readjudicate(
            pause["id"], cp.ReadjudicateRequest(**{"新校准编号": new_cal}))
        self.assertEqual(len(repeated["补判结果"]), 2)
        with cp.database() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM readjudications WHERE pause_id=?",
                (pause["id"],)).fetchone()[0]
        self.assertEqual(count, 2)

    def test_failed_readjudication_keeps_reading_and_allows_retry(self):
        cal_a = self._calibration("DEV-A", "2", "CAL-A1")
        r61 = self._reading("DEV-A", "2026-11-10T08:00", "10", "R61")
        self._withdraw(cal_a)
        pause = self._issue_pause(cal_a, "DEV-A")
        cp.resume_pause(pause["id"], cp.ResumeRequest())

        bad_cal = self._calibration("DEV-A", "无法换算", "CAL-BAD")
        failed = cp.readjudicate(
            pause["id"], cp.ReadjudicateRequest(**{"新校准编号": bad_cal}))
        self.assertEqual(failed["待复核读数编号"], [r61["id"]])
        held = store.find("raw_reading", r61["id"])
        self.assertEqual(held["status"], "待复核")
        self.assertTrue(held["可补判"])
        # 读数没有丢：换有效校准重试成功。
        good_cal = self._calibration("DEV-A", "1.5", "CAL-A2")
        retried = cp.readjudicate(
            pause["id"], cp.ReadjudicateRequest(**{"新校准编号": good_cal}))
        self.assertEqual(
            retried["补判结果"][0]["calibrated_value"], "15")
        self.assertEqual(
            store.find("raw_reading", r61["id"])["status"], "已确认")

    def test_confirmed_and_aggregated_records_are_not_reopened(self):
        cal_a = self._calibration("DEV-A", "2", "CAL-A1")
        r61 = self._reading("DEV-A", "2026-11-10T08:00", "10", "R61")
        # 暂停前已对外确认的读数。
        self.raw_reading.run_action(r61["id"], "持久化读数")
        self.assertEqual(store.find("raw_reading", r61["id"])["status"], "已确认")
        # 暂停前已进入归集的读数：后续即使出现在挂账表里也不得翻案。
        aggregated = self._reading("DEV-A", "2026-11-10T11:00", "7")
        with store.edit("raw_reading"):
            store.find("raw_reading", aggregated["id"])["已归集"] = True

        self._withdraw(cal_a)
        pause = self._issue_pause(cal_a, "DEV-A")

        confirmed = store.find("raw_reading", r61["id"])
        self.assertEqual(confirmed["status"], "已确认")
        self.assertEqual(confirmed["原校准编号"], "CAL-A1")
        # 已归集读数在登记暂停时就被排除在挂账之外，状态保持不变。
        self.assertEqual(
            store.find("raw_reading", aggregated["id"])["status"], "草稿")
        with cp.database() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO pause_readings(pause_id, reading_id) VALUES (?,?)",
                (pause["id"], aggregated["id"]))
        new_cal = self._calibration("DEV-A", "1.5", "CAL-A2")
        cp.readjudicate(pause["id"],
                        cp.ReadjudicateRequest(**{"新校准编号": new_cal}))
        self.assertEqual(
            store.find("raw_reading", aggregated["id"])["status"], "草稿")


if __name__ == "__main__":
    unittest.main()
