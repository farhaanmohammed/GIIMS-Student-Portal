from django.db import transaction
from django.utils import timezone

from apps.academics.models import Course
from apps.admissions.models import Admission
from apps.fees.services import apply_course_fee_structure_to_admission
from apps.students.services import generate_student_id_for_enrollment


def enroll_admission(admission, user):
    """
    Transition admission from ENQUIRED to ENROLLED.

    Requires the admission's course to have an active ``FeeStructure``
    assigned. Atomically transitions the admission, assigns the permanent
    ``student_id``, and snapshots the course's fee structure into an approved
    ``FeePlan`` for the admission.
    """
    if admission.status != Admission.Status.ENQUIRED:
        raise ValueError("Only ENQUIRED admissions can be enrolled.")

    with transaction.atomic():
        admission = Admission.objects.select_for_update().get(pk=admission.pk)
        if admission.status != Admission.Status.ENQUIRED:
            raise ValueError("Only ENQUIRED admissions can be enrolled.")

        course = Course.objects.select_related("fee_structure").get(pk=admission.course_id)
        fee_structure = course.fee_structure
        if fee_structure is None or not fee_structure.is_active:
            raise ValueError(
                f"Cannot enroll student: course {course.code} does not have an active "
                "fee structure assigned."
            )

        admission.status = Admission.Status.ENROLLED
        admission.enrolled_at = timezone.now()
        admission.enrolled_by = user
        admission.save(update_fields=["status", "enrolled_at", "enrolled_by", "updated_at"])

        generate_student_id_for_enrollment(admission)
        apply_course_fee_structure_to_admission(admission, fee_structure, actor=user)
        return admission
