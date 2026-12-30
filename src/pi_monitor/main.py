import asyncio
import contextlib
import html
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)

from pi_monitor.config import settings
from pi_monitor.monitor import (
    container_action,
    format_docker_time,
    get_container_env,
    get_container_info,
    get_current_wifi,
    get_system_summary,
    get_tailscale_summary,
    list_containers,
    list_saved_wifi,
    prune_docker,
    reboot_host,
    record_metrics,
    render_metrics_chart,
    switch_wifi,
    update_container_env,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

router = Router()
router.message.filter(F.from_user.id == settings.admin_id)
router.callback_query.filter(F.from_user.id == settings.admin_id)

SECRET_PATTERNS = ("TOKEN", "SECRET", "PASS", "KEY", "AUTH", "CREDENTIAL", "DSN", "COOKIE")


def _is_secret_key(key: str) -> bool:
    upper = key.upper()
    return any(p in upper for p in SECRET_PATTERNS)


def _format_env_line(line: str, reveal: bool = False) -> str:
    if "=" not in line:
        return line
    key, val = line.split("=", 1)
    if not reveal and _is_secret_key(key) and val:
        masked = f"{val[:2]}***{val[-2:]}" if len(val) > 8 else "******"
        return f"{key}={masked}"
    return line


class EnvEditState(StatesGroup):
    waiting_input = State()


def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Refresh", callback_data="dash"),
                InlineKeyboardButton(text="🐳 Containers", callback_data="docker"),
            ],
            [
                InlineKeyboardButton(text="📈 Charts", callback_data="chart:24"),
                InlineKeyboardButton(text="📶 Wi-Fi", callback_data="wifi"),
            ],
            [
                InlineKeyboardButton(text="🌐 Tailscale", callback_data="tailscale"),
                InlineKeyboardButton(text="🧹 Prune Docker", callback_data="prune"),
            ],
            [InlineKeyboardButton(text="♻️ Reboot Pi", callback_data="reboot_ask")],
        ]
    )


def chart_kb(hours: int) -> InlineKeyboardMarkup:
    def btn(h: int) -> InlineKeyboardButton:
        mark = "• " if h == hours else ""
        return InlineKeyboardButton(text=f"{mark}{h}h", callback_data=f"chart:{h}")

    return InlineKeyboardMarkup(
        inline_keyboard=[
            [btn(6), btn(12), btn(24)],
            [
                InlineKeyboardButton(text="⬅️ Back", callback_data="dash"),
                InlineKeyboardButton(text="🔄 Refresh", callback_data=f"chart:{hours}"),
            ],
        ]
    )


def back_to_dash_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ Back", callback_data="dash")]])


def reboot_confirm_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⚠️ Yes, reboot", callback_data="reboot_yes"),
                InlineKeyboardButton(text="Cancel", callback_data="dash"),
            ]
        ]
    )


async def _build_docker_view() -> tuple[str, InlineKeyboardMarkup]:
    containers = await list_containers()
    rows: list[list[InlineKeyboardButton]] = []
    for c in containers:
        icon = "🟢" if c.running else "🔴"
        rows.append([InlineKeyboardButton(text=f"{icon} {c.name} ({c.status})", callback_data=f"c:{c.name}")])
    rows.append(
        [
            InlineKeyboardButton(text="⬅️ Back", callback_data="dash"),
            InlineKeyboardButton(text="🔄 Refresh", callback_data="docker"),
        ]
    )
    return "🐳 <b>Docker Containers:</b>\nSelect a container to manage.", InlineKeyboardMarkup(inline_keyboard=rows)


async def _edit_or_send(call: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
    if isinstance(call.message, Message):
        if call.message.photo:
            await call.message.answer(text, parse_mode="HTML", reply_markup=kb)
            with contextlib.suppress(Exception):
                await call.message.delete()
        else:
            with contextlib.suppress(Exception):
                await call.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await call.answer()


async def _build_wifi_view() -> tuple[str, InlineKeyboardMarkup]:
    networks = await list_saved_wifi()
    rows: list[list[InlineKeyboardButton]] = []
    for net in networks:
        icon = "🟢" if net.active else "⚪"
        rows.append([InlineKeyboardButton(text=f"{icon} {net.ssid}", callback_data=f"wifi:set:{net.uuid}")])
    rows.append(
        [
            InlineKeyboardButton(text="🔄 Refresh", callback_data="wifi"),
            InlineKeyboardButton(text="⬅️ Back", callback_data="dash"),
        ]
    )
    text = (
        "📶 <b>Saved Wi-Fi Networks:</b>\nSelect a network to switch."
        if networks
        else "📶 No saved Wi-Fi networks found."
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data == "wifi")
async def cb_wifi(call: CallbackQuery) -> None:
    text, kb = await _build_wifi_view()
    await _edit_or_send(call, text, kb)


@router.callback_query(F.data.startswith("wifi:set:"))
async def cb_wifi_switch(call: CallbackQuery) -> None:
    if not call.data:
        return
    uuid = call.data.removeprefix("wifi:set:")
    await call.answer("Switching Wi-Fi...")

    if isinstance(call.message, Message):
        with contextlib.suppress(Exception):
            await call.message.edit_text(
                "📶 Switching Wi-Fi...\n<i>Connection will drop for a few seconds.</i>",
                parse_mode="HTML",
            )

    try:
        res = await switch_wifi(uuid)
    except Exception as err:
        res = f"❌ Wi-Fi switch error: {html.escape(str(err))}"

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📶 Wi-Fi list", callback_data="wifi"),
                InlineKeyboardButton(text="⬅️ Main menu", callback_data="dash"),
            ]
        ]
    )
    if isinstance(call.message, Message):
        with contextlib.suppress(Exception):
            await call.message.edit_text(res, parse_mode="HTML", reply_markup=kb)


@router.message(CommandStart())
@router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    text, _, _ = await get_system_summary()
    await message.answer(text, parse_mode="HTML", reply_markup=main_menu_kb())


@router.message(Command("charts"))
async def cmd_charts(message: Message) -> None:
    img_bytes = await render_metrics_chart(hours=24)
    if not img_bytes:
        await message.answer("⏳ Not enough data yet. Wait a couple of minutes for metrics to collect.")
        return
    photo = BufferedInputFile(img_bytes, filename="pi_metrics_24h.png")
    await message.answer_photo(
        photo=photo,
        caption="📈 <b>Raspberry Pi 5 metrics (24h)</b>",
        parse_mode="HTML",
        reply_markup=chart_kb(24),
    )


@router.message(Command("docker"))
async def cmd_docker(message: Message) -> None:
    try:
        text, kb = await _build_docker_view()
    except Exception as err:
        await message.answer(f"❌ Docker error: {err}")
        return
    await message.answer(text, parse_mode="HTML", reply_markup=kb)


@router.message(Command("tailscale"))
async def cmd_tailscale(message: Message) -> None:
    text = await get_tailscale_summary()
    await message.answer(text, parse_mode="HTML", reply_markup=back_to_dash_kb())


@router.message(Command("prune"))
async def cmd_prune(message: Message) -> None:
    status_msg = await message.answer("🧹 Pruning dangling images...")
    try:
        res = await prune_docker()
    except Exception as err:
        res = f"❌ Prune error: {err}"
    await status_msg.edit_text(res, parse_mode="HTML", reply_markup=back_to_dash_kb())


@router.message(Command("reboot"))
async def cmd_reboot(message: Message) -> None:
    await message.answer(
        "⚠️ <b>Are you sure you want to reboot Raspberry Pi 5?</b>\nAll bots will be unavailable for ~30–60 seconds.",
        parse_mode="HTML",
        reply_markup=reboot_confirm_kb(),
    )


@router.callback_query(F.data == "dash")
async def cb_dash(call: CallbackQuery) -> None:
    text, _, _ = await get_system_summary()
    await _edit_or_send(call, text, main_menu_kb())


@router.callback_query(F.data.startswith("chart:"))
async def cb_chart(call: CallbackQuery) -> None:
    if not call.data or not isinstance(call.message, Message):
        return
    hours = int(call.data.removeprefix("chart:"))

    img_bytes = await render_metrics_chart(hours=hours)
    if not img_bytes:
        await call.answer("⏳ Not enough data yet. Wait a couple of minutes.", show_alert=True)
        return

    await call.answer()
    photo = BufferedInputFile(img_bytes, filename=f"pi_metrics_{hours}h.png")
    caption = f"📈 <b>Raspberry Pi 5 metrics ({hours}h)</b>"

    if call.message.photo:
        with contextlib.suppress(Exception):
            await call.message.edit_media(
                media=InputMediaPhoto(media=photo, caption=caption, parse_mode="HTML"),
                reply_markup=chart_kb(hours),
            )
    else:
        await call.message.answer_photo(
            photo=photo,
            caption=caption,
            parse_mode="HTML",
            reply_markup=chart_kb(hours),
        )
        with contextlib.suppress(Exception):
            await call.message.delete()


@router.callback_query(F.data == "tailscale")
async def cb_tailscale(call: CallbackQuery) -> None:
    text = await get_tailscale_summary()
    await _edit_or_send(call, text, back_to_dash_kb())


@router.callback_query(F.data == "docker")
async def cb_docker(call: CallbackQuery) -> None:
    try:
        text, kb = await _build_docker_view()
    except Exception as err:
        await call.answer(f"Docker error: {err}", show_alert=True)
        return
    await _edit_or_send(call, text, kb)


@router.callback_query(F.data.startswith("c:"))
async def cb_container_menu(call: CallbackQuery, state: FSMContext) -> None:
    if not call.data:
        return
    await state.clear()
    name = call.data.removeprefix("c:")

    try:
        info = await get_container_info(name)
        icon = "🟢" if info.running else "🔴"
        details = (
            f"🐳 Container: <b>{html.escape(name)}</b>\n\n"
            f"📌 <b>Status:</b> {icon} <code>{html.escape(info.status)}</code>\n"
            f"🛠 <b>Created:</b> <code>{format_docker_time(info.created_at)}</code>\n"
            f"🚀 <b>Started:</b> <code>{format_docker_time(info.started_at)}</code>"
        )
    except Exception as err:
        details = f"🐳 Container: <b>{html.escape(name)}</b>\n❌ Error: {html.escape(str(err))}"

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📄 Logs (30)", callback_data=f"act:logs:{name}"),
                InlineKeyboardButton(text="⚙️ Env", callback_data=f"env:view:{name}"),
            ],
            [
                InlineKeyboardButton(text="🔄 Restart", callback_data=f"act:restart:{name}"),
                InlineKeyboardButton(text="▶️ Start", callback_data=f"act:start:{name}"),
                InlineKeyboardButton(text="⏹ Stop", callback_data=f"act:stop:{name}"),
            ],
            [InlineKeyboardButton(text="⬅️ Back to list", callback_data="docker")],
        ]
    )
    await _edit_or_send(call, details, kb)


@router.callback_query(F.data.startswith(("env:view:", "env:raw:")))
async def cb_env_view(call: CallbackQuery, state: FSMContext) -> None:
    if not call.data:
        return
    await state.clear()

    reveal = call.data.startswith("env:raw:")
    name = call.data.split(":", 2)[2]

    try:
        envs = await get_container_env(name)
        formatted = [_format_env_line(line, reveal=reveal) for line in envs]
        body = "\n".join(formatted) if formatted else "(no env variables)"
        if len(body) > 3500:
            body = body[:3500] + "\n... (truncated)"
        mode_note = " <i>(secrets visible)</i>" if reveal else ""
        text = f"⚙️ <b>ENV for {html.escape(name)}</b>{mode_note}:\n<pre>{html.escape(body)}</pre>"
    except Exception as err:
        text = f"❌ Error reading ENV: {html.escape(str(err))}"

    toggle_btn = (
        InlineKeyboardButton(text="🙈 Hide secrets", callback_data=f"env:view:{name}")
        if reveal
        else InlineKeyboardButton(text="👁 Show secrets", callback_data=f"env:raw:{name}")
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✏️ Edit / Add ENV", callback_data=f"env:edit:{name}"),
                toggle_btn,
            ],
            [InlineKeyboardButton(text="⬅️ Back", callback_data=f"c:{name}")],
        ]
    )
    await _edit_or_send(call, text, kb)


@router.callback_query(F.data.startswith("env:edit:"))
async def cb_env_edit_start(call: CallbackQuery, state: FSMContext) -> None:
    if not call.data:
        return
    name = call.data.removeprefix("env:edit:")
    await state.set_state(EnvEditState.waiting_input)
    await state.update_data(container_name=name)

    text = (
        f"✏️ <b>Edit ENV for {html.escape(name)}</b>\n\n"
        "Send variables (one per line):\n"
        "• <code>KEY=VALUE</code> — set or update\n"
        "• <code>-KEY</code> — remove variable\n\n"
        "<i>Container will be recreated to apply changes.</i>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="❌ Cancel", callback_data=f"env:view:{name}")]]
    )
    await _edit_or_send(call, text, kb)


@router.message(EnvEditState.waiting_input)
async def msg_env_edit_input(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    name: str = data["container_name"]
    raw_lines = [line.strip() for line in (message.text or "").splitlines() if line.strip()]

    with contextlib.suppress(Exception):
        await message.delete()

    changes: dict[str, str | None] = {}
    for line in raw_lines:
        if line.startswith("-") and "=" not in line:
            key = line[1:].strip()
            if key:
                changes[key] = None
        elif "=" in line:
            key, val = line.split("=", 1)
            key = key.strip()
            if key:
                changes[key] = val

    if not changes:
        await message.answer("⚠️ Invalid format. Send <code>KEY=VALUE</code> or <code>-KEY</code>.", parse_mode="HTML")
        return

    await state.update_data(changes=changes)

    preview_lines = []
    for k, v in changes.items():
        if v is None:
            preview_lines.append(f"➖ <code>{html.escape(k)}</code>")
        else:
            shown = _format_env_line(f"{k}={v}", reveal=False)
            preview_lines.append(f"✏️ <code>{html.escape(shown)}</code>")

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔄 Apply & Restart", callback_data="env:apply:1")],
            [InlineKeyboardButton(text="💾 Apply without starting", callback_data="env:apply:0")],
            [InlineKeyboardButton(text="❌ Cancel", callback_data=f"env:view:{name}")],
        ]
    )
    await message.answer(
        f"Confirm ENV changes for <b>{html.escape(name)}</b>:\n\n" + "\n".join(preview_lines),
        parse_mode="HTML",
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("env:apply:"))
async def cb_env_apply(call: CallbackQuery, state: FSMContext) -> None:
    if not call.data:
        return
    data = await state.get_data()
    name: str | None = data.get("container_name")
    changes: dict[str, str | None] | None = data.get("changes")
    await state.clear()

    if not name or not changes:
        await call.answer("Session expired, try again.", show_alert=True)
        return

    restart = call.data.endswith(":1")
    await call.answer("Recreating container...")

    try:
        res = await update_container_env(name, changes, restart=restart)
    except Exception as err:
        res = f"❌ Failed to update ENV: {html.escape(str(err))}"

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⚙️ View ENV", callback_data=f"env:view:{name}"),
                InlineKeyboardButton(text="⬅️ Container", callback_data=f"c:{name}"),
            ]
        ]
    )
    if isinstance(call.message, Message):
        with contextlib.suppress(Exception):
            await call.message.edit_text(res, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data.startswith("act:"))
async def cb_container_action(call: CallbackQuery) -> None:
    if not call.data:
        return
    _, action, name = call.data.split(":", 2)
    await call.answer("Running...")
    try:
        result = await container_action(name, action)
    except Exception as err:
        result = f"❌ Error: {err}"

    if action == "logs":
        text = f"📄 <b>Logs for {html.escape(name)} (last 30 lines):</b>\n<pre>{html.escape(result)}</pre>"
    else:
        text = result

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⬅️ Back", callback_data=f"c:{name}"),
                InlineKeyboardButton(text="📄 Refresh logs", callback_data=f"act:logs:{name}"),
            ]
        ]
    )
    if isinstance(call.message, Message):
        with contextlib.suppress(Exception):
            await call.message.edit_text(text, parse_mode="HTML", reply_markup=kb)


@router.callback_query(F.data == "prune")
async def cb_prune(call: CallbackQuery) -> None:
    await call.answer("Pruning dangling images...")
    try:
        res = await prune_docker()
    except Exception as err:
        res = f"❌ Prune error: {err}"
    if isinstance(call.message, Message):
        with contextlib.suppress(Exception):
            await call.message.edit_text(res, parse_mode="HTML", reply_markup=back_to_dash_kb())


@router.callback_query(F.data == "reboot_ask")
async def cb_reboot_ask(call: CallbackQuery) -> None:
    await _edit_or_send(
        call,
        "⚠️ <b>Are you sure you want to reboot Raspberry Pi 5?</b>\nAll bots will be unavailable for ~30–60 seconds.",
        reboot_confirm_kb(),
    )


@router.callback_query(F.data == "reboot_yes")
async def cb_reboot_yes(call: CallbackQuery) -> None:
    await _edit_or_send(
        call,
        "♻️ Sending reboot command. Back online shortly!",
        InlineKeyboardMarkup(inline_keyboard=[]),
    )
    await reboot_host()


async def alert_loop(bot: Bot) -> None:
    known_down: set[str] = set()
    known_started_at: dict[str, str] = {}
    known_wifi: str | None = None
    initialized = False
    temp_alerted = False
    disk_alerted = False

    while True:
        await asyncio.sleep(settings.check_interval_sec)
        try:
            temp, disk_pct = await record_metrics()

            if temp is not None:
                if temp >= settings.temp_alert_c and not temp_alerted:
                    temp_alerted = True
                    await bot.send_message(
                        settings.admin_id,
                        f"🔥 <b>High CPU temperature:</b> <code>{temp:.1f}°C</code>",
                        parse_mode="HTML",
                    )
                elif temp < settings.temp_alert_c - 5:
                    temp_alerted = False

            if disk_pct >= settings.disk_alert_pct and not disk_alerted:
                disk_alerted = True
                await bot.send_message(
                    settings.admin_id,
                    f"💿 <b>Low disk space:</b> <code>{disk_pct:.0f}%</code> used",
                    parse_mode="HTML",
                )
            elif disk_pct < settings.disk_alert_pct - 5:
                disk_alerted = False

            if settings.notify_wifi_change:
                wifi_ssid, wifi_sig = await get_current_wifi()
                if wifi_ssid:
                    if known_wifi is None:
                        known_wifi = wifi_ssid
                    elif wifi_ssid != known_wifi:
                        sig_str = f" ({wifi_sig}%)" if wifi_sig is not None else ""
                        kb = InlineKeyboardMarkup(
                            inline_keyboard=[[InlineKeyboardButton(text="📶 Switch Wi-Fi", callback_data="wifi")]]
                        )
                        await bot.send_message(
                            settings.admin_id,
                            f"📶 <b>Wi-Fi network changed!</b>\n"
                            f"<code>{html.escape(known_wifi)}</code> → <code>{html.escape(wifi_ssid)}</code>{sig_str}",
                            parse_mode="HTML",
                            reply_markup=kb,
                        )
                        known_wifi = wifi_ssid

            containers = await list_containers()
            if not initialized:
                for c in containers:
                    if c.started_at:
                        known_started_at[c.name] = c.started_at
                    if not c.running:
                        known_down.add(c.name)
                initialized = True
                continue

            for c in containers:
                prev_started = known_started_at.get(c.name)

                if not c.running and c.name not in known_down:
                    known_down.add(c.name)
                    await bot.send_message(
                        settings.admin_id,
                        f"🚨 Container <b>{html.escape(c.name)}</b> stopped (status: <code>{c.status}</code>)!",
                        parse_mode="HTML",
                    )
                elif c.running and c.name in known_down:
                    known_down.remove(c.name)
                    await bot.send_message(
                        settings.admin_id,
                        f"✅ Container <b>{html.escape(c.name)}</b> is back online.",
                        parse_mode="HTML",
                    )
                elif (
                    c.running
                    and settings.notify_container_restart
                    and c.started_at
                    and prev_started
                    and c.started_at != prev_started
                ):
                    await bot.send_message(
                        settings.admin_id,
                        f"🔄 Container <b>{html.escape(c.name)}</b> restarted.",
                        parse_mode="HTML",
                    )

                if c.started_at:
                    known_started_at[c.name] = c.started_at
        except Exception:
            logging.exception("Alert loop error")


async def async_main() -> None:
    bot = Bot(token=settings.bot_token)
    dp = Dispatcher()
    dp.include_router(router)

    await bot.set_my_commands(
        [
            BotCommand(command="status", description="🍓 Raspberry Pi system summary"),
            BotCommand(command="charts", description="📈 System metrics charts (6h/12h/24h)"),
            BotCommand(command="docker", description="🐳 Manage Docker containers"),
            BotCommand(command="tailscale", description="🌐 Tailscale & Funnel status"),
            BotCommand(command="prune", description="🧹 Prune dangling Docker images"),
            BotCommand(command="reboot", description="♻️ Reboot Raspberry Pi"),
        ]
    )

    bg_task = asyncio.create_task(alert_loop(bot))
    with contextlib.suppress(Exception):
        await bot.send_message(
            settings.admin_id,
            "🍓 <b>Pi Monitor started</b> (use /status or open the menu)",
            parse_mode="HTML",
        )

    try:
        await dp.start_polling(bot)
    finally:
        bg_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await bg_task


def run() -> None:
    asyncio.run(async_main())
