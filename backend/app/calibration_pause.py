"""校准撤回暂停与补判领域。

计量员撤销不合格校准后，按撤回范围（设备 + 受影响时段）登记一份「校准暂停凭据」。
暂停只阻断对应设备、对应时段读数的确认与下游交付，原始值采集始终继续；校准恢复后
按新校准对挂起读数补判。暂停凭据、凭据-读数挂账、补判结果各自独立建表，补判表以
（凭据、读数）为主键，重复恢复同一校准只产出一份最终结果。

与 dispatch_feature 一致使用独立 SQLite 库（CALIBRATION_PAUSE_DB），每次接口调用是
一个事务；读数本体仍保存在通用 workbench 库的 raw_reading 模块中。
"""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field

router = APIRouter(prefix="/api/calibration-pauses", tags=["校准暂停"])

CALIBRATION_MODULE = "calibration"
RAW_READING_MODULE = "raw_reading"

# 读数终态：补判/确认只处理尚未归集的记录，已归集结果不得再翻案。
TERMINAL_READING_STATUSES = ("已确认", "已撤回")


class PauseIssue(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    calibration_id: int = Field(alias="校准编号", description="被撤回的校准记录 id")
    sensor_code: str = Field(alias="传感器编号", min_length=1)
    start_time: str = Field(alias="影响起始时刻", min_length=1)
    end_time: str = Field(alias="影响结束时刻", min_length=1)
    remark: str | None = Field(alias="备注说明", default=None)


class ResumeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    remark: str | None = Field(alias="备注说明", default=None)


class ReadjudicateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    calibration_id: int = Field(alias="新校准编号", description="恢复后作为补判依据的校准 id")
    remark: str | None = Field(alias="备注说明", default=None)


@contextmanager
def database():
    path = Path(os.environ.get("CALIBRATION_PAUSE_DB", "runtime/calibration_pause.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    try:
        with conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS pauses ("
                "id INTEGER PRIMARY KEY, credential TEXT UNIQUE NOT NULL, "
                "calibration_id INTEGER NOT NULL, sensor_code TEXT NOT NULL, "
                "start_time TEXT NOT NULL, end_time TEXT NOT NULL, "
                "state TEXT NOT NULL, remark TEXT)"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS pause_readings ("
                "pause_id INTEGER NOT NULL, reading_id INTEGER NOT NULL, "
                "attached_at TEXT NOT NULL DEFAULT 'issue', "
                "PRIMARY KEY (pause_id, reading_id))"
            )
            conn.execute(
                "CREATE TABLE IF NOT EXISTS readjudications ("
                "pause_id INTEGER NOT NULL, reading_id INTEGER NOT NULL, "
                "calibration_id INTEGER NOT NULL, calibrated_value TEXT, "
                "result_status TEXT NOT NULL, "
                "PRIMARY KEY (pause_id, reading_id))"
            )
            conn.execute("BEGIN IMMEDIATE")
            yield conn
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 通用 workbench 库上的领域辅助
# --------------------------------------------------------------------------- #

def _in_window(reading: dict[str, Any], start_time: str, end_time: str) -> bool:
    """采集时刻按可比较的时间字符串落在受影响时段内（含边界）。"""
    moment = str(reading.get("采集时刻") or "")
    return bool(moment) and start_time <= moment <= end_time


def latest_confirmed_calibration(sensor_code: str) -> dict[str, Any] | None:
    """返回该设备当前可作为依据的已确认校准（取最新一条）；被撤校准不会入选。"""
    from app.store import store

    candidates = [
        row for row in store.rows(CALIBRATION_MODULE)
        if row.get("传感器编号") == sensor_code and row.get("status") == "已确认"
    ]
    return max(candidates, key=lambda row: int(row.get("id", 0)), default=None)


def active_pause_for(sensor_code: str, moment: str,
                     store_: Any | None = None) -> dict[str, Any] | None:
    """查询设备在某采集时刻上是否存在生效中的暂停凭据。

    传入 ``store_`` 时复用调用方已开启的 workbench 事务（用于回填原校准编号）。
    """
    with database() as conn:
        row = conn.execute(
            "SELECT * FROM pauses WHERE state='生效中' AND sensor_code=? "
            "AND ? BETWEEN start_time AND end_time ORDER BY id DESC LIMIT 1",
            (sensor_code, moment),
        ).fetchone()
        if row is None:
            return None
        pause = dict(row)
        if store_ is not None and not pause.get("calibration_code"):
            calibration = store_.find(CALIBRATION_MODULE, pause["calibration_id"])
            if calibration is not None:
                pause["calibration_code"] = str(
                    calibration.get("登记编号") or f"CALI-ID-{calibration['id']}")
        return pause


def attach_new_reading(reading: dict[str, Any], store_: Any | None = None) -> dict[str, Any] | None:
    """采集端持久化读数时调用：若落在生效暂停范围内则挂账，原始值照常保存。

    暂停库写入（挂账）与读数本体的状态变更分属两个库，本体在调用方的 store 事务内
    提交；挂账行随暂停库自身事务提交，恢复与补判都以挂账表为准枚举读数。
    """
    pause = active_pause_for(str(reading.get("传感器编号") or ""),
                             str(reading.get("采集时刻") or ""), store_=store_)
    if pause is None:
        return None
    fallback = pause.get("calibration_code")
    if not fallback and store_ is not None:
        calibration = store_.find(CALIBRATION_MODULE, pause["calibration_id"])
        if calibration is not None:
            fallback = str(calibration.get("登记编号") or f"CALI-ID-{calibration['id']}")
    reading["暂停凭据编号"] = pause["credential"]
    reading["原校准编号"] = reading.get("原校准编号") or fallback \
        or _calibration_code(pause["calibration_id"])
    reading["暂停状态"] = "生效中"
    reading["可补判"] = True
    reading["status"] = "暂停确认"
    reading["pending"] = True
    with database() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO pause_readings(pause_id, reading_id, attached_at) "
            "VALUES (?, ?, 'collect')",
            (pause["id"], int(reading["id"])),
        )
    return pause


def _calibration_code(calibration_id: int) -> str:
    from app.store import store

    calibration = store.find(CALIBRATION_MODULE, calibration_id)
    if calibration is None:
        return f"CALI-ID-{calibration_id}"
    return str(calibration.get("登记编号") or f"CALI-ID-{calibration_id}")


def _calibrated_value(raw_value: Any, coefficient: Any) -> float:
    """按校准系数换算：结果 = 原始值 × 系数。无法换算时抛错，读数交回待复核。"""
    return round(float(raw_value) * float(coefficient), 6)


def _attach_scope_readings(conn: sqlite3.Connection, pause_id: int,
                           sensor_code: str, start_time: str,
                           end_time: str) -> list[int]:
    """暂停登记时把作用域内未归集读数挂账并置为暂停确认，返回挂账读数 id 列表。"""
    from app.store import store

    affected: list[int] = []
    credential = _credential_code(conn, pause_id)
    withdrawn_code = _calibration_code(
        conn.execute("SELECT calibration_id FROM pauses WHERE id=?", (pause_id,))
        .fetchone()["calibration_id"])
    for reading in store.rows(RAW_READING_MODULE):
        if reading.get("传感器编号") != sensor_code:
            continue
        if not _in_window(reading, start_time, end_time):
            continue
        if bool(reading.get("已归集")):
            # 已进入归集的结果不受本次暂停影响。
            continue
        reading_id = int(reading["id"])
        conn.execute(
            "INSERT OR IGNORE INTO pause_readings(pause_id, reading_id, attached_at) "
            "VALUES (?, ?, 'issue')",
            (pause_id, reading_id),
        )
        affected.append(reading_id)
        # 已对外确认的记录保留原校准编号与状态，仅在挂账中留痕，不再阻断或翻案。
        if reading.get("status") in TERMINAL_READING_STATUSES:
            reading.setdefault("原校准编号", reading.get("校准编号") or withdrawn_code)
            continue
        reading["暂停凭据编号"] = credential
        reading["原校准编号"] = (
            reading.get("原校准编号") or reading.get("校准编号") or withdrawn_code)
        reading["暂停状态"] = "生效中"
        reading["可补判"] = True
        reading["status"] = "暂停确认"
        reading["pending"] = True
    return affected


def _credential_code(conn: sqlite3.Connection, pause_id: int) -> str:
    row = conn.execute("SELECT credential FROM pauses WHERE id=?", (pause_id,)).fetchone()
    return str(row["credential"]) if row else f"PAUS-{pause_id:04d}"


def _public_pause(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    attached = conn.execute(
        "SELECT COUNT(*) AS n FROM pause_readings WHERE pause_id=?", (row["id"],)
    ).fetchone()["n"]
    decided = conn.execute(
        "SELECT COUNT(*) AS n FROM readjudications WHERE pause_id=? "
        "AND result_status='已补判'", (row["id"],)
    ).fetchone()["n"]
    return {
        "id": row["id"],
        "暂停凭据编号": row["credential"],
        "校准编号": row["calibration_id"],
        "传感器编号": row["sensor_code"],
        "影响起始时刻": row["start_time"],
        "影响结束时刻": row["end_time"],
        "状态": row["state"],
        "挂账读数": attached,
        "已补判读数": decided,
        "备注说明": row["remark"],
    }


# --------------------------------------------------------------------------- #
# HTTP 接口
# --------------------------------------------------------------------------- #

@router.post("", status_code=201)
def issue_pause(payload: PauseIssue) -> dict[str, Any]:
    """按校准撤回范围登记暂停凭据，并确认受影响设备与时段内的读数。"""
    from app.store import store

    with store.edit(CALIBRATION_MODULE):
        calibration = store.find(CALIBRATION_MODULE, payload.calibration_id)
        if calibration is None:
            raise HTTPException(404, detail=f"校准记录 {payload.calibration_id} 不存在或已归档")
        if calibration.get("status") != "已撤回":
            raise HTTPException(
                409, detail="只能对已撤回的校准登记暂停凭据，当前校准状态为"
                            f"「{calibration.get('status')}」")
        if calibration.get("传感器编号") != payload.sensor_code:
            raise HTTPException(
                409, detail="暂停设备与被撤校准的传感器编号不一致："
                            f"校准属于 {calibration.get('传感器编号')}")

    if payload.start_time > payload.end_time:
        raise HTTPException(422, detail="影响起始时刻不能晚于影响结束时刻")

    with database() as conn:
        duplicate = conn.execute(
            "SELECT id FROM pauses WHERE calibration_id=? AND state='生效中'",
            (payload.calibration_id,),
        ).fetchone()
        if duplicate is not None:
            raise HTTPException(409, detail="该被撤校准已存在生效中的暂停凭据，不能重复登记")
        next_id = conn.execute(
            "SELECT COALESCE(MAX(id), 0) + 1 AS next_id FROM pauses"
        ).fetchone()["next_id"]
        credential = f"PAUS-{next_id:04d}"
        with store.edit(RAW_READING_MODULE):
            conn.execute(
                "INSERT INTO pauses(id, credential, calibration_id, sensor_code, "
                "start_time, end_time, state, remark) VALUES (?, ?, ?, ?, ?, ?, '生效中', ?)",
                (next_id, credential, payload.calibration_id, payload.sensor_code,
                 payload.start_time, payload.end_time, payload.remark),
            )
            affected = _attach_scope_readings(
                conn, next_id, payload.sensor_code, payload.start_time, payload.end_time)
            result = _public_pause(
                conn, conn.execute("SELECT * FROM pauses WHERE id=?", (next_id,)).fetchone())
    result["受影响读数编号"] = affected
    return result


@router.get("")
def list_pauses(state: str | None = None) -> list[dict[str, Any]]:
    with database() as conn:
        if state:
            rows = conn.execute(
                "SELECT * FROM pauses WHERE state=? ORDER BY id DESC", (state,))
        else:
            rows = conn.execute("SELECT * FROM pauses ORDER BY id DESC")
        return [_public_pause(conn, row) for row in rows]


@router.get("/{pause_id}")
def get_pause(pause_id: int) -> dict[str, Any]:
    with database() as conn:
        row = conn.execute("SELECT * FROM pauses WHERE id=?", (pause_id,)).fetchone()
        if row is None:
            raise HTTPException(404, detail=f"暂停凭据 {pause_id} 不存在")
        detail = _public_pause(conn, row)
        links = conn.execute(
            "SELECT reading_id, attached_at FROM pause_readings WHERE pause_id=? ORDER BY reading_id",
            (pause_id,),
        ).fetchall()
    detail["挂账读数编号"] = [item["reading_id"] for item in links]
    return detail


@router.get("/{pause_id}/readings")
def pause_readings(pause_id: int) -> dict[str, Any]:
    """取回暂停范围内的原始读数，并标注恢复后哪些可以补判。"""
    from app.store import store

    with database() as conn:
        row = conn.execute("SELECT * FROM pauses WHERE id=?", (pause_id,)).fetchone()
        if row is None:
            raise HTTPException(404, detail=f"暂停凭据 {pause_id} 不存在")
        links = conn.execute(
            "SELECT reading_id FROM pause_readings WHERE pause_id=? ORDER BY reading_id",
            (pause_id,),
        ).fetchall()
        reading_ids = [item["reading_id"] for item in links]
        decisions = {
            item["reading_id"]: dict(item)
            for item in conn.execute(
                "SELECT reading_id, calibration_id, calibrated_value, result_status "
                "FROM readjudications WHERE pause_id=?", (pause_id,))
        }
    readings: list[dict[str, Any]] = []
    for reading_id in reading_ids:
        reading = store.find(RAW_READING_MODULE, reading_id)
        if reading is None:
            continue
        decision = decisions.get(reading_id)
        eligible = reading.get("status") not in TERMINAL_READING_STATUSES \
            and not bool(reading.get("已归集"))
        item = {
            "读数编号": reading_id,
            "传感器编号": reading.get("传感器编号"),
            "采集时刻": reading.get("采集时刻"),
            "原始值": reading.get("数值"),
            "单位": reading.get("单位"),
            "状态": reading.get("status"),
            "可补判": eligible,
            "原校准编号": reading.get("原校准编号"),
            "暂停凭据编号": reading.get("暂停凭据编号"),
        }
        if decision is not None:
            item["补判结果"] = decision
        readings.append(item)
    return {
        "暂停凭据编号": row["credential"],
        "状态": row["state"],
        "读数": readings,
        "可补判数量": sum(1 for item in readings if item["可补判"]),
    }


@router.post("/{pause_id}/resume")
def resume_pause(pause_id: int, payload: ResumeRequest) -> dict[str, Any]:
    """恢复采集确认：解除阻断，挂账读数回到待复核，等待新校准补判。"""
    from app.store import store

    with database() as conn:
        row = conn.execute("SELECT * FROM pauses WHERE id=?", (pause_id,)).fetchone()
        if row is None:
            raise HTTPException(404, detail=f"暂停凭据 {pause_id} 不存在")
        if row["state"] != "生效中":
            raise HTTPException(409, detail=f"暂停凭据当前状态为「{row['state']}」，无需恢复")
        link_rows = conn.execute(
            "SELECT reading_id FROM pause_readings WHERE pause_id=?", (pause_id,)
        ).fetchall()
        reading_ids = [item["reading_id"] for item in link_rows]
        with store.edit(RAW_READING_MODULE):
            for reading_id in reading_ids:
                reading = store.find(RAW_READING_MODULE, reading_id)
                if reading is None or reading.get("status") != "暂停确认":
                    continue
                reading["status"] = "待复核"
                reading["pending"] = True
                reading["暂停状态"] = "已恢复"
                reading["可补判"] = True
            conn.execute(
                "UPDATE pauses SET state='已恢复', remark=COALESCE(?, remark) WHERE id=?",
                (payload.remark, pause_id),
            )
            return _public_pause(
                conn, conn.execute("SELECT * FROM pauses WHERE id=?", (pause_id,)).fetchone())


@router.post("/{pause_id}/readjudicate")
def readjudicate(pause_id: int, payload: ReadjudicateRequest) -> dict[str, Any]:
    """按新校准对暂停范围内读数补判；失败不吞读数，重复调用幂等。"""
    from app.store import store

    with database() as conn:
        row = conn.execute("SELECT * FROM pauses WHERE id=?", (pause_id,)).fetchone()
        if row is None:
            raise HTTPException(404, detail=f"暂停凭据 {pause_id} 不存在")
        with store.edit(CALIBRATION_MODULE):
            calibration = store.find(CALIBRATION_MODULE, payload.calibration_id)
            if calibration is None:
                raise HTTPException(404, detail=f"校准记录 {payload.calibration_id} 不存在或已归档")
            if calibration.get("status") != "已确认":
                raise HTTPException(409, detail="补判依据必须是已确认校准，不能使用被撤回的校准")
            if calibration.get("传感器编号") != row["sensor_code"]:
                raise HTTPException(409, detail="补判校准所属设备与暂停凭据不一致")

        link_rows = conn.execute(
            "SELECT reading_id FROM pause_readings WHERE pause_id=? ORDER BY reading_id",
            (pause_id,),
        ).fetchall()
        decided: list[dict[str, Any]] = []
        held: list[int] = []
        with store.edit(RAW_READING_MODULE):
            for link in link_rows:
                reading_id = link["reading_id"]
                reading = store.find(RAW_READING_MODULE, reading_id)
                if reading is None or bool(reading.get("已归集")):
                    continue
                existing = conn.execute(
                    "SELECT result_status FROM readjudications "
                    "WHERE pause_id=? AND reading_id=?",
                    (pause_id, reading_id),
                ).fetchone()
                if existing is not None and existing["result_status"] == "已补判":
                    # 重复恢复同一校准：已补判结果原样返回，不再产生第二份结果。
                    decided.append(dict(conn.execute(
                        "SELECT reading_id, calibration_id, calibrated_value, result_status "
                        "FROM readjudications WHERE pause_id=? AND reading_id=?",
                        (pause_id, reading_id)).fetchone()))
                    continue
                # 已对外确认的记录保留原校准编号与状态，不重新补判。
                if reading.get("status") in TERMINAL_READING_STATUSES:
                    continue
                try:
                    value = _calibrated_value(reading.get("数值"),
                                              calibration.get("校准系数"))
                    value_text = format(value, "g")
                except (TypeError, ValueError):
                    # 补判失败不能吞掉待确认读数：交回待复核，留待下次重试。
                    reading["status"] = "待复核"
                    reading["pending"] = True
                    reading["暂停状态"] = "补判失败"
                    reading["可补判"] = True
                    conn.execute(
                        "INSERT INTO readjudications(pause_id, reading_id, calibration_id, "
                        "calibrated_value, result_status) VALUES (?, ?, ?, NULL, '待复核') "
                        "ON CONFLICT(pause_id, reading_id) DO UPDATE SET "
                        "calibration_id=excluded.calibration_id, calibrated_value=NULL, "
                        "result_status='待复核'",
                        (pause_id, reading_id, payload.calibration_id),
                    )
                    held.append(reading_id)
                    continue
                reading["校准编号"] = str(calibration.get("登记编号")
                                          or f"CALI-ID-{calibration['id']}")
                reading["校准后数值"] = value_text
                reading["status"] = "已确认"
                reading["pending"] = False
                reading["暂停状态"] = "已补判"
                reading["可补判"] = False
                conn.execute(
                    "INSERT INTO readjudications(pause_id, reading_id, calibration_id, "
                    "calibrated_value, result_status) VALUES (?, ?, ?, ?, '已补判') "
                    "ON CONFLICT(pause_id, reading_id) DO UPDATE SET "
                    "calibration_id=excluded.calibration_id, "
                    "calibrated_value=excluded.calibrated_value, result_status='已补判'",
                    (pause_id, reading_id, payload.calibration_id, value_text),
                )
                decided.append({
                    "reading_id": reading_id,
                    "calibration_id": payload.calibration_id,
                    "calibrated_value": value_text,
                    "result_status": "已补判",
                })
            # 全部挂账读数已有终局结果后，凭据收尾；有待复核读数则保持已恢复可重试。
            pending_left = conn.execute(
                "SELECT COUNT(*) AS n FROM pause_readings pr WHERE pr.pause_id=? AND NOT EXISTS ("
                "SELECT 1 FROM readjudications r WHERE r.pause_id=pr.pause_id "
                "AND r.reading_id=pr.reading_id AND r.result_status='已补判')",
                (pause_id,),
            ).fetchone()["n"]
            if pending_left == 0 and row["state"] == "生效中":
                conn.execute("UPDATE pauses SET state='已恢复' WHERE id=?", (pause_id,))
            summary = _public_pause(
                conn, conn.execute("SELECT * FROM pauses WHERE id=?", (pause_id,)).fetchone())
    summary["补判结果"] = decided
    summary["待复核读数编号"] = held
    return summary
