"""Business-rule violations. The API layer maps these to HTTP 409 with `code`."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import Job


class DomainError(Exception):
    """Base class for every rule the domain refuses to break."""

    code = "rule_violation"

    def __init__(self, message: str, jobs: Sequence[Job] = ()) -> None:
        super().__init__(message)
        self.jobs = jobs  # the booked work standing in the way, when it is that


class CapacityExceeded(DomainError):
    """Technician already holds the maximum number of open jobs."""

    code = "capacity_exceeded"


class SkillMismatch(DomainError):
    """Technician does not have the skill the job requires."""

    code = "skill_mismatch"


class TechnicianUnavailable(DomainError):
    """Technician is deactivated and takes no new work."""

    code = "technician_inactive"


class ScheduleConflict(DomainError):
    """The start time breaks the shift, the arrival window, or another booked job."""

    code = "schedule_conflict"


class OnLeave(ScheduleConflict):
    """The technician is away then: on leave, or it is their weekly day off."""

    code = "on_leave"


class OnBreak(ScheduleConflict):
    """The job would run into the technician's daily break."""

    code = "on_break"


class BookedDuringLeave(DomainError):
    """Work is booked while they would be away. It may go back to the queue if the
    office says so; a customer may have been promised that time."""

    code = "booked_during_leave"


class UnderWayDuringLeave(DomainError):
    """They have set off for, or are at, a job they would be away for."""

    code = "under_way_during_leave"


class HasBookedWork(DomainError):
    """The technician still has jobs booked, so cannot be removed or deactivated."""

    code = "has_booked_work"


class CustomerHasOpenJobs(DomainError):
    """The customer still has work waiting or booked, so cannot be removed."""

    code = "customer_has_open_jobs"


class DeviceNotOfCustomer(DomainError):
    """A job's device must belong to the job's customer."""

    code = "device_not_of_customer"


class ServiceTypeExists(DomainError):
    """Two service types with one name could not be told apart when picking."""

    code = "service_type_exists"


class ChargedUnderWarranty(DomainError):
    """A repair under warranty cannot carry a fee."""

    code = "charged_under_warranty"


class NoFeeToCollect(DomainError):
    """There is nothing to collect until the service report carries a fee."""

    code = "no_fee"


class PaymentExceedsBalance(DomainError):
    """A payment cannot be more than what is still owed."""

    code = "payment_exceeds_balance"


class FeeBelowPaid(DomainError):
    """A corrected fee cannot be less than what was already collected."""

    code = "fee_below_paid"


class JobHasPayments(DomainError):
    """A job money was collected for cannot be cancelled."""

    code = "job_has_payments"


class UnknownMessageField(DomainError):
    """A message text asks for something that cannot be filled in."""

    code = "unknown_message_field"


class InvalidTransition(DomainError):
    """Job status change is not allowed from the current state."""

    code = "invalid_transition"


class NoAvailableTechnician(DomainError):
    """No technician can take the job right now."""

    code = "no_available_technician"
