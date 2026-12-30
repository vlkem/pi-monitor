import asyncio
import html
import io
import re
import subprocess
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from itertools import pairwise

import docker
import matplotlib

matplotlib.use("Agg")
from pathlib import Path

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import psutil


@dataclass(slots=True)
class ContainerInfo:
    name: str
    status: str
    running: bool
    started_at: str
    created_at: str


@dataclass(slots=True)
class MetricPoint:
    ts: datetime
    temp: float | None
    cpu: float
    ram: float
    fan_rpm: int | None = None
    fan_state: int | None = None


@dataclass(slots=True)
class WifiNetwork:
    uuid: str
    ssid: str
    active: bool


# Храним до 24 часов при интервале 60 сек
METRICS_HISTORY: deque[MetricPoint] = deque(maxlen=1440)


def _read_fan_info() -> tuple[int | None, int | None]:
    """Возвращает (rpm, level) для PWM-кулера Raspberry Pi 5."""
    rpm: int | None = None
    state: int | None = None

    for hwmon in Path("/sys/class/hwmon").glob("hwmon*"):
        try:
            name = (hwmon / "name").read_text(encoding="utf-8").strip()
            fan_file = hwmon / "fan1_input"
            if fan_file.exists() and (name == "pwmfan" or rpm is None):
                rpm = int(fan_file.read_text(encoding="utf-8").strip())
                if name == "pwmfan":
                    break
        except (OSError, ValueError):
            continue

    for cdev in Path("/sys/class/thermal").glob("cooling_device*"):
        try:
            if (cdev / "type").read_text(encoding="utf-8").strip() == "pwm-fan":
                state = int((cdev / "cur_state").read_text(encoding="utf-8").strip())
                break
        except (OSError, ValueError):
            continue

    return rpm, state


def _is_fan_active(p: MetricPoint) -> bool:
    if p.fan_rpm is not None:
        return p.fan_rpm > 0
    return (p.fan_state or 0) > 0


def _format_duration(seconds: float) -> str:
    mins = round(seconds / 60)
    hours, rem_mins = divmod(mins, 60)
    if hours:
        return f"{hours}h {rem_mins}m"
    return f"{rem_mins}m"


def format_docker_time(iso_str: str) -> str:
    """Конвертирует RFC3339-время Docker (с наносекундами) в локальное читаемое время."""
    if not iso_str or iso_str.startswith("0001-01-01"):
        return "never"
    try:
        cleaned = re.sub(r"\.(\d{6})\d+", r".\1", iso_str).replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned).astimezone()
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return iso_str


def _run_cmd(cmd: list[str], timeout: int = 5) -> str:
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
        return (res.stdout or res.stderr).strip()
    except FileNotFoundError:
        return "n/a"
    except Exception as err:
        return f"err: {err}"


def _read_cpu_temp() -> float | None:
    out = _run_cmd(["vcgencmd", "measure_temp"])
    if out.startswith("temp="):
        try:
            return float(out.split("=")[1].replace("'C", ""))
        except ValueError:
            pass
    try:
        with open("/sys/class/thermal/thermal_zone0/temp", encoding="utf-8") as f:
            return round(int(f.read().strip()) / 1000.0, 1)
    except OSError:
        return None


def _format_uptime() -> str:
    sec = int(time.time() - psutil.boot_time())
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    parts.append(f"{mins}m")
    return " ".join(parts)


def _bar(pct: float, width: int = 10) -> str:
    filled = round(max(0.0, min(100.0, pct)) / 100 * width)
    return "▰" * filled + "▱" * (width - filled)


def _level_icon(val: float, warn: float, crit: float) -> str:
    if val >= crit:
        return "🔴"
    if val >= warn:
        return "🟡"
    return "🟢"


def record_metrics_sync() -> tuple[float | None, float]:
    """Снимает текущие метрики, сохраняет точку в историю и возвращает (temp, disk_pct)."""
    cpu = psutil.cpu_percent(interval=0.4)
    ram = psutil.virtual_memory().percent
    disk_pct = psutil.disk_usage("/").percent
    temp = _read_cpu_temp()
    fan_rpm, fan_state = _read_fan_info()

    METRICS_HISTORY.append(
        MetricPoint(ts=datetime.now(), temp=temp, cpu=cpu, ram=ram, fan_rpm=fan_rpm, fan_state=fan_state)
    )
    return temp, disk_pct


def render_metrics_chart_sync(hours: int = 24) -> bytes | None:
    cutoff = datetime.now() - timedelta(hours=hours)
    points = [p for p in METRICS_HISTORY if p.ts >= cutoff]
    if len(points) < 2:
        return None

    times = [p.ts for p in points]
    temps = [p.temp for p in points]
    cpus = [p.cpu for p in points]
    rams = [p.ram for p in points]

    plt.style.use("dark_background")
    fig, axes = plt.subplots(3, 1, figsize=(9, 7), sharex=True, dpi=120)
    fig.patch.set_facecolor("#1e1e2e")

    # Статистика работы кулера за выбранное окно
    fan_present = any(p.fan_rpm is not None or p.fan_state is not None for p in points)
    fan_title_part = ""
    if fan_present:
        active_sec = 0.0
        total_sec = 0.0
        starts = 0
        for prev, curr in pairwise(points):
            dt = (curr.ts - prev.ts).total_seconds()
            if 0 < dt <= 300:
                total_sec += dt
                if _is_fan_active(prev):
                    active_sec += dt
            if not _is_fan_active(prev) and _is_fan_active(curr):
                starts += 1

        if active_sec > 0 and total_sec > 0:
            pct = active_sec / total_sec * 100
            starts_note = f", {starts}x" if starts else ", continuous"
            fan_title_part = f"  •  Fan: {_format_duration(active_sec)} ({pct:.0f}%{starts_note})"
        else:
            fan_title_part = "  •  Fan: off"

    # 1. Температура + кулер (вторая ось Y)
    ax = axes[0]
    ax.set_facecolor("#181825")
    valid_t = [(t, v) for t, v in zip(times, temps, strict=True) if v is not None]
    if valid_t:
        ax.plot([x[0] for x in valid_t], [x[1] for x in valid_t], color="#f38ba8", linewidth=1.8)
        ax.fill_between([x[0] for x in valid_t], [x[1] for x in valid_t], color="#f38ba8", alpha=0.15)
        ax.axhline(75, color="#fab387", linestyle="--", linewidth=0.9, alpha=0.7)
    ax.set_ylabel("Temp °C", color="#f38ba8")
    ax.set_title(f"Raspberry Pi 5 — Last {hours}h{fan_title_part}", color="#cdd6f4", fontsize=11, pad=10)
    ax.grid(True, alpha=0.15)

    valid_rpm = [(p.ts, p.fan_rpm) for p in points if p.fan_rpm is not None]
    if valid_rpm and any(v > 0 for _, v in valid_rpm):
        ax_fan = ax.twinx()
        rpm_t = [x[0] for x in valid_rpm]
        rpm_v = [x[1] for x in valid_rpm]
        ax_fan.step(rpm_t, rpm_v, where="post", color="#89dceb", linewidth=1.0, alpha=0.75)
        ax_fan.fill_between(rpm_t, rpm_v, step="post", color="#89dceb", alpha=0.12)
        ax_fan.set_ylim(0, max(max(rpm_v) * 1.2, 3000))
        ax_fan.set_ylabel("Fan RPM", color="#89dceb")
        ax_fan.tick_params(axis="y", colors="#89dceb")
        ax_fan.grid(False)

    # 2. CPU
    ax = axes[1]
    ax.set_facecolor("#181825")
    ax.plot(times, cpus, color="#89b4fa", linewidth=1.6)
    ax.fill_between(times, cpus, color="#89b4fa", alpha=0.15)
    ax.set_ylim(0, 100)
    ax.set_ylabel("CPU %", color="#cdd6f4")
    ax.grid(True, alpha=0.15)

    # 3. RAM
    ax = axes[2]
    ax.set_facecolor("#181825")
    ax.plot(times, rams, color="#a6e3a1", linewidth=1.6)
    ax.fill_between(times, rams, color="#a6e3a1", alpha=0.15)
    ax.set_ylim(0, 100)
    ax.set_ylabel("RAM %", color="#cdd6f4")
    ax.grid(True, alpha=0.15)

    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M"))
    fig.autofmt_xdate(rotation=30)
    plt.tight_layout()

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=fig.get_facecolor())
    plt.close(fig)
    return buf.getvalue()


def get_system_summary_sync() -> tuple[str, float | None, float]:
    cpu = psutil.cpu_percent(interval=0.4)
    ram = psutil.virtual_memory()
    disk = psutil.disk_usage("/")
    temp = _read_cpu_temp()
    throttled = _run_cmd(["vcgencmd", "get_throttled"])
    load1, _, _ = psutil.getloadavg()

    docker_ok = True
    try:
        containers = list_containers_sync()
        running = sum(1 for c in containers if c.running)
        total = len(containers)
        docker_ok = running == total
        docker_icon = "🟢" if docker_ok else "🔴"
        docker_str = f"<code>{running} / {total} running</code> {docker_icon}"
    except Exception:
        docker_ok = False
        docker_str = "<code>unavailable</code> 🔴"

    temp_str = f"{temp:.1f}°C" if temp is not None else "n/a"
    temp_icon = _level_icon(temp, warn=65.0, crit=75.0) if temp is not None else "⚪"
    power_ok = "0x0" in throttled
    power_str = "<code>OK</code> ✅" if power_ok else f"<code>{throttled}</code> ⚠️"

    has_crit = not docker_ok or not power_ok or (temp is not None and temp >= 75.0) or disk.percent >= 85.0
    has_warn = (temp is not None and temp >= 65.0) or ram.percent >= 85.0 or disk.percent >= 75.0
    if has_crit:
        badge = "🔴 Attention required"
    elif has_warn:
        badge = "🟡 Elevated load"
    else:
        badge = "🟢 All systems operational"

    wifi_ssid, wifi_sig = get_current_wifi_sync()
    if wifi_ssid:
        sig_str = f" ({wifi_sig}%)" if wifi_sig is not None else ""
        wifi_str = f"<code>{wifi_ssid}</code>{sig_str}"
    else:
        wifi_str = "<code>disconnected / eth</code>"

    fan_rpm, fan_state = _read_fan_info()
    fan_line = ""
    if fan_rpm is not None or fan_state is not None:
        if fan_rpm and fan_rpm > 0:
            lvl = f" (lvl {fan_state})" if fan_state else ""
            fan_str = f"<code>{fan_rpm} RPM</code>{lvl}"
        elif fan_state and fan_state > 0:
            fan_str = f"<code>lvl {fan_state}</code>"
        else:
            fan_str = "<code>OFF</code>"
        fan_line = f"🌀 <b>Fan:</b>  {fan_str}\n"

    now_str = datetime.now().strftime("%H:%M:%S")

    text = (
        f"🍓 <b>Raspberry Pi 5</b>  •  <code>{badge}</code>\n\n"
        "<blockquote>"
        f"🌡 <b>Temp:</b> <code>{temp_str}</code> {temp_icon}  |  ⚡ <b>Power:</b> {power_str}\n"
        f"{fan_line}"
        f"🧠 <b>CPU:</b>  <code>{_bar(cpu)}</code> <b>{cpu:.0f}%</b> <i>(load {load1:.2f})</i>\n"
        f"💾 <b>RAM:</b>  <code>{_bar(ram.percent)}</code> <b>{ram.percent:.0f}%</b> "
        f"<i>({ram.used / 1024**3:.2f}/{ram.total / 1024**3:.2f} GB)</i>\n"
        f"💿 <b>Disk:</b> <code>{_bar(disk.percent)}</code> <b>{disk.percent:.0f}%</b> "
        f"<i>({disk.used / 1024**3:.1f}/{disk.total / 1024**3:.1f} GB)</i>"
        "</blockquote>\n\n"
        f"🐳 <b>Docker:</b> {docker_str}\n"
        f"📶 <b>Wi-Fi:</b> {wifi_str}\n"
        f"⏱ <b>Uptime:</b> <code>{_format_uptime()}</code>  •  🕒 <code>{now_str}</code>"
    )
    return text, temp, disk.percent


def get_tailscale_summary_sync() -> str:
    status = _run_cmd(["tailscale", "status"])
    funnel = _run_cmd(["tailscale", "funnel", "status"])
    return (
        "🌐 <b>Tailscale Status</b>\n"
        f"<pre>{status[:1500]}</pre>\n\n"
        "🔀 <b>Tailscale Funnel</b>\n"
        f"<pre>{funnel[:1000]}</pre>"
    )


def list_containers_sync() -> list[ContainerInfo]:
    client = docker.from_env()
    try:
        items = client.containers.list(all=True)
        return sorted(
            [
                ContainerInfo(
                    name=c.name,
                    status=c.status,
                    running=(c.status == "running"),
                    started_at=str((c.attrs.get("State") or {}).get("StartedAt") or ""),
                    created_at=str(c.attrs.get("Created") or ""),
                )
                for c in items
            ],
            key=lambda x: x.name,
        )
    finally:
        client.close()


def get_container_info_sync(name: str) -> ContainerInfo:
    client = docker.from_env()
    try:
        c = client.containers.get(name)
        return ContainerInfo(
            name=c.name,
            status=c.status,
            running=(c.status == "running"),
            started_at=str((c.attrs.get("State") or {}).get("StartedAt") or ""),
            created_at=str(c.attrs.get("Created") or ""),
        )
    finally:
        client.close()


def get_container_env_sync(name: str) -> list[str]:
    client = docker.from_env()
    try:
        c = client.containers.get(name)
        return list((c.attrs.get("Config") or {}).get("Env") or [])
    finally:
        client.close()


def update_container_env_sync(name: str, changes: dict[str, str | None], restart: bool = True) -> str:
    """
    Обновляет ENV контейнера и пересоздает его.
    changes: {"KEY": "VALUE"} для установки/изменения, {"KEY": None} для удаления.
    """
    client = docker.from_env()
    try:
        old = client.containers.get(name)
        attrs = old.attrs
        was_running = old.status == "running"

        config = attrs.get("Config") or {}
        host_config = attrs.get("HostConfig") or {}
        networks = (attrs.get("NetworkSettings") or {}).get("Networks") or {}

        env_map: dict[str, str] = {}
        for item in config.get("Env") or []:
            if "=" in item:
                k, v = item.split("=", 1)
                env_map[k] = v

        for k, v in changes.items():
            if v is None:
                env_map.pop(k, None)
            else:
                env_map[k] = v

        new_env = [f"{k}={v}" for k, v in env_map.items()]

        net_names = list(networks.keys())
        networking_config = None
        if net_names:
            first_net = net_names[0]
            first_cfg = networks[first_net]
            networking_config = {
                "EndpointsConfig": {
                    first_net: {
                        "Aliases": first_cfg.get("Aliases"),
                        "IPAMConfig": first_cfg.get("IPAMConfig"),
                    }
                }
            }

        backup_name = f"{name}_bak_{int(time.time())}"
        if was_running:
            old.stop(timeout=10)
        old.rename(backup_name)

        try:
            created = client.api.create_container(
                image=config.get("Image"),
                name=name,
                command=config.get("Cmd"),
                entrypoint=config.get("Entrypoint"),
                environment=new_env,
                working_dir=config.get("WorkingDir") or None,
                user=config.get("User") or None,
                labels=config.get("Labels"),
                volumes=list((config.get("Volumes") or {}).keys()) or None,
                ports=list((config.get("ExposedPorts") or {}).keys()) or None,
                host_config=host_config,
                networking_config=networking_config,
            )
            new_container = client.containers.get(created["Id"])

            for extra_net in net_names[1:]:
                net_obj = client.networks.get(extra_net)
                extra_cfg = networks[extra_net]
                net_obj.connect(new_container, aliases=extra_cfg.get("Aliases"))

            if restart or was_running:
                new_container.start()

            old.remove(force=True)
            status_note = "recreated and started" if (restart or was_running) else "recreated (stopped)"
            return f"✅ Container <b>{name}</b> {status_note}."
        except Exception:
            old.rename(name)
            if was_running:
                old.start()
            raise
    finally:
        client.close()


def container_action_sync(name: str, action: str) -> str:
    client = docker.from_env()
    try:
        c = client.containers.get(name)
        if action == "restart":
            c.restart(timeout=10)
            return f"🔄 Container <b>{name}</b> restarted."
        if action == "stop":
            c.stop(timeout=10)
            return f"⏹ Container <b>{name}</b> stopped."
        if action == "start":
            c.start()
            return f"▶️ Container <b>{name}</b> started."
        if action == "logs":
            raw = c.logs(tail=30).decode("utf-8", errors="replace").strip()
            return raw[-3500:] if raw else "(logs are empty)"
        return "Unknown action."
    finally:
        client.close()


def prune_docker_sync() -> str:
    client = docker.from_env()
    try:
        res = client.images.prune(filters={"dangling": True})
        reclaimed_mb = res.get("SpaceReclaimed", 0) / (1024 * 1024)
        deleted = len(res.get("ImagesDeleted") or [])
        return f"🧹 Removed images: <b>{deleted}</b>, reclaimed: <b>{reclaimed_mb:.1f} MB</b>."
    finally:
        client.close()


def reboot_host_sync() -> str:
    return _run_cmd(["sudo", "/sbin/reboot"])


async def record_metrics() -> tuple[float | None, float]:
    return await asyncio.to_thread(record_metrics_sync)


async def render_metrics_chart(hours: int = 24) -> bytes | None:
    return await asyncio.to_thread(render_metrics_chart_sync, hours)


async def get_system_summary() -> tuple[str, float | None, float]:
    return await asyncio.to_thread(get_system_summary_sync)


async def get_tailscale_summary() -> str:
    return await asyncio.to_thread(get_tailscale_summary_sync)


async def list_containers() -> list[ContainerInfo]:
    return await asyncio.to_thread(list_containers_sync)


async def container_action(name: str, action: str) -> str:
    return await asyncio.to_thread(container_action_sync, name, action)


async def prune_docker() -> str:
    return await asyncio.to_thread(prune_docker_sync)


async def reboot_host() -> str:
    return await asyncio.to_thread(reboot_host_sync)


async def get_container_info(name: str) -> ContainerInfo:
    return await asyncio.to_thread(get_container_info_sync, name)


async def get_container_env(name: str) -> list[str]:
    return await asyncio.to_thread(get_container_env_sync, name)


async def update_container_env(name: str, changes: dict[str, str | None], restart: bool = True) -> str:
    return await asyncio.to_thread(update_container_env_sync, name, changes, restart)


def _get_conn_ssid(uuid: str) -> str:
    res = subprocess.run(
        ["nmcli", "-g", "802-11-wireless.ssid", "connection", "show", "uuid", uuid],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    return res.stdout.strip() if res.returncode == 0 else ""


def get_current_wifi_sync() -> tuple[str | None, int | None]:
    """Возвращает (SSID, signal_pct) активной Wi-Fi сети или (None, None)."""
    out = _run_cmd(["nmcli", "-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi"])
    for line in out.splitlines():
        parts = line.split(":")
        if len(parts) >= 3 and parts[0] == "yes":
            ssid = parts[1] or "hidden"
            try:
                signal = int(parts[2])
            except ValueError:
                signal = None
            return ssid, signal
    return None, None


def list_saved_wifi_sync() -> list[WifiNetwork]:
    """Возвращает сохранённые Wi-Fi подключения с реальным SSID и UUID."""
    out = _run_cmd(["nmcli", "-t", "-f", "UUID,TYPE,DEVICE,NAME", "connection", "show"])
    networks: list[WifiNetwork] = []
    for line in out.splitlines():
        parts = line.split(":", 3)
        if len(parts) < 4 or parts[1] != "802-11-wireless":
            continue
        uuid, _, device, profile_name = parts
        ssid = _get_conn_ssid(uuid) or profile_name.replace(r"\:", ":")
        networks.append(WifiNetwork(uuid=uuid, ssid=ssid, active=bool(device.strip())))
    return sorted(networks, key=lambda x: (not x.active, x.ssid.lower()))


def switch_wifi_sync(uuid: str) -> str:
    """Переключает малинку на сохранённую Wi-Fi сеть по UUID."""
    label = _get_conn_ssid(uuid) or uuid
    res = subprocess.run(
        ["sudo", "/usr/bin/nmcli", "connection", "up", "uuid", uuid],
        capture_output=True,
        text=True,
        timeout=25,
        check=False,
    )
    if res.returncode == 0:
        return f"✅ Connected to <b>{html.escape(label)}</b>."
    err = (res.stderr or res.stdout).strip() or "unknown error"
    return f"❌ Failed to switch to <b>{html.escape(label)}</b>:\n<pre>{html.escape(err[:1000])}</pre>"


async def list_saved_wifi() -> list[WifiNetwork]:
    return await asyncio.to_thread(list_saved_wifi_sync)


async def switch_wifi(uuid: str) -> str:
    return await asyncio.to_thread(switch_wifi_sync, uuid)


async def get_current_wifi() -> tuple[str | None, int | None]:
    return await asyncio.to_thread(get_current_wifi_sync)
