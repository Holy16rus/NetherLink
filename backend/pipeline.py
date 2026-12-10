"""
Pipeline: сбор и проверка идут параллельно через producer/consumer.

Схема:
  Producer: источники сканируются параллельно, распарсенные прокси
            кладутся в asyncio.Queue
  Consumer: читает из очереди, дедуплицирует, проверяет батчами

Это даёт ~40-60% выигрыша по времени — проверка начинается
сразу, не ожидая сбора всех источников.
"""
import asyncio
from datetime import datetime
import json
import os
import re
import time
from pathlib import Path
from typing import Callable, Awaitable

from backend.config import OUTPUT_FILE, CHECK_CONCURRENCY, ROOT
from backend.scraper import collect_local_files, discover_repo_files, fetch_and_parse
from backend.checker import check_node, speed_test_node, protocol_check, xray_protocol_check
from backend.services import geoip_batch, dnsbl_check_batch
from backend.generator import generate_configs
from backend.quality import collapse_backends, collapse_exit, select_quality, rank_key, describe as describe_selection
from backend.web_sources import fetch_web_proxies
from backend.state import record_check_results, filter_stable, save_history, get_success_rate, _node_key
from backend.verify import verify_nodes, find_mihomo
from backend.telegram_source import fetch_telegram_nodes
from backend import pool as node_pool
from backend.status import build_status, write_status

LIVE_PROXY_RE = re.compile(
    r"^(?P<proto>[a-z][a-z0-9]*)://(?:([^:@]+)(?::([^@]*))?@)?(?P<server>[^:]+):(?P<port>\d+)$"
)
_QUEUE_SENTINEL = None

EmitFn = Callable[[str, dict], Awaitable[None]]

PROTOCOL_CHECK_CONCURRENCY = 30  # было 15 — sing-box бенчмарк показывает 30 стабильно
TCP_CONCURRENCY = CHECK_CONCURRENCY


async def _noop(event: str, data: dict) -> None:
    pass



async def _produce(
    sources: list[str],
    local_files: list[str],
    queue: asyncio.Queue,
    cancel_event: asyncio.Event,
    metrics: dict,
    emit: EmitFn,
    per_repo_limit: int = 40,
    web_sources_fn: Awaitable | None = None,
):
    local_nodes = await collect_local_files(local_files)
    if local_nodes:
        metrics["candidates"] += len(local_nodes)
        await queue.put(local_nodes)
        await emit("log", {"level": "info", "text": f"Локальные файлы: {len(local_nodes)} прокси"})

    if not sources:
        await queue.put(_QUEUE_SENTINEL)
        return

    total_sources = len(sources)
    metrics["total_sources"] = total_sources

    src_sem = asyncio.Semaphore(15)
    file_sem = asyncio.Semaphore(30)

    async def process_source(idx: int, source: str):
        if cancel_event.is_set():
            return
        async with src_sem:
            metrics["current_source"] = idx + 1
            await emit("status", {
                "status": "running",
                "message": f"[{idx+1}/{total_sources}] {source[:60]}...",
            })
            try:
                files = await discover_repo_files(source, per_repo_limit, cancel_event)
            except Exception as e:
                await emit("log", {"level": "warn", "text": f"Источник недоступен: {source[:50]} — {e}"})
                return

            async def process_file(item):
                if cancel_event.is_set():
                    return
                async with file_sem:
                    _, nodes = await fetch_and_parse(item, cancel_event)
                    if nodes and not cancel_event.is_set():
                        metrics["candidates"] += len(nodes)
                        await queue.put(nodes)
                        await emit("log", {
                            "level": "info",
                            "text": f"+{len(nodes)} из {item['path'][:50]}",
                        })

            await asyncio.gather(*[process_file(f) for f in files])

    # Web-источники запускаем конкурентно с GitHub источниками.
    # Раньше web_task был отдельной корутиной — producer мог завершиться
    # раньше web_task и положить sentinel → consumer выходил,
    # не дождавшись HTTP-прокси из web-источников.
    # Теперь web_sources_fn — часть _produce, sentinel ждёт её.
    tasks = [process_source(i, src) for i, src in enumerate(sources)]
    if web_sources_fn is not None:
        tasks.append(web_sources_fn)
    await asyncio.gather(*tasks)
    await queue.put(_QUEUE_SENTINEL)



async def _consume(
    queue: asyncio.Queue,
    cancel_event: asyncio.Event,
    opts: dict,
    metrics: dict,
    emit: EmitFn,
) -> tuple[list[dict], list[dict]]:
    """Возвращает (live_nodes, all_checked_nodes)."""
    timeout = opts.get("timeout", 10)
    max_checks = opts.get("max_checks", 0)
    limit = opts.get("limit", 100)
    # early_stop: по умолчанию 6x лимита; в строгом режиме headless ставит 0 —
    # живых по TCP нужно как можно больше, настоящий отсев делает verify.
    early_stop = opts.get("early_stop", limit * 6 if limit > 0 else 0)
    # early_stop применяется только к туннельным. HTTP/socks5 проверяются
    # в рамках своего бюджета (http_budget) — не дают туннельным
    # переполнить early_stop и убить проверку HTTP полностью.

    TUNNEL_PROTOCOLS = ("vmess", "vless", "trojan", "ss", "hysteria2", "hy2")
    tunnel_checked = 0  # для лога
    other_checked = 0   # http/socks5 — для лога

    # Раздельный бюджет: HTTP/socks5 — 80%, туннельные — 20%.
    # HTTP live rate ~3% (публичные прокси), tunnel ~50%.
    # Чтобы получить 50/50 в финальном отборе, нужно проверить
    # в 4 раза больше HTTP чем tunnel — компенсировать низкую выживаемость.
    # Бюджеты можно задать явно (tunnel_checks/http_checks). Туннельные берём
    # широко: TCP-проверка дешёвая, а доля живых в публичных пулах ~1-5%.
    http_budget = int(opts.get("http_checks") or (max_checks * 0.80 if max_checks > 0 else 0))
    tunnel_budget = int(opts.get("tunnel_checks") or (max_checks * 0.20 if max_checks > 0 else 0))
    budget_on = http_budget > 0 or tunnel_budget > 0

    seen_keys: set = set()
    live_nodes: list[dict] = []
    all_checked: list[dict] = []

    check_sem = asyncio.Semaphore(TCP_CONCURRENCY)
    pending_nodes: list[dict] = []

    async def flush_pending():
        nonlocal pending_nodes, tunnel_checked, other_checked
        if not pending_nodes or cancel_event.is_set():
            pending_nodes = []
            return
        batch = pending_nodes
        pending_nodes = []

        # Разделяем по типам и применяем раздельный бюджет.
        tunnel_part = [n for n in batch if n.get("protocol", "").lower() in TUNNEL_PROTOCOLS]
        other_part = [n for n in batch if n.get("protocol", "").lower() not in TUNNEL_PROTOCOLS]

        # Жёстко обрезаем по бюджету — не перерасходуем.
        if tunnel_budget > 0 and tunnel_checked + len(tunnel_part) > tunnel_budget:
            tunnel_part = tunnel_part[:tunnel_budget - tunnel_checked]
        if http_budget > 0 and other_checked + len(other_part) > http_budget:
            other_part = other_part[:http_budget - other_checked]

        # Если бюджет уже исчерпан — пустой список.
        if tunnel_budget > 0 and tunnel_checked >= tunnel_budget:
            tunnel_part = []
        if http_budget > 0 and other_checked >= http_budget:
            other_part = []

        batch = tunnel_part + other_part
        if not batch:
            return

        tunnel_checked += len(tunnel_part)
        other_checked += len(other_part)
        metrics["checking_total"] += len(batch)

        async def check_one(node):
            if cancel_event.is_set():
                return None
            async with check_sem:
                return await check_node(node, timeout, cancel_event)

        tasks = [asyncio.create_task(check_one(n)) for n in batch]
        for coro in asyncio.as_completed(tasks):
            if cancel_event.is_set():
                for t in tasks:
                    t.cancel()
                break
            result = await coro
            if result:
                live_nodes.append(result)
            metrics["checking_progress"] += 1
            metrics["live"] = len(live_nodes)
            await emit("metrics", dict(metrics))
            if early_stop > 0 and len(live_nodes) >= early_stop:
                # Проверяем: не только ли туннельные переполнили лимит?
                tunnel_live = sum(1 for n in live_nodes if n.get("protocol", "").lower() in TUNNEL_PROTOCOLS)
                other_live = len(live_nodes) - tunnel_live
                # Если HTTP/socks5 ещё не проверены — не останавливаем.
                if other_live > 0 or other_checked >= http_budget:
                    for t in tasks:
                        t.cancel()
                    break

    FLUSH_BATCH = 50  # меньше батч = точнее бюджет (было 150 — перепроверял 2.5x бюджета)

    await emit("log", {"level": "info", "text": f"Consumer: max_checks={max_checks}, limit={opts.get('limit', '?')}"})

    while True:
        try:
            batch = await asyncio.wait_for(queue.get(), timeout=1.0)
        except asyncio.TimeoutError:
            if len(pending_nodes) >= FLUSH_BATCH // 2:
                await flush_pending()
            # Не выходим по общему max_checks пока HTTP-бюджет не исчерпан.
            # Раньше туннельные забивали счётчик → HTTP не проверялись.
            if budget_on and tunnel_checked >= tunnel_budget and other_checked >= http_budget:
                await flush_pending()
                await emit("log", {"level": "info", "text": f"Бюджеты исчерпаны: tunnel={tunnel_checked}/{tunnel_budget}, http={other_checked}/{http_budget}"})
                cancel_event.set()  # остановить producer — иначе queue.put() блокируется
                break
            continue

        if batch is _QUEUE_SENTINEL:
            await flush_pending()
            break

        if cancel_event.is_set():
            break

        new_nodes = []
        for node in batch:
            proto = node.get("protocol", "").lower()
            if proto == "socks4":
                continue
            key = (
                proto,
                str(node.get("server", "")).lower(),
                int(node.get("port", 0)),
                node.get("uuid") or node.get("password") or node.get("username") or "",
            )
            if not key[1] or not key[2] or key in seen_keys:
                continue
            seen_keys.add(key)
            new_nodes.append(node)

        all_checked.extend(new_nodes)
        metrics["deduped"] = len(seen_keys)
        pending_nodes.extend(new_nodes)

        if len(pending_nodes) >= FLUSH_BATCH:
            # Выходим только если оба бюджета исчерпаны.
            if budget_on and tunnel_checked >= tunnel_budget and other_checked >= http_budget:
                await emit("log", {"level": "info", "text": f"Бюджеты исчерпаны: tunnel={tunnel_checked}/{tunnel_budget}, http={other_checked}/{http_budget}"})
                cancel_event.set()
                break
            else:
                await flush_pending()

    return live_nodes, all_checked


async def _protocol_check_batch(nodes, timeout, cancel_event, emit):
    """Проверяет туннельные протоколы через Xray core (как настоящий клиент Happ),
    fallback на sing-box. hy2 — только sing-box (Xray его не поддерживает).
    Только для нод, уже прошедших TCP-фильтр. Низкая конкурентность (15-20).
    """
    candidates = [n for n in nodes if n.get("protocol", "").lower() in ("vmess", "vless", "trojan", "ss", "hysteria2", "hy2")]
    non_tunnel = [n for n in nodes if n.get("protocol", "").lower() in ("http", "https", "socks5")]
    if not candidates:
        await emit("log", {"level": "info", "text": "Нет туннельных прокси для протокольной проверки"})
        return nodes

    await emit("log", {"level": "info", "text": f"Protocol check: {len(candidates)} туннельных (xray+sing-box), {PROTOCOL_CHECK_CONCURRENCY} параллельно..."})

    sem = asyncio.Semaphore(PROTOCOL_CHECK_CONCURRENCY)
    passed = []

    async def check_one(node):
        if cancel_event.is_set():
            return None
        async with sem:
            proto = node.get("protocol", "").lower()
            latency = None
            if proto in ("hysteria2", "hy2"):
                # Xray core не поддерживает hy2 — только sing-box
                latency = await protocol_check(node, timeout, cancel_event)
            else:
                # Xray — как настоящий клиент (Happ), sing-box — fallback
                latency = await xray_protocol_check(node, timeout, cancel_event)
                if latency is None:
                    latency = await protocol_check(node, timeout, cancel_event)
            if latency is not None:
                node["latency_ms"] = latency
                return node
            return None

    tasks = [asyncio.create_task(check_one(n)) for n in candidates]
    for coro in asyncio.as_completed(tasks):
        if cancel_event.is_set():
            for t in tasks:
                t.cancel()
            break
        result = await coro
        if result:
            passed.append(result)

    await emit("log", {"level": "info", "text": f"Protocol check: {len(passed)}/{len(candidates)} прошли sing-box"})
    return non_tunnel + passed


async def _strict_verify_batch(nodes, opts, cancel_event, emit):
    """Строгая проверка ядром клиента (mihomo): HTTPS-проба + закачка >=200 КБ.

    Порядок проверки — по ценности: сперва туннели (reality первыми), потом
    http/socks5, внутри группы — по TCP-пингу. Бюджет по времени (`verify_budget`,
    сек) и цель (`verify_target`) не дают растянуть прогон: что не успели — не берём.
    Возвращает (прошедшие, реально проверенные).
    """
    if not nodes:
        return [], []

    def prio(n):
        tunnel = n.get("protocol", "").lower() not in ("http", "https", "socks5")
        # пул (miss==0, уже проходили) первым; затем туннели, reality, пинг
        in_pool = 0 if n.get("seen_ok") else 1
        return (in_pool, 0 if tunnel else 1, 0 if n.get("pbk") else 1, n.get("latency_ms") or 99999)

    ordered = sorted(nodes, key=prio)
    budget = float(opts.get("verify_budget", 1500))
    target = opts.get("verify_target")
    await emit("log", {"level": "info",
                       "text": f"Строгая проверка (mihomo): {len(ordered)} кандидатов, бюджет {budget:.0f}с"
                               + (f", цель {target}" if target else "")})
    return await verify_nodes(
        ordered, cancel_event,
        conc=int(opts.get("verify_conc", 300)),
        batch_size=int(opts.get("verify_batch", 450)),
        parallel=int(opts.get("verify_parallel", 1)),
        deadline=time.monotonic() + budget,
        target=int(target) if target else None,
        extras=opts.get("verify_extras"),
        emit=emit,
    )


async def _speed_test_batch(nodes, timeout, cancel_event, emit):
    if not nodes:
        return nodes
    testable = [n for n in nodes if n.get("protocol", "").lower() in ("http", "https", "socks5")]
    if not testable:
        return nodes

    await emit("log", {"level": "info", "text": f"Speed test: {len(testable)} прокси..."})

    sem = asyncio.Semaphore(50)
    checked = 0

    async def test_one(node):
        nonlocal checked
        if cancel_event.is_set():
            return None
        async with sem:
            result = await speed_test_node(node, timeout, cancel_event)
            checked += 1
            if checked % 10 == 0:
                await emit("log", {"level": "info", "text": f"Speed test: {checked}/{len(testable)}"})
            return result

    tasks = [test_one(n) for n in testable]
    results = await asyncio.gather(*tasks)
    speed_map = {id(n): r for n, r in zip(testable, results) if r is not None}

    for node in nodes:
        sid = id(node)
        if sid in speed_map:
            node["speed_mbps"] = speed_map[sid]

    fast = sum(1 for n in nodes if n.get("speed_mbps") is not None and n["speed_mbps"] > 0)
    await emit("log", {"level": "info", "text": f"Speed test: {fast}/{len(testable)} имеют скорость"})
    return nodes


def _node_ident(node):
    """Идентичность ноды (совпадает с TCP-дедупом consumer'а)."""
    return (
        str(node.get("protocol", "")).lower(),
        str(node.get("server", "")).lower(),
        int(node.get("port", 0) or 0),
        str(node.get("uuid") or node.get("password") or node.get("username") or "").lower(),
    )


async def _recheck_top_nodes(nodes, limit, timeout, cancel_event, emit, fill_pool=None, fill_to=None):
    if not nodes or limit <= 0:
        return nodes

    top = sorted(nodes, key=lambda n: (
        -(n.get("speed_mbps") or 0),
        n.get("latency_ms") or 999999
    ))[:limit]

    await emit("log", {"level": "info", "text": f"Re-check: перепроверка топ-{len(top)} прокси..."})

    sem = asyncio.Semaphore(30)
    rechecked = []

    async def recheck_one(node):
        if cancel_event.is_set():
            return None
        async with sem:
            result = await check_node(node, timeout, cancel_event)
            return result

    tasks = [asyncio.create_task(recheck_one(n)) for n in top]
    pending = set(tasks)
    while pending and not cancel_event.is_set():
        done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            result = task.result()
            if result:
                rechecked.append(result)
    for task in pending:
        task.cancel()
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)

    await emit("log", {"level": "info", "text": f"Re-check: {len(rechecked)}/{len(top)} живы после перепроверки"})

    # Добор до полного списка: после честной перепроверки топ не должен усыхать —
    # берём следующих по рангу из пула и проверяем их тем же способом.
    if fill_to and fill_pool and len(rechecked) < fill_to:
        seen = {_node_ident(n) for n in top}
        need = fill_to - len(rechecked)
        extra = []
        for n in fill_pool:
            k = _node_ident(n)
            if k in seen:
                continue
            seen.add(k)
            extra.append(n)
            if len(extra) >= need * 3:
                break
        if extra:
            await emit("log", {"level": "info", "text": f"Re-check: добор до {fill_to} — проверяю ещё {len(extra)} из пула (не хватает {need})..."})
            ex_tasks = [asyncio.create_task(recheck_one(n)) for n in extra]
            pending2 = set(ex_tasks)
            while pending2 and len(rechecked) < fill_to and not cancel_event.is_set():
                done2, pending2 = await asyncio.wait(pending2, return_when=asyncio.FIRST_COMPLETED)
                for task in done2:
                    result = task.result()
                    if result:
                        rechecked.append(result)
            for task in pending2:
                task.cancel()
            if pending2:
                await asyncio.gather(*pending2, return_exceptions=True)
            await emit("log", {"level": "info", "text": f"Re-check: итог с добором — {len(rechecked)}/{fill_to}"})

    try:
        rechecked.sort(key=lambda n: rank_key(n, get_success_rate))
    except Exception:
        rechecked.sort(key=lambda n: n.get("latency_ms") or 999999)

    return rechecked


async def run_pipeline(
    sources: list[str],
    local_files: list[str],
    opts: dict,
    cancel_event: asyncio.Event,
    emit: EmitFn = _noop,
) -> dict:
    metrics = {
        "total_sources": 0,
        "current_source": 0,
        "candidates": 0,
        "deduped": 0,
        "checking_progress": 0,
        "checking_total": 0,
        "live": 0,
        "checker_rated": 0,
        "checker_filtered": 0,
        "geo_checked": 0,
        "selected": 0,
        "countries": 0,
    }

    await emit("status", {"status": "running", "message": "Параллельный сбор и проверка прокси..."})

    queue: asyncio.Queue = asyncio.Queue(maxsize=50)

    # НЕ сортируем источники: туннельные первыми убивают HTTP.
    # Раньше туннельные заливали очередь первыми, consumer проверял
    # только их, а HTTP (от web-источников) не доходили до проверки.
    # Теперь раздельный бюджет в consumer гарантирует HTTP долю.

    # Раньше сюда стояла ещё одна копия producer'а (без web-источников): она клала свой
    # sentinel, и consumer мог выйти до того, как второй producer отдаст web-/Telegram-ноды.
    # Теперь producer ровно один — с extra-источниками внутри.

    async def _feed_web_sources():
        if not opts.get("use_web_sources", True):
            return
        await emit("status", {"status": "running", "message": "Сбор прокси с web-источников..."})
        try:
            web_nodes = await fetch_web_proxies(cancel_event)
            if web_nodes:
                metrics["candidates"] += len(web_nodes)
                # Конвертируем protocol="http" на SOCKS-порту в "socks5".
                # Web-источники часто отдают SOCKS-прокси (1080, 4145)
                # с protocol="http" — http_check на SOCKS-порту = None.
                SOCKS_PORTS = {1080, 1081, 4145, 1085, 9050, 4153, 1020}
                clean_nodes = []
                for n in web_nodes:
                    if n.get("protocol", "").lower() == "http" and n.get("port") in SOCKS_PORTS:
                        n["protocol"] = "socks5"
                    clean_nodes.append(n)
                web_nodes = clean_nodes

                CHUNK = 150
                for i in range(0, len(web_nodes), CHUNK):
                    if cancel_event.is_set():
                        break
                    await queue.put(web_nodes[i:i + CHUNK])
                await emit("log", {"level": "info", "text": f"Web-источники: +{len(web_nodes)} прокси (после фильтра SOCKS-портов)"})
        except Exception as e:
            await emit("log", {"level": "warn", "text": f"Web-источники ошибка: {e}"})

    async def _feed_telegram():
        channels = opts.get("telegram_channels") or []
        if not channels:
            return
        try:
            async def _push(ch, nodes):
                metrics["candidates"] += len(nodes)
                CHUNK = 150
                for i in range(0, len(nodes), CHUNK):
                    if cancel_event.is_set():
                        break
                    await queue.put(nodes[i:i + CHUNK])

            tg_nodes, per = await fetch_telegram_nodes(
                channels, int(opts.get("telegram_pages", 6)), cancel_event, on_channel=_push)
            live_ch = sum(1 for v in per.values() if v)
            await emit("log", {"level": "info",
                               "text": f"Telegram: +{len(tg_nodes)} нод из {live_ch}/{len(channels)} каналов"})
        except Exception as e:
            await emit("log", {"level": "warn", "text": f"Telegram-источники ошибка: {e}"})

    async def _feed_extra():
        await asyncio.gather(_feed_web_sources(), _feed_telegram())

    # Extra-источники запускаются ВНУТРИ _produce (как часть producer),
    # чтобы sentinel гарантированно ждал их завершения.
    producer_task = asyncio.create_task(
        _produce(
            sources,
            local_files,
            queue,
            cancel_event,
            metrics,
            emit,
            per_repo_limit=opts.get("per_repo_limit", 40),
            web_sources_fn=_feed_extra(),
        )
    )

    producer_time_budget = opts.get("producer_timeout", 180)

    async def _guarded_producer():
        """Продюсер под лимитом времени. Sentinel кладём ВСЕГДА, как бы он ни закончился
        (штатно, по таймауту, по ошибке): иначе consumer ждёт очередь вечно — штатный
        sentinel кладёт только сам _produce, а при отмене по таймауту он не доходит."""
        try:
            await asyncio.wait_for(producer_task, timeout=producer_time_budget)
        except asyncio.TimeoutError:
            await emit("log", {"level": "warn",
                               "text": f"Сбор источников остановлен по таймауту {producer_time_budget}с — "
                                       f"работаем с тем, что успели собрать"})
        except asyncio.CancelledError:
            raise
        except Exception as e:
            await emit("log", {"level": "warn", "text": f"Сбор источников: ошибка {type(e).__name__}: {e}"})
        finally:
            # очередь ограничена (maxsize=50): при полной put_nowait упал бы и consumer завис
            try:
                queue.put_nowait(_QUEUE_SENTINEL)
            except asyncio.QueueFull:
                try:
                    await asyncio.wait_for(queue.put(_QUEUE_SENTINEL), timeout=60)
                except Exception:
                    pass

    producer_limited = asyncio.ensure_future(_guarded_producer())
    # забираем исключение фонового продюсера, чтобы оно не всплывало
    # в логах как «Task exception was never retrieved»
    producer_limited.add_done_callback(lambda t: t.cancelled() or t.exception())

    consumer_task = asyncio.create_task(
        _consume(queue, cancel_event, opts, metrics, emit)
    )

    live_nodes: list[dict] = []
    all_checked: list[dict] = []
    was_cancelled = cancel_event.is_set()
    try:
        live_nodes, all_checked = await consumer_task
    finally:
        if not producer_limited.done():
            try:
                cancel_event.set()
                producer_limited.cancel()
                await producer_limited
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
        if not was_cancelled:
            cancel_event.clear()

    if was_cancelled:
        return {"status": "cancelled", "message": "Отменено", "selected": [], "metrics": metrics}

    metrics["live"] = len(live_nodes)
    await emit("metrics", dict(metrics))
    await emit("log", {"level": "info",
                       "text": f"Живых прокси после TCP: {len(live_nodes)} / {metrics['checking_total']} проверено"})

    strict = bool(opts.get("strict_verify")) and find_mihomo() is not None
    if opts.get("strict_verify") and not strict:
        await emit("log", {"level": "warn", "text": "mihomo не найден — строгая проверка отключена, работает прежний режим"})

    if not live_nodes:
        return {"status": "error", "message": "Нет живых прокси", "selected": [], "metrics": metrics}

    if all_checked and not strict:
        record_check_results(live_nodes, all_checked)
        await emit("log", {"level": "info", "text": "История сохранена в proxy-history.json"})

    # ── Клоны бэкендов: один воркер через N edge-IP — это один канал ──
    pre_collapse_keys = {_node_key(n) for n in live_nodes}
    before_collapse = len(live_nodes)
    live_nodes = collapse_backends(live_nodes, get_success_rate)
    if before_collapse != len(live_nodes):
        await emit("log", {"level": "info",
                           "text": f"Клоны бэкендов свёрнуты: {before_collapse} → {len(live_nodes)}"})

    timeout = opts.get("timeout", 10)
    strict_checked = strict_passed = tcp_live_count = pool_size = None
    if strict:
        # Строгая проверка ядром клиента (mihomo): данные реально прошли через ноду.
        tcp_live_count = len(live_nodes)
        # Резервный пул: ноды, прошедшие проверку в прошлые прогоны, проверяем снова
        # вместе со свежими — «мигающие» ноды дают списки длиннее одного прохода.
        pool_nodes = node_pool.pool_candidates() if opts.get("use_pool", True) else []
        fresh_keys = {node_pool.node_key(n) for n in live_nodes}
        pool_extra = [n for n in pool_nodes if node_pool.node_key(n) not in fresh_keys]
        if pool_extra:
            await emit("log", {"level": "info", "text": f"Резервный пул: +{len(pool_extra)} нод к проверке"})
        candidates = pool_extra + live_nodes   # пул первым: у него выше шанс пройти
        live_nodes, verified_checked = await _strict_verify_batch(candidates, opts, cancel_event, emit)
        await emit("log", {"level": "info",
                           "text": f"Строгая проверка: {len(live_nodes)} живых из {len(verified_checked)} проверенных "
                                   f"(TCP-живых было {tcp_live_count}, из пула {len(pool_extra)})"})
        if opts.get("use_pool", True) and verified_checked:
            try:
                merged = node_pool.merge_pool(pool_nodes, live_nodes, verified_checked)
                node_pool.save_pool(merged)
                pool_size = len(merged)
                await emit("log", {"level": "info", "text": f"Резервный пул сохранён: {len(merged)} нод"})
            except Exception as e:
                await emit("log", {"level": "warn", "text": f"Пул не сохранён: {e}"})
        strict_checked, strict_passed = len(verified_checked), len(live_nodes)
        if all_checked:
            tcp_dead = [n for n in all_checked if _node_key(n) not in pre_collapse_keys]
            record_check_results(live_nodes, tcp_dead + verified_checked)
            await emit("log", {"level": "info", "text": "История сохранена в proxy-history.json"})
        # Разные входы с одним ВЫХОДНЫМ IP — один канал, а не разнообразие.
        if opts.get("collapse_exit", True):
            before_exit = len(live_nodes)
            live_nodes = collapse_exit(live_nodes, get_success_rate)
            if before_exit != len(live_nodes):
                await emit("log", {"level": "info",
                                   "text": f"Дедуп по выходному IP: {before_exit} → {len(live_nodes)}"})
    else:
        live_nodes = await _protocol_check_batch(live_nodes, timeout, cancel_event, emit)

    if not live_nodes:
        return {"status": "error", "message": "Нет живых после протокольной проверки", "selected": [], "metrics": metrics}

    now = datetime.now()
    ts_dir = now.strftime("%H-%M_%d.%m.%y")
    history_dir = ROOT / "Proxy-Data" / ts_dir

    lines = []
    for n in live_nodes:
        proto = n.get("protocol", "http").lower()
        server = n.get("server", "")
        port = n.get("port", 0)
        user = n.get("username")
        password = n.get("password")
        if user and password:
            lines.append(f"{proto}://{user}:{password}@{server}:{port}")
        elif user:
            lines.append(f"{proto}://{user}@{server}:{port}")
        else:
            lines.append(f"{proto}://{server}:{port}")

    text = "\n".join(lines)

    try:
        (ROOT / "liveproxy.txt").write_text(text, "utf-8")
        await emit("log", {"level": "info", "text": f"liveproxy.txt → {len(lines)} шт."})
    except Exception as e:
        await emit("log", {"level": "warn", "text": f"liveproxy.txt: {e}"})

    try:
        history_dir.mkdir(parents=True, exist_ok=True)
        (history_dir / "live.txt").write_text(text, "utf-8")

        saved_nodes = []
        for n in live_nodes:
            sn = {
                "protocol": n.get("protocol", "http").lower(),
                "server": n.get("server", ""),
                "port": int(n.get("port", 0)),
            }
            if n.get("username"):
                sn["username"] = n["username"]
            if n.get("password"):
                sn["password"] = n["password"]
            if n.get("latency_ms") is not None:
                sn["latency_ms"] = n["latency_ms"]
            if n.get("speed_mbps") is not None:
                sn["speed_mbps"] = n["speed_mbps"]
            saved_nodes.append(sn)
        (history_dir / "nodes.json").write_text(
            json.dumps(saved_nodes, ensure_ascii=False), "utf-8")

        meta = {
            "timestamp": now.isoformat(),
            "live": len(live_nodes),
            "checked": metrics.get("checking_total", 0),
            "candidates": metrics.get("candidates", 0),
            "sources": metrics.get("total_sources", 0),
            "checker_rated": metrics.get("checker_rated", 0),
            "geoip_success": metrics.get("geoip", 0),
        }
        (history_dir / "meta.json").write_text(
            json.dumps(meta, indent=2, ensure_ascii=False), "utf-8")

        await emit("log", {"level": "info", "text": f"Proxy-Data/{ts_dir}/ → {len(lines)} шт."})
    except Exception as e:
        await emit("log", {"level": "warn", "text": f"Proxy-Data: {e}"})

    if cancel_event.is_set():
        return {"status": "cancelled", "message": "Отменено", "selected": [], "metrics": metrics}

    use_local = (ROOT / "GeoIP" / "GeoLite2-Country.mmdb").is_file()
    await emit("status", {"status": "running", "message": f"GeoIP ({len(live_nodes)} прокси, {'локально' if use_local else 'ip-api.com'})..."})

    unique_ips = list(dict.fromkeys(n.get("server", "") for n in live_nodes if n.get("server")))
    geo_data = await geoip_batch(unique_ips, cancel_event)

    metrics["geo_checked"] = len(geo_data)
    await emit("metrics", dict(metrics))

    for node in live_nodes:
        ip = node.get("server", "")
        if ip in geo_data:
            info = geo_data[ip]
            node["_ip"] = info.get("ip") or ip
            if node.get("country", "ZZ") == "ZZ":
                node["country"] = info.get("country", "ZZ")
            if info.get("lat") is not None and info.get("lon") is not None:
                node["lat"] = info["lat"]
                node["lon"] = info["lon"]

    known = sum(1 for n in live_nodes if n.get("country") != "ZZ")
    await emit("log", {"level": "info", "text": f"GeoIP: {known}/{len(live_nodes)} определено"})

    # ── DNSBL-фильтр спам-баз (бесплатно, без ключей) ────────────────
    # Отсекаем прокси, замеченные в спаме/абузе (SpamCop/Spamhaus/SORBS).
    # host → IP берём из geo_data (там уже есть резолв доменов).
    spam_hosts = {}
    for node in live_nodes:
        host = node.get("server", "")
        if not host:
            continue
        ip = geo_data.get(host, {}).get("ip") or host
        if ip:
            spam_hosts[host] = ip
    if spam_hosts:
        spam_map = await dnsbl_check_batch(spam_hosts, cancel_event)
        spam_count = sum(1 for h, bad in spam_map.items() if bad)
        if spam_count:
            clean_nodes = [n for n in live_nodes if not spam_map.get(n.get("server", ""), False)]
            await emit("log", {"level": "info",
                               "text": f"DNSBL: {spam_count} прокси в спам-базах отсечено ({len(live_nodes)} → {len(clean_nodes)})"})
            live_nodes = clean_nodes
        else:
            await emit("log", {"level": "info", "text": "DNSBL: все прокси чистые (0 в спам-базах)"})

    geo_points = [
        {"lat": n["lat"], "lon": n["lon"], "country": n.get("country", "ZZ"), "latency_ms": n.get("latency_ms")}
        for n in live_nodes if n.get("lat") is not None and n.get("lon") is not None
    ]
    await emit("geo_points", {"points": geo_points})

    await emit("status", {"status": "running", "message": "Отбор прокси..."})
    # Speed test отключён — экономит ~30% времени пайплайна.
    # speed_mbps используется только для сортировки топ-100/50,
    # но latency_ms достаточно для ранжирования.
    # live_nodes = await _speed_test_batch(live_nodes, timeout, cancel_event, emit)

    stable_nodes = filter_stable(live_nodes)
    await emit("log", {"level": "info", "text": f"История: {len(stable_nodes)}/{len(live_nodes)} стабильны (учитывается в ранге)"})

    await emit("status", {"status": "running", "message": "Финальный отбор (ранг: стабильность + пинг + разнообразие)..."})

    limit = opts.get("limit", 100)
    # В строгом режиме пул целиком проверен реальной закачкой — квота на тип
    # (http_share) не нужна, список заполняется лучшими по рангу.
    http_share = 0 if strict else 0.5
    selected = select_quality(live_nodes, limit, get_success_rate, http_share=http_share)
    sel = describe_selection(selected)

    countries = {n.get("country", "ZZ") for n in selected}
    metrics["selected"] = len(selected)
    metrics["countries"] = len(countries)

    socks5 = sum(1 for n in selected if n.get("protocol", "").lower() == "socks5")
    http   = sum(1 for n in selected if n.get("protocol", "").lower() in ("http", "https"))
    other  = len(selected) - socks5 - http
    await emit("log", {"level": "info",
                       "text": f"Отобрано: {len(selected)} (SOCKS5:{socks5} HTTP:{http} др:{other}) | "
                               f"воркерных:{sel['workers']} бэкендов:{sel['unique_backends']} макс/подсеть:{sel['max_per_subnet']}"})
    await emit("metrics", dict(metrics))

    await emit("status", {"status": "running", "message": "Формирование топ-100 и топ-50..."})

    # топ-100 и топ-50 — подмножества основного списка (тот же ранк и лимиты)
    top_100 = select_quality(selected, 100, get_success_rate, http_share=http_share)
    top_50 = select_quality(top_100, 50, get_success_rate, http_share=http_share)

    if strict:
        # Ноды только что прошли строгую проверку тем же ядром, что у клиента.
        # Старый перечек (TCP/порт 80) слабее и мог бы выбить живых — пропускаем.
        top_100_rechecked, top_50_rechecked = top_100, top_50
    else:
        top_100_rechecked = await _recheck_top_nodes(
            top_100, len(top_100), timeout, cancel_event, emit,
            fill_pool=selected, fill_to=100,
        )
        top_50_rechecked = await _recheck_top_nodes(
            top_50, len(top_50), timeout, cancel_event, emit,
            fill_pool=top_100_rechecked, fill_to=50,
        )

    configs = generate_configs(selected, top_nodes_100=top_100_rechecked, top_nodes_50=top_50_rechecked, all_live_nodes=live_nodes)

    if strict and strict_checked:
        try:
            st = build_status(kind="generate", selected=selected, top_100=top_100_rechecked,
                              top_50=top_50_rechecked, checked=strict_checked, passed=strict_passed or 0,
                              pool_size=pool_size, tcp_live=tcp_live_count,
                              candidates=metrics.get("candidates"),
                              check_from=os.environ.get("CHECK_FROM", "GitHub Actions"),
                              extras=opts.get("verify_extras"))
            configs["status.json"] = json.dumps(st, ensure_ascii=False, indent=1)
        except Exception as e:
            await emit("log", {"level": "warn", "text": f"status.json: {e}"})

    for name, content in configs.items():
        file_path = ROOT / name
        file_path.write_text(content, "utf-8")
        await emit("log", {"level": "info", "text": f"{name} → {len(content)} байт"})

    return {
        "status": "done",
        "message": f"Готово: {len(selected)} прокси, {len(countries)} стран, configs: {', '.join(configs.keys())}",
        "selected": selected,
        "top_100": top_100_rechecked,
        "top_50": top_50_rechecked,
        "metrics": metrics,
        "configs": list(configs.keys()),
    }


def parse_live_file(path: Path) -> list[dict]:
    nodes_json = path.parent / "nodes.json" if path.name == "live.txt" else None
    if nodes_json and nodes_json.is_file():
        try:
            return json.loads(nodes_json.read_text("utf-8"))
        except Exception:
            pass

    nodes = []
    for line in path.read_text("utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        m = LIVE_PROXY_RE.match(line)
        if not m:
            continue
        proto = m.group("proto").lower()
        server = m.group("server")
        port = int(m.group("port"))
        username = m.group(2)
        password = m.group(3)
        node: dict = {"protocol": proto, "server": server, "port": port}
        if username:
            node["username"] = username
        if password:
            node["password"] = password
        nodes.append(node)
    return nodes


async def run_pipeline_from_nodes(
    nodes: list[dict],
    opts: dict,
    cancel_event: asyncio.Event,
    emit: EmitFn = _noop,
    source_label: str = "Proxy-Data",
) -> dict:
    metrics = {
        "total_sources": 0,
        "current_source": 0,
        "candidates": len(nodes),
        "deduped": len(nodes),
        "checking_progress": len(nodes),
        "checking_total": len(nodes),
        "live": len(nodes),
        "checker_rated": 0,
        "checker_filtered": 0,
        "geo_checked": 0,
        "selected": 0,
        "countries": 0,
    }

    live_nodes = nodes
    await emit("status", {"status": "running", "message": f"Загружено {len(nodes)} прокси из {source_label}"})
    await emit("log", {"level": "info", "text": f"Загружено: {len(nodes)} прокси из {source_label}"})
    await emit("metrics", dict(metrics))

    if cancel_event.is_set():
        return {"status": "cancelled", "message": "Отменено", "selected": [], "metrics": metrics}

    use_local = (ROOT / "GeoIP" / "GeoLite2-Country.mmdb").is_file()
    await emit("status", {"status": "running", "message": f"GeoIP ({len(live_nodes)} прокси, {'MaxMind локально' if use_local else 'ip-api.com'})..."})

    unique_ips = list(dict.fromkeys(n.get("server", "") for n in live_nodes if n.get("server")))
    geo_data = await geoip_batch(unique_ips, cancel_event)

    metrics["geo_checked"] = len(geo_data)
    await emit("metrics", dict(metrics))

    for node in live_nodes:
        ip = node.get("server", "")
        if ip in geo_data:
            info = geo_data[ip]
            node["_ip"] = info.get("ip") or ip
            if node.get("country", "ZZ") == "ZZ":
                node["country"] = info.get("country", "ZZ")
            if info.get("lat") is not None and info.get("lon") is not None:
                node["lat"] = info["lat"]
                node["lon"] = info["lon"]

    known = sum(1 for n in live_nodes if n.get("country") != "ZZ")
    await emit("log", {"level": "info", "text": f"GeoIP: {known}/{len(live_nodes)} определено"})
    geo_points = [
        {"lat": n["lat"], "lon": n["lon"], "country": n.get("country", "ZZ"), "latency_ms": n.get("latency_ms")}
        for n in live_nodes if n.get("lat") is not None and n.get("lon") is not None
    ]
    await emit("geo_points", {"points": geo_points})

    timeout = opts.get("timeout", 10)
    live_nodes = await _speed_test_batch(live_nodes, timeout, cancel_event, emit)

    stable_nodes = filter_stable(live_nodes)
    await emit("log", {"level": "info", "text": f"История: {len(stable_nodes)}/{len(live_nodes)} стабильны"})

    await emit("status", {"status": "running", "message": "Финальный отбор..."})

    limit = opts.get("limit", 100)
    selected = select_quality(live_nodes, limit, get_success_rate)

    countries = {n.get("country", "ZZ") for n in selected}
    metrics["selected"] = len(selected)
    metrics["countries"] = len(countries)

    socks5 = sum(1 for n in selected if n.get("protocol", "").lower() == "socks5")
    http   = sum(1 for n in selected if n.get("protocol", "").lower() in ("http", "https"))
    other  = len(selected) - socks5 - http
    await emit("log", {"level": "info",
                       "text": f"Отобрано: {len(selected)} (SOCKS5:{socks5} HTTP:{http} др:{other})"})

    top_100 = select_quality(selected, 100, get_success_rate)
    top_50 = select_quality(top_100, 50, get_success_rate)

    top_100_rechecked = await _recheck_top_nodes(
        top_100, len(top_100), timeout, cancel_event, emit,
        fill_pool=selected, fill_to=100,
    )
    top_50_rechecked = await _recheck_top_nodes(
        top_50, len(top_50), timeout, cancel_event, emit,
        fill_pool=top_100_rechecked, fill_to=50,
    )

    configs = generate_configs(selected, top_nodes_100=top_100_rechecked, top_nodes_50=top_50_rechecked, all_live_nodes=live_nodes)

    for name, content in configs.items():
        file_path = ROOT / name
        file_path.write_text(content, "utf-8")
        await emit("log", {"level": "info", "text": f"{name} → {len(content)} байт"})

    return {
        "status": "done",
        "message": f"Готово: {len(selected)} прокси, {len(countries)} стран",
        "selected": selected,
        "top_100": top_100_rechecked,
        "top_50": top_50_rechecked,
        "metrics": metrics,
        "configs": list(configs.keys()),
    }
