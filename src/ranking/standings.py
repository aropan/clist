"""Persistence for independent rows of one locked contest."""

import json
from collections import Counter, defaultdict
from dataclasses import dataclass
from itertools import batched
from math import isfinite

from django.db import IntegrityError, connection, models, transaction
from django.db.models.deletion import Collector
from django.utils import timezone

from clist.models import Resource
from clist.templatetags.extras import canonize, place_as_n_place_field
from ranking.management.modules.excepts import ExceptionParseStandings
from ranking.models import (
    Account,
    Statistics,
    apply_statistic_account_changes,
    locked_statistic_win_counts,
    statistic_account_changes,
)


@dataclass
class StandingWrite:
    statistic: Statistics
    defaults: dict
    row: dict
    previous: dict
    changed: bool
    created: bool = False


class AccountResourcesChanged(ExceptionParseStandings):
    def __init__(self):
        super().__init__("Account cascade needs additional resource locks", preserve_reparse=True)


def lock_account_resources(resource_id, *, include_related=False):
    if not include_related:
        Account.lock_resource(resource_id)
        return {resource_id}

    # Account.related and Account.duplicate can cascade across resources. Follow
    # resource links because overrides can still change the accounts involved.
    quote = connection.ops.quote_name
    accounts = quote(Account._meta.db_table)
    resources = quote(Resource._meta.db_table)
    with connection.cursor() as cursor:
        cursor.execute(
            f"""
            WITH RECURSIVE links(source_id, target_id) AS MATERIALIZED (
                SELECT parent.resource_id, child.resource_id
                FROM {accounts} AS child
                JOIN {accounts} AS parent ON parent.id = child.related_id
                WHERE child.related_id IS NOT NULL AND child.resource_id <> parent.resource_id
                UNION
                SELECT parent.resource_id, child.resource_id
                FROM {accounts} AS child
                JOIN {accounts} AS parent ON parent.id = child.duplicate_id
                WHERE child.duplicate_id IS NOT NULL AND child.resource_id <> parent.resource_id
            ),
            affected(id) AS (
                VALUES (%s::bigint)
                UNION
                SELECT links.target_id
                FROM affected
                JOIN links ON links.source_id = affected.id
            )
            SELECT resource.id
            FROM {resources} AS resource
            JOIN affected ON affected.id = resource.id
            ORDER BY resource.id
            FOR NO KEY UPDATE OF resource
            """,
            [resource_id],
        )
        return {pk for (pk,) in cursor.fetchall()}


def _collect_account_deletion(accounts):
    collector = Collector(using=accounts.db, origin=accounts)
    collector.collect(accounts.all())
    return collector


def _account_deletion_resources(collector):
    return {account.resource_id for account in collector.data.get(Account, ())}


def _delete_account_cascade(collector, locked_resources):
    if not _account_deletion_resources(collector) <= locked_resources:
        # A link added while waiting may require an earlier lock. Roll back the
        # operation so a later run can take the complete set in order.
        raise AccountResourcesChanged()
    return collector.delete()


def delete_locked_account(account, locked_resources):
    collector = Collector(using=account._state.db, origin=account)
    collector.collect([account])
    return _delete_account_cascade(collector, locked_resources)


def delete_accounts(accounts, *, locked_resources=None):
    with transaction.atomic(using=accounts.db):
        if locked_resources is None:
            # Discover the cascade, lock resources, then reevaluate the selection.
            # A previously empty account can receive results while cleanup waits.
            affected = _account_deletion_resources(_collect_account_deletion(accounts))
            resources = Resource.objects.using(accounts.db).filter(pk__in=affected).order_by("pk")
            locked_resources = set(resources.select_for_update(no_key=True).values_list("pk", flat=True))
        collector = _collect_account_deletion(accounts)
        return _delete_account_cascade(collector, locked_resources)


def refresh_standings_account(account, current=None):
    """Refresh the cached profile and the baseline used by count_resource_accounts."""
    if current is None:
        current = Account.objects.select_for_update(no_key=True).get(pk=account.pk)
    for field in ("info", "deleted", "account_type", "rating", "rating50", "rating_update_time", "resource_rank"):
        setattr(account, field, getattr(current, field))
    account._original_account_type = current.account_type


def prepare_statistic_update(statistic, defaults):
    """Apply incoming fields in memory and return whether the stored payload differs."""
    if defaults.get("skip_in_stats", statistic.skip_in_stats) != statistic.skip_in_stats:
        statistic.remember_participation()
    changed = False
    for field, value in defaults.items():
        if not changed:
            if field == "resource":
                changed = statistic.resource_id != value.pk
            else:
                previous = getattr(statistic, field)
                expected = str(value) if field == "place" and value is not None else value
                changed = previous != expected
                # Python considers True and 1 equal, but their JSON types differ.
                if not changed and field == "addition":
                    changed = canonize(previous) != canonize(value)
        setattr(statistic, field, value)
    return changed


def _accepts_rating(account, addition, rating_time):
    if rating_time is None or "new_rating" not in addition:
        return False
    return (
        "rating" not in account.info or account.rating_update_time is None or account.rating_update_time < rating_time
    )


def _set_standings_rating(account, addition, rating_time):
    if not _accepts_rating(account, addition, rating_time):
        return False
    account.info["rating"] = addition["new_rating"]
    account.rating_update_time = rating_time
    return True


def save_standings_rating(account, addition, rating_time):
    if not _accepts_rating(account, addition, rating_time):
        return
    refresh_standings_account(account)
    if _set_standings_rating(account, addition, rating_time):
        account.save(update_fields=["info", "rating_update_time"])


def _batch_payload(group, fields):
    """Use Django's column conversions before encoding the PostgreSQL recordset."""
    payload = []
    for pk, (_, values) in group.items():
        row = {"id": pk}
        for field in fields:
            value = values[field.name]
            value = field.get_prep_value(value.pk if field.is_relation else value)
            if value is not None and isinstance(field, models.DateTimeField):
                value = value.isoformat()
            if isinstance(field, models.FloatField) and value is not None and not isfinite(value):
                # PostgreSQL accepts nonfinite floats in numeric columns when passed as strings.
                value = str(value)
            row[field.column] = value
        payload.append(row)
    return json.dumps(payload)


def _update_rows(model, rows):
    """Write one batch, keeping an omitted field distinct from an explicit null."""
    groups = defaultdict(dict)
    seen = set()
    for instance, values in rows:
        if instance.pk is None or instance.pk in seen:
            raise ValueError(f"Invalid standings target for {model.__name__}")
        seen.add(instance.pk)
        groups[tuple(sorted(values))][instance.pk] = instance, values

    quote = connection.ops.quote_name
    table = quote(model._meta.db_table)
    for names, group in groups.items():
        if model is Account and "n_win" in names:
            wins = locked_statistic_win_counts(list(group))
            for pk, (_, values) in group.items():
                values["n_win"] = wins.get(pk, 0)
        fields = [model._meta.get_field(name) for name in names]
        columns = ["id bigint"]
        assignments = ['"modified" = %s']
        returning = ["modified"]
        for field in fields:
            column = quote(field.column)
            # Assign from text so the destination rejects overlong values like an ORM save.
            sql_type = "text" if isinstance(field, models.CharField) else field.db_type(connection)
            columns.append(f"{column} {sql_type}")
            value = f"v.{column}"
            if model is Account:
                if field.name == "info":
                    value = f"t.{column} || {value}"
                elif field.name in ("last_activity", "last_rating_activity"):
                    value = f"GREATEST(t.{column}, {value})"
                    returning.append(field.name)
                elif field.name == "n_win":
                    returning.append(field.name)
                elif field.name not in ("rating", "rating50", "rating_update_time", "resource_rank"):
                    value = f"COALESCE(t.{column}, 0) + {value}"
                    returning.append(field.name)
            assignments.append(f"{column} = {value}")

        # Identifiers and SQL types come from the models. All row data is bound.
        result_columns = ", ".join(f"t.{quote(name)}" for name in returning)
        sql = (
            f"UPDATE {table} AS t SET {', '.join(assignments)} "
            f"FROM jsonb_to_recordset(%s::jsonb) AS v({', '.join(columns)}) "
            f"WHERE t.id = v.id RETURNING t.id, {result_columns}"
        )
        with connection.cursor() as cursor:
            cursor.execute(sql, [timezone.now(), _batch_payload(group, fields)])
            saved = {pk: values for pk, *values in cursor.fetchall()}
        if saved.keys() != group.keys():
            raise RuntimeError(f"Incomplete standings update for {table}")
        for pk, values in saved.items():
            for field, value in zip(returning, values, strict=True):
                setattr(group[pk][0], field, value)


def _update_result_counters(results, contest, resource, fields):
    account_changes = []
    for result in results:
        result.resource = resource
        result.contest = contest
        diff, _ = statistic_account_changes(result, created=False, update_fields=fields)
        if diff:
            account_changes.append((result.account, diff))
    _update_rows(Account, account_changes)


def reset_standings_places(ids, contest, resource, *, batch_size):
    """Remove old places and their contributions before applying the first page."""
    # Match the place filter in set_resources_accounts. A rebuild can
    # exclude a live placement even if the contest has since finished.
    rebuilt = models.Q(
        skip_in_stats=False, contest__stage__isnull=True, contest__invisible=False, contest__end_time__lt=timezone.now()
    )
    for batch in batched(sorted(ids), batch_size, strict=False):
        rows = Statistics.objects.filter(pk__in=batch).select_related("account").order_by("pk")
        results = list(rows.annotate(in_rebuild=rebuilt).select_for_update(of=("self",)))
        rows.update(place=None, place_as_int=None)
        placed = {
            r.account_id: r.in_rebuild and r.created > contest.end_time for r in results if r._stats.get("n_places")
        }
        remaining = defaultdict(Counter)
        if placed:
            places = (
                Statistics.objects
                .filter(account_id__in=placed.keys(), place_as_int__range=(1, 10))
                .values("account_id", "place_as_int", "contest__kind")
                .annotate(total=models.Count("pk"), included=models.Count("pk", filter=rebuilt))
            )
            for entry in places:
                account_id = entry["account_id"]
                # If this place could already have been dropped, protect every
                # possible survivor. Otherwise reserve only guaranteed counts.
                count = entry["total"]
                if placed[account_id]:
                    count = entry["included"] if resource.is_major_kind(entry["contest__kind"]) else 0
                remaining[account_id][place_as_n_place_field(entry["place_as_int"])] += count
        for result in results:
            if field := place_as_n_place_field(result.place_as_int):
                count = min(result.account.n_places or 0, getattr(result.account, field) or 0)
                if count <= remaining[result.account_id][field]:
                    result._stats.pop("n_places", None)
                    result._stats.pop(field, None)
            result.place = result.place_as_int = None
        _update_result_counters(results, contest, resource, ["place", "place_as_int"])


def locked_results(statistics, pks, *, batch_size):
    """Lock in primary key order, then yield surviving rows in standings order."""
    rows = (
        statistics
        .select_for_update(of=("self",))
        .select_related("account")
        .only(
            "account__key",
            "addition",
            "last_activity",
            "medal",
            "n_first_ac",
            "place",
            "place_as_int",
            "skip_in_stats",
            "solving",
        )
        .order_by("pk")
    )
    for ids in batched(pks, batch_size, strict=False):
        batch = rows.filter(pk__in=ids).in_bulk()
        for pk in ids:
            if pk in batch:
                yield batch[pk]


def save_standings_awards(results, contest, resource, *, batch_size):
    """Apply the combined award delta without refreshing retained result timestamps."""
    fields = ["addition", "n_first_ac", "medal"]
    for batch in batched(results, batch_size, strict=False):
        Statistics.objects.bulk_update(batch, fields)
        _update_result_counters(batch, contest, resource, fields)


def needs_account_save(account):
    profile_type = account.profile_account_type()
    return (
        account.deleted
        or account.info.get("download_avatar_url_")
        or (profile_type and profile_type != account.account_type)
    )


def _account_rows(writes, rating_time, rating_updates):
    pending = {}
    for write in writes:
        stat = write.statistic
        account = stat.account
        diff, activity = {}, {}
        if write.changed:
            diff, activity = statistic_account_changes(stat, created=write.created, update_fields=write.defaults)
            activity = {
                name: value
                for name, value in activity.items()
                if not getattr(account, name) or getattr(account, name) < value
            }
        if diff or activity or _accepts_rating(account, stat.addition, rating_time):
            if account.pk in pending:
                raise ValueError("Duplicate account in standings batch")
            pending[account.pk] = stat, diff, activity

    if not pending:
        return
    locked = Account.objects.select_for_update(no_key=True).filter(pk__in=pending).order_by("pk")
    for current in locked:
        stat, diff, activity = pending.pop(current.pk)
        account = stat.account
        refresh_standings_account(account, current)
        rated = _set_standings_rating(account, stat.addition, rating_time)
        if needs_account_save(account):
            if rated:
                account.save(update_fields=["info", "rating_update_time"])
            apply_statistic_account_changes(account, diff, activity)
            continue

        values = {**diff, **activity}
        if rated or diff or activity:
            fields = []
            if account.sync_rating(fields):
                rating_updates.add(account.resource_id)
            values.update({field: getattr(account, field) for field in fields})
        if rated:
            values.update(info={"rating": account.info["rating"]}, rating_update_time=rating_time)
        if values:
            yield account, values
    if pending:
        raise RuntimeError("Missing standings accounts")


def _insert_statistics(missing):
    keys = [(write.statistic.account_id, write.statistic.contest_id) for write in missing]
    with transaction.atomic():
        inserted = Statistics.objects.bulk_create([write.statistic for write in missing])
    by_key = {(stat.account_id, stat.contest_id): stat for stat in inserted}
    ids = {stat.pk for stat in inserted}
    if None in ids or len(ids) != len(keys) or len(by_key) != len(keys) or by_key.keys() != set(keys):
        raise RuntimeError("Incomplete standings insert")
    for key, write in zip(keys, missing, strict=True):
        write.statistic = by_key[key]


def _participation_conflict(error):
    cause = error.__cause__
    if getattr(cause, "sqlstate", None) != "23505" or cause.diag.table_name != Statistics._meta.db_table:
        return False
    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(cursor, Statistics._meta.db_table)
    constraint = constraints.get(cause.diag.constraint_name)
    return constraint and constraint["unique"] and set(constraint["columns"]) == {"account_id", "contest_id"}


def _reconcile_missing(missing, rating_time):
    # The savepoint rolled back the entire insert. Discard every provisional ID.
    locked = Statistics.objects.select_for_update(of=("self",))
    for write in missing:
        account = write.statistic.account
        contest = write.statistic.contest
        save_standings_rating(account, write.defaults["addition"], rating_time)
        stat, created = locked.get_or_create(account=account, contest=contest, defaults=write.defaults)
        write.statistic, write.created = stat, created
        if created:
            continue
        stat.account, stat.contest = account, contest
        write.changed = prepare_statistic_update(stat, write.defaults)
        if write.changed:
            stat.save(update_fields=list(write.defaults))
        else:
            Statistics.objects.filter(pk=stat.pk).update(modified=timezone.now())


def save_standings_batch(writes, rating_time, rating_updates):
    """Persist a batch while the caller holds the resource and contest row locks."""
    if not writes:
        return
    existing = [write for write in writes if not write.created]
    _update_rows(Statistics, ((write.statistic, write.defaults) for write in existing if write.changed))
    missing = [write for write in writes if write.created]
    if missing:
        try:
            _insert_statistics(missing)
        except IntegrityError as error:
            if not _participation_conflict(error):
                raise
            _reconcile_missing(missing, rating_time)
            # Normal saves already applied the recovered group's account effects.
            writes = existing
    _update_rows(Account, _account_rows(writes, rating_time, rating_updates))
