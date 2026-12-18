"""Management command to run the asynchronous CSV import worker."""

from __future__ import annotations

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.imports.error_classification import UnsupportedPostgresLocaleError
from apps.imports.worker_services import run_import_worker_loop


class Command(BaseCommand):
    """Run the PostgreSQL-backed asynchronous CSV import worker."""

    help = "Process queued CSV import jobs from PostgreSQL using SKIP LOCKED and lease fencing."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--concurrency",
            type=int,
            default=1,
            help="Number of concurrent worker threads (default: 1).",
        )
        parser.add_argument(
            "--poll-interval",
            type=float,
            default=1.0,
            help="Polling interval in seconds when queue is idle (default: 1.0).",
        )
        parser.add_argument(
            "--lease-seconds",
            type=int,
            default=int(getattr(settings, "IMPORT_JOB_LEASE_SECONDS", 90)),
            help="Worker lease duration in seconds (default: IMPORT_JOB_LEASE_SECONDS).",
        )
        parser.add_argument(
            "--heartbeat-interval",
            type=int,
            default=int(getattr(settings, "IMPORT_JOB_HEARTBEAT_INTERVAL_SECONDS", 15)),
            help="Secondary heartbeat renewal interval in seconds (default: 15).",
        )
        parser.add_argument(
            "--keepalive-interval",
            type=int,
            default=int(getattr(settings, "IMPORT_PRIMARY_KEEPALIVE_INTERVAL_SECONDS", 30)),
            help="Primary SELECT 1 keepalive interval in seconds (default: 30).",
        )
        parser.add_argument(
            "--statement-timeout-ms",
            type=int,
            default=int(getattr(settings, "IMPORT_STATEMENT_TIMEOUT_MS", 60000)),
            help="PostgreSQL transaction-local statement_timeout in milliseconds (default: 60000).",
        )
        parser.add_argument(
            "--once",
            action="store_true",
            help="Process currently eligible queued jobs and exit once the queue is empty.",
        )
        parser.add_argument(
            "--max-jobs",
            type=int,
            default=None,
            help="Optional maximum number of claimed jobs to process before exiting.",
        )

    def handle(self, *args, **options) -> None:
        concurrency = int(options["concurrency"])
        poll_interval = float(options["poll_interval"])
        lease_seconds = int(options["lease_seconds"])
        heartbeat_interval = int(options["heartbeat_interval"])
        keepalive_interval = int(options["keepalive_interval"])
        statement_timeout_ms = int(options["statement_timeout_ms"])
        once = bool(options["once"])
        max_jobs = options["max_jobs"]

        if concurrency < 1:
            raise CommandError("--concurrency must be >= 1.")
        if poll_interval <= 0:
            raise CommandError("--poll-interval must be > 0.")
        if lease_seconds < 10:
            raise CommandError("--lease-seconds must be >= 10.")
        if heartbeat_interval < 1:
            raise CommandError("--heartbeat-interval must be >= 1.")
        if keepalive_interval < 1:
            raise CommandError("--keepalive-interval must be >= 1.")
        if statement_timeout_ms < 1:
            raise CommandError("--statement-timeout-ms must be >= 1.")
        if max_jobs is not None and int(max_jobs) < 1:
            raise CommandError("--max-jobs must be >= 1.")

        self.stdout.write(
            self.style.NOTICE(
                f"Starting import worker (concurrency={concurrency}, lease={lease_seconds}s, "
                f"heartbeat={heartbeat_interval}s, once={once})."
            )
        )

        try:
            summary = run_import_worker_loop(
                concurrency=concurrency,
                poll_interval_seconds=poll_interval,
                lease_seconds=lease_seconds,
                heartbeat_interval_seconds=heartbeat_interval,
                keepalive_interval_seconds=keepalive_interval,
                statement_timeout_ms=statement_timeout_ms,
                once=once,
                max_jobs=max_jobs,
            )
        except UnsupportedPostgresLocaleError as exc:
            raise CommandError(str(exc)) from exc

        self.stdout.write(
            self.style.SUCCESS(
                f"Import worker stopped cleanly: processed={summary['processed']} "
                f"completed={summary['completed']} retried={summary['retried']} "
                f"deferred={summary['deferred']} failed={summary['failed']} fenced={summary['fenced']}."
            )
        )
