from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, Mock
from uuid import UUID

import pytest

import mevo2glpi_worker_publisher.runtime.heartbeat as heartbeat_module
from mevo2glpi_common.backoff import ExponentialBackoffPolicy
from mevo2glpi_database import (
    AdvisoryLock,
    MailIngestionErrorScope,
    MailIngestionStage,
    WorkerRuntimeState,
)
from mevo2glpi_worker_publisher.graph import (
    GraphMailboxProtocol,
    GraphOperation,
    GraphTransportError,
)
from mevo2glpi_worker_publisher.publisher import (
    DiscoveryRetryOutcome,
    IdleOutcome,
    PublisherFailure,
    PublisherLifecycleProtocol,
    PublisherWorker,
    RetryScheduledOutcome,
)
from mevo2glpi_worker_publisher.runtime.context import RuntimeReportingPublisherWorker

_NOW = datetime(2026, 12, 3, 10, tzinfo=UTC)


@pytest.mark.parametrize(
    ("retry_pending", "last_error_from_ingestion", "expected_state"),
    [
        pytest.param(False, False, WorkerRuntimeState.RUNNING, id="empty-inbox"),
        pytest.param(True, False, WorkerRuntimeState.DEGRADED, id="waiting-for-retry"),
        pytest.param(False, True, WorkerRuntimeState.DEGRADED, id="ingestion-error"),
    ],
)
def test_publisher_reports_recovery_only_for_a_successful_inbox_probe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    retry_pending: bool,
    last_error_from_ingestion: bool,
    expected_state: WorkerRuntimeState,
) -> None:
    graph = Mock(spec=GraphMailboxProtocol)
    graph.list_messages.side_effect = [
        GraphTransportError(GraphOperation.LIST_MESSAGES),
        (),
    ]
    lifecycle = Mock(spec=PublisherLifecycleProtocol)
    lifecycle.resume_or_claim_next.return_value = None
    lifecycle.get_next_system_retry_at.return_value = None
    lifecycle.discover_messages.return_value = 0
    monotonic = Mock(return_value=0.0)
    publisher = PublisherWorker(
        mailbox_id=UUID(int=1),
        graph=graph,
        lifecycle=lifecycle,
        audio_root=tmp_path,
        retry_policy=ExponentialBackoffPolicy(initial_seconds=5, maximum_seconds=60),
        poll_interval_seconds=30,
        system_probe_interval_seconds=60,
        maximum_attachment_bytes=1024,
        now=lambda: _NOW,
    )
    repository = Mock()
    monkeypatch.setattr(
        heartbeat_module,
        "WorkerRuntimeStatusRepository",
        Mock(return_value=repository),
    )
    lock = MagicMock(spec=AdvisoryLock)
    heartbeat = heartbeat_module.PublisherRuntimeHeartbeatReporter(
        lock,
        heartbeat_interval_seconds=10,
        now=lambda: _NOW,
        monotonic=monotonic,
    )
    worker = RuntimeReportingPublisherWorker(
        worker=publisher,
        heartbeat=heartbeat,
        ownership_guard=lock.ensure_held,
        checkpoint_callback=heartbeat.pulse_if_due,
        wait_callback=Mock(),
    )

    failed = worker.run_once()
    assert isinstance(failed, DiscoveryRetryOutcome)
    assert repository.record_heartbeat.call_args.kwargs["state"] is (
        WorkerRuntimeState.DEGRADED
    )
    if retry_pending:
        lifecycle.get_next_system_retry_at.return_value = _NOW + timedelta(seconds=45)
    if last_error_from_ingestion:
        heartbeat.report_outcome(
            RetryScheduledOutcome(
                ingestion_uuid=UUID(int=2),
                stage=MailIngestionStage.VALIDATION,
                failure=PublisherFailure(
                    scope=MailIngestionErrorScope.SYSTEM,
                    category="graph_unavailable",
                    technical_code="transport_error",
                ),
                next_attempt_at=_NOW,
            )
        )

    # Recovery on the first successful scan must be reported before the next pulse.
    monotonic.return_value = 5.0
    idle = worker.run_once()

    assert isinstance(idle, IdleOutcome)
    assert idle.wait_seconds == (45 if retry_pending else 30)
    assert graph.list_messages.call_count == (1 if retry_pending else 2)
    recorded = repository.record_heartbeat.call_args.kwargs
    assert recorded["state"] is expected_state
    if expected_state is WorkerRuntimeState.RUNNING:
        assert recorded["error_category"] is None
        assert recorded["error_code"] is None
        assert recorded["current_ingestion_uuid"] is None
    else:
        assert recorded["error_category"] == "graph_unavailable"
        assert recorded["error_code"] == "transport_error"
