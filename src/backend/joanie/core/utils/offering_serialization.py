"""Serialize the course runs of an offering to synchronize them with webhooks."""

import logging

from joanie.core import enums

logger = logging.getLogger(__name__)


def get_serialized_course_runs(offering, visibility=None):
    """
    Synchronize course runs related to an offering.
    """
    product = offering.product
    certifying = product.type == enums.PRODUCT_TYPE_CERTIFICATE
    course = offering.course
    course_runs = course.course_runs.all()
    if not certifying:
        # All runs are sent with the same resource link (offering.uri) and the
        # last one wins: skip course runs the product does not target.
        target_course_runs = product.target_course_runs.filter(course=course)
        if target_course_runs.exists():
            course_runs = target_course_runs
    serialized_course_runs = []
    for course_run in course_runs:
        if course_run.is_archived:
            continue
        if serialized_runs := course_run.get_serialized(
            visibility=visibility,
            certifying=certifying,
            product=product,
        ):
            logger.debug("[SYNC] %s", serialized_runs)
            serialized_course_runs.append(serialized_runs)
    if serialized_course_runs:
        return serialized_course_runs

    return None
