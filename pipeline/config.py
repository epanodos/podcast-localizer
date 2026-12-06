"""Project configuration, cross-platform locking, atomic I/O, and GPU checks."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from typing import Any, Iterator

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_NAMES = ("project.local.json", "project.json")


class BusyError(RuntimeError):
    """Raised when an episode lock or the local GPU is currently in use."""


def canonical_hash(value: Any) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8-sig"))


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", newline="\n", dir=path.parent, prefix=f".{path.name}.", delete=False
    ) as tmp:
        tmp.write(text)
        temp_path = Path(tmp.name)
    try:
        for attempt in range(3):
            try:
                os.replace(temp_path, path)
                return
            except PermissionError as exc:
                if getattr(exc, "winerror", None) not in (5, 32) or attempt == 2:
                    raise
                time.sleep(0.1 * (attempt + 1))
    finally:
        if temp_path.exists():
            temp_path.unlink(missing_ok=True)


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def process_alive(pid: int | None) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == 259  # STILL_ACTIVE
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class FileLock:
    """Non-blocking cross-platform advisory file lock."""

    def __init__(self, path: Path):
        self.path = path
        self._handle: Any = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        try:
            if msvcrt is not None:
                handle.seek(0)
                if handle.tell() == 0 and self.path.stat().st_size == 0:
                    handle.write(b"0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            elif fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._handle = handle
            return True
        except OSError:
            handle.close()
            return False

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            if msvcrt is not None:
                self._handle.seek(0)
                msvcrt.locking(self._handle.fileno(), msvcrt.LK_UNLCK, 1)
            elif fcntl is not None:
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
        finally:
            self._handle.close()
            self._handle = None


@contextmanager
def locked(path: Path) -> Iterator[None]:
    lock = FileLock(path)
    if not lock.acquire():
        raise BusyError(f"Active lock: {path}")
    try:
        yield
    finally:
        lock.release()


def gpu_lock_path(workspace: Path) -> Path:
    return workspace / "state" / ".gpu.lock"


def ensure_cuda_idle(skip_check: bool = False) -> None:
    """Ensure no active CUDA compute process occupies the GPU.

    On Windows, WDDM marks ordinary desktop/browser clients as ``C+G`` even when
    no CUDA compute engine is active. Query Windows GPU engine counters to avoid
    false positives while still blocking real concurrent CUDA workloads.
    """
    if skip_check:
        return
    nvidia_smi = shutil.which("nvidia-smi") or shutil.which("nvidia-smi.exe")
    if not nvidia_smi:
        return
    result = subprocess.run([nvidia_smi, "-q", "-x"], capture_output=True, check=True, timeout=12)
    devices = ET.fromstring(result.stdout.decode("utf-8", errors="replace")).findall("gpu")
    if not devices or any(g.find("processes") is None for g in devices):
        return
    mixed: set[int] = set()
    for gpu in devices:
        for proc in gpu.findall("processes/process_info"):
            kind = proc.findtext("type")
            pid_text = proc.findtext("pid")
            if not pid_text or not pid_text.isdigit():
                continue
            pid = int(pid_text)
            if pid == os.getpid():
                continue
            if kind == "C" or kind not in ("G", "C+G"):
                raise BusyError(f"CUDA compute process active (pid={pid})")
            if kind == "C+G":
                mixed.add(pid)
    if mixed and os.name == "nt":
        query = (
            "$ErrorActionPreference='Stop'; "
            "Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine "
            "| Where-Object { $_.UtilizationPercentage -gt 0 -and $_.Name -match 'engtype_(Compute|Cuda)' } "
            "| ForEach-Object { if ($_.Name -match 'pid_(\\d+)') { $Matches[1] } }"
        )
        sample = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", query],
            check=False,
            capture_output=True,
            timeout=25,
        )
        if sample.returncode == 0:
            active = mixed.intersection(int(s) for s in sample.stdout.split() if s.isdigit())
            if active:
                raise BusyError(f"Active Windows GPU compute engines: {sorted(active)}")
    elif mixed:
        raise BusyError(f"Active GPU compute processes: {sorted(mixed)}")


def _resolve_optional_path(base: Path, raw: str | None) -> Path | None:
    if not raw:
        return None
    expanded = Path(os.path.expandvars(os.path.expanduser(raw)))
    return expanded if expanded.is_absolute() else (base / expanded)


@dataclass
class ProjectConfig:
    """Resolved runtime & workspace configuration for a localization project."""

    workspace: Path
    config_path: Path | None = None
    podcast_name: str = "My Podcast"
    episodes_dir: Path = field(init=False)
    delivery_dir: Path = field(init=False)
    state_dir: Path = field(init=False)
    glossary_path: Path | None = None
    speakers: dict[str, Path] = field(default_factory=dict)
    tts_runtime: Path | None = None
    tts_python: Path | None = None
    tts_mode: str = "grouped_fast"
    tts_offline: bool = False
    asr_model: str = "large-v3-turbo"
    asr_device: str = "cuda"
    asr_compute_type: str = "float16"
    asr_language: str = "en"
    asr_python: Path | None = None
    mastering_target_lufs: float = -16.0
    mastering_true_peak_dbtp: float = -1.1
    contact_note: str | None = None
    low_priority_gpu_workers: bool = True

    def __post_init__(self) -> None:
        self.workspace = self.workspace.resolve()
        self.episodes_dir = self.workspace / "episodes"
        self.delivery_dir = self.workspace / "deliveries"
        self.state_dir = self.workspace / "state"

    @classmethod
    def load(cls, config_path: Path | None = None, workspace: Path | None = None) -> "ProjectConfig":
        chosen = config_path
        if chosen is None and os.environ.get("PODCAST_LOCALIZER_CONFIG"):
            chosen = Path(os.environ["PODCAST_LOCALIZER_CONFIG"])
        if chosen is None:
            search_root = (workspace or Path.cwd()).resolve()
            for candidate_name in DEFAULT_CONFIG_NAMES:
                candidate = search_root / candidate_name
                if candidate.is_file():
                    chosen = candidate
                    break
        if chosen is None or not chosen.is_file():
            if config_path is not None:
                raise FileNotFoundError(f"Project config not found: {config_path}")
            return cls(workspace=workspace or Path.cwd())

        raw = read_json(chosen)
        base = chosen.resolve().parent
        ws = workspace or _resolve_optional_path(base, raw.get("workspace")) or base
        cfg = cls(
            workspace=ws,
            config_path=chosen.resolve(),
            podcast_name=raw.get("podcast_name", "My Podcast"),
            glossary_path=_resolve_optional_path(base, raw.get("glossary_path")),
            tts_runtime=_resolve_optional_path(base, raw.get("tts", {}).get("runtime")),
            tts_python=_resolve_optional_path(base, raw.get("tts", {}).get("python")),
            tts_mode=raw.get("tts", {}).get("mode", "grouped_fast"),
            tts_offline=bool(raw.get("tts", {}).get("offline", False)),
            asr_model=str(raw.get("asr", {}).get("model", "large-v3-turbo")),
            asr_device=str(raw.get("asr", {}).get("device", "cuda")),
            asr_compute_type=str(raw.get("asr", {}).get("compute_type", "float16")),
            asr_language=str(raw.get("asr", {}).get("language", "en")),
            asr_python=_resolve_optional_path(base, raw.get("asr", {}).get("python")),
            mastering_target_lufs=float(raw.get("mastering", {}).get("target_lufs", -16.0)),
            mastering_true_peak_dbtp=float(raw.get("mastering", {}).get("true_peak_limit_dbtp", -1.1)),
            contact_note=raw.get("delivery", {}).get("contact_note"),
            low_priority_gpu_workers=bool(raw.get("tts", {}).get("low_priority", True)),
        )
        if raw.get("episodes_dir"):
            cfg.episodes_dir = _resolve_optional_path(base, raw["episodes_dir"]) or cfg.episodes_dir
        if raw.get("delivery_dir"):
            cfg.delivery_dir = _resolve_optional_path(base, raw["delivery_dir"]) or cfg.delivery_dir
        if raw.get("state_dir"):
            cfg.state_dir = _resolve_optional_path(base, raw["state_dir"]) or cfg.state_dir
        speakers_raw = raw.get("speakers", {})
        if isinstance(speakers_raw, dict):
            for speaker_id, ref_path in speakers_raw.items():
                resolved = _resolve_optional_path(base, ref_path)
                if resolved is not None:
                    cfg.speakers[str(speaker_id)] = resolved
        return cfg

    def episode_dir(self, slug: str) -> Path:
        candidate = Path(slug)
        if candidate.is_absolute() or candidate.exists() and (candidate / "episode.json").exists():
            return candidate.resolve()
        if "/" in slug or "\\" in slug or slug in (".", ".."):
            raise ValueError(f"Invalid episode slug: {slug}")
        return (self.episodes_dir / slug).resolve()

    def references_for_episode(self, ep_dir: Path) -> dict[str, Path]:
        """Merge project-wide voice references with per-episode overrides (e.g. guests)."""
        refs = dict(self.speakers)
        local_dir = ep_dir / "voice_references"
        if local_dir.is_dir():
            for wav in sorted(local_dir.glob("*.wav")):
                stem = wav.stem
                if stem.startswith("guest_"):
                    refs[stem.removeprefix("guest_")] = wav
                else:
                    refs[stem] = wav
        ep_meta_path = ep_dir / "episode.json"
        if ep_meta_path.is_file():
            ep_meta = read_json(ep_meta_path)
            for speaker_id, rel in (ep_meta.get("speakers") or {}).items():
                resolved = _resolve_optional_path(ep_dir, rel)
                if resolved is not None:
                    refs[str(speaker_id)] = resolved
        return refs

    def pronunciation_profile(self, ep_dir: Path | None = None) -> dict[str, Any]:
        """Merge shared project glossary with optional per-episode overrides."""
        protected: list[str] = []
        glossary: dict[str, Any] = {}
        sources: list[Path] = []
        if self.glossary_path and self.glossary_path.is_file():
            sources.append(self.glossary_path)
        if ep_dir is not None:
            for rel in ("engine/tts_profile.json", "glossary.json"):
                candidate = ep_dir / rel
                if candidate.is_file():
                    sources.append(candidate)
        for src in sources:
            data = read_json(src)
            for term in data.get("protected_terms", []):
                if isinstance(term, str) and term and term not in protected:
                    protected.append(term)
            for word, rule in (data.get("glossary") or {}).items():
                glossary[str(word)] = rule
        return {
            "schema_version": 1,
            "protected_terms": protected,
            "glossary": glossary,
            "sources": [str(s) for s in sources],
        }
