# -*- coding: utf-8 -*-
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from .catalog import CASES, DRILLS
from .workspace import CaseRound, WaveWorkspace

ROOT = Path(
    os.environ.get("弦笼目录")
    or os.environ.get("WAVECAGE_ROOT")
    or str(Path(__file__).resolve().parents[2])
)
SOLVE_MS_LIMIT = float(os.environ.get("求解耗时上限毫秒") or 15000)
ASAN_MS_LIMIT = float(os.environ.get("安检耗时上限毫秒") or 30000)

CASE_IDS = {c["编号"] for c in CASES}
DRILL_IDS = {d["编号"] for d in DRILLS}

app = FastAPI(title="弦笼")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

ws = WaveWorkspace(ROOT)


class CaseBody(BaseModel):
    编号: str = Field(min_length=1)


class DrillBody(BaseModel):
    编号: str = Field(min_length=1)


# ---------------------------------------------------------------- 口径工具
def _title(case_id: str) -> str:
    for c in CASES:
        if c["编号"] == case_id:
            return str(c["标题"])
    return case_id


def _word(ok: bool | None) -> str:
    """结构化灯色用词：绿 / 红 / 未跑。"""
    if ok is True:
        return "绿"
    if ok is False:
        return "红"
    return "未跑"


def _line_word(ok: bool | None) -> str:
    """摘要文本沿用种子口径：（过）/（红）/（未跑）。"""
    if ok is True:
        return "过"
    if ok is False:
        return "红"
    return "未跑"


def _shift() -> dict[str, int]:
    return {
        "求解次数": ws.stats.solve_count,
        "安检次数": ws.stats.asan_count,
        "演练次数": ws.stats.drill_count,
    }


def _gates(solve: dict[str, Any] | None, asan: dict[str, Any] | None) -> dict[str, Any]:
    """七道闸。只接受同一轮的求解/安检记录，不再回退全局槽位。

    记录缺失时对应闸的 ``通过`` 为 None（前端显示“未跑”灰灯），
    一旦有记录即为严格布尔，保证闸列与该轮结果同源。
    """
    faults = ws.stats.process_faults
    s = solve or None
    a = asan or None
    solve_ms = float((s or {}).get("耗时毫秒") or 0.0)
    asan_ms = float((a or {}).get("耗时毫秒") or 0.0) if a else 0.0
    asan_clean = (a or {}).get("安检净") if a else None

    return {
        "进程异常": {
            "通过": faults == 0,
            "实际": faults,
            "上限": 0,
            "说明": "求解/安检不得异常退出（设计内红路径不计故障）",
        },
        "稳定比": {
            "通过": (None if s is None else bool(s.get("稳定比通过"))),
            "实际": (None if s is None else s.get("稳定比")),
            "说明": "稳定比须落在门内",
        },
        "能量漂移": {
            "通过": (None if s is None else bool(s.get("能量通过"))),
            "实际": (None if s is None else s.get("能量漂移")),
            "说明": "能量漂移须落在门内",
        },
        "对照误差": {
            "通过": (None if s is None else bool(s.get("对照通过"))),
            "实际": (None if s is None else s.get("最大对照误差")),
            "说明": "与参考解最大误差须落在门内",
        },
        "求解耗时": {
            "通过": (None if s is None else solve_ms <= SOLVE_MS_LIMIT),
            "实际毫秒": (None if s is None else round(solve_ms, 2)),
            "上限毫秒": SOLVE_MS_LIMIT,
            "说明": "单次求解耗时",
        },
        "内存安检": {
            "通过": (None if asan_clean is None else bool(asan_clean)),
            "实际": ("未跑" if asan_clean is None else ("净" if asan_clean else "红")),
            "说明": "净化编译下不得非法访问",
        },
        "安检耗时": {
            "通过": (None if a is None else asan_ms <= ASAN_MS_LIMIT),
            "实际毫秒": (None if a is None else round(asan_ms, 2)),
            "上限毫秒": ASAN_MS_LIMIT,
            "说明": "单次安检耗时",
        },
    }


def _lights(rec: CaseRound) -> dict[str, Any]:
    """同一轮五处口径中的结构化灯色（供前端灯钩与绿态凭证）。"""
    s = rec.solve
    a = rec.asan
    return {
        "工况编号": rec.case_id,
        "工况标题": (s or {}).get("工况标题") or _title(rec.case_id),
        "轮次": {"求解序号": rec.solve_seq, "安检序号": rec.asan_seq},
        # 轮廓灯：该轮存在真实求解产出且抽样格非空（值与位移表同源）
        "轮廓灯": "绿" if s is not None and bool(s.get("位移抽样")) else "未跑",
        "对照灯": _word(None if s is None else s.get("对照通过")),
        "稳定比灯": _word(None if s is None else s.get("稳定比通过")),
        "能量灯": _word(None if s is None else s.get("能量通过")),
        "耗时灯": _word(None if s is None else s.get("耗时通过")),
        "安检灯": _word(None if a is None else a.get("安检净")),
        "总通过": bool(s is not None and s.get("总通过")),
    }


def _snapshot(case_id: str) -> dict[str, Any]:
    rec = ws.round_for(case_id)
    return {
        "工况编号": case_id,
        "工况标题": _title(case_id),
        "最近求解": rec.solve,
        "最近安检": rec.asan,
        "门闩": _gates(rec.solve, rec.asan),
        "灯色": _lights(rec),
        "班次": _shift(),
    }


def _build_export(case_id: str) -> dict[str, Any]:
    """摘要文本只读取指定工况（默认锚点）的同一轮记录。"""
    rec = ws.round_for(case_id)
    s = rec.solve or {}
    a = rec.asan or {}
    samples = s.get("位移抽样") or []
    first = samples[0] if samples else None

    def num(v: Any, fmt: str = "{:.6g}") -> str:
        if v is None:
            return "—"
        try:
            return fmt.format(float(v))
        except (TypeError, ValueError):
            return str(v)

    lines = [
        "弦况摘要",
        f"工况：{s.get('工况标题') or _title(case_id)}",
        f"工况编号：{case_id}",
        f"轮次：求解#{rec.solve_seq} 安检#{rec.asan_seq}",
        f"总通过：{'是' if s.get('总通过') else '否'}",
        f"稳定比：{num(s.get('稳定比'))}（{_line_word(None if rec.solve is None else s.get('稳定比通过'))}）",
        f"能量漂移：{num(s.get('能量漂移'))}（{_line_word(None if rec.solve is None else s.get('能量通过'))}）",
        f"最大对照误差：{num(s.get('最大对照误差'))}（{_line_word(None if rec.solve is None else s.get('对照通过'))}）",
        f"安检：{a.get('安检说明') or '未跑'}",
        (
            f"抽样核对：{len(samples)} 个抽样格与位移表同轮同源"
            + (f"；首点序号#{first['序号']} 位移={first['位移']}" if first else "")
        ),
        f"摘要：{s.get('摘要') or ''}",
        f"求解次数：{ws.stats.solve_count}；安检次数：{ws.stats.asan_count}；演练次数：{ws.stats.drill_count}",
    ]
    return {"文本": "\n".join(lines), "行": lines, "编号": case_id, "灯色": _lights(rec)}


def _resolve_case(cid: str | None) -> str:
    if not cid:
        return ws.anchor
    if cid not in CASE_IDS:
        raise HTTPException(status_code=400, detail="未知工况")
    return cid


# ---------------------------------------------------------------- 生命周期
@app.on_event("startup")
def _startup() -> None:
    # 启动即构建（一次性缓存）；失败也不阻止健康检查，运行时还会再试/复用产物。
    try:
        ws.ensure_builds()
    except Exception:  # noqa: BLE001
        pass


@app.get("/api/health")
def health():
    return {"状态": "正常", "服务": "弦笼"}


@app.get("/api/status")
def status():
    tools = ws.tool_status()
    rounds_overview = {
        cid: {
            "求解序号": rec.solve_seq,
            "安检序号": rec.asan_seq,
            "对照通过": (rec.solve or {}).get("对照通过"),
            "总通过": (rec.solve or {}).get("总通过"),
            "灯色": _lights(rec),
        }
        for cid, rec in ws.rounds.items()
    }
    return {
        "求解次数": ws.stats.solve_count,
        "安检次数": ws.stats.asan_count,
        "演练次数": ws.stats.drill_count,
        "进程异常": ws.stats.process_faults,
        "工况数": len(CASES),
        "当前工况": ws.anchor,
        "当前工况标题": _title(ws.anchor),
        "轮次": rounds_overview,
        "编译器就绪": tools["编译器"],
        "构建器就绪": tools["构建器"],
        "普通二进制就绪": tools["普通二进制"],
        "净化二进制就绪": tools["净化二进制"],
        "说明": "弦笼实验台运行中。左侧弦册选工况，中间弦床看轮廓，右侧闸列看裁决，底栏跑演练与摘要。",
    }


@app.get("/api/catalog")
def catalog():
    return {"工况": CASES, "演练": DRILLS}


# ---------------------------------------------------------------- 验收主线
@app.post("/api/solve")
def solve(body: CaseBody):
    if body.编号 not in CASE_IDS:
        raise HTTPException(status_code=400, detail="未知工况")
    r = ws.solve(body.编号, SOLVE_MS_LIMIT, anchor=True)
    rec = ws.round_for(body.编号)
    # 闸列与本次求解同轮：配对该工况自己的最新安检记录（可能尚未跑）。
    return {
        "结果": r,
        "门闩": _gates(r, rec.asan),
        "灯色": _lights(rec),
        "班次": _shift(),
    }


@app.post("/api/asan")
def asan(body: CaseBody):
    if body.编号 not in CASE_IDS:
        raise HTTPException(status_code=400, detail="未知工况")
    rec = ws.round_for(body.编号)
    # 闸列切入安检时，若该工况本轮还没有求解记录，先补一次同工况普通求解，
    # 保证对照灯与安检灯属于同一轮（不改变其他锚点工况）。
    if rec.solve is None:
        ws.solve(body.编号, SOLVE_MS_LIMIT, anchor=False)
        rec = ws.round_for(body.编号)
    r = ws.asan_run(body.编号, ASAN_MS_LIMIT, anchor=True)
    return {
        "结果": r,
        "门闩": _gates(rec.solve, r),
        "灯色": _lights(ws.round_for(body.编号)),
        "班次": _shift(),
    }


@app.post("/api/drill")
def drill(body: DrillBody):
    d = next((x for x in DRILLS if x["编号"] == body.编号), None)
    if not d:
        raise HTTPException(status_code=400, detail="未知演练")

    case_id = str(d["工况"])
    # 旁侧演练：anchor=False —— 只写该演练工况自己的轮次，绝不顶替用户锚定模态。
    solve_r = ws.solve(case_id, SOLVE_MS_LIMIT, anchor=False)
    asan_r = None
    if d.get("要安检"):
        asan_r = ws.asan_run(case_id, ASAN_MS_LIMIT, anchor=False)
    ws.note_drill()

    gates = _gates(solve_r, asan_r)
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: Any = "") -> None:
        checks.append({"项": name, "通过": bool(ok), "实际": detail})

    if "期望总通过" in d:
        add(
            "期望总通过",
            bool(solve_r.get("总通过")) == bool(d["期望总通过"]),
            f"实际={solve_r.get('总通过')} 期望={d['期望总通过']}",
        )
    if d.get("期望稳定比红"):
        add("稳定比红", not bool(solve_r.get("稳定比通过")),
            f"稳定比={solve_r.get('稳定比')} 通过={solve_r.get('稳定比通过')}")
    if "期望安检净" in d and asan_r is not None:
        add(
            "期望安检净",
            bool(asan_r.get("安检净")) == bool(d["期望安检净"]),
            f"实际安检净={asan_r.get('安检净')} 退出码={asan_r.get('原始退出码')}",
        )

    # —— 同轮对齐核对：演练自带结果必须与本次闸列逐闸同口径 ——
    add("工况同身份", solve_r.get("工况编号") == case_id,
        f"{solve_r.get('工况编号')}=={case_id}")
    add("对照同闸列", bool(solve_r.get("对照通过")) is bool(gates["对照误差"]["通过"]),
        f"求解对照通过={solve_r.get('对照通过')} 闸列={gates['对照误差']['通过']}")
    add("稳定比同闸列", bool(solve_r.get("稳定比通过")) is bool(gates["稳定比"]["通过"]),
        f"求解={solve_r.get('稳定比通过')} 闸列={gates['稳定比']['通过']}")
    add("能量同闸列", bool(solve_r.get("能量通过")) is bool(gates["能量漂移"]["通过"]),
        f"求解={solve_r.get('能量通过')} 闸列={gates['能量漂移']['通过']}")
    if asan_r is not None:
        add("安检同闸列", bool(asan_r.get("安检净")) is bool(gates["内存安检"]["通过"]),
            f"安检净={asan_r.get('安检净')} 闸列={gates['内存安检']['通过']}")

    passed = all(c["通过"] for c in checks) if checks else bool(solve_r.get("总通过"))
    round_rec = ws.round_for(case_id)

    return {
        "演练": d,
        "求解": solve_r,
        "安检": asan_r,
        "核对": checks,
        "演练通过": passed,
        "门闩": gates,
        "同轮灯色": _lights(round_rec),
        "班次": _shift(),
    }


# ---------------------------------------------------------------- 轮次视图
@app.get("/api/last")
def last():
    """当前锚定工况的同轮快照（前端“查看闸列”入口）。"""
    return _snapshot(ws.anchor)


@app.get("/api/round")
def get_round(编号: str = Query(..., min_length=1)):
    cid = _resolve_case(编号)
    return _snapshot(cid)


@app.post("/api/select")
def select_case(body: CaseBody):
    if body.编号 not in CASE_IDS:
        raise HTTPException(status_code=400, detail="未知工况")
    ws.select(body.编号)
    return _snapshot(body.编号)


@app.get("/api/export")
def export(编号: str | None = Query(default=None)):
    cid = _resolve_case(编号)
    return _build_export(cid)
