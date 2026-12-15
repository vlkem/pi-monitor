import asyncio
import contextlib
import html
import logging

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from pi_monitor.config import settings
from pi_monitor.monitor import (
    container_action,
    get_system_summary,
    get_tailscale_summary,
    list_containers,
    prune_docker,
    reboot_host,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

router = Router()
router.message.filter(F.from_user.id == settings.admin_id)
router.callback_query.filter(F.from_user.id == settings.admin_id)


def main_menu_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🔄 Refresh", callback_data="dash"),
                InlineKeyboardButton(text="🐳 Containers", callback_data="docker"),
            ],
            [
                InlineKeyboardButton(text="🌐 Tailscale", callback_data="tailscale"),
                InlineKeyboardButton(text="🧹 Prune Docker", callback_data="prune"),
            ],
            [InlineKeyboardButton(text="♻️ Reboot Pi", callback_data="reboot_ask")],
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
            InlineKeyboardButton(text="🔄 Refresh", callback_data="docker"),
            InlineKeyboardButton(text="⬅️ Back", callback_data="dash"),
        ]
    )
    return "🐳 <b>Docker Containers:</b>\nSelect a container to manage.", InlineKeyboardMarkup(inline_keyboard=rows)


async def _edit_or_send(call: CallbackQuery, text: str, kb: InlineKeyboardMarkup) -> None:
    if isinstance(call.message, Message):
        with contextlib.suppress(Exception):
            await call.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
    await call.answer()


@router.message(CommandStart())
@router.message(Command("status"))
async def cmd_status(message: Message) -> None:
    text, _, _ = await get_system_summary()
    await message.answer(text, parse_mode="HTML", reply_markup=main_menu_kb())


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
async def cb_container_menu(call: CallbackQuery) -> None:
    if not call.data:
        return
    name = call.data.removeprefix("c:")
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="📄 Logs (30)", callback_data=f"act:logs:{name}"),
                InlineKeyboardButton(text="🔄 Restart", callback_data=f"act:restart:{name}"),
            ],
            [
                InlineKeyboardButton(text="▶️ Start", callback_data=f"act:start:{name}"),
                InlineKeyboardButton(text="⏹ Stop", callback_data=f"act:stop:{name}"),
            ],
            [InlineKeyboardButton(text="⬅️ Back to list", callback_data="docker")],
        ]
    )
    await _edit_or_send(call, f"🐳 Container: <b>{html.escape(name)}</b>", kb)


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
                InlineKeyboardButton(text="📄 Refresh logs", callback_data=f"act:logs:{name}"),
                InlineKeyboardButton(text="⬅️ Back", callback_data=f"c:{name}"),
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
    initialized = False
    temp_alerted = False
    disk_alerted = False

    while True:
        await asyncio.sleep(settings.check_interval_sec)
        try:
            _, temp, disk_pct = await get_system_summary()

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
