"""Deterministic data-quality assessment for export eligibility.

Quality assessment is read-only by default. It does not alter source records,
approve qualification, verify an email, or perform exports.
"""

from .engine import assess_company, assess_database, export_ready_queue
from .models import QAIssue, QARecord, QAReport
from .persistence import persist_quality_run

__all__ = ["QAIssue", "QARecord", "QAReport", "assess_company", "assess_database", "export_ready_queue", "persist_quality_run"]
