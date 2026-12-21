from __future__ import annotations

import asyncio
import logging
import random
import time
import traceback
from datetime import datetime, timezone
from html import escape

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from taskiq_redis import ListQueueBroker

from core.config import settings
from core.database import SessionFactory, init_database
from core.models import SearchTaskStatus
from core.repositories import (
    get_admin_users,
    get_task_by_public_id,
    get_user_by_id,
    set_task_hold_details,
    update_task_counts,
    update_task_status,
)
from modules.yht.config import yht_settings
from modules.yht.logic import (
    TCDDClient,
    YHTAmbiguousRequestError,
    YHTError,
    YHTRateLimitError,
    YHTTransportClosedError,
    close_browser_transport,
)
from modules.yht.utils import format_route_sentence


logger = logging.getLogger(__name__)

broker = ListQueueBroker(url=settings.redis_url, socket_timeout=None)


def _jittered(value: float, spread: float = 0.2) -> float:
    """Apply ±spread multiplicative jitter so waits are never perfectly periodic."""
    return value * random.uniform(1 - spread, 1 + spread)


def _poll_sleep() -> float:
    """Normal polling cadence with configured jitter."""
    return _jittered(
        yht_settings.poll_interval_seconds,
        yht_settings.poll_jitter_ratio,
    )


def _error_backoff(error_count: int) -> float:
    """Exponential backoff (jittered) after `error_count` consecutive failures."""
    base = yht_settings.error_backoff_base_seconds
    cap = yht_settings.error_backoff_max_seconds
    delay = min(cap, base * (2 ** max(0, error_count - 1)))
    return _jittered(delay)


def _rate_limit_sleep(retry_after: float | None) -> float:
    """Cooldown for an HTTP 429/503, honoring Retry-After within sane bounds."""
    cooldown = retry_after if retry_after else yht_settings.rate_limit_cooldown_seconds
    cooldown = max(cooldown, float(yht_settings.poll_interval_seconds))
    cooldown = min(cooldown, yht_settings.error_backoff_max_seconds)
    return _jittered(cooldown, 0.1)


def _retry_after_delay(retry_after: float | None, default: float) -> float:
    """Wait for a short retry, honoring Retry-After but never beyond the cap."""
    delay = retry_after if retry_after else default
    return _jittered(min(delay, yht_settings.error_backoff_max_seconds))


async def _sleep_unless_cancelled(task_id: str, seconds: float) -> bool:
    """Sleep ``seconds`` in poll-sized chunks; stop early if the task is cancelled.

    Returns True when the task was found cancelled (or gone) while waiting. Long
    waits (cooldowns, hold-expiry waits) would otherwise ignore ``/cancel``
    until they finish.
    """
    remaining = float(seconds)
    chunk = float(max(1, yht_settings.poll_interval_seconds))
    while remaining > 0:
        step = min(chunk, remaining)
        await asyncio.sleep(step)
        remaining -= step
        if remaining <= 0:
            return False
        async with SessionFactory() as session:
            task = await get_task_by_public_id(session, task_id)
        if task is None or task.status in {
            SearchTaskStatus.cancelled,
            SearchTaskStatus.failed,
            SearchTaskStatus.completed,
        }:
            return True
    return False


@broker.on_event("startup")
async def startup() -> None:
    await init_database()
    await TCDDClient().ensure_station_cache()


@broker.on_event("shutdown")
async def shutdown() -> None:
    # The browser is shared by every task in this worker, so it is closed here
    # and not in the per-task ``client.close()``.
    await close_browser_transport()


def _format_admin_error(task, user, error_text: str) -> str:
    username = f"@{user.username}" if user and user.username else "-"
    return (
        "<b>YHT hata bildirimi</b>\n"
        f"<b>Kullanıcı:</b> {escape(username)}\n"
        f"<b>Telegram ID:</b> <code>{escape(str(getattr(user, 'telegram_user_id', '-')))}</code>\n"
        f"<b>Görev:</b> <code>{escape(task.task_id)}</code>\n"
        f"<b>Güzergâh:</b> {escape(task.from_station)} -&gt; {escape(task.to_station)}\n"
        f"<b>Tarih:</b> {escape(task.travel_date.isoformat())} {escape(task.travel_hour)}\n"
        f"<b>Durum:</b> {escape(task.status.value)}\n"
        f"<b>Hata:</b> <code>{escape(error_text)}</code>"
    )


async def _notify_admins(bot: Bot, text: str) -> None:
    async with SessionFactory() as session:
        admin_users = await get_admin_users(session)
    for admin_user in admin_users:
        await bot.send_message(admin_user.telegram_user_id, text, parse_mode="HTML")


async def _fail_task_with_notifications(
    bot: Bot,
    *,
    task_id: str,
    user_id: int,
    user_message: str,
    last_result: str,
    error_text: str,
) -> None:
    async with SessionFactory() as session:
        task = await get_task_by_public_id(session, task_id)
        user = await get_user_by_id(session, user_id)
        if task is not None:
            task = await update_task_status(
                session,
                task_id=task_id,
                status=SearchTaskStatus.failed,
                last_result=last_result,
            )
    if user is not None:
        await bot.send_message(user.telegram_user_id, user_message)
    if task is not None:
        await _notify_admins(bot, _format_admin_error(task, user, error_text))


def _economy_message(task, economy_count: int) -> str:
    route_text = format_route_sentence(
        task.from_station,
        task.to_station,
        task.travel_date,
        task.travel_hour,
    )
    if economy_count == 0:
        return f"{route_text} *ekonomi* sınıfında *boş koltuk bulunmamaktadır.*"
    return (
        f"{route_text} *ekonomi* sınıfında *{economy_count}* boş koltuk bulunmaktadır."
    )


def _business_message(task, business_count: int) -> str:
    route_text = format_route_sentence(
        task.from_station,
        task.to_station,
        task.travel_date,
        task.travel_hour,
    )
    if business_count == 0:
        return f"{route_text} *business* sınıfında *boş koltuk bulunmamaktadır.*"
    return f"{route_text} *business* sınıfında *{business_count}* boş koltuk bulunmaktadır."


def _hold_message(task, hold_result: dict, hold_attempt_count: int) -> str:
    route_text = format_route_sentence(
        task.from_station,
        task.to_station,
        task.travel_date,
        task.travel_hour,
    )
    return (
        f"{route_text} için *{hold_result['wagon_number']}. vagonda {hold_result['seat_number']}* numaralı koltuk tutuldu.\n"
        f"Koltuk *{yht_settings.hold_duration_minutes} dakika* boyunca sizin için tutulacaktır.\n"
        "İsterseniz koltuğu /yhtrelease komutuyla hemen bırakabilirsiniz."
    )


def _rate_limit_elapsed(since: float | None) -> float:
    return 0.0 if since is None else time.monotonic() - since


def _rate_limit_expired(since: float | None) -> bool:
    return _rate_limit_elapsed(since) >= yht_settings.rate_limit_give_up_minutes * 60.0


def _cap_to_give_up(delay: float, since: float | None) -> float:
    """Never sleep past the give-up deadline, so the task ends on time."""
    remaining = yht_settings.rate_limit_give_up_minutes * 60.0 - _rate_limit_elapsed(
        since
    )
    return max(1.0, min(delay, remaining + 1.0))


async def _fail_for_rate_limit(bot: Bot, task, exc: Exception) -> None:
    minutes = yht_settings.rate_limit_give_up_minutes
    await _fail_task_with_notifications(
        bot,
        task_id=task.task_id,
        user_id=task.user_id,
        user_message=(
            f"TCDD {minutes:g} dakikadır isteklerimizi sınırladığı için arama "
            "iptal edildi. Lütfen daha sonra tekrar deneyin."
        ),
        last_result="rate limited",
        error_text=f"{minutes:g} dakikadır kesintisiz rate limit: {exc}",
    )


@broker.task
async def monitor_yht_task(task_id: str) -> None:
    client = TCDDClient()
    error_count = 0
    rate_limited_since: float | None = None
    hold_error_count = 0
    deferred_sleep: float | None = None
    sleep_seconds = yht_settings.poll_interval_seconds
    current_user_id = None
    bot = Bot(
        token=settings.telegram_bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.MARKDOWN),
    )

    try:
        while True:
            if deferred_sleep is not None:
                # A wait requested by the previous iteration (hold retry or
                # unknown-outcome cooldown). It happens outside any DB session
                # and stays responsive to /cancel.
                wait, deferred_sleep = deferred_sleep, None
                await _sleep_unless_cancelled(task_id, wait)
            sleep_seconds = _poll_sleep()
            now = datetime.now(timezone.utc)
            async with SessionFactory() as session:
                task = await get_task_by_public_id(session, task_id)
                if task is None:
                    return
                user = await get_user_by_id(session, task.user_id)
                current_user_id = task.user_id
                if user is None:
                    await update_task_status(
                        session,
                        task_id=task_id,
                        status=SearchTaskStatus.failed,
                        last_result="user record missing",
                    )
                    return

                if task.status in {SearchTaskStatus.completed, SearchTaskStatus.failed}:
                    return

                if task.status == SearchTaskStatus.cancelled:
                    await bot.send_message(
                        user.telegram_user_id,
                        "YHT araması iptal edildi.",
                    )
                    return

                if task.status == SearchTaskStatus.seat_held:
                    expires_at = task.hold_expires_at
                    if expires_at is not None and expires_at.tzinfo is None:
                        expires_at = expires_at.replace(tzinfo=timezone.utc)
                    if expires_at is not None and expires_at > now:
                        task.last_checked_at = now
                        await session.commit()
                        remaining_seconds = int((expires_at - now).total_seconds())
                        sleep_seconds = max(
                            1,
                            min(yht_settings.poll_interval_seconds, remaining_seconds),
                        )
                    else:
                        attempts = task.hold_attempt_count or 0
                        if (
                            task.train_car_id is not None
                            and task.allocation_id is not None
                            and task.seat_number is not None
                        ):
                            try:
                                await client.release_seat(
                                    train_car_id=task.train_car_id,
                                    allocation_id=task.allocation_id,
                                    seat_number=task.seat_number,
                                )
                            except Exception as release_exc:
                                logger.warning(
                                    "Releasing expired seat for task %s failed: %r",
                                    task_id,
                                    release_exc,
                                )
                                await _notify_admins(
                                    bot,
                                    _format_admin_error(
                                        task,
                                        user,
                                        f"Seat release failed: {release_exc!r}",
                                    ),
                                )

                        if attempts >= yht_settings.max_hold_attempts:
                            await update_task_status(
                                session,
                                task_id=task_id,
                                status=SearchTaskStatus.completed,
                                last_result="hold retry limit reached",
                            )
                            await bot.send_message(
                                user.telegram_user_id,
                                "Tutulan koltuğun süresi doldu ve yeniden deneme sınırına ulaşıldı. İşlem sonlandırıldı.",
                            )
                            return

                        task.train_id = None
                        task.train_car_id = None
                        task.allocation_id = None
                        task.seat_number = None
                        task.hold_expires_at = None
                        task.status = SearchTaskStatus.running
                        task.last_checked_at = now
                        task.last_result = "hold expired retrying"
                        await session.commit()
                        await bot.send_message(
                            user.telegram_user_id,
                            "Tutulan koltuğun süresi doldu. Sistem yeniden koltuk tutmayı deneyecek.",
                        )
                        task = await get_task_by_public_id(session, task_id)
                        if task is None:
                            return
                    if task.status == SearchTaskStatus.seat_held:
                        await asyncio.sleep(sleep_seconds)
                        continue

                await update_task_status(
                    session,
                    task_id=task_id,
                    status=SearchTaskStatus.running,
                    last_result="checking availability",
                )

                try:
                    availability = await client.check_specific_departure(
                        from_station=task.from_station,
                        to_station=task.to_station,
                        travel_date=task.travel_date,
                        travel_hour=task.travel_hour,
                    )
                except YHTRateLimitError as exc:
                    # Throttling is not a hard failure: don't spend the error
                    # budget, just wait out the server-requested cooldown and
                    # retry. This keeps the bot polite and avoids escalating a
                    # temporary 429 into a permanent block.
                    if rate_limited_since is None:
                        rate_limited_since = time.monotonic()
                    if _rate_limit_expired(rate_limited_since):
                        await _fail_for_rate_limit(bot, task, exc)
                        return
                    await update_task_status(
                        session,
                        task_id=task_id,
                        status=SearchTaskStatus.running,
                        last_result="rate limited, cooling down",
                    )
                    sleep_seconds = _cap_to_give_up(
                        _rate_limit_sleep(exc.retry_after), rate_limited_since
                    )
                except YHTTransportClosedError:
                    # Worker is shutting down. Leave the task as it is so it can
                    # be resumed on the next start instead of failing it.
                    return
                except YHTError as exc:
                    rate_limited_since = None
                    error_count += 1
                    await update_task_status(
                        session,
                        task_id=task_id,
                        status=(
                            SearchTaskStatus.failed
                            if error_count >= yht_settings.max_poll_errors
                            else SearchTaskStatus.running
                        ),
                        last_result="tcdd error",
                    )
                    if error_count >= yht_settings.max_poll_errors:
                        await bot.send_message(
                            user.telegram_user_id,
                            "YHT araması sırasında bir sorun oluştu. Lütfen daha sonra tekrar deneyin.",
                        )
                        await _notify_admins(
                            bot, _format_admin_error(task, user, str(exc))
                        )
                        return
                    sleep_seconds = _error_backoff(error_count)
                except Exception as exc:
                    rate_limited_since = None
                    error_count += 1
                    await update_task_status(
                        session,
                        task_id=task_id,
                        status=(
                            SearchTaskStatus.failed
                            if error_count >= yht_settings.max_poll_errors
                            else SearchTaskStatus.running
                        ),
                        last_result="unexpected error",
                    )
                    if error_count >= yht_settings.max_poll_errors:
                        await bot.send_message(
                            user.telegram_user_id,
                            "YHT araması sırasında bir hata oluştu. Lütfen daha sonra tekrar deneyin.",
                        )
                        await _notify_admins(
                            bot, _format_admin_error(task, user, str(exc))
                        )
                        return
                    sleep_seconds = _error_backoff(error_count)
                else:
                    error_count = 0
                    # A successful availability check only ends a throttling
                    # window when we are not about to hold a seat: if the hold
                    # itself keeps getting throttled, the window must keep
                    # running or the task would never give up.
                    if availability is None or availability.economy_available <= 0:
                        rate_limited_since = None

                    if availability is None:
                        previous_text = task.last_result or ""
                        message = "Seçtiğiniz saat için tren bulunamadı."
                        await update_task_status(
                            session,
                            task_id=task_id,
                            status=SearchTaskStatus.running,
                            last_result="train not found for selected departure",
                        )
                        if previous_text != "train not found for selected departure":
                            await bot.send_message(user.telegram_user_id, message)
                    elif availability.economy_available > 0:
                        hold_result = None
                        hold_error_trace = ""
                        hold_outcome_unknown = False
                        hold_cancelled = False
                        hold_retry_after: float | None = None
                        hold_rate_limited = False
                        remaining_attempts = max(
                            1,
                            yht_settings.max_poll_errors - hold_error_count,
                        )
                        for attempt_index in range(remaining_attempts):
                            try:
                                hold_result = await client.hold_seat(
                                    train_id=availability.train_id,
                                    from_station=task.from_station,
                                    to_station=task.to_station,
                                    travel_date=task.travel_date,
                                    search_token=availability.search_token,
                                )
                                hold_error_count = 0
                                rate_limited_since = None
                                break
                            except YHTTransportClosedError:
                                return
                            except YHTAmbiguousRequestError as hold_exc:
                                # The select-seat request may have been applied
                                # by TCDD. We have no allocation id, so we can
                                # neither track nor release that seat, and
                                # trying again could hold a second one. Stop
                                # retrying and let any hold expire first.
                                hold_outcome_unknown = True
                                await _notify_admins(
                                    bot,
                                    _format_admin_error(
                                        task,
                                        user,
                                        "Seat hold outcome unknown, a seat may "
                                        f"be held without tracking: {hold_exc}",
                                    ),
                                )
                                break
                            except Exception as hold_exc:
                                hold_trace = traceback.format_exc()
                                if isinstance(hold_exc, YHTRateLimitError):
                                    # Throttling is not a hold failure; it only
                                    # counts toward the rate limit window.
                                    if rate_limited_since is None:
                                        rate_limited_since = time.monotonic()
                                    hold_rate_limited = True
                                    hold_retry_after = hold_exc.retry_after
                                    if _rate_limit_expired(rate_limited_since):
                                        await _fail_for_rate_limit(bot, task, hold_exc)
                                        return
                                else:
                                    rate_limited_since = None
                                    hold_rate_limited = False
                                    hold_error_count += 1
                                    hold_error_trace = hold_trace
                                    if hold_error_count >= yht_settings.max_poll_errors:
                                        await _fail_task_with_notifications(
                                            bot,
                                            task_id=task_id,
                                            user_id=task.user_id,
                                            user_message=(
                                                "Koltuk tutma sırasında bir hata oluştu. "
                                                "İşlem durduruldu."
                                            ),
                                            last_result="seat hold failed",
                                            error_text=hold_error_trace,
                                        )
                                        return
                                if attempt_index < remaining_attempts - 1:
                                    if await _sleep_unless_cancelled(
                                        task_id,
                                        _retry_after_delay(
                                            hold_retry_after if hold_rate_limited else None,
                                            yht_settings.hold_retry_delay_seconds,
                                        ),
                                    ):
                                        hold_cancelled = True
                                        break
                        if hold_cancelled:
                            # Re-read the task at the top of the loop, which
                            # handles cancellation and notifies the user.
                            continue
                        if hold_outcome_unknown:
                            await update_task_status(
                                session,
                                task_id=task_id,
                                status=SearchTaskStatus.running,
                                last_result="seat hold outcome unknown, waiting",
                            )
                            deferred_sleep = _jittered(
                                yht_settings.hold_duration_minutes * 60.0 + 30.0,
                                0.05,
                            )
                            continue
                        if hold_result is None:
                            await update_task_status(
                                session,
                                task_id=task_id,
                                status=SearchTaskStatus.running,
                                last_result=(
                                    "rate limited, cooling down"
                                    if hold_rate_limited
                                    else "seat hold retrying"
                                ),
                            )
                            deferred_sleep = (
                                _cap_to_give_up(
                                    _rate_limit_sleep(hold_retry_after),
                                    rate_limited_since,
                                )
                                if hold_rate_limited
                                else _jittered(yht_settings.hold_retry_delay_seconds)
                            )
                            continue
                        hold_attempt_count = (task.hold_attempt_count or 0) + 1
                        message = _hold_message(
                            task,
                            hold_result,
                            hold_attempt_count,
                        )
                        await set_task_hold_details(
                            session,
                            task_id=task_id,
                            train_id=int(hold_result["train_id"]),
                            train_car_id=int(hold_result["train_car_id"]),
                            allocation_id=str(hold_result["allocation_id"]),
                            seat_number=str(hold_result["seat_number"]),
                            last_result="seat held",
                        )
                        await bot.send_message(user.telegram_user_id, message)
                        sleep_seconds = yht_settings.poll_interval_seconds
                    else:
                        outgoing_messages = []
                        if task.last_economy_count != availability.economy_available:
                            outgoing_messages.append(
                                _economy_message(task, availability.economy_available)
                            )
                        if task.last_business_count != availability.business_available:
                            outgoing_messages.append(
                                _business_message(task, availability.business_available)
                            )
                        await update_task_counts(
                            session,
                            task_id=task_id,
                            economy_count=availability.economy_available,
                            business_count=availability.business_available,
                            last_result="availability updated",
                        )
                        for outgoing_message in outgoing_messages:
                            await bot.send_message(
                                user.telegram_user_id, outgoing_message
                            )
            await _sleep_unless_cancelled(task_id, sleep_seconds)
    except Exception:
        if current_user_id is not None:
            await _fail_task_with_notifications(
                bot,
                task_id=task_id,
                user_id=current_user_id,
                user_message=(
                    "YHT araması sırasında beklenmeyen bir hata oluştu. "
                    "İşlem durduruldu."
                ),
                last_result="unexpected error",
                error_text=traceback.format_exc(),
            )
        raise
    finally:
        await client.close()
        await bot.session.close()
