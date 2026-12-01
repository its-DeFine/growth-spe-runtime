"""Disabled desired-state plan for the existing agent-platform scheduler, NOT a scheduler."""

from dataclasses import dataclass
from datetime import timedelta

from .contracts import digest, instant


@dataclass(frozen=True)
class SchedulePlan:
    report_hours: int = 24
    opportunity_hours: int = 72
    timezone: str = "UTC"
    enabled: bool = False
    deployment_target: str | None = None
    effect_policy_revision: str | None = None

    def validate_activation(self):
        if self.report_hours <= 0 or self.opportunity_hours <= 0 or self.timezone != "UTC":
            raise ValueError("positive UTC interval required")
        if not self.deployment_target or not self.effect_policy_revision:
            raise PermissionError("exact deployment target and effect policy required")
        return {"eligible_for_host_review": True, "active_job_created": False}

    def slot(self, kind, anchor, now):
        """Pure test-clock slot calculation, not evidence that cron has run.

        72 hours is an anchored interval, NOT day-of-month */3 (uneven at month boundaries).
        Host deduplicates returned key and catches up at most one latest slot.
        """
        hours = {"reporting": self.report_hours, "opportunities": self.opportunity_hours}[kind]
        if hours <= 0:
            raise ValueError("positive interval required")
        index = int((instant(now) - instant(anchor)).total_seconds() // (hours * 3600))
        if index < 0:
            return None
        due = instant(anchor) + timedelta(hours=index * hours)
        return {
            "key": digest([kind, anchor, index, hours]),
            "due_at": due.isoformat(),
            "fixture_clock_only": True,
            "active_job_created": False,
        }
