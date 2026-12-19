"""
Tracking update pipeline.

Architecture:
    background_trackers_update (periodic cron)
        └─ update_trackers (dispatcher)
              └─ per carrier group → process_carrier_tracking_batch (Huey sub-task)
                    └─ process_carrier_trackers
                          └─ batches of 10 → fetch → save

The dispatcher (`update_trackers`) runs a single lightweight query to find
stale trackers, groups them by carrier, and enqueues one Huey sub-task per
carrier.  Each sub-task (`process_carrier_trackers`) fetches tracking info
in batches of 10 with a flat inter-batch delay — O(n) total wall-clock.
"""

import datetime
import functools
import json
import time
import typing
from contextlib import contextmanager, nullcontext, suppress

import psutil
from django.conf import settings
from django.utils import timezone
from huey.contrib.djhuey import HUEY
from huey.exceptions import TaskLockedException
from huey.storage import RedisStorage

import karrio.sdk as karrio
import karrio.lib as lib
from karrio.api.gateway import Gateway

import karrio.server.core.utils as utils
from karrio.server.core.logging import logger
from karrio.server.core.utils import resolve_carrier
import karrio.server.manager.models as models
import karrio.server.tracing.utils as tracing
import karrio.server.core.datatypes as datatypes
import karrio.server.manager.serializers as serializers

DEFAULT_TRACKERS_UPDATE_INTERVAL = getattr(
    settings, "DEFAULT_TRACKERS_UPDATE_INTERVAL", 7200
)
TRACKER_BATCH_SIZE = 10
TRACKING_LOCK_SECONDS = 15 * 60
TRACKER_BATCH_DELAY = int(getattr(settings, "TRACKER_BATCH_DELAY", 3))
TRACKER_MAX_ACTIVE_DAYS = int(getattr(settings, "TRACKER_MAX_ACTIVE_DAYS", 90))


# ─────────────────────────────────────────────────────────────────
# Dispatcher
# ─────────────────────────────────────────────────────────────────


@contextmanager
def tracking_lock(group=None):
    """Use a renewable lease on the shared queue so a killed worker cannot block polling."""
    if not isinstance(HUEY.storage, RedisStorage):
        # Preserve the local dispatch lock without registering unbounded group
        # names in Huey's in-process lock registry.
        if group is None:
            with HUEY.lock_task("background_trackers_update"):
                yield None
        else:
            yield None
        return

    from redis.exceptions import LockNotOwnedError

    name = json.dumps(group) if group is not None else "dispatcher"
    lock = HUEY.storage.conn.lock(
        f"{HUEY.name}.tracking.{name}", timeout=TRACKING_LOCK_SECONDS, blocking=False
    )
    if not lock.acquire():
        raise TaskLockedException(name)

    def renew():
        try:
            lock.reacquire()
        except LockNotOwnedError:
            # The previous batch outlived the lease. Resume only if no
            # other worker has taken over the group.
            if not lock.acquire():
                raise TaskLockedException(name) from None

    try:
        yield renew
    finally:
        # A slow or stalled batch may have outlived the lease. Redis checks
        # the ownership token before releasing or renewing it.
        with suppress(LockNotOwnedError):
            lock.release()


def _get_max_active_days() -> int:
    """Return the live TRACKER_MAX_ACTIVE_DAYS value from constance (falls back to settings)."""
    try:
        from constance import config as constance_config
        return int(getattr(constance_config, "TRACKER_MAX_ACTIVE_DAYS", TRACKER_MAX_ACTIVE_DAYS))
    except Exception:
        return TRACKER_MAX_ACTIVE_DAYS


def _retire_aged_out_trackers(max_age_cutoff: datetime.datetime) -> int:
    """Mark trackers older than max_age_cutoff as retired.

    Sets status='unknown' and delivered=None so they are excluded from the
    ``delivered=False`` filter on the next polling cycle.
    """
    return models.Tracking.objects.filter(
        delivered=False,
        is_archived=False,  # belt-and-suspenders: manager already excludes archived
        created_at__lt=max_age_cutoff,
    ).update(
        status="unknown",
        delivered=None,
        updated_at=timezone.now(),
    )


def update_trackers(
    delta: datetime.timedelta = datetime.timedelta(
        seconds=DEFAULT_TRACKERS_UPDATE_INTERVAL
    ),
    tracker_ids: typing.Optional[typing.List[str]] = None,
    schema: str = None,
    scheduled: bool = False,
):
    """Group stale trackers by carrier connection and owner and enqueue one sub-task per group."""
    # A previous sweep writes changes after its start time. Requiring a full
    # interval here would skip those trackers at the next scheduled sweep.
    # Keep a half-interval guard against polling recently updated trackers.
    if scheduled:
        delta = delta / 2

    max_active_days = _get_max_active_days()
    max_age_cutoff = timezone.now() - datetime.timedelta(days=max_active_days)

    logger.info(
        "Starting tracker update dispatcher",
        delta_seconds=delta.total_seconds(),
        tracker_count=len(tracker_ids) if tracker_ids else 0,
        max_active_days=max_active_days,
    )

    # Retire trackers that have exceeded the maximum active age
    if not tracker_ids:
        retired = _retire_aged_out_trackers(max_age_cutoff)
        if retired:
            logger.info(
                "Retired aged-out trackers",
                count=retired,
                max_active_days=max_active_days,
            )

    qs = (
        models.Tracking.objects.filter(id__in=tracker_ids)
        if tracker_ids
        else models.Tracking.objects.filter(
            delivered=False,
            is_archived=False,  # belt-and-suspenders: manager already excludes archived
            updated_at__lt=timezone.now() - delta,
            created_at__gt=max_age_cutoff,
        )
    )
    groups = _group_tracker_ids(qs)
    if not groups:
        logger.info("No active trackers found needing update")
        return

    for group_key, ids_for_carrier in sorted(groups.items()):
        logger.info(
            "Dispatching carrier tracking batch",
            carrier_id=group_key[0],
            tracker_count=len(ids_for_carrier),
        )
        from karrio.server.events.task_definitions.base import (
            process_carrier_tracking_batch,
        )

        process_carrier_tracking_batch(
            tracker_ids=ids_for_carrier,
            schema=schema,
            scheduled=scheduled,
        )

    logger.info(
        "Tracker update dispatcher complete",
        total_trackers=sum(map(len, groups.values())),
        carrier_groups=len(groups),
    )


# ─────────────────────────────────────────────────────────────────
# Per-carrier batch processor
# ─────────────────────────────────────────────────────────────────


def process_carrier_trackers(
    tracker_ids: typing.List[str], schema: str = None, scheduled: bool = False, **kwargs
):
    """Recheck group membership for old or mixed tasks before using credentials."""
    groups = _group_tracker_ids(models.Tracking.objects.filter(id__in=tracker_ids))
    for key, ids in groups.items():
        guard = tracking_lock((schema, key)) if scheduled else nullcontext()
        try:
            with guard as renew:
                _process_connection_group(key, ids, renew)
        except TaskLockedException:
            logger.warning(
                f"Skipping overlapping scheduled tracking group "
                f"schema={schema!r} carrier_id={key[0]!r} trackers={len(ids)}"
            )


def _worker_rss():
    try:
        return f"{psutil.Process().memory_info().rss / 2**20:.1f}"
    except (psutil.Error, OSError):
        return "unavailable"


def _process_connection_group(key, ids: typing.List[str], renew):
    total_batches = (len(ids) + TRACKER_BATCH_SIZE - 1) // TRACKER_BATCH_SIZE
    gateway = None
    # TrackingManager joins the shipment. Only its PK and status are needed
    # for status propagation, never the label, invoice or other documents.
    trackers = models.Tracking.objects.only(
        *(
            field.name
            for field in models.Tracking._meta.concrete_fields
            if field.name != "shipment"
        ),
        "shipment__status",
    )
    summary = f"carrier_id={key[0]!r} trackers={len(ids)} batches={total_batches}"
    logger.info(f"Starting carrier tracking {summary} rss_mib={_worker_rss()}")
    try:
        for offset in range(0, len(ids), TRACKER_BATCH_SIZE):
            if offset:
                time.sleep(TRACKER_BATCH_DELAY)
                if renew:
                    renew()

            # Recheck the owner and connection in case they changed between
            # the ID scan and this batch. The next sweep picks up moved rows.
            batch_ids = ids[offset : offset + TRACKER_BATCH_SIZE]
            batch = [
                tracker
                for tracker in trackers.filter(id__in=batch_ids)
                if _group_key(tracker.carrier, tracker.created_by_id) == key
            ]
            if not batch:
                continue

            if gateway is None:
                carrier = resolve_carrier(batch[0].carrier or {}, context=None)
                if not carrier:
                    logger.warning("Could not resolve carrier for tracking batch")
                    return
                gateway = carrier.gateway

            batch_num = offset // TRACKER_BATCH_SIZE + 1
            _process_batch(gateway, batch, batch_num, total_batches)
    finally:
        logger.info(f"Finished carrier tracking {summary} rss_mib={_worker_rss()}")


# ─────────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────────


def _carrier_id(carrier_snapshot: typing.Optional[dict]) -> str:
    if carrier_snapshot is None:
        return ""
    return carrier_snapshot.get("carrier_id") or ""


def _group_key(
    carrier_snapshot: typing.Optional[dict], owner_id: typing.Any = None
) -> typing.Tuple[str, str, str, str]:
    """Key deciding which trackers are polled together.

    The carrier_id label is free text chosen by each owner and is not unique, so
    it must not decide whose credentials are used. Trackers are grouped by the
    connection they were created with (type and id, as resolve_carrier reads
    them); the label comes first only to keep the dispatch order, and is the sole
    key for a snapshot that has no connection id.

    A group is also one owner (the tracker's creator): trackers of several owners
    on a shared system connection use the same credentials, but the tracing
    record of a batch is saved under one owner's context, so they are not mixed.
    This trades some batching for separation.
    """
    snapshot = carrier_snapshot or {}
    connection_id = snapshot.get("connection_id") or snapshot.get(
        "carrier_connection_id"
    )

    owner = str(owner_id or "")

    if not connection_id:
        return (_carrier_id(snapshot), "", "", owner)

    return (
        _carrier_id(snapshot),
        str(snapshot.get("connection_type") or utils.ConnectionType.ACCOUNT),
        str(connection_id),
        owner,
    )


def _group_tracker_ids(qs):
    """Keep IDs only, without caching the carrier snapshots or joined models."""
    groups = {}
    rows = qs.values_list("id", "carrier", "created_by_id")
    for tracker_id, snapshot, owner_id in rows.iterator(chunk_size=500):
        groups.setdefault(_group_key(snapshot, owner_id), []).append(tracker_id)
    return groups


def _process_batch(
    gateway: Gateway,
    batch: typing.List[models.Tracking],
    batch_num: int,
    total_batches: int,
):
    """Fetch + save a single batch of up to 10 trackers."""
    try:
        # Keep the gateway and its auth cache. The SDK writes through settings
        # and persistence reads the gateway, so both must use the same new tracer.
        gateway.tracer = gateway.settings.tracer = lib.Tracer(
            telemetry=gateway.tracer.telemetry
        )
        tracking_numbers = [t.tracking_number for t in batch]
        options: dict = functools.reduce(
            lambda acc, t: {**acc, **(t.options or {})}, batch, {}
        )

        request = karrio.Tracking.fetch(
            datatypes.TrackingRequest(
                tracking_numbers=tracking_numbers, options=options
            )
        )
        try:
            response = request.from_(gateway).parse()
        finally:
            # Carrier errors and malformed responses also have useful traces.
            _save_tracing(gateway, batch)

        _save_results(response, batch)

        logger.info(
            "Tracking batch processed",
            batch=f"{batch_num}/{total_batches}",
            count=len(batch),
        )

    except Exception as e:
        logger.warning(
            "Tracking batch failed",
            batch=f"{batch_num}/{total_batches}",
            error=str(e),
        )
        logger.exception("Tracking batch error")


def _save_results(response, batch: typing.List[models.Tracking]):
    """Persist tracking details for a single batch using bulk operations.

    Applies change detection in memory for each tracker, then saves all
    changed trackers in a single bulk_update call to avoid N+1 UPDATE queries.
    """
    tracking_details, _ = response if response else ([], [])
    changed_trackers = []

    for details in tracking_details or []:
        try:
            tracker = next(
                (t for t in batch if t.tracking_number == details.tracking_number),
                None,
            )
            if tracker is None:
                continue

            changes = serializers.apply_tracker_changes(
                tracker,
                dict(
                    events=details.events,
                    delivered=details.delivered,
                    status=utils.compute_tracking_status(details).value,
                    estimated_delivery=details.estimated_delivery,
                    options={
                        **(tracker.options or {}),
                        tracker.tracking_number: details.meta,
                    },
                    meta=details.meta,
                    info=lib.to_dict(details.info or {}),
                    images=details.images,
                ),
            )

            if changes:
                changed_trackers.append((tracker, changes))

        except Exception as e:
            logger.warning(
                "Failed to apply tracker changes",
                tracking_number=details.tracking_number,
                error=str(e),
            )
            logger.exception(
                "Tracker change error",
                tracking_number=details.tracking_number,
            )

    # Single bulk save for all changed trackers + batch shipment status updates
    try:
        serializers.bulk_save_trackers(changed_trackers)
    except Exception as e:
        logger.warning("Bulk save failed, falling back to individual saves", error=str(e))
        for tracker, changes in changed_trackers:
            try:
                tracker.save(update_fields=changes)
                if tracker.shipment_id:
                    # A rolled-back bulk update can leave the in-memory status
                    # ahead of the database. Reload once for the individual
                    # save, whose webhook serialises the entire shipment.
                    tracker.shipment = models.Shipment.all_objects.select_related(
                        "created_by"
                    ).get(pk=tracker.shipment_id)
                    serializers.update_shipment_tracker(tracker)
            except Exception as inner_e:
                logger.exception(
                    "Fallback save failed",
                    tracker_id=tracker.id,
                    error=str(inner_e),
                )


def _save_tracing(gateway: Gateway, batch: typing.List[models.Tracking]):
    """Persist API tracing records for a single batch."""
    try:
        context = serializers.get_object_context(batch[0])
        tracing.bulk_save_tracing_records(gateway.tracer, context=context)
    except Exception as e:
        logger.warning("Failed to save tracing records", error=str(e))
