"""原始读数领域服务：字段、状态和动作来自业务配置，数据处理骨架由基类复用。

校准撤回暂停在本模块叠加两条规则：
1. 采集端在暂停期间继续持久化原始值，新读数若落在生效暂停范围内则自动挂账为
   「暂停确认」，绝不因暂停拒收；
2. 读数确认按校准暂停凭据的状态流转——生效中阻断确认、恢复后无有效校准则交回
   待复核，被撤校准永远不能作为当前依据向下游交付。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService


class RawReadingService(BaseModuleService):
    MODULE = "raw_reading"
    ENTITY = "采集读数"
    OPERATION_TERM = "持久化读数"
    ACTION_HOLD = None
    LIST_FIELDS = ["传感器编号", "采集时刻", "数值", "单位", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["传感器编号", "采集时刻", "数值"]
    STATUS_ORDER = ["草稿", "待确认", "待复核", "暂停确认", "已确认", "已撤回"]
    ACTION_RULES = {"持久化读数": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    # 会把读数推向对外确认的动作，需要先过校准暂停凭据这一关。
    CONFIRM_ACTIONS = ("持久化读数", "提交确认")

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is not None:
            # 暂停只影响确认环节：原始值照常登记，落在暂停范围内则挂账等待补判。
            from app import calibration_pause

            calibration_pause.attach_new_reading(entry, store_=self._store())
        return entry, missing

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        if action in self.CONFIRM_ACTIONS:
            blocked = self._check_pause_gate(entry_id)
            if blocked is not None:
                return None, blocked
        return super()._run_action(entry_id, action)

    def _check_pause_gate(self, entry_id: int) -> str | None:
        """按校准暂停凭据决定读数能否确认，返回非空消息表示阻断。"""
        from app import calibration_pause
        from app.store import store

        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        sensor_code = str(entry.get("传感器编号") or "")
        moment = str(entry.get("采集时刻") or "")
        active = calibration_pause.active_pause_for(sensor_code, moment, store_=store)
        if active is not None:
            credential = active["credential"]
            entry["暂停凭据编号"] = credential
            entry["暂停状态"] = "生效中"
            entry["可补判"] = True
            entry["status"] = "暂停确认"
            entry["pending"] = True
            return (f"传感器 {sensor_code} 在 {moment} 的读数受暂停凭据 {credential} 约束，"
                    "暂停确认；原始值已留存，待校准恢复后补判")
        # 凭据已恢复但尚无有效校准时，读数交回待复核，不能拿被撤校准向下游交付。
        if entry.get("status") == "暂停确认" or (
                entry.get("暂停凭据编号") and not entry.get("校准编号")):
            latest = calibration_pause.latest_confirmed_calibration(sensor_code)
            if latest is None:
                entry["status"] = "待复核"
                entry["pending"] = True
                entry["暂停状态"] = entry.get("暂停状态") or "已恢复"
                entry["可补判"] = True
                return ("暂停凭据已恢复，但该设备暂无已确认校准，读数交回待复核，"
                        "不能以被撤校准作为当前依据")
            entry["校准编号"] = str(latest.get("登记编号")
                                    or f"CALI-ID-{latest['id']}")
        return None

    @staticmethod
    def _store():
        from app.store import store

        return store
