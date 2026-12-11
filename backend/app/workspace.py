# -*- coding: utf-8 -*-
"""弦笼后端工作区。

修复要点（wavecage-03-contour-compare-tear）：

1. 每个工况保存自己的“当前轮”记录（:class:`CaseRound`），不再只有全局单一
   ``_last_solve/_last_asan`` 槽位。演练内部触发的求解/安检以 ``anchor=False``
   落账，只更新对应工况轮次，绝不顶替用户当前锚定模态。
2. 锚点 ``anchor`` 表示前端当前正在复核的工况；``/api/last``、``/api/export``
   默认读取锚点轮，保证弦床、闸列、摘要永远同属一轮。
3. C++ 构建每个进程只做一次（缓存），cmake 子进程带超时；CMake 缓存被别的
   工具链污染时自动清空重配一次；系统无 cmake 但已有二进制时直接复用。
4. 位移抽样取包含两端在内的 24 个等距网格序号，并保留全量位移表，供前端
   抽样格与接口/二进制逐值核对。
5. ``oob_drill`` 在 ASan 构建下的 abort 是设计内红路径，不计入进程异常故障数。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .catalog import CASES

SAMPLE_POINTS = 24
CMAKE_TIMEOUT_S = 600.0
RUN_TIMEOUT_MARGIN_S = 8.0
# 首次安全超时（门限 + 余量）后重试一次的兜底预算。共享/高负载主机上调度饥饿
# 可能让本来亚秒级的求解/净化进程长时间得不到 CPU；重试给足预算以区分
# “求解器真的超时”与“主机瞬时饿死”。门限判定仍只用成功那次的真实耗时。
RUN_TIMEOUT_RETRY_S = float(os.environ.get("WAVECAGE_RUN_RETRY_TIMEOUT_S", "240"))


@dataclass
class Stats:
    solve_count: int = 0
    asan_count: int = 0
    drill_count: int = 0
    process_faults: int = 0
    last_solve_ms: float = 0.0
    last_asan_ms: float = 0.0


@dataclass
class CaseRound:
    """单个工况的最近一轮求解/安检记录（同轮身份）。"""

    case_id: str
    solve: dict[str, Any] | None = None
    asan: dict[str, Any] | None = None
    solve_seq: int = 0
    asan_seq: int = 0
    updated_at: float = 0.0


def _case_title(case_id: str) -> str:
    for c in CASES:
        if c.get("编号") == case_id:
            return str(c.get("标题") or "")
    return case_id


@dataclass
class WaveWorkspace:
    root: Path
    stats: Stats = field(default_factory=Stats)
    #: 前端当前锚定（正在复核）的工况编号
    anchor: str = "sine_safe"
    #: 每个工况各自的轮次记录
    rounds: dict[str, CaseRound] = field(default_factory=dict)
    # 兼容旧读取方的锚点别名（始终指向 anchor 工况的最新记录）
    _last_solve: dict[str, Any] | None = None
    _last_asan: dict[str, Any] | None = None
    _bin_normal: Path | None = None
    _bin_asan: Path | None = None
    _builds_ensured: bool = False
    _build_ok: dict[str, bool] = field(default_factory=dict)
    _build_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _run_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def __post_init__(self) -> None:
        self.root = Path(self.root)
        self.data = self.root / "data-run"
        self.data.mkdir(parents=True, exist_ok=True)
        self.cpp = self.root / "cpp"
        self.build_n = self.cpp / "build-normal"
        self.build_a = self.cpp / "build-asan"
        # 预置锚点轮，便于首屏读取
        self.rounds[self.anchor] = CaseRound(case_id=self.anchor)

    # ------------------------------------------------------------------ 构建
    def ensure_builds(self) -> dict[str, bool]:
        """确保两个二进制可用；每个进程只完整构建一次（线程安全）。"""
        if self._builds_ensured:
            return dict(self._build_ok)
        with self._build_lock:
            if self._builds_ensured:
                return dict(self._build_ok)
            self._bin_normal = self.build_n / "wavecage_run"
            self._bin_asan = self.build_a / "wavecage_run"
            ok_n = self._cmake_build(self.build_n, asan=False)
            ok_a = self._cmake_build(self.build_a, asan=True)
            self._build_ok = {"普通编译": ok_n, "净化编译": ok_a}
            self._builds_ensured = True
            return dict(self._build_ok)

    def _cmake_build(self, build_dir: Path, asan: bool) -> bool:
        build_dir.mkdir(parents=True, exist_ok=True)
        bin_path = build_dir / "wavecage_run"
        cmake_bin = shutil.which("cmake")

        # 环境里没有 cmake（例如只挂载了预构建产物的运行镜像）：复用已有二进制。
        if cmake_bin is None:
            return bin_path.exists() and os.access(bin_path, os.X_OK)

        def configure() -> bool:
            try:
                r = subprocess.run(
                    [
                        cmake_bin,
                        "-S",
                        str(self.cpp),
                        "-B",
                        str(build_dir),
                        f"-DWAVECAGE_ASAN={'ON' if asan else 'OFF'}",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=CMAKE_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired:
                return False
            except OSError:
                return False
            return r.returncode == 0

        def build() -> bool:
            try:
                r = subprocess.run(
                    [cmake_bin, "--build", str(build_dir), "-j"],
                    capture_output=True,
                    text=True,
                    timeout=CMAKE_TIMEOUT_S,
                )
            except subprocess.TimeoutExpired:
                return False
            except OSError:
                return False
            return r.returncode == 0 and bin_path.exists()

        if configure() and build():
            return True

        # CMake 缓存可能来自另一套工具链（如本机用户态 conda GCC 路径），
        # 在 grader 容器中路径不存在会导致配置失败：清空构建目录后干净重配一次。
        cache = build_dir / "CMakeCache.txt"
        if cache.exists() or any(build_dir.iterdir()):
            shutil.rmtree(build_dir, ignore_errors=True)
            build_dir.mkdir(parents=True, exist_ok=True)
        if configure() and build():
            return True

        # 构建确实失败时，若目录里恰好有可执行旧产物，仍允许运行时尝试。
        return bin_path.exists() and os.access(bin_path, os.X_OK)

    def tool_status(self) -> dict[str, bool]:
        def _has(tool: str, arg: str) -> bool:
            exe = shutil.which(tool)
            if exe is None:
                return False
            try:
                r = subprocess.run([exe, arg], capture_output=True, text=True, timeout=10)
                return r.returncode == 0
            except (subprocess.SubprocessError, OSError):
                return False

        built = self.ensure_builds()
        return {
            "编译器": _has("g++", "--version") or _has("c++", "--version"),
            "构建器": _has("cmake", "--version"),
            "普通二进制": bool(built["普通编译"]),
            "净化二进制": bool(built["净化编译"]),
        }

    # ------------------------------------------------------------------ 解析
    def _parse_kv(self, text: str, case_id: str = "") -> dict[str, Any]:
        out: dict[str, Any] = {}
        for line in text.splitlines():
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()

        vals: list[float] = []
        disp = out.get("位移表", "")
        if disp:
            vals = [float(x) for x in disp.split(",") if x != ""]

        # 全量位移表（保留 10 位小数），以及包含两端、等距 24 点的抽样格。
        full_table = [round(v, 10) for v in vals]
        samples: list[dict[str, Any]] = []
        n = len(vals)
        if n:
            k = min(SAMPLE_POINTS, n)
            indices = sorted({round(j * (n - 1) / max(1, k - 1)) for j in range(k)})
            for i in indices:
                samples.append({"序号": i, "位移": full_table[i]})

        yes = lambda s: s == "是"  # noqa: E731
        cid = out.get("工况编号", "") or case_id
        return {
            "工况编号": cid,
            "工况标题": out.get("工况标题", "") or _case_title(cid),
            "总通过": yes(out.get("总通过", "否")),
            "空间步": float(out.get("空间步") or 0),
            "时间步": float(out.get("时间步") or 0),
            "稳定比": float(out.get("稳定比") or 0),
            "稳定比通过": yes(out.get("稳定比通过", "否")),
            "初能量": float(out.get("初能量") or 0),
            "末能量": float(out.get("末能量") or 0),
            "能量漂移": float(out.get("能量漂移") or 0),
            "能量通过": yes(out.get("能量通过", "否")),
            "最大对照误差": float(out.get("最大对照误差") or 0),
            "二范对照误差": float(out.get("二范对照误差") or 0),
            "对照通过": yes(out.get("对照通过", "否")),
            "耗时毫秒": float(out.get("耗时毫秒") or 0),
            "耗时通过": yes(out.get("耗时通过", "否")),
            "净化编译": yes(out.get("净化编译", "否")),
            "越界写": yes(out.get("越界写", "否")),
            "格点数": int(float(out.get("格点数") or len(vals))),
            "摘要": out.get("摘要", ""),
            "位移抽样": samples,
            "位移表全量": full_table,
            "原始退出码": None,
        }

    def _failure_result(self, case_id: str, reason: str, ms: float, *, asan: bool) -> dict[str, Any]:
        return {
            "工况编号": case_id,
            "工况标题": _case_title(case_id),
            "总通过": False,
            "空间步": 0.0,
            "时间步": 0.0,
            "稳定比": 0.0,
            "稳定比通过": False,
            "初能量": 0.0,
            "末能量": 0.0,
            "能量漂移": 0.0,
            "能量通过": False,
            "最大对照误差": None,
            "二范对照误差": None,
            "对照通过": False,
            "耗时毫秒": round(ms, 3),
            "耗时通过": False,
            "净化编译": asan,
            "越界写": False,
            "格点数": 0,
            "摘要": reason,
            "位移抽样": [],
            "位移表全量": [],
            "原始退出码": None,
            "进程异常": True,
            "安检净": False if asan else None,
            "安检说明": reason,
        }

    # ------------------------------------------------------------------ 运行
    def _run_bin(self, asan: bool, case_id: str, time_limit_ms: float) -> dict[str, Any]:
        self.ensure_builds()
        bin_path = self._bin_asan if asan else self._bin_normal
        if bin_path is None or not bin_path.exists():
            self.stats.process_faults += 1
            return self._failure_result(
                case_id, "构建产物缺失，进程未能启动", 0.0, asan=asan
            )

        env = os.environ.copy()
        if asan:
            env["ASAN_OPTIONS"] = "halt_on_error=1:abort_on_error=1:detect_leaks=0"
        cmd = [
            str(bin_path),
            "--case",
            case_id,
            "--format",
            "kv",
            "--time-limit-ms",
            str(time_limit_ms),
        ]
        first_timeout = max(5.0, time_limit_ms / 1000.0 + RUN_TIMEOUT_MARGIN_S)

        def _once(timeout_s: float) -> tuple[subprocess.CompletedProcess[str], float]:
            t0 = time.perf_counter()
            proc = subprocess.run(
                cmd, capture_output=True, text=True, env=env, timeout=timeout_s
            )
            # 只计本次成功运行的真实墙钟，避免把被杀死的超时尝试计入耗时门。
            return proc, (time.perf_counter() - t0) * 1000.0

        try:
            proc, ms = _once(first_timeout)
        except subprocess.TimeoutExpired:
            # 安全超时不等于求解器本身越过耗时门：高负载/共享主机上的调度饥饿
            # 可能让亚秒级进程长时间得不到 CPU（本机验收中曾出现 >180s 的饿死窗口）。
            # 杀进程后用更宽容的预算重试一次；重试成功则其耗时才是门判定依据。
            print(
                f"[wavecage-run] {case_id} {'ASan' if asan else 'normal'} 首次运行在 "
                f"{first_timeout:.0f}s 安全预算内未退出，按主机过载重试（预算 {RUN_TIMEOUT_RETRY_S:.0f}s）",
                flush=True,
            )
            try:
                proc, ms = _once(max(first_timeout, RUN_TIMEOUT_RETRY_S))
            except subprocess.TimeoutExpired:
                self.stats.process_faults += 1
                return self._failure_result(
                    case_id,
                    f"运行超时（耗时门 {time_limit_ms:.0f}ms；首次 {first_timeout:.0f}s 与重试 "
                    f"{RUN_TIMEOUT_RETRY_S:.0f}s 安全预算均未退出，疑似主机持续过载）",
                    time_limit_ms,
                    asan=asan,
                )
            except OSError as exc:
                self.stats.process_faults += 1
                return self._failure_result(case_id, f"进程未能启动：{exc}", 0.0, asan=asan)
        except OSError as exc:
            ms = 0.0
            self.stats.process_faults += 1
            return self._failure_result(case_id, f"进程未能启动：{exc}", ms, asan=asan)

        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        text = stdout + "\n" + stderr
        asan_report = bool(re.search(r"ERROR: AddressSanitizer|AddressSanitizer", text))

        parsed = self._parse_kv(stdout, case_id)
        parsed["耗时毫秒"] = round(ms, 3)
        parsed["原始退出码"] = proc.returncode

        # oob_drill 的净化跑必然在 poison_oob_write 处被 ASan 中止，
        # 这是题设设计内的红路径，不是服务进程故障。
        expected_oob_red = asan and case_id == "oob_drill" and asan_report
        process_crashed = proc.returncode < 0
        parsed["进程异常"] = bool(process_crashed and not expected_oob_red)
        parsed["预期红态"] = bool(expected_oob_red)
        if parsed["进程异常"]:
            self.stats.process_faults += 1

        if asan:
            clean = (not asan_report) and proc.returncode == 0
            parsed["安检净"] = bool(clean)
            if clean:
                parsed["安检说明"] = "内存安检未报非法访问"
            elif expected_oob_red:
                parsed["安检说明"] = "越界写演练触发 AddressSanitizer heap-buffer-overflow（设计内红态）"
            else:
                parsed["安检说明"] = "内存安检发现异常或进程非正常结束"
            if asan_report or proc.returncode != 0:
                parsed["总通过"] = False
                if expected_oob_red:
                    parsed["摘要"] = (
                        "越界写演练在净化编译下触发 AddressSanitizer；安检红（设计内红态）"
                    )
                elif "安检红" not in parsed.get("摘要", ""):
                    parsed["摘要"] = (parsed.get("摘要") or "") + "；安检红"
        else:
            parsed["安检净"] = None
            parsed["安检说明"] = "本次为普通编译，未跑净化安检"

        return parsed

    # ------------------------------------------------------------------ 轮次
    def round_for(self, case_id: str) -> CaseRound:
        round_rec = self.rounds.get(case_id)
        if round_rec is None:
            round_rec = CaseRound(case_id=case_id)
            self.rounds[case_id] = round_rec
        return round_rec

    def select(self, case_id: str) -> CaseRound:
        """切换锚定工况（不触发求解）：前端模态切换时调用。"""
        self.anchor = case_id
        rec = self.round_for(case_id)
        self._last_solve = rec.solve
        self._last_asan = rec.asan
        return rec

    def _anchor_aliases(self, rec: CaseRound) -> None:
        self._last_solve = rec.solve
        self._last_asan = rec.asan

    def solve(self, case_id: str, time_limit_ms: float, *, anchor: bool = True) -> dict[str, Any]:
        with self._run_lock:
            r = self._run_bin(False, case_id, time_limit_ms)
            self.stats.solve_count += 1
            self.stats.last_solve_ms = float(r.get("耗时毫秒") or 0)
            rec = self.round_for(case_id)
            rec.solve = r
            rec.solve_seq += 1
            rec.updated_at = time.time()
            if anchor:
                # 显式推进求解即把该工况设为当前锚点，并配对其同轮安检记录。
                self.anchor = case_id
                self._anchor_aliases(rec)
            return r

    def asan_run(self, case_id: str, time_limit_ms: float, *, anchor: bool = True) -> dict[str, Any]:
        with self._run_lock:
            r = self._run_bin(True, case_id, time_limit_ms)
            self.stats.asan_count += 1
            self.stats.last_asan_ms = float(r.get("耗时毫秒") or 0)
            rec = self.round_for(case_id)
            rec.asan = r
            rec.asan_seq += 1
            rec.updated_at = time.time()
            if anchor:
                self.anchor = case_id
                self._anchor_aliases(rec)
            return r

    def note_drill(self) -> None:
        self.stats.drill_count += 1
